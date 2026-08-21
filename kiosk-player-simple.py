#!/usr/bin/env python3
"""
Simple Kiosk Player - Guaranteed to work

Most of the playlist is 24/7 YouTube live streams (webcams, "Starbase Live",
etc.) rather than fixed-length videos. Two things broke because of that:

1. Live streams essentially never hit EOF on their own, so mpv's
   --loop-playlist=inf never advanced past whichever one it started on -
   the per-item "duration" field from kiosk-config.json (shown as a badge
   in the web UI, implying "plays for N seconds then moves on") was loaded
   and then silently discarded, with nothing anywhere actually enforcing it.

2. A live stream's resolved manifest eventually expires while still
   mid-playback (observed directly: mpv stuck at the exact same time-pos for
   over 22 hours, paused-for-cache=true, core-idle=true - buffering that
   will never complete). The only watchdog here was "is the mpv process
   still running" (pgrep), which a stall like this never trips - the
   process stays alive, just frozen, forever, until someone notices and
   restarts it by hand.

Both are fixed by actively driving mpv over its JSON IPC socket instead of
just launching it once and leaving it alone: enforce each item's duration
by advancing early, and detect a stalled-but-alive stream (time-pos not
moving while not intentionally paused) and recover by reloading the current
URL fresh, in place - never by skipping to a different item. The configured
duration is the only thing that ever advances the playlist; a channel that
needs reloading five times to hold together for its full 2500s still gets
the full 2500s, not an early bump to whatever's next just because it
stalled. (An earlier version of this file *did* skip to the next item after
a couple of stalls, which defeated the point of per-channel duration
entirely - a chronically flaky stream would just cycle through the whole
playlist rapid-fire instead of settling anywhere.)
"""

import json
import os
import socket
import subprocess
import time
import sys
from pathlib import Path

CONFIG_FILE = Path.home() / 'kiosk-config.json'
SOCKET = Path('/tmp/kiosk_mpv.sock')
PLAYLIST_FILE = Path('/tmp/kiosk_playlist.m3u')
LOG_FILE = Path('/tmp/kiosk_player_simple.log')
MPV_LOG_FILE = Path('/tmp/kiosk_mpv_output.log')
MPV_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5MB - generous; mpv only writes on its own errors/warnings

POLL_INTERVAL = 5          # seconds between IPC status checks
STALL_THRESHOLD = 10       # seconds of a frozen time-pos before we call it a stall
RELOAD_MIN_INTERVAL = 15   # floor between reload attempts on the same item, so a stream
                           # that stalls again immediately after a reload can't spin-loop
LOG_MAX_BYTES = 1024 * 1024  # 1MB - same threshold kiosk-web.py's own logger uses

def _rotate_log_if_needed():
    """This kiosk runs unattended for months at a time, and every stall/
    reload/skip event gets a line here - without a cap this grows forever.
    Keeps exactly one backup, same rotate-on-write approach as kiosk-web.py's
    setup_logging() (that one rotates at process start instead of per-write
    since it's a standard logging.FileHandler; this one is a plain
    open-append-close per call, so the check has to happen here instead)."""
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            backup = LOG_FILE.with_suffix('.log.old')
            if backup.exists():
                backup.unlink()
            LOG_FILE.rename(backup)
    except Exception:
        pass

def log(msg):
    _rotate_log_if_needed()
    with open(LOG_FILE, 'a') as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} - {msg}\n")
    print(msg)

def load_items():
    """Returns [{'url', 'duration'}, ...] in config order - duration is None
    if unset/invalid, meaning "no cutoff, play until it ends or stalls"."""
    try:
        with open(CONFIG_FILE, 'r') as f:
            config = json.load(f)

        items = []
        for item in config.get('urls', []):
            if isinstance(item, dict):
                url = item.get('url')
                duration = item.get('duration')
            else:
                url = item
                duration = None
            if url:
                duration = int(duration) if isinstance(duration, (int, float)) and duration > 0 else None
                items.append({'url': url.strip(), 'duration': duration})
        return items
    except Exception as e:
        log(f"Error loading config: {e}")
        return []

def create_playlist(items):
    with open(PLAYLIST_FILE, 'w') as f:
        for item in items:
            f.write(f"{item['url']}\n")
    log(f"Created playlist with {len(items)} URLs")


