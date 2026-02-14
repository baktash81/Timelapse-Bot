# Timelapse Telegram Bot

**[Repository](https://github.com/baktash81/Timelapse-Bot)**

A Telegram bot that schedules captures of YouTube live streams and builds timelapse videos. Users set a time window and FPS; the bot grabs frames at an interval and assembles them into an MP4.

## Features

- **Schedule captures** — YouTube live URL, label, timezone (LA / Munich / Toronto), start/end time, FPS (2, 3, 5, 10).
- **Per-user YouTube login** — Users add cookies via the bot (paste, file, or optional extension / Web App) so streams that require login work.
- **Status & video** — List all captures, download partial or final video anytime.
- **Notifications** — Messages when a capture starts, ends, or errors.

## Requirements

- Python 3.10+
- [ffmpeg](https://ffmpeg.org/) and [yt-dlp](https://github.com/yt-dlp/yt-dlp/)
- Node.js 20+ (for yt-dlp YouTube extraction; e.g. install via [nvm](https://github.com/nvm-sh/nvm))
- Telegram Bot Token from [@BotFather](https://t.me/BotFather)

## Install

```bash
git clone https://github.com/baktash81/Timelapse-Bot.git
cd Timelapse-Bot
pip install -r requirements.txt
```

Create directories (optional; the bot creates them if missing):

```bash
mkdir -p bot_cache bot_cookies bot_logs bot_output
```

## Configuration

**Bot token (required)** — Use either:

1. **`.env` file** (recommended; not committed to git): in the project root create `.env` with:
   ```
   BOT_TOKEN=your_bot_token_from_botfather
   ```
   The bot loads this automatically. Never commit `.env`.

2. **Environment variable:** `export BOT_TOKEN=your_token` before running.

Other optional environment variables:

| Variable | Description |
|----------|-------------|
| `BOT_TOKEN` | Telegram bot token (required) |
| `YT_COOKIES` | Path to a global cookies file, or `browser:chrome` / `browser:firefox` |
| `YT_WEBAPP_URL` | Full URL to the login helper page (e.g. `https://your-domain.com/webapp_yt_login.html`) |
| `YT_LOGIN_BASE_URL` | Base URL for the one-time link page (extension flow) |
| `COOKIE_API_PORT` | Port for the cookie API (default `8765`); nginx can proxy `/api/` to it |
| `FFMPEG_BIN` | Path to ffmpeg (default: from PATH) |
| `YT_DLP_BIN` | Path to yt-dlp (default: from PATH) |
| `NODE_BIN` | Path to Node 20+ for yt-dlp (default: auto from nvm) |

## Run

Foreground (if using `.env`, no need to export):

```bash
python3 timelapse_bot.py
```

Background (survives disconnect; no auto-restart):

```bash
nohup python3 timelapse_bot.py >> bot_logs/timelapse_bot.log 2>&1 &
```

To stop: `pkill -f "python3 timelapse_bot.py"` or find PID and `kill <PID>`.

## Run as a service (systemd)

Runs as a service, restarts on failure, and can start on boot.

1. Copy the service file and set your paths/user:

   ```bash
   sudo cp timelapse_bot.service /etc/systemd/system/
   sudo nano /etc/systemd/system/timelapse_bot.service
   ```

   Set `User=`, `WorkingDirectory=` (e.g. `/path/to/Timelapse-Bot`), and `ExecStart=` to match your install path. Add the token:

   ```ini
   Environment=BOT_TOKEN=your_bot_token_here
   ```

   If Node is not in the default path, set:

   ```ini
   Environment=PATH=/usr/local/bin:/usr/bin:/bin:/path/to/node/bin
   ```

2. Enable and start:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable timelapse_bot
   sudo systemctl start timelapse_bot
   ```

3. Useful commands:

   - Status: `sudo systemctl status timelapse_bot`
   - Logs: `journalctl -u timelapse_bot -f`
   - Restart: `sudo systemctl restart timelapse_bot`

## Optional: YouTube login helper (Web App)

Users can open a small web page to paste cookies and send them to the bot. Serve `webapp_yt_login.html` over HTTPS, then set `YT_WEBAPP_URL` to that URL.

1. Put `webapp_yt_login.html` in a directory served by nginx (or any HTTPS server).
2. Point a domain (e.g. `yt-login.yourdomain.com`) at that server and get an SSL cert (e.g. Let’s Encrypt with certbot).
3. Set `YT_WEBAPP_URL=https://yt-login.yourdomain.com/webapp_yt_login.html`.
4. In BotFather → your bot → Bot Settings → set the Web App / Menu Button URL to the same URL.

## Optional: Cookie extension (no paste)

The `extension/` folder and `send.html` support a flow where users get a one-time link, open it on PC, and send cookies without copy-paste. Requires:

- Hosting `send.html` and the extension install page at `YT_LOGIN_BASE_URL`.
- Proxying `/api/yt-cookies` (or your API path) to the bot’s cookie API on `COOKIE_API_PORT`.

See the bot’s in-chat instructions for the “Get one-time link” flow.

## Project layout

```
Timelapse-Bot/
├── timelapse_bot.py      # Main bot
├── timelapse_bot.service # systemd unit (optional)
├── webapp_yt_login.html  # Login helper page (optional)
├── send.html             # One-time link page for extension (optional)
├── extension/            # Browser extension for cookies (optional)
├── bot_cache/            # Per-capture frames and state (created at run)
├── bot_cookies/          # Per-user cookies (created at run)
├── bot_logs/             # Log file (created at run)
└── bot_output/           # Final and partial videos (created at run)
```

## License

Use and modify as you like. Created by @baktashbak — Free Iran, Javid Shah.
