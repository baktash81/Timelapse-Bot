#!/usr/bin/env python3
"""
Timelapse Telegram Bot
======================
A Telegram bot for scheduling and managing YouTube live stream time-lapses.

Features:
- Add YouTube live stream URLs
- Choose timezone (LA / Munich / Toronto)
- Set start/end times
- Select timelapse style (Smooth / Standard / Fast)
- Live status updates per capture
- Get partial video at any time
- Notifications on start and end
- Per-user YouTube login: paste cookies, send file, or use Web App (third-party flow)

Optional Web App (third-party login): set YT_WEBAPP_URL to an HTTPS URL where
webapp_yt_login.html is hosted. Create the Web App in BotFather (Bot Settings → Menu Button or link).
Then /youtube_login shows "Open YouTube login helper" → user opens page, logs in at YouTube,
exports cookies, pastes in page, taps Send to Bot → returns to bot with account linked.

Run: python3 timelapse_bot.py
"""

import os
import json
import time
import queue
import glob
import shutil
import threading
import subprocess
import logging
import secrets
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytz
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, filters,
    ContextTypes
)
from telegram.constants import ParseMode

# Load .env from project root so BOT_TOKEN can be set there (repo-safe)
def _load_dotenv():
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    except ImportError:
        pass
_load_dotenv()

# ─── Config ───────────────────────────────────────────────
BOT_TOKEN   = os.environ.get("BOT_TOKEN", "").strip()
CACHE_ROOT  = "bot_cache"
OUTPUT_DIR  = "bot_output"
LOG_DIR     = "bot_logs"
LOG_FILE    = os.path.join(LOG_DIR, "timelapse_bot.log")
LOG_LEVEL   = logging.INFO
# YouTube cookies (needed when YouTube blocks with "Sign in to confirm you're not a bot").
# On server: export cookies from your browser to a file, upload it (e.g. as cookies.txt), then set:
#   YT_COOKIES=cookies.txt   (or full path). If unset, script dir "cookies.txt" is used if present.
# With browser: YT_COOKIES=browser:chrome or browser:firefox
YT_COOKIES  = os.environ.get("YT_COOKIES", "")
if not YT_COOKIES and os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")):
    YT_COOKIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
# Per-user YouTube cookies (uploaded/pasted via /youtube_login); stored under this dir
COOKIES_STORE = "bot_cookies"
# Optional: URL of a Telegram Web App (Mini App) for "login in browser and send cookies back".
# Default uses subdomain yt-login.baktashans.com — host webapp_yt_login.html there (HTTPS).
YT_WEBAPP_URL = os.environ.get("YT_WEBAPP_URL", "https://yt-login.baktashans.com/webapp_yt_login.html").strip()
# One-time token API for extension (no paste): server listens on this port; nginx proxies /api/ to it
COOKIE_API_PORT = int(os.environ.get("COOKIE_API_PORT", "8765"))
# Base URL for send page (extension flow), e.g. https://yt-login.baktashans.com
YT_LOGIN_BASE_URL = os.environ.get("YT_LOGIN_BASE_URL", "https://yt-login.baktashans.com").rstrip("/")
ONE_TIME_TOKEN_MINUTES = 7 * 24 * 60  # 1 week

# Project root (for subprocess cwd so relative paths always resolve when bot runs as service)
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
# Full paths for subprocess (systemd may have minimal PATH)
FFMPEG_BIN = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
YT_DLP_BIN = os.environ.get("YT_DLP_BIN") or shutil.which("yt-dlp") or "/usr/local/bin/yt-dlp"


def _node_bin_for_yt_dlp() -> Optional[str]:
    """Return path to Node 20+ for yt-dlp (YouTube requires JS runtime >= 20). Prefer nvm over system node."""
    explicit = os.environ.get("NODE_BIN", "").strip()
    if explicit and os.path.isfile(explicit):
        return explicit
    for nvm_dir in sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin")), reverse=True):
        node_path = os.path.join(nvm_dir, "node")
        if os.path.isfile(node_path):
            return node_path
    return None


def _ensure_node_on_path() -> None:
    """Put Node.js on PATH for yt-dlp (e.g. when bot runs under systemd without nvm). Prefer Node 20+."""
    node_bin = _node_bin_for_yt_dlp()
    if node_bin:
        node_dir = os.path.dirname(node_bin)
        os.environ["PATH"] = node_dir + os.pathsep + os.environ.get("PATH", "")
        return
    if shutil.which("node"):
        return
    for candidate in ["/usr/bin", "/usr/local/bin"]:
        if os.path.isfile(os.path.join(candidate, "node")):
            os.environ["PATH"] = candidate + os.pathsep + os.environ.get("PATH", "")
            return


NODE_BIN_FOR_YT_DLP = _node_bin_for_yt_dlp()
_ensure_node_on_path()

# ─── Conversation states ──────────────────────────────────
(
    WAITING_URL,
    WAITING_LABEL,
    WAITING_TIMEZONE,
    WAITING_START,
    WAITING_END,
    WAITING_INTERVAL,
    WAITING_STYLE,
    WAITING_COOKIES,
) = range(8)

# ─── Timelapse styles ─────────────────────────────────────
# "interval" = seconds between each captured frame; "fps" = output video playback FPS
STYLES = {
    "every5s":  {"fps": 10, "interval": 5,  "label": "Every 5s",   "desc": "1 frame every 5 sec"},
    "every10s": {"fps": 10, "interval": 10, "label": "Every 10s (recommended)", "desc": "1 frame every 10 sec"},
    "every15s": {"fps": 10, "interval": 15, "label": "Every 15s",  "desc": "1 frame every 15 sec"},
}


def get_style(style_key: str) -> dict:
    """Return style config; fallback to every10s for old captures with removed style keys."""
    return STYLES.get(style_key) or STYLES["every10s"]


# ─── Timezone map ─────────────────────────────────────────
TIMEZONES = {
    "la":      ("🇺🇸 Los Angeles, USA",  "America/Los_Angeles"),
    "munich":  ("🇩🇪 Munich, Germany",   "Europe/Berlin"),
    "toronto": ("🇨🇦 Toronto, Canada",   "America/Toronto"),
}

os.makedirs(CACHE_ROOT, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(COOKIES_STORE, exist_ok=True)

log_format = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
logging.basicConfig(
    format=log_format,
    level=LOG_LEVEL,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ]
)
logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════
#  In-memory session and capture state
# ════════════════════════════════════════════════════════════

# Per-user conversation data (used during setup flow)
user_sessions: dict[int, dict] = {}

# All active/completed captures keyed by capture_id
# capture_id = f"{user_id}_{label_slug}"
captures: dict[str, dict] = {}

# Thread handles
capture_threads: dict[str, threading.Thread] = {}

# One-time tokens for extension flow: token -> (user_id, created_at)
one_time_tokens: dict[str, tuple[int, float]] = {}

# User IDs to notify when cookies saved via extension (API); job queue drains this
cookie_notify_queue: queue.Queue = queue.Queue()



def safe_name(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in s).strip("_") or "cam"


def new_capture_id(user_id: int, label: str) -> str:
    return f"{user_id}_{safe_name(label)}_{int(time.time())}"


# ════════════════════════════════════════════════════════════
#  Stream capture logic
# ════════════════════════════════════════════════════════════

def get_user_cookies_path(user_id: int) -> Optional[str]:
    """Path to this user's saved YouTube cookies file (absolute), or None if not set."""
    path = os.path.join(PROJECT_ROOT, COOKIES_STORE, f"{user_id}.txt")
    return path if os.path.isfile(path) else None


def _text_looks_like_cookies(text: str) -> bool:
    """Heuristic: Netscape cookies often have .youtube.com and tabs or # comment."""
    if not text or len(text.strip()) < 80:
        return False
    t = text.strip()
    if "youtube.com" not in t and "google.com" not in t:
        return False
    if "\t" in t or t.startswith("#") or ".youtube.com" in t:
        return True
    return False