class MpvIPC:
    """Minimal JSON-IPC client for mpv's --input-ipc-server socket - stdlib
    only (no socat/subprocess round-trip needed for every single query)."""

    def __init__(self, socket_path):
        self.socket_path = str(socket_path)

    def command(self, *args):
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3)
            sock.connect(self.socket_path)
            sock.sendall((json.dumps({"command": list(args)}) + "\n").encode())
            data = sock.recv(8192).decode(errors='replace')
            sock.close()
            # mpv can send multiple newline-delimited JSON objects (events
            # mixed with the reply) - the reply to our own request is the
            # last well-formed line, since responses always come after any
            # events it emitted in between.
            for line in reversed(data.splitlines()):
                if not line.strip():
                    continue
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
            return None
        except Exception:
            return None

    def get_property(self, name):
        resp = self.command("get_property", name)
        if resp and resp.get("error") == "success":
            return resp.get("data")
        return None


def start_mpv():
    # Kill any existing mpv
    os.system("pkill -f mpv")
    time.sleep(2)

    if SOCKET.exists():
        SOCKET.unlink()

    items = load_items()
    if not items:
        log("No URLs found")
        return False, []

    create_playlist(items)

    cmd = [
        'mpv',
        '--fullscreen',
        '--no-terminal',
        '--loop-playlist=inf',
        '--no-osc',
        '--no-osd-bar',
        f'--input-ipc-server={SOCKET}',
        f'--playlist={PLAYLIST_FILE}',
        '--volume=100'
    ]

    log(f"Starting MPV: {' '.join(cmd)}")

    env = os.environ.copy()
    env['DISPLAY'] = ':0'

    # mpv's own stderr (yt-dlp resolution failures, network errors, etc.)
    # used to go to /dev/null - there was no way to see why a video failed
    # without exactly this kind of live IPC probing. Kept append-mode and
    # capped by truncating on each fresh mpv start so it can't grow forever
    # across restarts.
    with open(MPV_LOG_FILE, 'w') as mpv_log:
        subprocess.Popen(
            cmd,
            env=env,
            stdout=mpv_log,
            stderr=subprocess.STDOUT
        )

    # Give mpv a moment to create the socket before the watch loop starts
    # querying it.
    for _ in range(20):
        if SOCKET.exists():
            break
        time.sleep(0.5)

    return True, items

