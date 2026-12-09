"""Stage 3 — quota-safe voiceover + synthesized documentary SFX.

* Hard-caps the script at 850 characters BEFORE any ElevenLabs call.
* ElevenLabs ``eleven_flash_v2_5`` (with character timestamps) when
  ELEVENLABS_API_KEY is set; on missing key / 401 / 429 / quota errors it falls
  back to free ``edge-tts`` (``en-IN-PrabhatNeural``) with word boundaries.
* Voiceover is cached per date AND per script hash, so re-rendering visuals
  never spends ElevenLabs credits again.
* Synthesizes ``whoosh.wav``, ``bass_drop.wav`` and a -24 dBFS ambient
  ``tension_bed.wav`` with numpy/scipy (generated once, in ``assets/sfx``).

Outputs: ``output/<date>/voiceover.mp3``, ``voiceover_meta.json``, ``word_timings.json``
Run standalone:  python scripts/2_generate_assets.py [--date YYYY-MM-DD] [--force-voice]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import math
import re
import shutil
import sys
from pathlib import Path

import numpy as np
import requests
from scipy import signal
from scipy.io import wavfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (CACHE, MAX_SCRIPT_CHARS, SFX_DIR, day_dir, enforce_char_cap, env, ffmpeg_bin,  # noqa: E402
                    load_env, log, media_duration, read_json, run_cmd, today_ist, write_json)

SR = 44100
EDGE_VOICE = "en-IN-PrabhatNeural"
ELEVEN_MODEL = "eleven_flash_v2_5"
DEFAULT_ELEVEN_VOICE = "pNInz6obpgDQGcFmaJgB"
MAX_AUDIO_S = 57.5


# ====================================================================== SFX synthesis
def _write_wav(path: Path, data: np.ndarray) -> None:
    data = np.clip(data, -1.0, 1.0)
    wavfile.write(str(path), SR, (data * 32767).astype(np.int16))


def _db_to_amp(db: float) -> float:
    return 10 ** (db / 20)


def synth_whoosh(dur: float = 0.7) -> np.ndarray:
    n = int(SR * dur)
    t = np.linspace(0, 1, n)
    rng = np.random.default_rng(7)
    noise = rng.standard_normal(n)
    out = np.zeros(n)
    centers = np.geomspace(250, 7000, 14)
    for i, fc in enumerate(centers):
        sos = signal.butter(2, [fc / 1.35, min(fc * 1.35, SR / 2 - 100)], btype="band", fs=SR, output="sos")
        band = signal.sosfilt(sos, noise)
        peak = 0.25 + 0.5 * i / len(centers)              # higher bands peak later -> rising sweep
        env_ = np.exp(-((t - peak) ** 2) / (2 * 0.12 ** 2))
        out += band * env_
    out *= np.minimum(1, t / 0.08) * np.minimum(1, (1 - t) / 0.25)
    out /= np.max(np.abs(out)) + 1e-9
    pan = np.clip(t * 1.2 - 0.1, 0, 1)                      # sweeps left -> right
    stereo = np.stack([out * np.cos(pan * np.pi / 2), out * np.sin(pan * np.pi / 2)], axis=1)
    return stereo * _db_to_amp(-6)


def synth_bass_drop(dur: float = 2.0) -> np.ndarray:
    n = int(SR * dur)
    t = np.arange(n) / SR
    f = 32 + (115 - 32) * np.exp(-t * 3.2)                 # exponential pitch dive
    phase = 2 * np.pi * np.cumsum(f) / SR
    body = np.sin(phase) + 0.35 * np.sin(2 * phase) + 0.15 * np.sin(0.5 * phase)
    env_ = np.minimum(1, t / 0.006) * np.exp(-t * 1.6)
    rng = np.random.default_rng(3)
    click = signal.sosfilt(signal.butter(2, 1800, "low", fs=SR, output="sos"), rng.standard_normal(n))
    click *= np.exp(-t * 60) * 0.6
    out = np.tanh(1.6 * (body * env_ + click))
    out /= np.max(np.abs(out)) + 1e-9
    out *= _db_to_amp(-3)
    return np.stack([out, out], axis=1)


def synth_tension_bed(dur: float = 64.0, rms_db: float = -24.0) -> np.ndarray:
    n = int(SR * dur)
    t = np.arange(n) / SR
    lfo = 0.6 + 0.4 * np.sin(2 * np.pi * 0.07 * t)
    drone = (np.sin(2 * np.pi * 55 * t) + 0.6 * np.sin(2 * np.pi * 82.41 * t + 0.4)
             + 0.35 * np.sin(2 * np.pi * 110.3 * t) + 0.18 * np.sin(2 * np.pi * 164.8 * t)) * lfo
    rng = np.random.default_rng(11)
    noise = signal.sosfilt(signal.butter(3, 380, "low", fs=SR, output="sos"), rng.standard_normal(n))
    noise *= 0.5 + 0.5 * np.sin(2 * np.pi * 0.11 * t + 1.0)
    pulse = np.sin(2 * np.pi * 48 * t) * (np.maximum(0, np.sin(2 * np.pi * 1.0 * t)) ** 12)  # heartbeat-like tick
    shimmer = 0.04 * np.sin(2 * np.pi * 880 * t) * (0.5 + 0.5 * np.sin(2 * np.pi * 0.23 * t))
    mono = drone + 1.6 * noise / (np.std(noise) + 1e-9) * 0.3 + 0.5 * pulse + shimmer
    fade = np.minimum(1, t / 2.0) * np.minimum(1, (dur - t) / 2.0)
    mono *= fade
    rms = np.sqrt(np.mean(mono ** 2)) + 1e-12
    mono *= _db_to_amp(rms_db) / rms
    detune = np.roll(mono, int(SR * 0.013))
    return np.stack([mono, detune], axis=1)


def ensure_sfx(force: bool = False) -> dict[str, Path]:
    files = {"whoosh": SFX_DIR / "whoosh.wav", "bass_drop": SFX_DIR / "bass_drop.wav",
             "tension_bed": SFX_DIR / "tension_bed.wav"}
    makers = {"whoosh": synth_whoosh, "bass_drop": synth_bass_drop, "tension_bed": synth_tension_bed}
    for k, p in files.items():
        if force or not p.exists():
            _write_wav(p, makers[k]())
            log(f"  synthesized {p.name}")
    return files


# ====================================================================== text -> tokens
def script_tokens(s: dict) -> list[dict]:
    """Original script tokens with beat labels and char offsets in the joined script."""
    b = s["beats"]
    parts = [("hook", b["hook"]), ("open_loop", b["open_loop"])] + \
            [(f"ev{i + 1}", e) for i, e in enumerate(b["evidence"])] + [("payoff", b["payoff"])]
    toks = []
    for beat, text in parts:
        for w in text.split():
            toks.append({"w": w, "beat": beat})
    return toks


UNIT_WORDS = {"crore", "cr", "lakh", "lakhs", "billion", "million", "trillion", "bn"}


def spoken_form(tokens: list[dict]) -> tuple[str, list[int]]:
    """Text for edge-tts (₹/%/Cr spelled out) and char start of each original token in it."""
    out, starts, pos = [], [], 0
    pending_rupees = False
    for i, t in enumerate(tokens):
        w = t["w"]
        nxt = tokens[i + 1]["w"].lower().strip(".,!?") if i + 1 < len(tokens) else ""
        sp = w
        if pending_rupees and w.lower().strip(".,!?:;") in UNIT_WORDS:
            core = re.sub(r"(?i)^cr$", "crore", w.strip(".,!?:;"))
            sp = core + " rupees" + w[len(w.rstrip(".,!?:;")):]
            pending_rupees = False
        elif "₹" in w or re.match(r"(?i)^rs\.?\d", w):
            num = re.sub(r"(?i)₹|^rs\.?", "", w)
            if nxt in UNIT_WORDS:
                sp, pending_rupees = num, True
            else:
                tail = num[len(num.rstrip(".,!?:;")):]
                sp = num.rstrip(".,!?:;") + " rupees" + tail
        sp = sp.replace("%", " percent").replace("&", " and ")
        sp = re.sub(r"(?i)\bcr\b", "crore", sp)
        sp = re.sub(r"(?i)\bbps\b", "basis points", sp)
        starts.append(pos)
        out.append(sp)
        pos += len(sp) + 1
    return " ".join(out), starts


# ====================================================================== TTS engines
class TTSFallback(Exception):
    pass


def eleven_tts(text: str, mp3_path: Path) -> list[tuple[int, float]]:
    key = env("ELEVENLABS_API_KEY")
    if not key:
        raise TTSFallback("ELEVENLABS_API_KEY missing")
    if len(text) > MAX_SCRIPT_CHARS:
        raise TTSFallback(f"script {len(text)} chars exceeds hard cap {MAX_SCRIPT_CHARS}")
    voice = env("ELEVENLABS_VOICE_ID") or DEFAULT_ELEVEN_VOICE
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps?output_format=mp3_44100_128"
    payload = {"text": text, "model_id": ELEVEN_MODEL,
               "voice_settings": {"stability": 0.42, "similarity_boost": 0.8, "style": 0.35,
                                  "use_speaker_boost": True}}
    try:
        r = requests.post(url, json=payload, headers={"xi-api-key": key, "Content-Type": "application/json"},
                          timeout=120)
    except Exception as e:
        raise TTSFallback(f"ElevenLabs network error: {e}") from e
    if r.status_code != 200:
        body = r.text[:300].lower()
        reason = ("quota exceeded" if "quota" in body else "rate-limited" if r.status_code == 429
                  else "auth failed" if r.status_code == 401 else f"HTTP {r.status_code}")
        raise TTSFallback(f"ElevenLabs {reason}: {r.text[:160]}")
    data = r.json()
    mp3_path.write_bytes(base64.b64decode(data["audio_base64"]))
    al = data.get("alignment") or data.get("normalized_alignment") or {}
    starts = al.get("character_start_times_seconds") or []
    anchors = []
    prev_space = True
    for i, ch in enumerate(al.get("characters") or []):
        if i < len(starts) and not ch.isspace() and prev_space:
            anchors.append((i, float(starts[i])))
        prev_space = ch.isspace()
    return anchors


async def _edge_stream(text: str, rate: str, mp3_path: Path) -> list[tuple[str, float]]:
    import edge_tts

    try:
        comm = edge_tts.Communicate(text, EDGE_VOICE, rate=rate, boundary="WordBoundary")
    except TypeError:  # edge-tts < 7
        comm = edge_tts.Communicate(text, EDGE_VOICE, rate=rate)
    words = []
    with open(mp3_path, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                words.append((chunk.get("text", ""), chunk["offset"] / 1e7))
    return words


def edge_tts_synth(text: str, mp3_path: Path, rate: str) -> list[tuple[int, float]]:
    last = None
    for attempt in range(3):
        try:
            bounds = asyncio.run(_edge_stream(text, rate, mp3_path))
            break
        except Exception as e:
            last = e
            log(f"  edge-tts attempt {attempt + 1} failed: {e}")
    else:
        raise RuntimeError(f"edge-tts failed: {last}")
    anchors, cursor, low = [], 0, text.lower()
    for wtext, t in bounds:
        wt = wtext.strip().lower()
        if not wt:
            continue
        idx = low.find(wt, cursor, cursor + 60 + len(wt))
        if idx >= 0:
            anchors.append((idx, t))
            cursor = idx + len(wt)
    return anchors


# ====================================================================== timings
def build_timings(tokens: list[dict], tok_starts: list[int], text_len: int,
                  anchors: list[tuple[int, float]], duration: float) -> list[dict]:
    anchors = sorted(a for a in anchors if a[1] <= duration)
    if not anchors or anchors[0][0] > 0:
        anchors = [(0, anchors[0][1] if anchors else 0.05)] + anchors
    end_t = max(duration - 0.25, anchors[-1][1] + 0.2)
    anchors.append((text_len, end_t))
    ax = np.array([a[0] for a in anchors], dtype=float)
    at = np.maximum.accumulate(np.array([a[1] for a in anchors], dtype=float))
    starts = np.interp(np.array(tok_starts, dtype=float), ax, at)
    out = []
    for i, t in enumerate(tokens):
        st = float(starts[i])
        en = float(starts[i + 1]) if i + 1 < len(tokens) else end_t
        out.append({"w": t["w"], "beat": t["beat"], "start": round(st, 3), "end": round(max(en, st + 0.08), 3)})
    return out


def _atempo(src: Path, dst: Path, factor: float) -> None:
    r = run_cmd([ffmpeg_bin(), "-y", "-i", str(src), "-filter:a", f"atempo={factor:.4f}", "-b:a", "160k", str(dst)])
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-400:])


def run(date_str: str | None = None, force_voice: bool = False) -> dict:
    load_env()
    date_str = date_str or today_ist()
    out = day_dir(date_str)
    s = read_json(out / "script.json")
    if not s:
        raise RuntimeError("script.json missing — run the script stage first")
    log("Stage 3: synthesizing SFX (cached in assets/sfx)…")
    ensure_sfx()

    text = enforce_char_cap(s["script"], MAX_SCRIPT_CHARS)
    if text != s["script"]:
        log(f"  script trimmed to {len(text)} chars (hard cap {MAX_SCRIPT_CHARS})")
    tokens = script_tokens(s)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    mp3 = out / "voiceover.mp3"
    meta_p = out / "voiceover_meta.json"
    meta = read_json(meta_p, {}) or {}
    eleven_ready = bool(env("ELEVENLABS_API_KEY"))
    upgrade = meta.get("engine") == "edge-tts" and eleven_ready
    timings_p = out / "word_timings.json"

    if (not force_voice and not upgrade and mp3.exists() and meta.get("hash") == digest
            and timings_p.exists()):
        log(f"  voiceover cached for {date_str} ({meta.get('engine')}) — zero TTS credits used")
        return meta

    gcache = CACHE / "voice"
    gcache.mkdir(parents=True, exist_ok=True)
    cached_mp3, cached_meta = gcache / f"{digest}.mp3", gcache / f"{digest}.json"
    cm = read_json(cached_meta, {}) or {}
    if not force_voice and cached_mp3.exists() and cm and not (cm.get("engine") == "edge-tts" and eleven_ready):
        shutil.copyfile(cached_mp3, mp3)
        write_json(timings_p, cm["timings"])
        meta = {k: v for k, v in cm.items() if k != "timings"}
        write_json(meta_p, meta)
        log("  voiceover restored from script-hash cache — zero TTS credits used")
        return meta

    raw = out / "voiceover_raw.mp3"
    engine, anchors, tts_text, tok_starts = None, [], text, []
    if eleven_ready:
        log(f"  ElevenLabs {ELEVEN_MODEL}: {len(text)} chars (cap {MAX_SCRIPT_CHARS})")
        try:
            # ElevenLabs reads ₹/% natively and bills per char, so send the capped script as-is.
            anchors = eleven_tts(text, raw)
            engine = "elevenlabs"
            pos, tok_starts = 0, []
            for t in tokens:
                idx = text.find(t["w"], pos)
                idx = idx if idx >= 0 else pos
                tok_starts.append(idx)
                pos = idx + len(t["w"])
        except TTSFallback as e:
            log(f"  {e} — falling back to free edge-tts")
    if engine is None:
        tts_text, tok_starts = spoken_form(tokens)
        # Prabhat speaks ~1.84 words/s at +0%: pick the rate that lands near 56s, re-solve once if still long.
        n_words = len(tokens)
        pct = max(0, min(45, int(math.ceil((n_words / (1.84 * 56.5) - 1) * 100))))
        for _ in range(3):
            rate = f"+{pct}%"
            log(f"  edge-tts {EDGE_VOICE} rate {rate}")
            anchors = edge_tts_synth(tts_text, raw, rate)
            dur = media_duration(raw)
            if dur <= MAX_AUDIO_S:
                break
            pct = min(45, int(math.ceil(((1 + pct / 100) * dur / (MAX_AUDIO_S - 1.0) - 1) * 100)))
            log(f"  {dur:.1f}s is too long for a Short; re-voicing at +{pct}%")
        engine = "edge-tts"

    dur = media_duration(raw)
    factor = 1.0
    if dur > MAX_AUDIO_S:
        factor = min(1.25, dur / (MAX_AUDIO_S - 0.3))
        _atempo(raw, mp3, factor)
        anchors = [(c, t / factor) for c, t in anchors]
        raw.unlink(missing_ok=True)
    else:
        raw.replace(mp3)
    dur = media_duration(mp3)
    timings = build_timings(tokens, tok_starts, len(tts_text), anchors, dur)
    write_json(timings_p, timings)
    meta = {"hash": digest, "engine": engine, "voice": EDGE_VOICE if engine == "edge-tts"
            else (env("ELEVENLABS_VOICE_ID") or DEFAULT_ELEVEN_VOICE), "duration": round(dur, 3),
            "chars": len(text), "tempo": round(factor, 3), "anchors": len(anchors)}
    write_json(meta_p, meta)
    shutil.copyfile(mp3, cached_mp3)
    write_json(cached_meta, {**meta, "timings": timings})
    log(f"  voiceover ready: {engine}, {dur:.1f}s, {len(anchors)} timing anchors")
    return meta


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    ap.add_argument("--force-voice", action="store_true")
    ap.add_argument("--sfx-only", action="store_true")
    a = ap.parse_args()
    if a.sfx_only:
        ensure_sfx(force=True)
    else:
        print(run(a.date, a.force_voice))