def _sanitize_netscape_cookies(text: str) -> str:
    """Ensure valid Netscape cookie format for Python's cookiejar: header + lines with exactly 7
    tab-separated fields; value must not contain tabs; domain_specified must match leading dot."""
    header = "# Netscape HTTP Cookie File"
    lines_out = [header]
    for line in text.splitlines():
        line = line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("$"):
            if stripped.startswith("# Netscape") or stripped.startswith("# HTTP"):
                lines_out[0] = stripped.split("\n")[0]
            continue
        parts = line.split("\t", 6)
        if len(parts) != 7:
            continue
        domain, domain_specified, path, secure, expires, name, value = parts
        value_clean = value.replace("\t", " ")
        want_subdomains = domain_specified.upper() == "TRUE"
        has_dot = domain.startswith(".")
        if want_subdomains and not has_dot:
            domain = "." + domain
            domain_specified = "TRUE"
        elif not want_subdomains and has_dot:
            domain = domain.lstrip(".")
            domain_specified = "FALSE"
        else:
            domain_specified = "TRUE" if has_dot else "FALSE"
        lines_out.append("\t".join([domain, domain_specified, path, secure, expires, name, value_clean]))
    return "\n".join(lines_out) + "\n"


def _yt_dlp_cookie_args(user_id: Optional[int] = None) -> list:
    """Build yt-dlp cookie arguments: prefer user's cookies, else global YT_COOKIES. Paths are absolute."""
    if user_id:
        user_path = get_user_cookies_path(user_id)
        if user_path:
            return ["--cookies", os.path.abspath(user_path)]
    if not YT_COOKIES or not YT_COOKIES.strip():
        return []
    val = YT_COOKIES.strip()
    if val.lower().startswith("browser:"):
        return ["--cookies-from-browser", val.split(":", 1)[1].strip() or "chrome"]
    if os.path.isfile(val):
        return ["--cookies", os.path.abspath(val)]
    logger.warning("YT_COOKIES set but not a file and not browser:... — ignoring")
    return []


def _ensure_cookie_file_sanitized(cookie_path: str) -> None:
    """Read cookie file, sanitize, and overwrite if needed so yt-dlp never sees invalid format."""
    try:
        with open(cookie_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        fixed = _sanitize_netscape_cookies(raw)
        if fixed != raw:
            with open(cookie_path, "w", encoding="utf-8") as f:
                f.write(fixed)
            logger.info("Sanitized cookie file %s for Python cookiejar", cookie_path)
    except Exception as e:
        logger.debug("Could not sanitize cookie file %s: %s", cookie_path, e)


def _get_stream_url_once(
    youtube_url: str, cookie_args: list, extra_args: Optional[list] = None
) -> tuple[Optional[str], Optional[str]]:
    """One attempt at getting stream URL. Returns (url or None, stderr from last attempt)."""
    base = [YT_DLP_BIN, "-g", "--no-playlist", "--no-warnings"]
    if "youtube.com" in youtube_url:
        # YouTube requires JS runtime (Node 20+) for format extraction; use explicit path so we don't pick up system Node 12
        if NODE_BIN_FOR_YT_DLP:
            base.extend(["--js-runtimes", f"node:{NODE_BIN_FOR_YT_DLP}"])
        else:
            js_runtime = os.environ.get("YT_DLP_JS_RUNTIMES", "node").strip()
            if js_runtime:
                base.extend(["--js-runtimes", js_runtime])
    base += (extra_args or []) + cookie_args
    r = None
    for fmt in ["best", "best[ext=mp4]/best", "worst"]:
        cmd = base + ["-f", fmt, youtube_url]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=40, cwd=PROJECT_ROOT)
        if r.returncode == 0 and r.stdout.strip():
            url = r.stdout.strip().split("\n")[0]
            if url.startswith(("http://", "https://")):
                return (url, None)
        if r and r.returncode != 0 and r.stderr:
            logger.debug("yt-dlp -f %s: %s", fmt, r.stderr.strip()[:200])
    stderr = (r.stderr or r.stdout or "no output").strip() if r else None
    return (None, stderr)


def get_stream_url(youtube_url: str, user_id: Optional[int] = None) -> Optional[str]:
    """Get direct stream URL for a YouTube live (or regular) video. Uses user's cookies if set."""
    try:
        cookie_args = _yt_dlp_cookie_args(user_id)
        cookie_path = None
        if user_id:
            cookie_path = get_user_cookies_path(user_id)
        elif YT_COOKIES and os.path.isfile(YT_COOKIES.strip()):
            cookie_path = YT_COOKIES.strip()
        if cookie_path:
            _ensure_cookie_file_sanitized(cookie_path)
        url, stderr = _get_stream_url_once(youtube_url, cookie_args)
        if url:
            return url
        # If cookie file caused cookiejar error, we already sanitized; retry once more
        if cookie_path and stderr and ("cookiejar" in stderr or "UserWarning" in stderr or "invalid Netscape" in stderr):
            url, _ = _get_stream_url_once(youtube_url, cookie_args)
            if url:
                return url
        # "No video formats found" or "Sign in to confirm you're not a bot": try different player clients (YouTube changes often)
        needs_client_fallback = (
            stderr
            and "youtube.com" in youtube_url
            and ("No video formats found" in stderr or "Sign in to confirm" in stderr or "not a bot" in stderr)
        )
        if needs_client_fallback:
            for client in ["android", "android_vr", "ios", "web", "mweb", "tv_embedded"]:
                url, _ = _get_stream_url_once(
                    youtube_url, cookie_args,
                    extra_args=["--extractor-args", f"youtube:player_client={client}"]
                )
                if url:
                    logger.info("Got stream URL with player_client=%s", client)
                    return url
        logger.warning(
            "yt-dlp failed to get stream URL: %s — stderr: %s",
            youtube_url[:60],
            (stderr or "no output")[:300]
        )
        return None
    except subprocess.TimeoutExpired:
        logger.warning("get_stream_url timed out for %s", youtube_url[:50])
        return None
    except Exception as e:
        logger.warning("get_stream_url error: %s", e)
        return None


def capture_one_frame(stream_url: str, out_path: str) -> bool:
    try:
        # Use absolute path so ffmpeg writes to the right place when cwd=PROJECT_ROOT
        abs_out = out_path if os.path.isabs(out_path) else os.path.join(PROJECT_ROOT, out_path)
        # HLS live: limit read to 10s so ffmpeg doesn't hang; then grab one frame
        r = subprocess.run(
            [FFMPEG_BIN, "-y", "-loglevel", "error",
             "-timeout", "15000000", "-t", "10",
             "-i", stream_url,
             "-vframes", "1", "-q:v", "2", abs_out],
            capture_output=True, text=True, timeout=25, cwd=PROJECT_ROOT
        )
        if r.returncode == 0 and os.path.exists(abs_out) and os.path.getsize(abs_out) > 0:
            return True
        if r.returncode != 0 and (r.stderr or r.stdout):
            logger.warning(
                "capture_one_frame failed (exit %s): %s",
                r.returncode,
                (r.stderr or r.stdout).strip()[:400]
            )
        return False
    except subprocess.TimeoutExpired:
        logger.warning("capture_one_frame timed out for %s", out_path)
        return False
    except Exception as e:
        logger.warning("capture_one_frame failed: %s", e)
        return False


def assemble_timelapse(cache_dir: str, out_path: str, fps: int) -> bool:
    frames = sorted([
        f for f in os.listdir(cache_dir)
        if f.startswith("frame_") and f.endswith(".jpg")
    ])
    if not frames:
        return False

    # Concat demuxer: paths are relative to the list file's directory; use filename only to avoid doubling
    list_file = os.path.join(cache_dir, "frames.txt")
    duration_sec = 1 / fps
    with open(list_file, "w") as f:
        for fr in frames:
            name_escaped = fr.replace("'", "'\\''")
            f.write(f"file '{name_escaped}'\n")
            f.write(f"duration {duration_sec}\n")
        name_last = frames[-1].replace("'", "'\\''")
        f.write(f"file '{name_last}'\n")

    r = subprocess.run(
        [FFMPEG_BIN, "-y", "-loglevel", "error",
         "-f", "concat", "-safe", "0", "-i", list_file,
         "-vf", f"fps={fps},scale=1280:-2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
         out_path],
        capture_output=True, text=True, timeout=600
    )
    if r.returncode != 0 and (r.stderr or r.stdout):
        logger.warning("assemble_timelapse failed: %s", (r.stderr or r.stdout).strip()[:500])
    return r.returncode == 0 and os.path.exists(out_path)


