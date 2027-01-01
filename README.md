# muzziko-bot

Telegram bot that searches and downloads audio tracks as 320 kbps MP3 files with ID3 tags and album art, designed to run on the owner's own machine as a self-hosted service.

## Requirements

- Python 3.9+
- FFmpeg installed on the host
- Telegram bot token from BotFather

## Setup

1. Install dependencies:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and set `BOT_TOKEN` (and optional `MUZZIKO_HEALTH_PORT=8081`).

## Running on Your Machine (Self-Hosted Server)

Run directly in the foreground with the FSM supervisor (`server.py`):
```bash
./start.sh
```

Or install as a persistent background service on your Linux (`systemd --user`) or macOS (`launchd`) machine:
```bash
./install_service.sh
./install_service.sh --status
./install_service.sh --uninstall
```

On Linux, enable lingering so the user service stays active after logout:
```bash
loginctl enable-linger "$USER"
```

Check local service health (bound to `127.0.0.1` only):
```bash
curl http://127.0.0.1:8081/health
```

## Bot Commands

- Send a song title, artist name, lyrics snippet, or YouTube/Spotify/SoundCloud URL.
- `/song <query>`: Download the top match directly.
- `/lyrics <query>`: Display song lyrics.
- `@YourBot <query>`: Inline search in any chat.

## Tests

```bash
pytest -q tests/test_server_fsm.py
```
