#!/usr/bin/env python3
"""
Pi Kiosk Web Interface - Complete version
"""

import json
import os
import socket
import subprocess
import threading
import logging
import time
import re
import random
from pathlib import Path
from functools import wraps
from datetime import datetime
from typing import Dict, List, Optional, Any
import fcntl
from dataclasses import dataclass, asdict

from flask import Flask, request, jsonify, render_template_string, redirect, url_for, session
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_wtf import CSRFProtect
from werkzeug.security import check_password_hash
import secrets
import requests

# ============================================================================
# Configuration
# ============================================================================

@dataclass
class Config:
    """Application configuration"""
    config_file: Path = Path.home() / 'kiosk-config.json'
    playlist_file: Path = Path('/tmp/kiosk_playlist.m3u')
    socket_path: Path = Path('/tmp/kiosk_mpv.sock')
    mpv_log: Path = Path('/tmp/kiosk_mpv.log')
    kiosk_log: Path = Path('/tmp/kiosk_web.log')
    
    # Timeouts
    mpv_start_timeout: int = 30
    socket_connect_timeout: int = 5
    command_timeout: int = 10

CONFIG = Config()

# ============================================================================
# Logging Setup
# ============================================================================

def setup_logging():
    """Configure logging"""
    log_file = CONFIG.kiosk_log
    log_file.parent.mkdir(parents=True, exist_ok=True)
    
    # Rotate log if too big
    if log_file.exists() and log_file.stat().st_size > 1024 * 1024:  # 1MB
        backup = log_file.with_suffix('.log.old')
        if backup.exists():
            backup.unlink()
        log_file.rename(backup)
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        handlers=[
            logging.FileHandler(log_file),
            logging.StreamHandler()
        ]
    )
    return logging.getLogger(__name__)

logger = setup_logging()

# ============================================================================
# Video metadata (title/thumbnail) - lightweight, cached
# ============================================================================
# The playlist and "Now Playing" header used to show raw YouTube URLs / IDs,
# which is unreadable once there are more than a couple of entries (and
# actively confusing when several are similar-sounding live streams). This
# uses YouTube's public oEmbed endpoint - a single small JSON GET, no API key
# - rather than shelling out to yt-dlp just to read a title. Cached to disk
# since a video's title/thumbnail essentially never change, so this only
# costs a network round-trip the first time each video is seen.

VIDEO_META_CACHE_FILE = Path.home() / 'kiosk_video_meta_cache.json'
_video_meta_cache: Optional[Dict[str, Dict[str, Any]]] = None
_video_meta_lock = threading.Lock()

def _extract_video_id(url: str) -> Optional[str]:
    if not url:
        return None
    match = re.search(r'(?:v=|youtu\.be/|embed/)([a-zA-Z0-9_-]{11})', url)
    if match:
        return match.group(1)
    if re.match(r'^[a-zA-Z0-9_-]{11}$', url.strip()):
        return url.strip()
    return None

def _load_video_meta_cache() -> Dict[str, Dict[str, Any]]:
    global _video_meta_cache
    if _video_meta_cache is not None:
        return _video_meta_cache
    try:
        with open(VIDEO_META_CACHE_FILE) as f:
            _video_meta_cache = json.load(f)
    except Exception:
        _video_meta_cache = {}
    return _video_meta_cache

def _save_video_meta_cache():
    try:
        tmp = VIDEO_META_CACHE_FILE.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump(_video_meta_cache, f)
        tmp.replace(VIDEO_META_CACHE_FILE)
    except Exception as e:
        logger.warning(f"Failed to save video metadata cache: {e}")

def get_video_metadata(url: str) -> Dict[str, Any]:
    """{'title', 'thumbnail', 'available'} for a YouTube URL/ID. Falls back
    to the bare video ID as the title if the lookup fails or the URL isn't
    recognizable, so callers never need a separate error path."""
    video_id = _extract_video_id(url)
    if not video_id:
        return {'title': url, 'thumbnail': None, 'available': True}

    fallback = {
        'title': video_id,
        'thumbnail': f'https://i.ytimg.com/vi/{video_id}/mqdefault.jpg',
        'available': True
    }

    with _video_meta_lock:
        cache = _load_video_meta_cache()
        if video_id in cache:
            return cache[video_id]

        try:
            resp = requests.get(
                'https://www.youtube.com/oembed',
                params={'url': f'https://www.youtube.com/watch?v={video_id}', 'format': 'json'},
                timeout=5
            )
        except Exception as e:
            logger.warning(f"oEmbed lookup failed for {video_id}: {e}")
            # Network hiccup - don't cache a failure permanently for what
            # might just be a transient DNS/connectivity blip.
            return fallback

        if resp.status_code == 200:
            data = resp.json()
            meta = {
                'title': data.get('title') or video_id,
                'thumbnail': data.get('thumbnail_url') or fallback['thumbnail'],
                'available': True
            }
        elif resp.status_code == 404:
            # Confirmed gone (deleted/private) - worth caching permanently
            # so we don't re-check a known-dead video on every page load.
            meta = {'title': f'Unavailable ({video_id})', 'thumbnail': None, 'available': False}
        elif resp.status_code in (401, 403):
            # oEmbed itself refuses metadata (uploader restricted embedding)
            # - confirmed via yt-dlp that videos in this state can still
            # play fine, so this isn't "unavailable", just "no nicer title
            # available". Cache the ID-as-title fallback so we're not
            # re-requesting a title that will never come on every page load.
            meta = dict(fallback)
        else:
            # Rate-limited or a transient server error - don't cache either.
            return fallback

        cache[video_id] = meta
        _save_video_meta_cache()
        return meta