def save_state(cap: dict):
    state_file = os.path.join(cap["cache_dir"], "state.json")
    with open(state_file, "w") as f:
        json.dump({k: v for k, v in cap.items() if k != "app"}, f, indent=2, default=str)


def load_captures_from_disk(app: Application) -> None:
    """Load capture state from bot_cache and re-schedule any 'scheduled' captures. Mark interrupted 'capturing' as error."""
    if not os.path.isdir(CACHE_ROOT):
        return
    for name in os.listdir(CACHE_ROOT):
        cache_dir = os.path.join(CACHE_ROOT, name)
        if not os.path.isdir(cache_dir):
            continue
        state_file = os.path.join(cache_dir, "state.json")
        if not os.path.isfile(state_file):
            continue
        try:
            with open(state_file, "r") as f:
                cap = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Could not load state %s: %s", state_file, e)
            continue
        cap_id = cap.get("id") or name
        cap["cache_dir"] = cache_dir
        status = cap.get("status", "")
        if status == "capturing":
            cap["status"] = "error"
            cap["error_reason"] = "Interrupted (bot restarted)"
            captures[cap_id] = cap
            save_state(cap)
            logger.info("Marked interrupted capture %s as error (bot was restarted)", cap_id)
        elif status == "scheduled":
            captures[cap_id] = cap
            t = threading.Thread(target=run_capture, args=(cap_id, app), daemon=True, name=f"capture-{cap_id}")
            capture_threads[cap_id] = t
            t.start()
            logger.info("Re-scheduled capture %s (%s) from disk", cap_id, cap.get("label", ""))


def run_capture(cap_id: str, app: Application):
    """
    Main capture loop that runs in a background thread.
    Sends Telegram notifications on start/end and after each frame.
    """
    try:
        _run_capture_impl(cap_id, app)
    except Exception as e:
        logger.exception("Capture %s failed with error: %s", cap_id, e)
        cap = captures.get(cap_id)
        if cap:
            cap["status"] = "error"
            cap["error_reason"] = str(e)[:200]
            save_state(cap)
            chat_id = cap.get("chat_id")
            if chat_id and app and getattr(app, "bot", None):
                import asyncio
                loop = app.update_queue._loop
                asyncio.run_coroutine_threadsafe(
                    app.bot.send_message(
                        chat_id=chat_id,
                        text=f"❌ <b>{cap.get('label', cap_id)}</b> failed to start: {str(e)[:150]}",
                        parse_mode=ParseMode.HTML,
                    ),
                    loop,
                )


def _run_capture_impl(cap_id: str, app: Application):
    cap = captures[cap_id]
    # Ensure cache_dir is absolute so frame paths are correct regardless of process cwd
    if not os.path.isabs(cap["cache_dir"]):
        cap["cache_dir"] = os.path.join(PROJECT_ROOT, cap["cache_dir"])
    tz  = pytz.timezone(cap["timezone_key"])
    chat_id = cap["chat_id"]

    async def notify(text: str, video_path: str = None):
        try:
            if video_path and os.path.exists(video_path):
                with open(video_path, "rb") as vf:
                    await app.bot.send_video(chat_id=chat_id, video=vf, caption=text,
                                             parse_mode=ParseMode.HTML)
            else:
                await app.bot.send_message(chat_id=chat_id, text=text,
                                           parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.error(f"Notify error: {e}")

    def _main_loop():
        """Event loop of the Application (main thread). Use app.update_queue._loop, not app.bot."""
        return app.update_queue._loop

    def sync_notify(text: str, video_path: str = None):
        import asyncio
        asyncio.run_coroutine_threadsafe(notify(text, video_path), _main_loop())

    def run_on_main_loop(coro, wait=True):
        """Schedule a coroutine on the main app's event loop. If wait=True, block up to 60s for result."""
        import asyncio
        main_loop = _main_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, main_loop)
        if wait:
            return fut.result(timeout=60)
        return None

    # ── Wait for start ──
    now_local = datetime.now(tz)
    start_dt  = pytz.timezone(cap["timezone_key"]).localize(
        datetime.strptime(f"{now_local.date()} {cap['start_time']}", "%Y-%m-%d %H:%M")
    )
    end_dt = pytz.timezone(cap["timezone_key"]).localize(
        datetime.strptime(f"{now_local.date()} {cap['end_time']}", "%Y-%m-%d %H:%M")
    )

    now_tz = datetime.now(tz)
    wait_secs = (start_dt - now_tz).total_seconds()
    if wait_secs > 0:
        cap["status"] = "scheduled"
        save_state(cap)
        logger.info("Capture %s: waiting %.0fs until %s (%s)", cap_id, wait_secs, cap["start_time"], cap["timezone_label"])
        # Tell user when it will start so they can spot wrong timezone
        wait_msg = (
            f"⏳ <b>Waiting to start</b>\n\n"
            f"📷 <b>{cap['label']}</b>\n"
            f"▶️ Will start at <b>{cap['start_time']}</b> ({cap['timezone_label']})\n"
            f"🕐 Then runs until {cap['end_time']}\n\n"
            f"You'll get a message when capture starts."
        )
        run_on_main_loop(app.bot.send_message(chat_id=chat_id, text=wait_msg, parse_mode=ParseMode.HTML), wait=False)
        time.sleep(wait_secs)
    else:
        logger.info("Capture %s: start time %s already passed (wait_secs=%.0fs), starting immediately", cap_id, cap["start_time"], wait_secs)
        # If end time has also passed, don't run (0 frames)
        if now_tz >= end_dt:
            cap["status"] = "error"
            cap["error_reason"] = "Start and end time had already passed when the capture ran. Please schedule again."
            save_state(cap)
            run_on_main_loop(
                app.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ <b>{cap['label']}</b>: The window {cap['start_time']}–{cap['end_time']} ({cap['timezone_label']}) had already passed. Please schedule a new capture.",
                    parse_mode=ParseMode.HTML,
                ),
                wait=False,
            )
            return

    # ── Start notification ──
    cap["status"]    = "capturing"
    cap["started_at"] = datetime.now(tz).isoformat()
    save_state(cap)
    logger.info("Capture started: %s (%s) %s → %s", cap_id, cap["label"], cap["start_time"], cap["end_time"])

    style = get_style(cap["style"])
    start_msg = (
        f"🟢 <b>Capture started!</b>\n\n"
        f"📷 <b>{cap['label']}</b>\n"
        f"🕐 {cap['start_time']} → {cap['end_time']} ({cap['timezone_label']})\n"
        f"⏱ Interval: every {style['interval']}s\n"
        f"🎬 Style: {style['label']}\n"
        f"🖼 0 frames\n"
        f"🔗 {cap['url'][:50]}…"
    )
    # Fire-and-forget so we don't block the capture thread waiting on the main loop
    run_on_main_loop(app.bot.send_message(chat_id=chat_id, text=start_msg, parse_mode=ParseMode.HTML), wait=False)

    # ── Resolve stream URL ──
    logger.info("Capture %s: resolving stream URL...", cap_id)
    stream_url = get_stream_url(cap["url"], user_id=cap["user_id"])
    if not stream_url:
        logger.error("Capture %s: could not resolve stream URL for %s", cap_id, cap["url"][:50])
        cap["status"] = "error"
        cap["error_reason"] = "Could not resolve stream URL (cookies/stream)"
        save_state(cap)
        err_text = (
            f"❌ <b>{cap['label']}</b>: Could not resolve stream URL.\n\n"
            "• Video must be <b>live now</b> (not scheduled or ended).\n"
            "• <b>Cookies:</b> send /youtube_login, then paste cookies or use the one-time link. If YouTube says \"Sign in to confirm you're not a bot\", re-export cookies from your browser (while logged in to YouTube) and paste again.\n"
            "• See <code>bot_logs/timelapse_bot.log</code> for the exact error."
        )
        run_on_main_loop(app.bot.send_message(chat_id=chat_id, text=err_text, parse_mode=ParseMode.HTML), wait=False)
        return

    logger.info("Capture %s: stream URL resolved, starting frame loop", cap_id)
    frame_count      = 0
    failed_consec    = 0
    interval         = style["interval"]
    refresh_every    = 30
    os.makedirs(cap["cache_dir"], exist_ok=True)
    capture_loop_start = time.monotonic()
    cookie_warn_sent   = False

    # ── Capture loop ──
    while True:
        now = datetime.now(tz)
        if now >= end_dt:
            break

        if frame_count > 0 and frame_count % refresh_every == 0:
            new_url = get_stream_url(cap["url"], user_id=cap["user_id"])
            if new_url:
                stream_url = new_url

        ts       = now.strftime("%Y%m%d_%H%M%S")
        filename = f"frame_{frame_count + 1:05d}_{ts}.jpg"
        filepath = os.path.join(cap["cache_dir"], filename)

        loop_start = time.monotonic()
        ok = capture_one_frame(stream_url, filepath)

        if ok:
            if frame_count == 0:
                logger.info("Capture %s: first frame saved", cap_id)
            frame_count      += 1
            failed_consec     = 0
            cap["frame_count"] = frame_count
            cap["last_frame_at"] = now.isoformat()
            save_state(cap)
        else:
            failed_consec += 1
            if failed_consec == 1:
                logger.warning("Capture %s: first frame capture failed (will retry)", cap_id)
            if failed_consec >= 3:
                new_url = get_stream_url(cap["url"], user_id=cap["user_id"])
                if new_url:
                    stream_url = new_url
                failed_consec = 0

        # If no frames captured after at least one interval, notify about possible cookie/stream problem
        if frame_count == 0 and not cookie_warn_sent and (time.monotonic() - capture_loop_start) >= interval:
            cookie_warn_sent = True
            cookie_msg = (
                f"⚠️ <b>{cap['label']}</b>: No frames captured yet — there may be a problem with your cookie or the stream.\n\n"
                "Try refreshing cookies: use /youtube_login and paste new cookies (or use the one-time link)."
            )
            run_on_main_loop(app.bot.send_message(chat_id=chat_id, text=cookie_msg, parse_mode=ParseMode.HTML), wait=False)

        elapsed    = time.monotonic() - loop_start
        sleep_time = max(0, interval - elapsed)
        time_left  = (end_dt - datetime.now(tz)).total_seconds()
        if time_left <= sleep_time:
            break
        time.sleep(sleep_time)

    # ── Assemble final video ──
    cap["status"] = "assembling"
    save_state(cap)

    out_path = os.path.join(OUTPUT_DIR, f"{safe_name(cap['label'])}_final.mp4")
    fps      = style["fps"]
    success  = assemble_timelapse(cap["cache_dir"], out_path, fps)

    if success:
        cap["status"]     = "done"
        cap["output_path"] = out_path
        save_state(cap)
        logger.info("Capture done: %s (%s) %d frames → %s", cap_id, cap["label"], frame_count, out_path)

        file_size_mb = os.path.getsize(out_path) / (1024 * 1024)
        end_msg = (
            f"✅ <b>Capture complete!</b>\n\n"
            f"📷 <b>{cap['label']}</b>\n"
            f"🖼 {frame_count} frames captured\n"
            f"🎬 Style: {style['label']}\n"
            f"📦 Video size: {file_size_mb:.1f} MB\n\n"
            f"Sending your time-lapse now..."
        )
        async def send_done():
            await app.bot.send_message(chat_id=chat_id, text=end_msg, parse_mode=ParseMode.HTML)
            with open(out_path, "rb") as vf:
                await app.bot.send_video(
                    chat_id=chat_id, video=vf,
                    caption=f"🎥 <b>{cap['label']}</b> — Final timelapse ({frame_count} frames)",
                    parse_mode=ParseMode.HTML
                )
        run_on_main_loop(send_done(), wait=False)
    else:
        logger.error("Capture %s: failed to assemble video (%d frames)", cap_id, frame_count)
        cap["status"] = "error"
        cap["error_reason"] = "Failed to assemble video"
        save_state(cap)
        run_on_main_loop(app.bot.send_message(
            chat_id=chat_id,
            text=f"❌ <b>{cap['label']}</b>: Failed to assemble video. Cache is preserved.",
            parse_mode=ParseMode.HTML
        ), wait=False)


