import os
from pathlib import Path
from dotenv import load_dotenv

# Base directory
BASE_DIR = Path(__file__).resolve().parent

# Load environment variables
load_dotenv(BASE_DIR / ".env")

# Telegram Bot Token (from @BotFather)
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Bot username (optional, without @)
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip()

# Audio download directory
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

def _parse_int_env(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


# Maximum search results to fetch
MAX_SEARCH_RESULTS = _parse_int_env("MAX_SEARCH_RESULTS", 10, 1, 50)

# Page size for interactive search buttons
PAGE_SIZE = _parse_int_env("PAGE_SIZE", 5, 1, 10)

# Audio quality: 320, 256, 192 (default 320 kbps for highest MP3 quality)
_raw_quality = os.getenv("AUDIO_QUALITY", "320").strip()
AUDIO_QUALITY = _raw_quality if _raw_quality in {"128", "192", "256", "320"} else "320"

# Telegram bot file upload limit (in bytes, standard bot API limit is 50MB)
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024

# Timeout for network operations in seconds
REQUEST_TIMEOUT = _parse_int_env("REQUEST_TIMEOUT", 25, 5, 120)