# ============================================================================
# Configuration Manager
# ============================================================================

class ConfigManager:
    """Thread-safe configuration management"""
    
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cache: Optional[Dict] = None
        self._cache_time = 0
        self._cache_ttl = 2
        
    def _read_with_lock(self) -> Dict:
        """Read config with file lock"""
        default_config = {'urls': [], 'settings': {'volume': 100}}
        
        if not self.config_path.exists():
            logger.warning(f"Config file not found, creating default")
            self._write_with_lock(default_config)
            return default_config
            
        for attempt in range(3):
            try:
                with open(self.config_path, 'r') as f:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                    try:
                        data = json.load(f)
                        # Ensure structure
                        if 'urls' not in data:
                            data['urls'] = []
                        if 'settings' not in data:
                            data['settings'] = {}
                        if 'volume' not in data['settings']:
                            data['settings']['volume'] = 100
                        return data
                    finally:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except json.JSONDecodeError as e:
                logger.warning(f"Config JSON error (attempt {attempt + 1}): {e}")
                time.sleep(0.1)
            except Exception as e:
                logger.warning(f"Config read error (attempt {attempt + 1}): {e}")
                time.sleep(0.1)
        
        # If all fails, backup corrupt file
        if self.config_path.exists():
            backup = self.config_path.with_suffix('.json.bak')
            try:
                import shutil
                shutil.copy2(self.config_path, backup)
                logger.error(f"Corrupt config backed up to {backup}")
            except:
                pass
        
        return default_config
    
    def _write_with_lock(self, data: Dict):
        """Write config with file lock"""
        temp_path = self.config_path.with_suffix('.tmp')
        
        try:
            with open(temp_path, 'w') as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            
            # Atomic rename
            temp_path.replace(self.config_path)
        except Exception as e:
            logger.error(f"Error writing config: {e}")
            raise
    
    def get(self) -> Dict:
        """Get current config with caching"""
        with self._lock:
            now = time.time()
            if self._cache is None or (now - self._cache_time) > self._cache_ttl:
                self._cache = self._read_with_lock()
                self._cache_time = now
            return self._cache.copy()
    
    def update(self, updater):
        """Update config with function"""
        with self._lock:
            config = self._read_with_lock()
            updater(config)
            self._write_with_lock(config)
            self._cache = config
            self._cache_time = time.time()

# ============================================================================
# MPV Controller
# ============================================================================