# ════════════════════════════════════════════════════════════
#  Bot command handlers
# ════════════════════════════════════════════════════════════

def _start_message_text() -> str:
    """Short welcome message (e.g. after /start or after saving cookies)."""
    return (
        "👋 <b>Timelapse Bot</b>\n\n"
        "I record YouTube live streams and make timelapse videos. Use the buttons below or /help for full guide.\n\n"
        "🔓 Open source: <a href=\"https://github.com/baktash81/Timelapse-Bot\">GitHub</a>\n"
        "Created by @baktashbak · Free Iran - Javid Shah!"
    )


def get_help_text() -> str:
    """Comprehensive help: what the bot does, how to use it, commands, and tips."""
    return (
        "📖 <b>Timelapse Bot — Help</b>\n\n"
        "<b>What this bot does</b>\n"
        "Schedules captures of a YouTube live stream and builds a timelapse video. You set a time window (e.g. 18:00–21:00) and FPS; the bot grabs frames at an interval and assembles them into an MP4.\n\n"
        "<b>Before you start</b>\n"
        "• You must <b>log in with YouTube</b> (🔐 YouTube login). Use the extension or paste cookies. Required before adding a capture.\n"
        "• The stream must be <b>live</b> during your chosen window.\n\n"
        "<b>Commands & buttons</b>\n"
        "• <b>➕ Add capture</b> (/add) — Schedule a new capture (URL, label, timezone, start/end time, FPS).\n"
        "• <b>📊 Status</b> (/status) — List all your captures and their state (scheduled, capturing, done, error).\n"
        "• <b>🎥 Video</b> (/video) — Download the latest or choose which capture to build a (partial or final) video from.\n"
        "• <b>❌ Cancel</b> (/cancel) — Stop a scheduled or running capture.\n"
        "• <b>🔐 YouTube login</b> (/youtube_login) — Add or refresh your cookies (extension or paste).\n"
        "• <b>ℹ️ Help</b> (/help) — Show this message.\n\n"
        "<b>Style (Step 6)</b>\n"
        "• Every <b>5</b>, <b>10</b>, or <b>15</b> seconds between frames. <b>10 seconds is recommended.</b>\n\n"
        "<b>Tips</b>\n"
        "• Use /video anytime to get a partial video while a capture is still running.\n"
        "• If a capture fails with \"Could not resolve stream URL\", refresh your cookies and ensure the stream is live.\n\n"
        "🔓 Open source: <a href=\"https://github.com/baktash81/Timelapse-Bot\">GitHub</a>\n"
        "Created by @baktashbak · Free Iran - Javid Shah!"
    )


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    """Inline buttons for main actions."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add capture", callback_data="menu_add"),
            InlineKeyboardButton("📊 Status", callback_data="menu_status"),
        ],
        [
            InlineKeyboardButton("🎥 Video", callback_data="menu_video"),
            InlineKeyboardButton("🔐 YouTube login", callback_data="do_yt_login"),
        ],
        [
            InlineKeyboardButton("ℹ️ Help", callback_data="menu_help"),
            InlineKeyboardButton("🔓 GitHub", url="https://github.com/baktash81/Timelapse-Bot"),
        ],
    ])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        _start_message_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_main_menu_keyboard(),
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        get_help_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_main_menu_keyboard(),
    )


# ─── /add conversation ──────────────────────────────────────

def _add_step1_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="add_cancel")]])


async def _send_add_step1(chat_id: int, from_user_id: int, bot) -> None:
    """Send step 1 of add flow (URL)."""
    await bot.send_message(
        chat_id,
        "🔗 <b>Step 1/6</b> — Paste the YouTube live stream URL:",
        parse_mode=ParseMode.HTML,
        reply_markup=_add_step1_keyboard(),
    )


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not get_user_cookies_path(uid):
        msg = (
            "🔐 <b>YouTube login required</b>\n\n"
            "You must log in with your YouTube account before adding a capture.\n"
            "Tap the button below for step-by-step instructions."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔐 Log in to YouTube", callback_data="do_yt_login")],
            [InlineKeyboardButton("ℹ️ Help", callback_data="menu_help")],
        ])
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb)
        return ConversationHandler.END
    user_sessions[uid] = {}
    await _send_add_step1(update.effective_chat.id, uid, ctx.bot)
    return WAITING_URL


async def callback_menu_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Entry from main menu: Add capture. Require YouTube login."""
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    chat_id = query.message.chat_id
    if not get_user_cookies_path(uid):
        msg = (
            "🔐 <b>YouTube login required</b>\n\n"
            "Log in with your YouTube account first. Tap below for instructions."
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔐 Log in to YouTube", callback_data="do_yt_login")]])
        await query.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb)
        return ConversationHandler.END
    user_sessions[uid] = {}
    await _send_add_step1(chat_id, uid, ctx.bot)
    return WAITING_URL