def keep_screen_on():
    # Belt-and-suspenders: lxsession autostart disables DPMS, but force
    # the HDMI output on too in case power-saving kicks in anyway.
    subprocess.run(['vcgencmd', 'display_power', '1'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    subprocess.run(['xset', 's', 'off'], env=os.environ | {'DISPLAY': ':0'},
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    subprocess.run(['xset', '-dpms'], env=os.environ | {'DISPLAY': ':0'},
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)


def reload_item_in_place(ipc, index, url):
    """Re-resolves and replays `url` at the same playlist position, without
    touching any other entry.

    IMPORTANT: this is NOT the same as `loadfile <url> replace` - that flag
    replaces mpv's *entire* playlist with just this one file, silently
    destroying every other queued item. That was the original bug here: once
    a stall triggered a "replace" reload, the playlist collapsed to a single
    entry, "skip to next" then had nowhere else to go, and the kiosk got
    permanently stuck replaying whatever had just stalled. Verified against
    the real device (mpv v0.40.0) that this 3-step sequence is what actually
    swaps just one entry:
      1. insert-at-play <index> - inserts a fresh copy at `index`, pushing
         the stale entry to index+1. Despite the name, this does NOT
         actually switch playback by itself if something else is already
         playing (confirmed empirically) - hence step 2.
      2. playlist-play-index <index> - explicitly switches playback to the
         newly-inserted entry.
      3. playlist-remove <index + 1> - removes the now-stale old entry,
         which the insert pushed down by one slot.
    The item ends up at the same index it started at, so the caller's own
    index bookkeeping needs no adjustment."""
    ipc.command("loadfile", url, "insert-at-play", index)
    ipc.command("playlist-play-index", index)
    ipc.command("playlist-remove", index + 1)

def watch_playback(ipc, items):
    """Runs until mpv's process dies (caller restarts it) or forever
    otherwise. Enforces each item's configured duration and recovers from a
    stalled-but-alive stream. Returns when the mpv process is gone."""
    current_index = ipc.get_property("playlist-pos") or 0
    item_start = time.time()
    last_time_pos = None
    stall_since = None
    last_reload_attempt = 0
    tick = 0

    while True:
        time.sleep(POLL_INTERVAL)
        tick += 1

        if subprocess.run(['pgrep', '-f', 'mpv'], capture_output=True).returncode != 0:
            log("MPV process is gone, handing back to caller to restart")
            return

        if tick % 60 == 0:  # roughly every 5 minutes
            keep_screen_on()

            # mpv's own log fd is held open by the subprocess for its whole
            # lifetime, so it can't be safely truncated out from under it -
            # a restart is the clean way to get a fresh one, and with the
            # stall/skip fix above no longer forcing frequent restarts, a
            # single mpv process could otherwise run (and log) for months.
            try:
                if MPV_LOG_FILE.exists() and MPV_LOG_FILE.stat().st_size > MPV_LOG_MAX_BYTES:
                    log(f"mpv's own log exceeded {MPV_LOG_MAX_BYTES} bytes - restarting mpv for a fresh one")
                    return
            except Exception:
                pass

        pos = ipc.get_property("playlist-pos")
        if pos is None:
            continue  # socket not answering yet/right now - try again next tick

        if pos != current_index:
            log(f"Playlist advanced on its own: {current_index} -> {pos}")
            current_index = pos
            item_start = time.time()
            last_time_pos = None
            stall_since = None

        current_url = items[current_index]['url'] if current_index < len(items) else None
        duration = items[current_index]['duration'] if current_index < len(items) else None

        if duration and (time.time() - item_start) >= duration:
            log(f"Item {current_index} ({current_url}) hit its {duration}s duration cutoff, advancing")
            ipc.command("playlist-next", "force")
            current_index = ipc.get_property("playlist-pos")
            if current_index is None:
                current_index = pos
            item_start = time.time()
            last_time_pos = None
            stall_since = None
            continue

        time_pos = ipc.get_property("time-pos")
        paused = ipc.get_property("pause")
        core_idle = ipc.get_property("core-idle")

        frozen = (
            not paused
            and core_idle
            and time_pos is not None
            and last_time_pos is not None
            and time_pos == last_time_pos
        )

        if frozen:
            if stall_since is None:
                stall_since = time.time()
                log(f"Item {current_index} ({current_url}) looks stalled at time-pos={time_pos} - watching")
            elif time.time() - stall_since >= STALL_THRESHOLD and time.time() - last_reload_attempt >= RELOAD_MIN_INTERVAL:
                # Reload in place and nothing else - never skip to a
                # different item just because this one keeps stalling. Some
                # live streams (this kiosk plays mostly 24/7 webcams) need
                # reloading every minute or two by nature; the whole point of
                # the configured duration is that a channel stays selected
                # for that long regardless of how many times it needs a
                # reload along the way. Deliberately NOT resetting item_start
                # here either - a channel that stalls 10 times in its
                # 2500s window should still hand off at the same wall-clock
                # deadline as one that never stalled, not 2500s after its
                # *last* reload.
                log(f"Item {current_index} ({current_url}) confirmed stalled for "
                    f"{int(time.time() - stall_since)}s - reloading it in place")
                reload_item_in_place(ipc, current_index, current_url)
                last_reload_attempt = time.time()
                stall_since = None
                last_time_pos = None
        else:
            stall_since = None

        last_time_pos = time_pos


def main():
    log("=" * 50)
    log("Starting Simple Kiosk Player")
    log("=" * 50)

    keep_screen_on()

    ok, items = start_mpv()
    if not ok:
        log("Failed to start MPV")
        sys.exit(1)

    ipc = MpvIPC(SOCKET)

    try:
        while True:
            watch_playback(ipc, items)
            log("Restarting MPV...")
            ok, items = start_mpv()
            if not ok:
                log("Failed to restart MPV, waiting before retrying")
                time.sleep(10)
    except KeyboardInterrupt:
        log("Stopping...")
        os.system("pkill -f mpv")

if __name__ == '__main__':
    main()