class MPVController:
    """MPV process and IPC controller"""
    
    def __init__(self, config_manager: ConfigManager):
        self.config = config_manager
        self._ipc_lock = threading.RLock()
        
    def send_command(self, command: Dict, timeout: float = 5) -> List[Dict]:
        """Send command to MPV via IPC socket"""
        if not CONFIG.socket_path.exists():
            logger.debug(f"Socket not found: {CONFIG.socket_path}")
            return []
        
        with self._ipc_lock:
            try:
                # Create socket connection
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(str(CONFIG.socket_path))
                
                # Send command
                cmd_str = json.dumps(command) + '\n'
                sock.sendall(cmd_str.encode())
                
                # Receive response
                responses = []
                buffer = ''
                start_time = time.time()
                
                while time.time() - start_time < timeout:
                    try:
                        data = sock.recv(4096).decode()
                        if not data:
                            break
                        buffer += data
                        
                        # Process complete lines
                        while '\n' in buffer:
                            line, buffer = buffer.split('\n', 1)
                            line = line.strip()
                            if line:
                                try:
                                    responses.append(json.loads(line))
                                except json.JSONDecodeError as e:
                                    logger.debug(f"JSON decode error: {e}")
                    except socket.timeout:
                        break
                    except Exception as e:
                        logger.debug(f"Receive error: {e}")
                        break
                
                sock.close()
                return responses
                
            except ConnectionRefusedError:
                logger.debug("Connection refused - MPV may not be running")
                return []
            except FileNotFoundError:
                logger.debug("Socket file not found")
                return []
            except Exception as e:
                logger.debug(f"Socket error: {type(e).__name__}: {e}")
                return []

    def is_running(self) -> bool:
        """Whether mpv is actually up and responding on the IPC socket - not
        just whether the socket file exists (a stale socket file can be left
        behind after a crash). reload_playlist() below calls this; it was
        referenced but never defined, which made /api/sync 500 every time."""
        if not CONFIG.socket_path.exists():
            return False
        responses = self.send_command({"command": ["get_property", "mpv-version"]})
        return any(r.get('error') == 'success' for r in responses)

    def get_status(self) -> Dict:
        """Get current playback status"""
        status = {
            'running': False,
            'connected': False,
            'current_video': 'Not connected',
            'next_video': 'Unknown',
            'paused': False,
            'time_pos': 0,
            'duration': 0,
            'time_remaining': None,
            'socket_exists': CONFIG.socket_path.exists()
        }
        
        # Check if socket exists
        if not CONFIG.socket_path.exists():
            status['current_video'] = 'Player not started'
            return status
        
        # Try to get MPV version to test connection
        version_resp = self.send_command({"command": ["get_property", "mpv-version"]})
        if not version_resp:
            status['current_video'] = 'Player not responding'
            return status
        
        # Check if response contains success
        for resp in version_resp:
            if resp.get('error') == 'success':
                status['running'] = True
                status['connected'] = True
                break
        
        if not status['running']:
            status['current_video'] = 'Player error'
            return status
        
        # Get playlist and current video
        try:
            playlist_resp = self.send_command({"command": ["get_property", "playlist"]})
            if playlist_resp and 'data' in playlist_resp[0]:
                pl = playlist_resp[0]['data']
                for i, e in enumerate(pl):
                    if e.get('current'):
                        # Get filename
                        filename = e.get('filename', 'Unknown')

                        # Real title instead of the raw URL/ID for YouTube
                        # entries; anything else just gets length-truncated.
                        if 'youtube.com' in filename or 'youtu.be' in filename:
                            filename = get_video_metadata(filename)['title']
                        elif len(filename) > 50:
                            filename = filename[:47] + '...'

                        status['current_video'] = filename

                        # Get next video
                        if i + 1 < len(pl):
                            next_filename = pl[i + 1].get('filename', 'Unknown')
                            if 'youtube.com' in next_filename or 'youtu.be' in next_filename:
                                next_filename = get_video_metadata(next_filename)['title']
                            elif len(next_filename) > 50:
                                next_filename = next_filename[:47] + '...'
                            status['next_video'] = next_filename
                        break
        except Exception as e:
            logger.error(f"Error getting playlist: {e}")
        
        # Get pause state
        try:
            pause_resp = self.send_command({"command": ["get_property", "pause"]})
            if pause_resp and 'data' in pause_resp[0]:
                status['paused'] = pause_resp[0]['data']
        except:
            pass
        
        # Get time position
        try:
            time_resp = self.send_command({"command": ["get_property", "time-pos"]})
            if time_resp and 'data' in time_resp[0]:
                status['time_pos'] = time_resp[0]['data'] or 0
        except:
            pass
        
        # Get duration
        try:
            dur_resp = self.send_command({"command": ["get_property", "duration"]})
            if dur_resp and 'data' in dur_resp[0]:
                status['duration'] = dur_resp[0]['data'] or 0
        except:
            pass
        
        if status['duration'] and status['time_pos']:
            status['time_remaining'] = max(0, status['duration'] - status['time_pos'])

        return status

    def set_volume(self, volume: int):
        """Set volume"""
        volume = max(0, min(100, volume))
        self.send_command({"command": ["set_property", "volume", volume]})
        
        # Save to config
        def update_vol(cfg):
            if 'settings' not in cfg:
                cfg['settings'] = {}
            cfg['settings']['volume'] = volume
        
        self.config.update(update_vol)
    
    def reload_playlist(self) -> bool:
        """Reload playlist without restarting"""
        if not self.is_running():
            logger.info("MPV not running, cannot reload")
            return False
        
        try:
            config = self.config.get()
            urls = config.get('urls', [])
            
            if not urls:
                logger.warning("No URLs to reload")
                return False
            
            # playlist-clear specifically keeps whatever's currently playing
            # (documented mpv behavior, so a sync never causes a jarring
            # stop) - which means after re-appending everything fresh below,
            # that old kept entry is still sitting there as an orphaned
            # duplicate of whatever was already playing unless removed.
            self.send_command({"command": ["playlist-clear"]})
            time.sleep(0.2)

            # Add all videos
            for item in urls:
                url = item['url'] if isinstance(item, dict) else item
                url = self._normalize_url(url)
                self.send_command({"command": ["loadfile", url, "append-play"]})
                time.sleep(0.1)

            # The pre-existing kept entry is always at index 0 - it's the
            # sole survivor of playlist-clear, and appends only add after it.
            self.send_command({"command": ["playlist-remove", 0]})

            # Start from beginning
            if urls:
                self.send_command({"command": ["set", "playlist-pos", 0]})

            logger.info(f"Playlist reloaded with {len(urls)} videos")
            return True
        except Exception as e:
            logger.error(f"Playlist reload failed: {e}")
            return False
    
    @staticmethod
    def _normalize_url(url: str) -> str:
        """Normalize YouTube URLs"""
        url = url.strip()
        
        # Already full URL
        if 'youtube.com' in url or 'youtu.be' in url:
            return url
        
        # Just the video ID (11 characters)
        if re.match(r'^[a-zA-Z0-9_-]{11}$', url):
            return f'https://www.youtube.com/watch?v={url}'
        
        # watch?v= format
        if url.startswith('watch?v='):
            return f'https://www.youtube.com/{url}'
        
        return url

# ============================================================================
# Flask App
# ============================================================================

SECRET_KEY_FILE = Path.home() / '.kiosk_secret_key'

def _load_or_create_secret_key() -> str:
    """A random key generated fresh on every process start (the old
    behavior) invalidates every logged-in session - and every CSRF token -
    on each restart/redeploy, forcing a re-login each time. Persisting it
    keeps sessions alive across restarts instead."""
    try:
        if SECRET_KEY_FILE.exists():
            key = SECRET_KEY_FILE.read_text().strip()
            if key:
                return key
    except Exception as e:
        logger.warning(f"Could not read persisted secret key, generating a new one: {e}")

    key = secrets.token_hex(32)
    try:
        SECRET_KEY_FILE.write_text(key)
        SECRET_KEY_FILE.chmod(0o600)
    except Exception as e:
        logger.warning(f"Could not persist secret key - sessions won't survive a restart: {e}")
    return key

app = Flask(__name__)
app.secret_key = _load_or_create_secret_key()

# Protects every state-changing request (POST/PUT/PATCH/DELETE) - the admin
# API routes (add/remove video, volume, seek, shuffle, sync) were plain
# fetch() calls with no token, so a malicious page open in another tab could
# have silently ridden the logged-in session's cookie to trigger them.
# csrf_token() becomes available in every Jinja template automatically once
# this is initialized. The login form and the dashboard's JS fetch() calls
# both needed to start sending it - see LOGIN_TEMPLATE and INDEX_TEMPLATE.
csrf = CSRFProtect(app)

