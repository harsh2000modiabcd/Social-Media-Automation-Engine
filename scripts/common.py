"""Shared helpers for the Finance Documentary Studio pipeline.

Paths, IST dates, .env loading, per-day status files, ffmpeg discovery and
small text utilities used by every stage.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytz
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
OUTPUT = ROOT / "output"
ASSETS = ROOT / "assets"
SFX_DIR = ASSETS / "sfx"
CACHE = ROOT / "cache"
DATA = ROOT / "data"
ENV_FILE = ROOT / ".env"
TOPIC_HISTORY = ROOT / "topic_history.json"
IST = pytz.timezone("Asia/Kolkata")

for _d in (OUTPUT, ASSETS, SFX_DIR, CACHE, DATA):
    _d.mkdir(parents=True, exist_ok=True)

# Windows consoles default to cp1252; force UTF-8 so ₹ and Hinglish never crash a print.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------- style bible
BG = (11, 13, 16)            # #0B0D10
FG = (245, 245, 247)         # #F5F5F7
GOLD = (245, 176, 65)        # #F5B041
PINK = (255, 59, 107)        # #FF3B6B
MUTED = (138, 145, 158)
PANEL = (20, 24, 30)
GRID = (24, 28, 35)
W, H = 1080, 1920
FPS = 30
CAPTION_BOTTOM = H - 440     # captions never go below this line (Reels/Shorts UI safe zone)
MAX_SCRIPT_CHARS = 850

PINK_WORDS = {
    "scam", "scams", "fraud", "frauds", "loot", "looted", "ghotala", "ghotale", "loss", "losses",
    "crash", "crashed", "girawat", "nuksaan", "nuksan", "dhokha", "dhokhe", "penalty", "ban", "banned",
    "default", "defaulted", "gayab", "dooba", "doobe", "fake", "jhooth", "chori", "trap", "risk",
    "debt", "karz", "karza", "collapse", "bankrupt", "diwaliya", "khatra", "khatre", "warning", "alert",
    "fine", "raid", "arrest", "jail", "loophole", "hidden", "chupa", "chhupa", "secret", "galti", "lose",
    "lost", "minus", "plunge", "plunged", "tank", "tanked", "bleed", "wiped", "barbaad", "probe",
}
GOLD_HINTS = {"crore", "lakh", "lakhs", "crores", "rupees", "rupaye", "rupay", "paisa", "paise", "percent",
              "billion", "million", "trillion", "emi", "interest", "byaj", "return", "returns", "profit",
              "munafa", "salary", "tax", "gold", "sona", "sensex", "nifty"}


def today_ist() -> str:
    return _dt.datetime.now(IST).strftime("%Y-%m-%d")


def now_ist() -> _dt.datetime:
    return _dt.datetime.now(IST)


def load_env() -> None:
    load_dotenv(ENV_FILE, override=True)


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def day_dir(date_str: str) -> Path:
    if not DATE_RE.match(date_str):
        raise ValueError(f"Bad date: {date_str}")
    d = OUTPUT / date_str
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def set_status(date_str: str, **fields) -> dict:
    p = day_dir(date_str) / "status.json"
    st = read_json(p, {}) or {}
    st.update(fields)
    st["updated"] = now_ist().isoformat(timespec="seconds")
    write_json(p, st)
    return st


def log(msg: str) -> None:
    stamp = now_ist().strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


# ---------------------------------------------------------------- ffmpeg
def _find_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    if name == "ffmpeg":
        try:
            import imageio_ffmpeg  # shipped with moviepy

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    raise FileNotFoundError(f"{name} not found on PATH. Install FFmpeg (winget install Gyan.FFmpeg).")


def ffmpeg_bin() -> str:
    return _find_bin("ffmpeg")


def ffprobe_bin() -> str | None:
    try:
        return _find_bin("ffprobe")
    except FileNotFoundError:
        return None


def run_cmd(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=flags)


def probe(path: Path) -> dict:
    """Return ffprobe JSON (format + streams) or {} if unavailable."""
    fp = ffprobe_bin()
    if not fp:
        return {}
    r = run_cmd([fp, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], timeout=60)
    try:
        return json.loads(r.stdout)
    except Exception:
        return {}


def media_duration(path: Path) -> float:
    info = probe(path)
    try:
        return float(info["format"]["duration"])
    except Exception:
        pass
    # Fallback: parse ffmpeg banner
    r = run_cmd([ffmpeg_bin(), "-i", str(path)], timeout=60)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", r.stderr)
    if m:
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)
    return 0.0


# ---------------------------------------------------------------- text utils
def word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def clean_headline(title: str) -> tuple[str, str]:
    """Google News titles look like 'Headline text - Source'. Split them."""
    title = re.sub(r"\s+", " ", title or "").strip()
    if " - " in title:
        head, _, src = title.rpartition(" - ")
        if 2 <= len(src) <= 60 and len(head) > 15:
            return head.strip(), src.strip()
    return title, ""


def tokens(text: str) -> set[str]:
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "is", "are", "with", "as", "at", "by",
            "from", "its", "it", "be", "after", "over", "how", "why", "what", "will", "new", "india", "indian"}
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 2 and t not in stop}


def similarity(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def is_money_token(word: str) -> bool:
    w = word.lower().strip(".,!?:;\"'()")
    return bool(re.search(r"[0-9₹%$]", w)) or w in GOLD_HINTS


def is_pink_token(word: str, extra: set[str] | None = None) -> bool:
    w = word.lower().strip(".,!?:;\"'()")
    return w in PINK_WORDS or (extra is not None and w in extra)


def enforce_char_cap(text: str, cap: int = MAX_SCRIPT_CHARS) -> str:
    """Hard cap on characters, cutting at the last sentence end that fits."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= cap:
        return text
    cut = text[:cap]
    last = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("."), cut.rfind("?"), cut.rfind("!"))
    if last > cap * 0.6:
        return cut[: last + 1].strip()
    return cut[: cut.rfind(" ")].strip() + "."