async def got_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    url = update.message.text.strip()
    if "youtube.com" not in url and "youtu.be" not in url:
        await update.message.reply_text(
            "⚠️ Not a YouTube URL. Paste a link like https://youtube.com/watch?v=...",
            reply_markup=_add_step1_keyboard(),
        )
        return WAITING_URL
    user_sessions[uid]["url"] = url
    await update.message.reply_text(
        "🏷 <b>Step 2/6</b> — Short label for this stream (e.g. MainStage):",
        parse_mode=ParseMode.HTML,
        reply_markup=_add_step1_keyboard(),
    )
    return WAITING_LABEL


async def got_label(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    label = update.message.text.strip()[:40]
    user_sessions[uid]["label"] = label
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🇺🇸 Los Angeles", callback_data="tz_la"), InlineKeyboardButton("🇩🇪 Munich", callback_data="tz_munich")],
        [InlineKeyboardButton("🇨🇦 Toronto", callback_data="tz_toronto")],
        [InlineKeyboardButton("❌ Cancel", callback_data="add_cancel")],
    ])
    await update.message.reply_text(
        "🌍 <b>Step 3/6</b> — Timezone for start/end times:",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )
    return WAITING_TIMEZONE


async def got_timezone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    tz_key = query.data.replace("tz_", "")
    tz_label, tz_name = TIMEZONES[tz_key]
    user_sessions[uid]["timezone_key"] = tz_name
    user_sessions[uid]["timezone_label"] = tz_label
    now_local = datetime.now(pytz.timezone(tz_name))
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("09:00", callback_data="start_09:00"), InlineKeyboardButton("12:00", callback_data="start_12:00"), InlineKeyboardButton("18:00", callback_data="start_18:00")],
        [InlineKeyboardButton("❌ Cancel", callback_data="add_cancel")],
    ])
    await query.edit_message_text(
        f"✅ <b>{tz_label}</b> (local time now: {now_local.strftime('%H:%M')})\n\n"
        f"⏰ <b>Step 4/6</b> — Start time (HH:MM) or tap a button:",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )
    return WAITING_START


async def _set_start_and_ask_end(uid: int, start_text: str, chat_id: int, bot, edit_message=None) -> str:
    """Set start_time in session and send step 5 (end time). Used by got_start and got_start_callback."""
    user_sessions[uid]["start_time"] = start_text
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("12:00", callback_data=f"end_12:00"), InlineKeyboardButton("18:00", callback_data=f"end_18:00"), InlineKeyboardButton("21:00", callback_data=f"end_21:00")],
        [InlineKeyboardButton("❌ Cancel", callback_data="add_cancel")],
    ])
    msg = f"✅ Start: <b>{start_text}</b>\n\n⏰ <b>Step 5/6</b> — End time (HH:MM) or tap:"
    if edit_message:
        await edit_message.edit_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await bot.send_message(chat_id, msg, parse_mode=ParseMode.HTML, reply_markup=kb)
    return WAITING_END


async def got_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip()
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError:
        await update.message.reply_text("⚠️ Use HH:MM (e.g. 13:00)", parse_mode=ParseMode.HTML, reply_markup=_add_step1_keyboard())
        return WAITING_START
    return await _set_start_and_ask_end(uid, text, update.effective_chat.id, ctx.bot)


async def got_start_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    start_text = query.data.replace("start_", "")
    return await _set_start_and_ask_end(uid, start_text, query.message.chat_id, ctx.bot, edit_message=query.message)


