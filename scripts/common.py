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
import time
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
    # Windows refuses the swap while another process (OneDrive sync, the UI polling status) holds the file
    # open for a moment: retry briefly instead of failing the whole pipeline.
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05 * (attempt + 1))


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


# ---------------------------------------------------------------- India-only story filter
# The channel is "LAST 24 HOURS · INDIA": a story must be about Indian money/markets, never e.g. the Philippine SEC.
INDIA_MARKERS = re.compile(
    r"\bindia\b|\bindian\b|\bindia'?s\b|\bbharat|\bsensex\b|\bnifty\b|\brbi\b|\bsebi\b|\bnse\b|\bbse\b|dalal street|"
    r"\brupee|₹|\brs\.?\s?\d|\bcrore\b|\blakh\b|\bupi\b|\bnpci\b|\bepfo\b|\birdai\b|\bpfrda\b|\bgst\b|\bitr\b|\bcbdt\b|"
    r"\baadhaar|\bpan card|\bnbfcs?\b|\bdicgc\b|\bamfi\b|\blic\b|\bsbi\b|\bhdfc\b|\bicici\b|axis bank|\bkotak\b|"
    r"bank of baroda|\bpnb\b|\badani\b|\breliance\b|\btata\b|\binfosys\b|\bwipro\b|\bpaytm\b|\bphonepe\b|\bzerodha\b|"
    r"\bgroww\b|\bmuthoot\b|manappuram|\bmumbai\b|\bdelhi\b|\bbengaluru\b|\bbangalore\b|\bchennai\b|\bkolkata\b|"
    r"\bhyderabad\b|\bpune\b|\bahmedabad\b|\bgujarat\b|\bmaharashtra\b|\bkerala\b|tamil nadu|\bkarnataka\b|"
    r"uttar pradesh|\brajasthan\b|\bpunjab\b|\bbihar\b|\bsitharaman\b|\bmodi\b|finance ministry|\bdalal\b|\bril\b|"
    r"enforcement directorate|\bppf\b|\bscss\b|post office|advance tax|\bnifty\d*|\bkbc\b",
    re.I,
)
FOREIGN_MARKERS = re.compile(
    r"philippine|\bpakistan|\bbangladesh|sri lanka|\bnepal|\bnigeria|\bkenya|\bghana|south africa|\bmalaysia|"
    r"\bindonesia|\bsingapore\b|\bvietnam|\bthailand|\bchina\b|\bchinese\b|\bjapan|\bkorea|\bbritain|\bbritish\b|"
    r"\bu\.?k\.?\b|\baustralia|\bcanada|\bcanadian\b|\beurozone\b|\beuropean\b|\bgermany|\bfrance\b|\bdubai\b|\buae\b|"
    r"\bsaudi|\bus sec\b|\bnasdaq\b|\bdow jones\b|\bs&p 500\b|\bftse\b|\bnikkei\b|\bhang seng\b|\bkospi\b|"
    r"\bpeso\b|\bringgit\b|\bnaira\b|\byuan\b|\byen\b|\brba\b|\becb\b|\bbank of england\b|\brappler\b|\binquirer\b",
    re.I,
)
# Global context (Fed, Wall Street): fine when the headline has an Indian angle ("...impact on Indian SIPs"),
# disqualifying when it doesn't.
GLOBAL_MARKERS = re.compile(r"federal reserve|\bus fed\b|\bfed\b|\bfomc\b|\bwall street\b|\btrump\b|white house|"
                            r"\bu\.s\.\b|\bamerican\b|\bbitcoin\b|\bcrypto market", re.I)
INDIAN_SOURCES = re.compile(
    r"economic times|\bet now\b|etbfsi|\bet\b|moneycontrol|\bmint\b|livemint|business standard|hindustan times|"
    r"times of india|\bndtv|india today|the hindu|businessline|financial express|cnbc-?tv18|zee business|news18|"
    r"indian express|deccan herald|firstpost|business today|outlook|the print|theprint|scroll|\babp\b|aaj tak|"
    r"free press journal|republic|upstox|groww|cafemutual|value research|bankbazaar|tribune|telegraph india|"
    r"\bdna\b|zee news|navbharat|dainik|amar ujala|jagran|lokmat|\bpti\b|\bians\b|\bani\b|newsdrum|devdiscourse|"
    r"angel one|5paisa|trade brains|inc42|entrackr|the morning context|goodreturns|kotak neo|caclubindia|"
    r"economictimes|indiatimes|etv bharat|\bbharat\b|live ?law|newsx|udayavani|news karnataka|inshorts|mathrubhumi|"
    r"news on air|dailyhunt|news mobile|open magazine|storyboard18|equitymaster|business upturn|moneylife|"
    r"\bindia\b",
    re.I,
)
SOCIAL_SOURCES = re.compile(r"facebook|instagram|youtube|\bx\.com\b|^x$|twitter|linkedin|reddit|threads|tiktok|quora|"
                            r"medium\.com|^medium$|pinterest|telegram", re.I)


