import os
import logging
import urllib.request
from pathlib import Path
from typing import List
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("QuizBotConfig")


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(val: str | None, default: int = 0) -> int:
    if not val:
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def _parse_int_list(val: str | None) -> List[int]:
    if not val:
        return []
    result: List[int] = []
    for item in val.split(","):
        item = item.strip()
        if item:
            try:
                result.append(int(item))
            except ValueError:
                logger.warning(f"Invalid integer in ALLOWED_USERS ignored: {item}")
    return result


BASE_DIR: Path = Path(__file__).resolve().parent
DATA_DIR: Path = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

FONT_DIR: Path = Path(os.getenv("FONT_DIR", str(BASE_DIR / "assets" / "fonts")))
FONT_DIR.mkdir(parents=True, exist_ok=True)

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
MONGO_URL: str = os.getenv("MONGO_URL", "").strip()
DB_NAME: str = os.getenv("DB_NAME", "telegram_cbt_quiz_db").strip()

ADMIN_ID: int = _parse_int(os.getenv("ADMIN_ID"), 0)
ALLOWED_USERS: List[int] = _parse_int_list(os.getenv("ALLOWED_USERS"))
if ADMIN_ID and ADMIN_ID not in ALLOWED_USERS:
    ALLOWED_USERS.append(ADMIN_ID)

ALLOWED_USERS_ONLY: bool = _parse_bool(os.getenv("ALLOWED_USERS_ONLY"), False)
RENDER_URL: str = os.getenv("RENDER_URL", "").strip().rstrip("/")
PORT: int = _parse_int(os.getenv("PORT"), 8000)

SQLITE_DB_PATH: Path = DATA_DIR / "fallback_quiz.db"

FONT_REGULAR_PATH: Path = FONT_DIR / "NotoSansDevanagari-Regular.ttf"
FONT_BOLD_PATH: Path = FONT_DIR / "NotoSansDevanagari-Bold.ttf"

_FONT_SOURCES = {
    FONT_REGULAR_PATH: [
        "https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Regular.ttf",
        "https://github.com/google/fonts/raw/main/ofl/notosansdevanagari/NotoSansDevanagari%5Bwdth%2Cwght%5D.ttf",
    ],
    FONT_BOLD_PATH: [
        "https://raw.githubusercontent.com/googlefonts/noto-fonts/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Bold.ttf",
        "https://github.com/google/fonts/raw/main/ofl/notosansdevanagari/NotoSansDevanagari%5Bwdth%2Cwght%5D.ttf",
    ],
}


def ensure_fonts() -> None:
    for target_path, urls in _FONT_SOURCES.items():
        if target_path.exists() and target_path.stat().st_size > 10_000:
            continue
        downloaded = False
        for url in urls:
            try:
                logger.info(f"Downloading font {target_path.name} from {url}...")
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (QuizBot/1.0)"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = resp.read()
                    if len(data) > 10_000:
                        target_path.write_bytes(data)
                        logger.info(f"Successfully saved {target_path}")
                        downloaded = True
                        break
            except Exception as exc:
                logger.warning(f"Failed downloading {target_path.name} from {url}: {exc}")
        if not downloaded:
            logger.error(f"Could not download {target_path.name}; PDF/Image Hindi rendering may degrade.")


ensure_fonts()