async def _set_end_and_ask_style(uid: int, end_text: str, chat_id: int, bot, edit_message=None) -> str:
    user_sessions[uid]["end_time"] = end_text
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{v['label']}", callback_data=f"style_{k}")] for k, v in STYLES.items()]
        + [[InlineKeyboardButton("❌ Cancel", callback_data="add_cancel")]]
    )
    msg = (
        f"✅ End: <b>{end_text}</b>\n\n"
        f"🎬 <b>Step 6/6</b> — Style:\n"
        f"• Every <b>5</b>, <b>10</b>, or <b>15</b> seconds. <b>10 seconds is recommended.</b>"
    )
    if edit_message:
        await edit_message.edit_text(msg, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await bot.send_message(chat_id, msg, parse_mode=ParseMode.HTML, reply_markup=kb)
    return WAITING_STYLE


async def got_end(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip()
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError:
        await update.message.reply_text("⚠️ Use HH:MM (e.g. 16:30)", parse_mode=ParseMode.HTML)
        return WAITING_END
    start = user_sessions[uid]["start_time"]
    if text <= start:
        await update.message.reply_text(f"⚠️ End must be after {start}. Try again:")
        return WAITING_END
    return await _set_end_and_ask_style(uid, text, update.effective_chat.id, ctx.bot)


async def got_end_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    end_text = query.data.replace("end_", "")
    start = user_sessions[uid]["start_time"]
    if end_text <= start:
        await query.answer("End must be after start.", show_alert=True)
        return WAITING_END
    return await _set_end_and_ask_style(uid, end_text, query.message.chat_id, ctx.bot, edit_message=query.message)


async def got_style(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query  = update.callback_query
    await query.answer()
    uid    = query.from_user.id
    style_key = query.data.replace("style_", "")
    style  = STYLES[style_key]
    sess   = user_sessions[uid]
    sess["style"] = style_key

    # Build capture record
    cap_id     = new_capture_id(uid, sess["label"])
    cache_dir  = os.path.join(CACHE_ROOT, cap_id)
    os.makedirs(cache_dir, exist_ok=True)

    cap = {
        "id":             cap_id,
        "chat_id":        query.message.chat_id,
        "user_id":        uid,
        "label":          sess["label"],
        "url":            sess["url"],
        "timezone_key":   sess["timezone_key"],
        "timezone_label": sess["timezone_label"],
        "start_time":     sess["start_time"],
        "end_time":       sess["end_time"],
        "style":          style_key,
        "status":         "scheduled",
        "frame_count":    0,
        "cache_dir":      cache_dir,
        "output_path":    None,
        "started_at":     None,
        "last_frame_at":  None,
    }
    captures[cap_id] = cap
    save_state(cap)

    # Calculate estimated stats
    tz        = pytz.timezone(sess["timezone_key"])
    now_local = datetime.now(tz)
    start_dt  = tz.localize(datetime.strptime(f"{now_local.date()} {sess['start_time']}", "%Y-%m-%d %H:%M"))
    end_dt    = tz.localize(datetime.strptime(f"{now_local.date()} {sess['end_time']}", "%Y-%m-%d %H:%M"))
    duration_min  = (end_dt - start_dt).total_seconds() / 60
    est_frames    = int((end_dt - start_dt).total_seconds() / style["interval"]) + 1
    est_vid_secs  = est_frames / style["fps"]

    wait_secs = (start_dt - datetime.now(tz)).total_seconds()
    wait_str  = f"in {wait_secs/60:.0f} min" if wait_secs > 60 else "NOW"

    confirm = (
        f"✅ <b>Capture scheduled!</b>\n\n"
        f"📷 <b>{cap['label']}</b>\n"
        f"🔗 {cap['url'][:50]}...\n"
        f"🌍 {cap['timezone_label']}\n"
        f"🕐 {cap['start_time']} → {cap['end_time']} ({duration_min:.0f} min)\n"
        f"🎬 {style['label']} — every {style['interval']}s · {style['fps']} FPS\n"
        f"🖼 ~{est_frames} frames → ~{est_vid_secs:.0f}s video\n"
        f"▶️ Starting: {wait_str}\n\n"
        f"Use the buttons below to check status or get video."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Status", callback_data="menu_status"), InlineKeyboardButton("🎥 Video", callback_data="menu_video")],
        [InlineKeyboardButton("➕ Add another", callback_data="menu_add")],
    ])
    await query.edit_message_text(confirm, parse_mode=ParseMode.HTML, reply_markup=kb)

    # Launch capture thread
    app = ctx.application
    t = threading.Thread(
        target=run_capture,
        args=(cap_id, app),
        daemon=True,
        name=f"capture-{cap_id}"
    )
    capture_threads[cap_id] = t
    t.start()

    user_sessions.pop(uid, None)
    logger.info("Capture scheduled: %s (%s) by user %s", cap_id, cap["label"], uid)
    return ConversationHandler.END


async def conv_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    user_sessions.pop(uid, None)
    await update.message.reply_text("Cancelled.", reply_markup=_main_menu_keyboard())
    return ConversationHandler.END


async def callback_add_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_sessions.pop(query.from_user.id, None)
    await query.edit_message_text("Cancelled. Use the buttons below to add a capture.", reply_markup=_main_menu_keyboard())
    return ConversationHandler.END


# ─── /status ────────────────────────────────────────────────

STATUS_ICONS = {
    "scheduled":  "🕐",
    "capturing":  "🟢",
    "assembling": "⚙️",
    "done":       "✅",
    "error":      "❌",
}

def _format_status_capture(c: dict) -> str:
    """Format a single capture for status: label, status, details, action."""
    icon = STATUS_ICONS.get(c["status"], "❓")
    style = get_style(c["style"])
    tz = pytz.timezone(c["timezone_key"])
    now = datetime.now(tz)
    time_range = f"{c['start_time']}–{c['end_time']} ({c['timezone_label']})"

    block = f"{icon} <b>{c['label']}</b>\n"
    block += f"   Schedule: {time_range}\n"
    block += f"   Style: {style['label']} · every {style['interval']}s\n"

    if c["status"] == "scheduled":
        start_dt = tz.localize(datetime.strptime(f"{now.date()} {c['start_time']}", "%Y-%m-%d %H:%M"))
        wait_sec = (start_dt - now).total_seconds()
        if wait_sec > 60:
            block += f"   Starts in ~{int(wait_sec / 60)} min\n"
        else:
            block += f"   Starts very soon\n"

    elif c["status"] == "capturing":
        frames = c.get("frame_count", 0)
        end_dt = tz.localize(datetime.strptime(f"{now.date()} {c['end_time']}", "%Y-%m-%d %H:%M"))
        remaining = (end_dt - now).total_seconds()
        block += f"   Frames so far: <b>{frames}</b>\n"
        if remaining > 0:
            block += f"   Time left: ~{int(remaining / 60)} min\n"
        block += f"   → Use <b>Video</b> to download partial clip\n"

    elif c["status"] == "assembling":
        frames = c.get("frame_count", 0)
        block += f"   Building video from {frames} frames…\n"

    elif c["status"] == "done":
        frames = c.get("frame_count", 0)
        block += f"   Frames: <b>{frames}</b>\n"
        block += f"   → Use <b>Video</b> to download\n"

    elif c["status"] == "error":
        frames = c.get("frame_count", 0)
        cache_dir = c.get("cache_dir", "")
        if cache_dir and os.path.isdir(cache_dir):
            n_disk = len([f for f in os.listdir(cache_dir) if f.startswith("frame_") and f.endswith(".jpg")])
            frames = max(frames, n_disk)
        reason = (c.get("error_reason") or "Error").replace("\n", " ")[:120]
        block += f"   Frames saved: {frames}\n"
        block += f"   Reason: {reason}\n"
        if frames > 0:
            block += f"   → Use <b>Video</b> to get partial clip\n"

    return block.strip()


async def _send_status_to_chat(chat_id: int, uid: int, bot):
    """Build and send status message to chat_id. Clear structure: summary then one block per capture."""
    user_caps = [c for c in captures.values() if c["user_id"] == uid]
    if not user_caps:
        await bot.send_message(
            chat_id,
            "No captures yet. Use <b>Add capture</b> to schedule one.",
            parse_mode=ParseMode.HTML,
            reply_markup=_main_menu_keyboard(),
        )
        return

    by_status = {}
    for c in user_caps:
        by_status.setdefault(c["status"], []).append(c)
    parts = []
    for status, label in [
        ("scheduled", "scheduled"),
        ("capturing", "capturing"),
        ("assembling", "assembling"),
        ("done", "done"),
        ("error", "error"),
    ]:
        n = len(by_status.get(status, []))
        if n:
            parts.append(f"{STATUS_ICONS[status]} {n} {label}")
    summary = " · ".join(parts)
    total = len(user_caps)
    header = f"📊 <b>Your captures</b> ({total})\n{summary}\n"
    blocks = [_format_status_capture(c) for c in sorted(user_caps, key=lambda x: (x.get("started_at") or ""))]
    body = "\n\n".join(blocks)
    msg = header + "\n" + body

    await bot.send_message(chat_id, msg, parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await _send_status_to_chat(update.effective_chat.id, uid, ctx.bot)


async def callback_menu_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await _send_status_to_chat(query.message.chat_id, query.from_user.id, ctx.bot)


async def callback_menu_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(get_help_text(), parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())


async def callback_menu_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Trigger video flow from menu (same as /video)."""
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    user_caps = [c for c in captures.values() if c["user_id"] == uid]
    if not user_caps:
        await query.message.reply_text("No captures. Add one first.", reply_markup=_main_menu_keyboard())
        return
    if len(user_caps) == 1:
        await send_partial_video(update, ctx, user_caps[0], chat_id=query.message.chat_id)
        return
    kb_rows = [[InlineKeyboardButton(f"{STATUS_ICONS.get(c['status'], '❓')} {c['label']} ({c.get('frame_count', 0)} frames)", callback_data=f"getvideo_{c['id']}")] for c in user_caps]
    await query.message.reply_text("Which capture?", reply_markup=InlineKeyboardMarkup(kb_rows))


# ─── /video ─────────────────────────────────────────────────

async def cmd_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    user_caps = [c for c in captures.values() if c["user_id"] == uid]

    if not user_caps:
        await update.message.reply_text("No captures found. Use /add first.")
        return

    if len(user_caps) == 1:
        await send_partial_video(update, ctx, user_caps[0])
        return

    # Multiple captures — let user pick
    kb_rows = []
    for c in user_caps:
        icon   = STATUS_ICONS.get(c["status"], "❓")
        frames = c.get("frame_count", 0)
        label  = f"{icon} {c['label']} ({frames} frames)"
        kb_rows.append([InlineKeyboardButton(label, callback_data=f"getvideo_{c['id']}")])

    await update.message.reply_text(
        "🎥 Which capture do you want a video for?",
        reply_markup=InlineKeyboardMarkup(kb_rows)
    )


async def video_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query  = update.callback_query
    await query.answer()
    cap_id = query.data.replace("getvideo_", "")
    cap    = captures.get(cap_id)
    if not cap:
        await query.edit_message_text("❌ Capture not found.")
        return
    await query.edit_message_text(f"⏳ Building partial video for <b>{cap['label']}</b>...",
                                  parse_mode=ParseMode.HTML)
    await send_partial_video(update, ctx, cap, chat_id=query.message.chat_id)


async def send_partial_video(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE,
    cap: dict, chat_id: int = None
):
    target_chat = chat_id or update.effective_chat.id
    frames = cap.get("frame_count", 0)

    if cap["status"] == "done" and cap.get("output_path") and os.path.exists(cap["output_path"]):
        # Final video already assembled
        await ctx.bot.send_message(
            chat_id=target_chat,
            text=f"✅ Sending final timelapse for <b>{cap['label']}</b> ({frames} frames)...",
            parse_mode=ParseMode.HTML
        )
        with open(cap["output_path"], "rb") as vf:
            await ctx.bot.send_video(
                chat_id=target_chat, video=vf,
                caption=f"🎥 <b>{cap['label']}</b> — Final ({frames} frames)",
                parse_mode=ParseMode.HTML
            )
        return

    if frames == 0:
        await ctx.bot.send_message(
            chat_id=target_chat,
            text=f"⚠️ <b>{cap['label']}</b>: No frames captured yet.",
            parse_mode=ParseMode.HTML
        )
        return

    # Build a partial video on the fly
    style   = get_style(cap["style"])
    out_tmp = os.path.join(OUTPUT_DIR, f"{safe_name(cap['label'])}_partial_{frames}.mp4")

    await ctx.bot.send_message(
        chat_id=target_chat,
        text=f"⚙️ Building partial video for <b>{cap['label']}</b> ({frames} frames)...",
        parse_mode=ParseMode.HTML
    )

    success = assemble_timelapse(cap["cache_dir"], out_tmp, style["fps"])

    if success:
        size_mb = os.path.getsize(out_tmp) / (1024 * 1024)
        with open(out_tmp, "rb") as vf:
            await ctx.bot.send_video(
                chat_id=target_chat, video=vf,
                caption=(
                    f"🎥 <b>{cap['label']}</b> — Partial preview\n"
                    f"🖼 {frames} frames so far · {size_mb:.1f} MB\n"
                    f"🟢 Still capturing..."
                ),
                parse_mode=ParseMode.HTML
            )
        os.remove(out_tmp)
    else:
        await ctx.bot.send_message(
            chat_id=target_chat,
            text=f"❌ Failed to build partial video for <b>{cap['label']}</b>.",
            parse_mode=ParseMode.HTML
        )


# ─── /cancel ────────────────────────────────────────────────

async def cmd_cancel_capture(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    active = [c for c in captures.values()
              if c["user_id"] == uid and c["status"] in ("scheduled", "capturing")]

    if not active:
        await update.message.reply_text("No active captures to cancel.")
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"❌ {c['label']}", callback_data=f"cancelcap_{c['id']}")]
        for c in active
    ])
    await update.message.reply_text("Which capture to cancel?", reply_markup=kb)


async def cancel_capture_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query  = update.callback_query
    await query.answer()
    cap_id = query.data.replace("cancelcap_", "")
    cap    = captures.get(cap_id)
    if cap:
        cap["status"] = "cancelled"
        save_state(cap)
        await query.edit_message_text(f"❌ <b>{cap['label']}</b> cancelled.",
                                      parse_mode=ParseMode.HTML)
    else:
        await query.edit_message_text("Capture not found.")


# ─── One-time token API for extension (no paste) ─────────────

def _create_cookie_api_handler():
    tokens_ref = one_time_tokens
    store = COOKIES_STORE
    base_url = YT_LOGIN_BASE_URL

    class CookieAPIHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            logger.debug("CookieAPI %s", args[0] if args else format)

        def _cors_headers(self):
            return [
                ("Access-Control-Allow-Origin", base_url),
                ("Access-Control-Allow-Methods", "POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Content-Type"),
            ]

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                for k, v in self._cors_headers():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b'{"ok":true,"service":"cookie-api"}')
                return
            self.send_response(404)
            self.end_headers()

        def do_OPTIONS(self):
            self.send_response(204)
            for k, v in self._cors_headers():
                self.send_header(k, v)
            self.end_headers()

        def do_POST(self):
            path = self.path.split("?")[0]
            if path != "/api/yt-cookies":
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                for k, v in self._cors_headers():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b'{"error":"not found"}')
                return
            for k, v in self._cors_headers():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                data = json.loads(body) if body else {}
            except Exception as e:
                logger.debug("Cookie API body parse: %s", e)
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"invalid body"}')
                return
            token = (data.get("token") or "").strip()
            cookies = data.get("cookies")
            if isinstance(cookies, str):
                pass
            elif cookies is not None:
                cookies = None
            if not token or cookies is None or not cookies.strip():
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"token and cookies required"}')
                return
            now = time.time()
            entry = tokens_ref.get(token)
            if not entry:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"invalid or expired token"}')
                return
            user_id, created = entry
            if (now - created) > ONE_TIME_TOKEN_MINUTES * 60:
                tokens_ref.pop(token, None)
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"token expired"}')
                return
            if not _text_looks_like_cookies(cookies):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"invalid cookies format"}')
                return
            path = os.path.join(store, f"{user_id}.txt")
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(_sanitize_netscape_cookies(cookies))
                tokens_ref.pop(token, None)
                logger.info("User %s saved YouTube cookies via extension (token API)", user_id)
                try:
                    cookie_notify_queue.put_nowait(user_id)
                except Exception:
                    pass
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                for k, v in self._cors_headers():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                logger.warning("Cookie API save failed: %s", e)
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b'{"error":"save failed"}')

    return CookieAPIHandler


def _start_cookie_api_server():
    def run():
        try:
            handler = _create_cookie_api_handler()
            server = HTTPServer(("127.0.0.1", COOKIE_API_PORT), handler)
            logger.info("Cookie API listening on 127.0.0.1:%s (proxy /api/ to this port)", COOKIE_API_PORT)
            server.serve_forever()
        except OSError as e:
            logger.error("Cookie API failed to start on port %s: %s", COOKIE_API_PORT, e)
        except Exception as e:
            logger.exception("Cookie API error: %s", e)
    thread = threading.Thread(target=run, daemon=True, name="cookie-api")
    thread.start()


def create_one_time_token(user_id: int) -> str:
    """Generate a one-time token for the extension flow. Token valid for ONE_TIME_TOKEN_MINUTES."""
    token = secrets.token_urlsafe(24)
    one_time_tokens[token] = (user_id, time.time())
    return token


# ─── YouTube login (per-user cookies) ───────────────────────

def _youtube_login_message() -> str:
    return (
        "🔐 <b>YouTube login</b>\n\n"
        "<b>Why cookies?</b> YouTube often blocks automated access. Your cookies let the bot open the stream as \"you\" so captures work.\n\n"
        "<b>Is it safe?</b> Yes. Your cookies are stored only on this server under your account and are used only to fetch the stream. "
        "This bot is open source; your chat with the bot is private (Telegram is encrypted). Nobody else can use your cookies.\n\n"
        "<b>Two ways to add your cookies:</b>\n\n"
        "1. <b>Copy and paste by yourself</b> — more work: export cookies from your browser (e.g. \"Get cookies.txt\" extension), then paste the contents here or send the .txt file.\n\n"
        "2. <b>Use my extension</b> — I recommend this. "
        "Tap <b>Get one-time link</b> below, open it on your PC, install the extension once, then click Send. No copy-paste needed.\n\n"
        "Send your cookies now (paste or .txt file), or tap the button for the extension. /cancel to abort."
    )


async def _send_youtube_login_prompts(chat_id: int, bot, reply_markup_remove=False):
    """Send the login explanation and buttons. Used by cmd_youtube_login and callback_do_yt_login."""
    rows = [[InlineKeyboardButton("🔌 Get one-time link (no paste)", callback_data="yt_ext_link")]]
    if YT_WEBAPP_URL:
        rows.append([InlineKeyboardButton("🔐 Open YouTube login helper", url=YT_WEBAPP_URL)])
    inline_kb = InlineKeyboardMarkup(rows)
    await bot.send_message(chat_id, _youtube_login_message(), parse_mode=ParseMode.HTML, reply_markup=inline_kb)


async def cmd_youtube_login(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _send_youtube_login_prompts(update.effective_chat.id, ctx.bot)
    return WAITING_COOKIES


async def callback_do_yt_login(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Entry from menu: show YouTube login steps and go to WAITING_COOKIES."""
    query = update.callback_query
    await query.answer()
    await _send_youtube_login_prompts(query.message.chat_id, ctx.bot)
    return WAITING_COOKIES


async def callback_yt_ext_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Send one-time link for extension flow (no paste)."""
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    token = create_one_time_token(uid)
    link = f"{YT_LOGIN_BASE_URL}/send.html?token={urllib.parse.quote(token)}"
    text = (
        f"🔌 <b>One-time link (valid 1 week)</b>\n\n"
        f"1. On your PC, open this link:\n<code>{link}</code>\n\n"
        f"2. Install the extension once: <a href=\"{YT_LOGIN_BASE_URL}/extension/install.html\">Install instructions</a> "
        f"(download zip and load unpacked in Chrome).\n\n"
        f"3. Make sure you're logged in at <b>youtube.com</b> in the same browser.\n\n"
        f"4. On the page you opened, click <b>Send my YouTube cookies</b>.\n\n"
        f"Done — no copy-paste. Return to this chat; I'll confirm when cookies are saved."
    )
    await query.edit_message_text(text, parse_mode=ParseMode.HTML)


async def got_cookies_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    doc = update.message.document
    if not (doc.file_name or "").lower().endswith(".txt"):
        await update.message.reply_text("⚠️ Send a .txt file or paste the cookie contents here.", parse_mode=ParseMode.HTML)
        return WAITING_COOKIES
    path = os.path.join(COOKIES_STORE, f"{uid}.txt")
    try:
        file = await doc.get_file()
        await file.download_to_drive(path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(_sanitize_netscape_cookies(raw))
        logger.info("User %s saved YouTube cookies from file %s", uid, doc.file_name)
        await update.message.reply_text("✅ Cookies saved. You can add captures now.", parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())
    except Exception as e:
        logger.warning("Failed to save user cookies: %s", e)
        await update.message.reply_text("⚠️ Failed to save file. Try pasting the contents instead.")
    return ConversationHandler.END


async def got_cookies_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    if not _text_looks_like_cookies(text):
        await update.message.reply_text(
            "⚠️ That doesn’t look like a cookies file. Paste the <b>full</b> contents of your cookies.txt (it should contain youtube.com and many lines). Or send the .txt file.",
            parse_mode=ParseMode.HTML
        )
        return WAITING_COOKIES
    path = os.path.join(COOKIES_STORE, f"{uid}.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(_sanitize_netscape_cookies(text))
        logger.info("User %s saved YouTube cookies from pasted text", uid)
        await update.message.reply_text("✅ Cookies saved. You can add captures now.", parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())
    except Exception as e:
        logger.warning("Failed to save user cookies: %s", e)
        await update.message.reply_text("⚠️ Failed to save. Try again or send as a file.")
    return ConversationHandler.END


async def got_cookies_webapp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Save cookies sent from the YouTube login Mini App and close the keyboard."""
    uid = update.effective_user.id
    try:
        data = update.effective_message.web_app_data.data
    except Exception:
        data = None
    if not data or not data.strip():
        await update.message.reply_text("⚠️ No cookies received. Try again from the login helper or paste here.", reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END
    if not _text_looks_like_cookies(data):
        await update.message.reply_text(
            "⚠️ That doesn’t look like a cookies file. In the login helper, paste the full contents of your cookies.txt, then tap Send to Bot.",
            reply_markup=ReplyKeyboardRemove()
        )
        return ConversationHandler.END
    path = os.path.join(COOKIES_STORE, f"{uid}.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(_sanitize_netscape_cookies(data))
        logger.info("User %s saved YouTube cookies from Web App", uid)
        await update.message.reply_text(
            "✅ Cookies saved. You can add captures now.",
            parse_mode=ParseMode.HTML,
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(_start_message_text(), parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())
    except Exception as e:
        logger.warning("Failed to save user cookies from Web App: %s", e)
        await update.message.reply_text("⚠️ Failed to save. Try pasting cookies here in the chat.", reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


async def conv_cancel_cookies(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.", reply_markup=ReplyKeyboardRemove())
    await update.message.reply_text(_start_message_text(), parse_mode=ParseMode.HTML, reply_markup=_main_menu_keyboard())
    return ConversationHandler.END


async def cmd_youtube_logout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    path = get_user_cookies_path(uid)
    if path:
        try:
            os.remove(path)
            logger.info("User %s removed YouTube cookies", uid)
            await update.message.reply_text("✅ Your YouTube cookies have been removed. Your captures will use the server default (if any) or no cookies.")
        except OSError as e:
            logger.warning("Could not remove user cookies: %s", e)
            await update.message.reply_text("⚠️ Could not remove the file. Try again or contact the admin.")
    else:
        await update.message.reply_text("You don't have any YouTube cookies saved. Use /youtube_login to add some.")


async def cmd_youtube_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if get_user_cookies_path(uid):
        await update.message.reply_text(
            "🔐 <b>YouTube:</b> Using your account (cookies saved).\n"
            "Your captures will use these cookies. /youtube_logout to remove.",
            parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(
            "🔐 <b>YouTube:</b> No personal cookies saved.\n"
            "Your captures use the server default (if any). /youtube_login to add yours (paste or send file).",
            parse_mode=ParseMode.HTML
        )


async def _process_cookie_notifies(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drain cookie_notify_queue and send 'Cookies saved' + start message to each user (extension flow)."""
    while True:
        try:
            user_id = cookie_notify_queue.get_nowait()
        except queue.Empty:
            break
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="✅ <b>Cookies saved.</b> Your captures will use your YouTube account.",
                parse_mode=ParseMode.HTML,
            )
            await context.bot.send_message(
                chat_id=user_id,
                text=_start_message_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=_main_menu_keyboard(),
            )
        except Exception as e:
            logger.warning("Could not send cookie notification to %s: %s", user_id, e)


# ════════════════════════════════════════════════════════════
#  App entry point
# ════════════════════════════════════════════════════════════

def main():
    if not BOT_TOKEN:
        print("Error: Set BOT_TOKEN environment variable (e.g. export BOT_TOKEN=your_bot_token)")
        logger.error("BOT_TOKEN not set")
        return
    logger.info("Starting Timelapse Bot... (log file: %s)", LOG_FILE)
    print("🤖 Starting Timelapse Bot...")

    app = Application.builder().token(BOT_TOKEN).build()

    # Conversation handler for /add flow
    add_conv = ConversationHandler(
        entry_points=[
            CommandHandler("add", cmd_add),
            CallbackQueryHandler(callback_menu_add, pattern="^menu_add$"),
        ],
        states={
            WAITING_URL:      [MessageHandler(filters.TEXT & ~filters.COMMAND, got_url)],
            WAITING_LABEL:    [MessageHandler(filters.TEXT & ~filters.COMMAND, got_label)],
            WAITING_TIMEZONE: [CallbackQueryHandler(got_timezone, pattern="^tz_")],
            WAITING_START:    [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_start),
                CallbackQueryHandler(got_start_callback, pattern="^start_"),
            ],
            WAITING_END:      [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_end),
                CallbackQueryHandler(got_end_callback, pattern="^end_"),
            ],
            WAITING_STYLE:    [CallbackQueryHandler(got_style, pattern="^style_")],
        },
        fallbacks=[
            CommandHandler("cancel", conv_cancel),
            CallbackQueryHandler(callback_add_cancel, pattern="^add_cancel$"),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help",  cmd_help))
    app.add_handler(add_conv)
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("video",  cmd_video))
    app.add_handler(CommandHandler("cancel", cmd_cancel_capture))
    app.add_handler(CallbackQueryHandler(callback_menu_status, pattern="^menu_status$"))
    app.add_handler(CallbackQueryHandler(callback_menu_video, pattern="^menu_video$"))
    app.add_handler(CallbackQueryHandler(callback_menu_help, pattern="^menu_help$"))
    youtube_login_conv = ConversationHandler(
        entry_points=[
            CommandHandler("youtube_login", cmd_youtube_login),
            CallbackQueryHandler(callback_do_yt_login, pattern="^do_yt_login$"),
        ],
        states={
            WAITING_COOKIES: [
                MessageHandler(filters.Document.ALL, got_cookies_document),
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_cookies_text),
                MessageHandler(filters.StatusUpdate.WEB_APP_DATA, got_cookies_webapp),
            ],
        },
        fallbacks=[CommandHandler("cancel", conv_cancel_cookies)],
        allow_reentry=True,
    )
    app.add_handler(youtube_login_conv)
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, got_cookies_webapp))  # e.g. Web App used without /youtube_login
    app.add_handler(CommandHandler("youtube_logout", cmd_youtube_logout))
    app.add_handler(CommandHandler("youtube_status", cmd_youtube_status))

    app.add_handler(CallbackQueryHandler(video_callback,          pattern="^getvideo_"))
    app.add_handler(CallbackQueryHandler(cancel_capture_callback, pattern="^cancelcap_"))
    app.add_handler(CallbackQueryHandler(callback_yt_ext_link,    pattern="^yt_ext_link$"))

    _start_cookie_api_server()

    if app.job_queue is not None:
        app.job_queue.run_repeating(_process_cookie_notifies, interval=2, first=2)
    else:
        logger.info("JobQueue not available (install python-telegram-bot[job-queue] for extension cookie notifications)")

    load_captures_from_disk(app)

    logger.info("Bot running. Press Ctrl+C to stop.")
    print("✅ Bot running. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()