def india_score(title: str, source: str = "") -> tuple[int, int, int]:
    """(India markers, foreign-country markers, global-context markers) found in a headline."""
    t = title or ""
    return (len(INDIA_MARKERS.findall(t)), len(FOREIGN_MARKERS.findall(f"{t} {source or ''}")),
            len(GLOBAL_MARKERS.findall(t)))


def is_india_story(title: str, source: str = "") -> bool:
    """Strict India filter.
    * social-media posts never qualify (no verifiable outlet)
    * with an Indian marker (Sensex, RBI, ₹, crore, India...): Indian markers must outnumber foreign-country ones
    * without one: only from a known Indian outlet, and with no foreign or global-only (Fed / Wall Street) marker"""
    if not title or SOCIAL_SOURCES.search(source or ""):
        return False
    ind, foreign, glob = india_score(title, source)
    if ind:                                  # ties go to Indian outlets ("Sensex, Nifty outlook: DJIA, Nasdaq...")
        return ind > foreign or (ind == foreign and bool(INDIAN_SOURCES.search(source or "")))
    return foreign == 0 and glob == 0 and bool(INDIAN_SOURCES.search(source or ""))


def is_money_token(word: str) -> bool:
    w = word.lower().strip(".,!?:;\"'()")
    return bool(re.search(r"[0-9₹%$]", w)) or w in GOLD_HINTS


def is_pink_token(word: str, extra: set[str] | None = None) -> bool:
    w = word.lower().strip(".,!?:;\"'()")
    return w in PINK_WORDS or (extra is not None and w in extra)


# ---------------------------------------------------------------- TTS pronunciation
# Captions always show the script as written; only the text sent to TTS is rewritten.
ACRONYMS = {
    "ED": "E.D.", "RBI": "R.B.I.", "CBI": "C.B.I.", "UPI": "U.P.I.", "EMI": "E.M.I.", "EMIs": "E.M.I.s",
    "GST": "G.S.T.", "FD": "F.D.", "FDs": "F.D.s", "IPO": "I.P.O.", "NBFC": "N.B.F.C.", "KYC": "K.Y.C.",
    "NPA": "N.P.A.", "MDR": "M.D.R.", "NPCI": "N.P.C.I.", "ETF": "E.T.F.", "SIP": "S.I.P.", "SIPs": "S.I.P.s",
    "DICGC": "D.I.C.G.C.", "OTP": "O.T.P.", "ITR": "I.T.R.", "TDS": "T.D.S.", "FII": "F.I.I.", "FIIs": "F.I.I.s",
}
CASE_INSENSITIVE = {"sebi": "Sebi"}
# Hindi "par" (पर): the spelling "par"/"pur" drifts to "paar"/"por"; "parr" keeps the short vowel.
# Hindi "hi" (ही): read as English "high" unless spelled "hee". Whole words only.
# "bade" (बड़े) -> not English "bayd"; "faislon" (फ़ैसलों) -> not "face lawn"; "band" (बंद) -> not music "band".
PHONETIC = {"par": "parr", "uspar": "usparr", "ispar": "isparr", "jispar": "jisparr", "hi": "hee",
            "bade": "badey", "faislon": "fais-lon", "band": "bund"}
SPOKEN_OVERRIDES = {"1930": "one nine three zero"}   # cyber-fraud helpline is read digit by digit
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
         "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_TOKEN_SPLIT = re.compile(r"^([\"'(\[]*)(.*?)([\"')\].,!?:;]*)$", re.S)


def _two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")


def year_words(y: int) -> str:
    """2026 -> 'twenty twenty-six', 2005 -> 'two thousand five', 1999 -> 'nineteen ninety-nine'."""
    hi, lo = divmod(y, 100)
    if 2000 <= y <= 2009:
        return "two thousand" + (f" {_ONES[lo]}" if lo else "")
    if lo == 0:
        return f"{_two_digits(hi)} hundred"
    return f"{_two_digits(hi)} " + (f"oh {_ONES[lo]}" if lo < 10 else _two_digits(lo))


def pronounce_token(word: str) -> str:
    """Pronunciation fix for one script token (punctuation is preserved)."""
    m = _TOKEN_SPLIT.match(word)
    pre, core, post = (m.group(1), m.group(2), m.group(3)) if m else ("", word, "")
    poss = ""
    if core.endswith(("'s", "’s")):
        core, poss = core[:-2], core[-2:]
    if core in ACRONYMS:
        new = ACRONYMS[core]
        if new.endswith(".") and post.startswith("."):
            post = post[1:]
        core = new
    elif core.lower() in CASE_INSENSITIVE:
        core = CASE_INSENSITIVE[core.lower()]
    elif core.lower() in PHONETIC:
        rep = PHONETIC[core.lower()]
        core = rep.capitalize() if core[:1].isupper() else rep
    elif core in SPOKEN_OVERRIDES:
        core = SPOKEN_OVERRIDES[core]
    elif re.fullmatch(r"(?:19[5-9]\d|20\d\d)", core):
        core = year_words(int(core))
    return pre + core + poss + post


def tts_normalize(text: str) -> str:
    """Script text -> text for TTS (acronyms spelled, 'par' fixed, years in words)."""
    return " ".join(pronounce_token(w) for w in text.split())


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
