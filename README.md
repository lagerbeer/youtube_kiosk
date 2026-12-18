# YouTube Kiosk (Pi)

A fullscreen YouTube kiosk for a Raspberry Pi: a curated playlist of YouTube videos and live streams loops on the display via `mpv`, with a password-protected Flask web control panel for managing the playlist and controlling playback remotely.

![Pi Kiosk control page: now-playing controls with seek and volume, and the YouTube playlist editor](docs/dashboard.png)

Not affiliated with YouTube/Google. This just plays publicly available YouTube content for personal use.

## How it works

- **`kiosk-player-simple.py`** - the actual player. Reads `kiosk-config.json`'s list of YouTube URLs, builds an m3u playlist, and launches `mpv` fullscreen against it (`mpv` resolves each YouTube URL itself via its built-in `ytdl_hook`, which shells out to whichever `yt-dlp` it finds on `PATH`). It then actively drives `mpv` over its JSON IPC socket rather than just leaving it alone:
  - **Per-item duration** - `kiosk-config.json` supports a `duration` (seconds) per entry. Since most entries here tend to be 24/7 live streams (webcams etc.) rather than fixed-length videos, they never hit a natural end-of-file for `mpv`'s own playlist auto-advance to trigger on - so this script tracks elapsed time per item itself and explicitly advances the playlist once an item's duration is up.
  - **Stall detection and recovery** - a live stream's resolved manifest can expire mid-playback, leaving `mpv` running but permanently stuck buffering with no visible symptom besides a frozen screen. This polls `mpv`'s own IPC properties (`time-pos`, `core-idle`, `paused-for-cache`) every few seconds, and if playback looks genuinely frozen, first tries reloading the stalled entry fresh (swapping just that one playlist slot via `insert-at-play` + `playlist-play-index` + `playlist-remove`, never touching the rest of the playlist), then escalates to skipping to the next item if it stalls again shortly after a reload.
  - **Log rotation** - both its own log and `mpv`'s captured output are capped, since this is meant to run unattended for months at a time.
- **`kiosk-web.py`** - the Flask control panel (port 5001): login-gated dashboard showing what's currently playing (with transport controls, volume, seek), playlist management (add/remove/shuffle/sync - each video shown with its real title and thumbnail, fetched via YouTube's public oEmbed endpoint and cached to disk), and a `/diagnostics` page (mpv/socket status, recent logs, disk/temp/uptime).

## Hardware / OS assumptions

- Raspberry Pi (or any Linux box with a desktop session) running Raspberry Pi OS (Debian-based)
- A desktop session running on `:0` that `mpv --fullscreen` can take over
- `mpv` (tested against v0.40.0 - the stall-recovery IPC commands used here, `insert-at-play`/`playlist-play-index`, need a reasonably recent version)
- The standalone [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) binary on `PATH` (e.g. `/usr/local/bin/yt-dlp`) - **not** the `python3-yt-dlp`/pip-installed package, which lags behind and breaks against YouTube far more often. `mpv`'s `ytdl_hook` looks up `yt-dlp` on `PATH` by default, so whichever one resolves first wins; keep the standalone binary current (`yt-dlp -U`) since YouTube changes break older versions regularly.

## Installation

This Pi's system Python is [externally managed](https://peps.python.org/pep-0668/) (Debian/Raspberry Pi OS default as of Bookworm+), so the actual dependencies here were installed via `apt`, not `pip`:

```bash
sudo apt update
sudo apt install python3-flask python3-flask-login python3-flaskext.wtf python3-requests mpv
```

(`requirements.txt` is included for reference / if you'd rather set this up in a venv instead - `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.)

Install the standalone `yt-dlp` binary (not via apt/pip - see above):

```bash
sudo curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp -o /usr/local/bin/yt-dlp
sudo chmod +x /usr/local/bin/yt-dlp
```

Clone this repo to `/home/pi/`:

```bash
cd /home/pi
git clone https://github.com/lagerbeer/youtube_kiosk.git
cd youtube_kiosk
cp kiosk-config.example.json kiosk-config.json
```

Edit `kiosk-config.json` with your own playlist - each entry is `{"url": "<youtube url or bare video ID>", "duration": <seconds, optional>}`.

`kiosk-config.json` is gitignored (it's your personal playlist, edited live through the web UI from then on) - everything else here is safe to commit.

### Login credentials

The single admin account's password is stored as a `werkzeug`-hashed value in `kiosk-web.py`'s `USERS` dict, not in plaintext. To set your own:

```bash
python3 -c "from werkzeug.security import generate_password_hash as g; print(g('your-new-password'))"
```

and paste the result into `USERS['admin']['password_hash']`.

### systemd services

```bash
sudo cp kiosk-player.service kiosk-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kiosk-player.service kiosk-web.service
```

`kiosk-player.service` runs the actual `mpv` display loop; `kiosk-web.service` runs the Flask control panel. Both restart automatically on crash (`Restart=always`).

The web control panel is then available at `http://<pi-ip>:5001`.

## Notes

- **Sessions survive restarts** - `app.secret_key` (used for both login sessions and CSRF tokens) is generated once and persisted to `~/.kiosk_secret_key` (owner-only permissions), rather than regenerating randomly on every process start - otherwise every redeploy/restart would silently log everyone out.
- **CSRF-protected** - all state-changing requests (add/remove video, volume, seek, shuffle, sync) require a valid CSRF token, via `Flask-WTF`'s `CSRFProtect`.
- Video titles/thumbnails are cached to `~/kiosk_video_meta_cache.json` - deleting it just means the next page load re-fetches them from YouTube's oEmbed endpoint.

## Credits

- [mpv](https://mpv.io/) for the actual playback engine
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) for resolving YouTube URLs to a playable stream

## License

[MIT](LICENSE) © 2026 lagerbeer