# Initialize managers
config_manager = ConfigManager(CONFIG.config_file)
mpv = MPVController(config_manager)

# Login manager
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# User database - password is scrypt-hashed (via werkzeug.security), not
# stored in plaintext. To set a new one, generate a fresh hash with:
#   python3 -c "from werkzeug.security import generate_password_hash as g; print(g('new-password-here'))"
# and paste the result in below.
USERS = {
    'admin': {
        'password_hash': 'scrypt:32768:8:1$UXrzgSBdXx49ZfP1$2c7d3f4a0886306ad3225c5b7abc998c5e50c355287e5dfde8265956f64e526355c8c6101c7b7351968b4f31c31c13f21d8ad9cfb922d888d2a11b62739430cf',
        'role': 'admin'
    }
}

class User(UserMixin):
    def __init__(self, id, role='admin'):
        self.id = id
        self.role = role

@login_manager.user_loader
def load_user(user_id):
    user = USERS.get(user_id)
    if user:
        return User(user_id, user['role'])
    return None

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'admin':
            return jsonify({'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated_function

# ============================================================================
# HTML Templates
# ============================================================================

LOGIN_TEMPLATE = '''<!DOCTYPE html>
<html>
<head>
    <title>Pi Kiosk - Login</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); min-height: 100vh; }
        .login-card { border: none; border-radius: 15px; box-shadow: 0 10px 30px rgba(0,0,0,0.2); }
    </style>
</head>
<body>
    <div class="container">
        <div class="row justify-content-center mt-5">
            <div class="col-md-4">
                <div class="card login-card">
                    <div class="card-body p-5">
                        <h3 class="text-center mb-4">Pi Kiosk</h3>
                        {% if error %}
                        <div class="alert alert-danger">{{ error }}</div>
                        {% endif %}
                        <form method="post">
                            <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
                            <div class="mb-3">
                                <input type="text" name="username" class="form-control" placeholder="Username" required>
                            </div>
                            <div class="mb-3">
                                <input type="password" name="password" class="form-control" placeholder="Password" required>
                            </div>
                            <button type="submit" class="btn btn-primary w-100">Login</button>
                        </form>
                    </div>
                </div>
            </div>
        </div>
    </div>
</body>
</html>'''

INDEX_TEMPLATE = '''<!DOCTYPE html>
<html>
<head>
    <title>Pi Kiosk Control</title>
    <meta name="csrf-token" content="{{ csrf_token() }}">
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css" rel="stylesheet">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        .status-card { background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; }
        .video-item { transition: all 0.3s; }
        .video-item:hover { transform: translateX(5px); background-color: #f8f9fa; }
        .progress-bar { transition: width 0.1s linear; }
        .btn-toolbar { gap: 0.5rem; }
        .status-warning { background-color: #ffc107; color: #000; }
        .status-error { background-color: #dc3545; color: #fff; }
    </style>
</head>
<body class="bg-light">
    <nav class="navbar navbar-dark bg-primary">
        <div class="container-fluid">
            <span class="navbar-brand"><i class="bi bi-tv"></i> Pi Kiosk</span>
            <div>
                <span class="text-white me-3">{{ current_user.id }}</span>
                <a href="/logout" class="btn btn-outline-light btn-sm">
                    <i class="bi bi-box-arrow-right"></i> Logout
                </a>
            </div>
        </div>
    </nav>

    <!-- Toast notifications - replaces alert() for success/error feedback -->
    <div class="toast-container position-fixed top-0 end-0 p-3" style="z-index: 1080;">
        <div id="app-toast" class="toast align-items-center border-0" role="alert" aria-live="assertive" aria-atomic="true">
            <div class="d-flex">
                <div class="toast-body" id="app-toast-body"></div>
                <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
            </div>
        </div>
    </div>

    <!-- Reusable confirmation dialog - replaces confirm() for destructive actions -->
    <div class="modal fade" id="confirm-modal" tabindex="-1" aria-hidden="true">
        <div class="modal-dialog modal-dialog-centered">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title"><i class="bi bi-question-circle"></i> Confirm</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body" id="confirm-modal-body"></div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
                    <button type="button" class="btn btn-danger" id="confirm-modal-confirm-btn">Confirm</button>
                </div>
            </div>
        </div>
    </div>

    <div class="container py-4">
        <!-- Status Card -->
        <div class="card status-card mb-4 shadow">
            <div class="card-body">
                <div class="d-flex justify-content-between align-items-center mb-3">
                    <h5 class="mb-0"><i class="bi bi-play-circle"></i> Now Playing</h5>
                    <span class="badge bg-light text-dark" id="player-status">Loading...</span>
                </div>
                
                <div id="current-video" class="h5 mb-3">Loading...</div>
                <div id="next-video" class="text-white-50 small mb-3">Next: Loading...</div>
                <div id="socket-status" class="small text-white-50 mb-2"></div>
                
                <div class="progress mb-3" style="height: 10px;">
                    <div id="progress-bar" class="progress-bar bg-success" style="width: 0%"></div>
                </div>
                
                <div class="btn-toolbar justify-content-between">
                    <div class="btn-group">
                        <button class="btn btn-light" onclick="control('prev')">
                            <i class="bi bi-skip-backward"></i>
                        </button>
                        <button id="pause-btn" class="btn btn-light" onclick="togglePause()">
                            <i class="bi bi-pause"></i>
                        </button>
                        <button class="btn btn-light" onclick="control('next')">
                            <i class="bi bi-skip-forward"></i>
                        </button>
                    </div>
                    <div class="btn-group">
                        <button class="btn btn-light" onclick="seek(-10)">-10s</button>
                        <button class="btn btn-light" onclick="seek(10)">+10s</button>
                        <button class="btn btn-light" onclick="seek(-30)">-30s</button>
                        <button class="btn btn-light" onclick="seek(30)">+30s</button>
                    </div>
                </div>
                
                <div class="mt-3">
                    <label class="text-white-50 small">Volume: <span id="vol-display">{{ volume }}</span>%</label>
                    <input type="range" id="volume" class="form-range" min="0" max="100" value="{{ volume }}">
                </div>
            </div>
        </div>

        <!-- Playlist Card -->
        <div class="card shadow mb-4">
            <div class="card-header bg-white">
                <div class="d-flex justify-content-between align-items-center">
                    <h5 class="mb-0"><i class="bi bi-list-ul"></i> Playlist</h5>
                    <span class="badge bg-primary" id="playlist-count">{{ urls|length }}</span>
                </div>
            </div>
            
            <div class="card-body">
                <div id="playlist" class="list-group mb-3">
                    {% for item in urls %}
                    <div class="list-group-item video-item d-flex justify-content-between align-items-center {{ 'border-danger' if not item.available }}">
                        <div class="d-flex align-items-center flex-grow-1" style="min-width: 0;">
                            {% if item.thumbnail %}
                            <img src="{{ item.thumbnail }}" alt="" loading="lazy"
                                 style="width: 80px; height: 45px; object-fit: cover; border-radius: 4px; margin-right: 12px; flex-shrink: 0;">
                            {% endif %}
                            <div style="min-width: 0;">
                                <div class="small text-truncate {{ 'text-danger' if not item.available }}" style="max-width: 420px;" title="{{ item.url }}">
                                    {% if not item.available %}<i class="bi bi-exclamation-triangle-fill"></i>{% endif %}
                                    {{ item.title }}
                                </div>
                                {% if item.duration %}
                                <span class="badge bg-secondary mt-1">{{ item.duration }}s</span>
                                {% endif %}
                            </div>
                        </div>
                        {% if role == 'admin' %}
                        <button class="btn btn-danger btn-sm flex-shrink-0" onclick="removeVideo({{ loop.index0 }})">
                            <i class="bi bi-trash"></i>
                        </button>
                        {% endif %}
                    </div>
                    {% endfor %}
                </div>
                
                {% if role == 'admin' %}
                <div class="row g-2 mb-3">
                    <div class="col-md-6">
                        <input type="text" id="new-url" class="form-control" placeholder="YouTube URL or ID">
                    </div>
                    <div class="col-md-2">
                        <input type="number" id="new-duration" class="form-control" placeholder="Seconds">
                    </div>
                    <div class="col-md-4">
                        <button class="btn btn-success w-100" onclick="addVideo()">
                            <i class="bi bi-plus"></i> Add Video
                        </button>
                    </div>
                </div>
                
                <div class="btn-group w-100">
                    <button class="btn btn-warning" onclick="shufflePlaylist()">
                        <i class="bi bi-shuffle"></i> Shuffle
                    </button>
                    <button class="btn btn-primary" onclick="syncPlaylist()">
                        <i class="bi bi-arrow-repeat"></i> Sync
                    </button>
                    <a href="/diagnostics" class="btn btn-secondary">
                        <i class="bi bi-wrench"></i> Diagnostics
                    </a>
                </div>
                {% endif %}
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        // All state-changing requests need this token now that CSRFProtect is
        // on (see app.py) - plain fetch() would otherwise get a 400.
        const CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]').content;

        function csrfFetch(url, options = {}) {
            options.headers = Object.assign({}, options.headers, {'X-CSRFToken': CSRF_TOKEN});
            return fetch(url, options);
        }

        // Toast feedback - replaces alert(). type is 'success' or 'danger'
        // (any Bootstrap contextual color works, those are the two used here).
        const appToastEl = document.getElementById('app-toast');
        const appToast = new bootstrap.Toast(appToastEl, {delay: 4000});
        function showToast(message, type = 'success') {
            appToastEl.className = 'toast align-items-center border-0 text-bg-' + type;
            document.getElementById('app-toast-body').textContent = message;
            appToast.show();
        }

        // Confirmation dialog - replaces confirm(). onConfirm runs only if
        // the user actually clicks Confirm; canceling/dismissing does nothing.
        const confirmModalEl = document.getElementById('confirm-modal');
        const confirmModal = new bootstrap.Modal(confirmModalEl);
        const confirmModalBtn = document.getElementById('confirm-modal-confirm-btn');
        function confirmAction(message, onConfirm) {
            document.getElementById('confirm-modal-body').textContent = message;
            confirmModalBtn.onclick = () => {
                confirmModal.hide();
                onConfirm();
            };
            confirmModal.show();
        }

        // Re-renders just the playlist section from a fresh copy of this same
        // page, instead of a full location.reload() - avoids the jarring
        // whole-page flash for what's really just one list updating.
        function refreshPlaylist() {
            fetch('/').then(r => r.text()).then(html => {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                document.getElementById('playlist').innerHTML = doc.getElementById('playlist').innerHTML;
                document.getElementById('playlist-count').textContent = doc.getElementById('playlist-count').textContent;
            });
        }

        // Status update
        function updateStatus() {
            fetch('/api/status')
                .then(r => r.json())
                .then(status => {
                    // Update socket status
                    let socketStatus = document.getElementById('socket-status');
                    if (!status.socket_exists) {
                        socketStatus.innerHTML = '⚠️ Socket not found - Player may not be running';
                        socketStatus.className = 'small text-warning mb-2';
                    } else if (!status.connected) {
                        socketStatus.innerHTML = '⚠️ Socket exists but player not responding';
                        socketStatus.className = 'small text-warning mb-2';
                    } else {
                        socketStatus.innerHTML = '✅ Connected to player';
                        socketStatus.className = 'small text-success mb-2';
                    }
                    
                    // Player status
                    let statusBadge = document.getElementById('player-status');
                    if (!status.running) {
                        statusBadge.innerHTML = '<span class="text-danger">Offline</span>';
                    } else if (status.paused) {
                        statusBadge.innerHTML = '<span class="text-warning">Paused</span>';
                    } else {
                        statusBadge.innerHTML = '<span class="text-success">Playing</span>';
                    }
                    
                    // Current video - textContent, not innerHTML: this is now a real
                    // YouTube title (could contain anything), not a regex-validated ID
                    document.getElementById('current-video').textContent = status.current_video || 'Unknown';

                    // Next video
                    document.getElementById('next-video').textContent = 'Next: ' + (status.next_video || 'None');
                    
                    // Progress bar
                    if (status.duration > 0) {
                        let percent = (status.time_pos / status.duration) * 100;
                        document.getElementById('progress-bar').style.width = percent + '%';
                    } else {
                        document.getElementById('progress-bar').style.width = '0%';
                    }
                    
                    // Pause button
                    let pauseBtn = document.getElementById('pause-btn');
                    pauseBtn.innerHTML = status.paused ? 
                        '<i class="bi bi-play"></i>' : 
                        '<i class="bi bi-pause"></i>';
                })
                .catch(error => {
                    console.error('Status error:', error);
                    document.getElementById('socket-status').innerHTML = '❌ Error connecting to server';
                });
        }

        function control(cmd) {
            csrfFetch('/api/control', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({command: cmd})
            }).then(() => setTimeout(updateStatus, 100));
        }

        function togglePause() {
            control('toggle');
        }

        function seek(seconds) {
            csrfFetch('/api/seek', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({seconds: seconds})
            });
        }

        // Volume
        document.getElementById('volume').addEventListener('input', e => {
            document.getElementById('vol-display').textContent = e.target.value;
        });

        document.getElementById('volume').addEventListener('change', e => {
            csrfFetch('/api/volume', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({volume: parseInt(e.target.value)})
            });
        });

        // Playlist management
        function addVideo() {
            let urlInput = document.getElementById('new-url');
            let url = urlInput.value.trim();
            let duration = document.getElementById('new-duration').value;

            if (!url) {
                showToast('Please enter a URL or video ID', 'danger');
                return;
            }

            csrfFetch('/api/playlist', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({url: url, duration: duration})
            }).then(r => r.json()).then(d => {
                if (d.success) {
                    urlInput.value = '';
                    document.getElementById('new-duration').value = '';
                    refreshPlaylist();
                    showToast('Video added');
                } else {
                    showToast('Failed: ' + d.error, 'danger');
                }
            });
        }

        function removeVideo(index) {
            confirmAction('Remove this video from the playlist?', () => {
                csrfFetch('/api/playlist?index=' + index, {method: 'DELETE'})
                    .then(() => {
                        refreshPlaylist();
                        showToast('Video removed');
                    });
            });
        }

        function shufflePlaylist() {
            confirmAction('Shuffle the playlist order?', () => {
                csrfFetch('/api/playlist/shuffle', {method: 'POST'})
                    .then(() => {
                        refreshPlaylist();
                        showToast('Playlist shuffled');
                    });
            });
        }

        function syncPlaylist() {
            csrfFetch('/api/sync', {method: 'POST'})
                .then(r => r.json())
                .then(d => {
                    showToast(d.success ? 'Playlist synced' : 'Failed: ' + d.error, d.success ? 'success' : 'danger');
                    updateStatus();
                });
        }

        // Auto refresh status
        updateStatus();
        setInterval(updateStatus, 3000);
    </script>
</body>
</html>'''

DIAGNOSTICS_TEMPLATE = '''<!DOCTYPE html>
<html>
<head>
    <title>Pi Kiosk - Diagnostics</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css" rel="stylesheet">
    <style>
        pre { background: #f8f9fa; padding: 10px; border-radius: 5px; font-size: 12px; }
        .status-good { color: green; }
        .status-bad { color: red; }
        .status-warn { color: orange; }
    </style>
</head>
<body class="bg-light">
    <nav class="navbar navbar-dark bg-primary">
        <div class="container-fluid">
            <span class="navbar-brand"><i class="bi bi-wrench"></i> System Diagnostics</span>
            <a href="/" class="btn btn-outline-light btn-sm">
                <i class="bi bi-arrow-left"></i> Back
            </a>
        </div>
    </nav>

    <div class="container py-4">
        <div class="row">
            <div class="col-md-6 mb-4">
                <div class="card h-100 shadow">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="bi bi-info-circle"></i> System Info</h5>
                    </div>
                    <div class="card-body">
                        <table class="table table-sm">
                            <tr>
                                <th>MPV Running:</th>
                                <td>
                                    {% if info.mpv_running %}
                                    <span class="status-good">✅ Yes</span>
                                    {% else %}
                                    <span class="status-bad">❌ No</span>
                                    {% endif %}
                                </td>
                            </tr>
                            <tr>
                                <th>Socket:</th>
                                <td>
                                    {% if info.socket_exists %}
                                    <span class="status-good">✅ Exists</span>
                                    {% else %}
                                    <span class="status-bad">❌ Missing</span>
                                    {% endif %}
                                </td>
                            </tr>
                            <tr>
                                <th>Socket Connect:</th>
                                <td class="{{ 'status-good' if 'Success' in info.socket_connect else 'status-bad' }}">
                                    {{ info.socket_connect }}
                                </td>
                            </tr>
                            <tr>
                                <th>Socket Info:</th>
                                <td><small>{{ info.socket_info }}</small></td>
                            </tr>
                            <tr>
                                <th>Config File:</th>
                                <td>
                                    {% if info.config_exists %}
                                    <span class="status-good">✅ Exists</span>
                                    {% else %}
                                    <span class="status-bad">❌ Missing</span>
                                    {% endif %}
                                </td>
                            </tr>
                            <tr>
                                <th>Config URLs:</th>
                                <td>{{ info.urls }}</td>
                            </tr>
                            <tr>
                                <th>Temperature:</th>
                                <td>{{ info.temp }}</td>
                            </tr>
                            <tr>
                                <th>Disk:</th>
                                <td><small>{{ info.disk }}</small></td>
                            </tr>
                            <tr>
                                <th>Uptime:</th>
                                <td>{{ info.uptime }}</td>
                            </tr>
                            <tr>
                                <th>IP Address:</th>
                                <td>{{ info.hostname }}</td>
                            </tr>
                        </table>
                    </div>
                </div>
            </div>
            
            <div class="col-md-6 mb-4">
                <div class="card h-100 shadow">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="bi bi-terminal"></i> MPV Processes</h5>
                    </div>
                    <div class="card-body">
                        <pre>{{ info.mpv_processes }}</pre>
                    </div>
                </div>
            </div>
            
            <div class="col-12 mb-4">
                <div class="card shadow">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="bi bi-film"></i> Player Log</h5>
                    </div>
                    <div class="card-body">
                        <pre style="max-height: 200px; overflow-y: auto;">{{ info.player_log }}</pre>
                    </div>
                </div>
            </div>
            
            <div class="col-12 mb-4">
                <div class="card shadow">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="bi bi-film"></i> MPV Log</h5>
                    </div>
                    <div class="card-body">
                        <pre style="max-height: 200px; overflow-y: auto;">{{ info.mpv_log }}</pre>
                    </div>
                </div>
            </div>
            
            <div class="col-12 mb-4">
                <div class="card shadow">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="bi bi-film"></i> Web Log</h5>
                    </div>
                    <div class="card-body">
                        <pre style="max-height: 200px; overflow-y: auto;">{{ info.web_log }}</pre>
                    </div>
                </div>
            </div>
        </div>
        
        <div class="text-center">
            <button class="btn btn-primary" onclick="location.reload()">
                <i class="bi bi-arrow-clockwise"></i> Refresh
            </button>
        </div>
    </div>
</body>
</html>'''

# ============================================================================
# Routes
# ============================================================================

@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login page"""
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        if username in USERS and check_password_hash(USERS[username]['password_hash'], password):
            login_user(User(username, USERS[username]['role']))
            logger.info(f"User {username} logged in from {request.remote_addr}")
            return redirect(url_for('index'))
        
        logger.warning(f"Failed login attempt for {username} from {request.remote_addr}")
        return render_template_string(LOGIN_TEMPLATE, error='Invalid credentials')
    
    return render_template_string(LOGIN_TEMPLATE)

@app.route('/logout')
@login_required
def logout():
    """Logout"""
    logger.info(f"User {current_user.id} logged out")
    logout_user()
    return redirect(url_for('login'))

@app.route('/')
@login_required
def index():
    """Main interface"""
    config = config_manager.get()

    enriched_urls = []
    for item in config.get('urls', []):
        url = item['url'] if isinstance(item, dict) else item
        duration = item.get('duration') if isinstance(item, dict) else None
        meta = get_video_metadata(url)
        enriched_urls.append({
            'url': url,
            'duration': duration,
            'title': meta['title'],
            'thumbnail': meta['thumbnail'],
            'available': meta['available']
        })

    return render_template_string(
        INDEX_TEMPLATE,
        urls=enriched_urls,
        volume=config.get('settings', {}).get('volume', 100),
        role=current_user.role,
        current_user=current_user
    )

@app.route('/api/status')
@login_required
def get_status():
    """Get current playback status"""
    try:
        logger.info("Status API called")
        status = mpv.get_status()
        logger.info(f"Status result: running={status['running']}, connected={status.get('connected', False)}")
        return jsonify(status)
    except Exception as e:
        logger.error(f"Status error: {e}")
        return jsonify({'error': str(e), 'running': False}), 500

@app.route('/api/control', methods=['POST'])
@login_required
def control():
    """Playback control"""
    try:
        command = request.json.get('command')
        
        if command == 'prev':
            mpv.send_command({"command": ["playlist-prev"]})
        elif command == 'next':
            mpv.send_command({"command": ["playlist-next"]})
        elif command == 'toggle':
            mpv.send_command({"command": ["cycle", "pause"]})
        else:
            return jsonify({'error': 'Unknown command'}), 400
        
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"Control error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/volume', methods=['POST'])
@login_required
def set_volume():
    """Set volume"""
    try:
        volume = int(request.json.get('volume', 100))
        mpv.set_volume(volume)
        return jsonify({'volume': volume})
    except Exception as e:
        logger.error(f"Volume error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/seek', methods=['POST'])
@login_required
def seek():
    """Seek in video"""
    try:
        seconds = int(request.json.get('seconds', 0))
        mpv.send_command({"command": ["seek", str(seconds)]})
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"Seek error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/playlist', methods=['GET', 'POST', 'DELETE'])
@login_required
@admin_required
def playlist():
    """Playlist management"""
    if request.method == 'GET':
        config = config_manager.get()
        return jsonify(config.get('urls', []))
    
    elif request.method == 'POST':
        data = request.json
        url = data.get('url', '').strip()
        duration = data.get('duration')
        
        if not url:
            return jsonify({'error': 'URL required'}), 400
        
        # Normalize URL
        if not (url.startswith('http://') or url.startswith('https://')):
            if re.match(r'^[a-zA-Z0-9_-]{11}$', url):
                url = f'https://www.youtube.com/watch?v={url}'
            else:
                url = f'https://youtube.com/{url}'
        
        def add_url(cfg):
            cfg['urls'].append({
                'url': url,
                'duration': int(duration) if duration and str(duration).isdigit() else None
            })
        
        config_manager.update(add_url)
        logger.info(f"Added URL: {url}")
        return jsonify({'success': True})
    
    elif request.method == 'DELETE':
        index = request.args.get('index')
        if index is None:
            return jsonify({'error': 'Index required'}), 400
        
        index = int(index)
        
        def remove_url(cfg):
            if 0 <= index < len(cfg['urls']):
                cfg['urls'].pop(index)
        
        config_manager.update(remove_url)
        logger.info(f"Removed URL at index {index}")
        return jsonify({'success': True})

@app.route('/api/playlist/shuffle', methods=['POST'])
@login_required
@admin_required
def shuffle_playlist():
    """Shuffle playlist"""
    def do_shuffle(cfg):
        random.shuffle(cfg['urls'])
    
    config_manager.update(do_shuffle)
    logger.info("Playlist shuffled")
    mpv.reload_playlist()
    return jsonify({'success': True})

@app.route('/api/sync', methods=['POST'])
@login_required
@admin_required
def sync():
    """Sync playlist to MPV"""
    try:
        if mpv.reload_playlist():
            return jsonify({'success': True, 'message': 'Synced successfully'})
        else:
            return jsonify({'success': False, 'message': 'MPV not running'})
    except Exception as e:
        logger.error(f"Sync error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/diagnostics')
@login_required
@admin_required
def diagnostics():
    """System diagnostics"""
    import subprocess
    
    info = {}
    
    # Check MPV process
    try:
        mpv_procs = subprocess.getoutput('ps aux | grep -E "[m]pv|[k]iosk-player.py"')
        info['mpv_processes'] = mpv_procs if mpv_procs else 'No MPV processes found'
    except:
        info['mpv_processes'] = 'Error checking processes'
    
    # Check socket
    info['socket_exists'] = CONFIG.socket_path.exists()
    if info['socket_exists']:
        try:
            socket_stat = subprocess.getoutput(f'ls -la {CONFIG.socket_path}')
            info['socket_info'] = socket_stat
        except:
            info['socket_info'] = 'Error getting socket info'
    else:
        info['socket_info'] = 'Socket file missing'
    
    # Check if we can connect to socket
    info['mpv_running'] = False
    if info['socket_exists']:
        try:
            test_cmd = mpv.send_command({"command": ["get_property", "mpv-version"]})
            if test_cmd:
                info['socket_connect'] = 'Success - MPV responsive'
                info['mpv_running'] = True
            else:
                info['socket_connect'] = 'Socket exists but no response'
        except Exception as e:
            info['socket_connect'] = f'Error: {str(e)}'
    else:
        info['socket_connect'] = 'Cannot test - socket missing'
    
    # Config
    config = config_manager.get()
    info['urls'] = len(config.get('urls', []))
    info['config_file'] = str(CONFIG.config_file)
    info['config_exists'] = CONFIG.config_file.exists()
    
    # System info
    try:
        info['temp'] = subprocess.getoutput('vcgencmd measure_temp').strip()
    except:
        info['temp'] = 'N/A'
    
    try:
        info['disk'] = subprocess.getoutput('df -h / | tail -1').strip()
    except:
        info['disk'] = 'N/A'
    
    try:
        info['uptime'] = subprocess.getoutput('uptime -p').strip()
    except:
        info['uptime'] = 'N/A'
    
    try:
        info['hostname'] = subprocess.getoutput('hostname -I').strip()
    except:
        info['hostname'] = 'N/A'
    
    # Logs
    try:
        with open('/tmp/kiosk_player.log', 'r') as f:
            info['player_log'] = ''.join(f.readlines()[-30:])
    except:
        info['player_log'] = 'No player log file'
    
    try:
        with open('/tmp/kiosk_mpv.log', 'r') as f:
            info['mpv_log'] = ''.join(f.readlines()[-30:])
    except:
        info['mpv_log'] = 'No MPV log file'
    
    try:
        with open('/tmp/kiosk_web.log', 'r') as f:
            info['web_log'] = ''.join(f.readlines()[-30:])
    except:
        info['web_log'] = 'No web log file'
    
    return render_template_string(DIAGNOSTICS_TEMPLATE, info=info)

# ============================================================================
# Main
# ============================================================================

if __name__ == '__main__':
    logger.info("=" * 60)
    logger.info("Starting Pi Kiosk Web Interface")
    logger.info("=" * 60)
    logger.info(f"Config file: {CONFIG.config_file}")
    logger.info(f"Socket: {CONFIG.socket_path}")
    logger.info(f"Log file: {CONFIG.kiosk_log}")
    logger.info("=" * 60)
    
    # Ensure config exists
    config_manager.get()
    
    # Run Flask
    app.run(
        host='0.0.0.0',
        port=5001,
        debug=False,
        threaded=True
    )