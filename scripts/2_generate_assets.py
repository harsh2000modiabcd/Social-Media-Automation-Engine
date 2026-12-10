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
                    pronounce_token,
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


def synth_tick(dur: float = 0.14) -> np.ndarray:
    """Crisp typewriter/shutter tick for EXHIBIT card cuts: two bright transients 28 ms apart."""
    n = int(SR * dur)
    t = np.arange(n) / SR
    rng = np.random.default_rng(21)
    hiss = signal.sosfilt(signal.butter(2, [2200, 9000], btype="band", fs=SR, output="sos"), rng.standard_normal(n))

    def transient(at: float, amp: float) -> np.ndarray:
        tt = np.clip(t - at, 0, None)
        on = (t >= at).astype(float)
        click = hiss * np.exp(-tt * 380) * on
        body = np.sin(2 * np.pi * 1350 * tt) * np.exp(-tt * 140) * on * 0.35   # the "key strike" body
        return amp * (click + body)

    out = transient(0.0, 1.0) + transient(0.028, 0.55)                       # shutter open / close
    out /= np.max(np.abs(out)) + 1e-9
    out *= _db_to_amp(-4)
    return np.stack([out, out * 0.92], axis=1)


def synth_thump(dur: float = 0.7) -> np.ndarray:
    """Subtle sub-bass thump that opens the video at 0.0s."""
    n = int(SR * dur)
    t = np.arange(n) / SR
    f = 46 + 26 * np.exp(-t * 18)
    phase = 2 * np.pi * np.cumsum(f) / SR
    body = (np.sin(phase) + 0.2 * np.sin(2 * phase)) * np.minimum(1, t / 0.004) * np.exp(-t * 6.5)
    out = np.tanh(1.3 * body)
    out /= np.max(np.abs(out)) + 1e-9
    out *= _db_to_amp(-4)
    return np.stack([out, out], axis=1)


def ensure_sfx(force: bool = False) -> dict[str, Path]:
    files = {"whoosh": SFX_DIR / "whoosh.wav", "bass_drop": SFX_DIR / "bass_drop.wav",
             "tension_bed": SFX_DIR / "tension_bed.wav", "tick": SFX_DIR / "tick.wav",
             "thump": SFX_DIR / "thump.wav"}
    makers = {"whoosh": synth_whoosh, "bass_drop": synth_bass_drop, "tension_bed": synth_tension_bed,
              "tick": synth_tick, "thump": synth_thump}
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


def spoken_form(tokens: list[dict], expand_symbols: bool = True) -> tuple[str, list[int]]:
    """Text actually sent to TTS, plus the char start of each original script token inside it.

    Every token first goes through the pronunciation normalizer (ED -> E.D., RBI -> R.B.I., SEBI -> Sebi,
    par -> parr, hi -> hee, 2026 -> twenty twenty-six). Rupee amounts are always spoken number-first with
    "rupees" after the whole unit chain: "₹22 lakh crore" -> "22 lakh crore rupees" (both engines).
    With expand_symbols (edge-tts) % and & are spelled out too; ElevenLabs reads those natively.
    Captions keep the original tokens; the char starts keep word timing aligned to them.
    """
    PUNCT = ".,!?:;"

    def unit(word: str) -> bool:
        return word.lower().strip(PUNCT) in UNIT_WORDS

    out, starts, pos = [], [], 0
    pending_rupees = False
    for i, t in enumerate(tokens):
        w = pronounce_token(t["w"])
        nxt = tokens[i + 1]["w"] if i + 1 < len(tokens) else ""
        sp = w
        if pending_rupees and unit(w):
            core = re.sub(r"(?i)^cr$", "crore", w.rstrip(PUNCT))
            tail = w[len(w.rstrip(PUNCT)):]
            if unit(nxt) and not tail:          # "lakh" in "₹22 lakh crore": rupees goes after "crore"
                sp = core
            else:
                sp = core + " rupees" + tail
                pending_rupees = False
        elif re.fullmatch(r"(?i)(?:₹|rs\.?)", w) and re.match(r"\d", nxt):
            sp, pending_rupees = "", True       # bare "Rs 500": the number token carries the amount
        elif "₹" in w or re.match(r"(?i)^rs\.?\d", w) or (pending_rupees and re.match(r"\d", w)):
            num = re.sub(r"(?i)₹|^rs\.?", "", w)
            tail = num[len(num.rstrip(PUNCT)):]
            if unit(nxt) and not tail:
                sp, pending_rupees = num, True
            else:
                sp = num.rstrip(PUNCT) + " rupees" + tail
                pending_rupees = False
        else:
            pending_rupees = False
        if expand_symbols:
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


def _main_voice(date_str: str | None = None, force_voice: bool = False) -> dict:
    load_env()
    date_str = date_str or today_ist()
    out = day_dir(date_str)
    s = read_json(out / "script.json")
    if not s:
        raise RuntimeError("script.json missing — run the script stage first")
    log("Stage 3: synthesizing SFX (cached in assets/sfx)…")
    ensure_sfx()

    tokens = script_tokens(s)
    # Pronunciation-normalized text (E.D., R.B.I., Sebi, pur, years in words). This exact string is what
    # ElevenLabs receives, so the 850-char hard cap is checked on it, before any API call.
    text, eleven_starts = spoken_form(tokens, expand_symbols=False)
    if len(text) > MAX_SCRIPT_CHARS:
        log(f"  normalized script is {len(text)} chars > {MAX_SCRIPT_CHARS}: trimming for the cap")
        text = enforce_char_cap(text, MAX_SCRIPT_CHARS)
    changed = [f"{t['w']}→{pronounce_token(t['w'])}" for t in tokens if pronounce_token(t["w"]) != t["w"]]
    if changed:
        log("  pronunciation fixes: " + ", ".join(dict.fromkeys(changed)))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
    mp3 = out / "voiceover.mp3"
    meta_p = out / "voiceover_meta.json"
    meta = read_json(meta_p, {}) or {}
    eleven_ready = bool(env("ELEVENLABS_API_KEY"))
    upgrade = meta.get("engine") == "edge-tts" and eleven_ready
    timings_p = out / "word_timings.json"

    def relabel(tm: list[dict]) -> list[dict]:
        """Same spoken text, possibly different beat split (e.g. a long hook moved into the open loop)."""
        if len(tm) == len(tokens):
            for w, t in zip(tm, tokens):
                w["beat"] = t["beat"]
        return tm

    if (not force_voice and not upgrade and mp3.exists() and meta.get("hash") == digest
            and timings_p.exists()):
        write_json(timings_p, relabel(read_json(timings_p, [])))
        log(f"  voiceover cached for {date_str} ({meta.get('engine')}) — zero TTS credits used")
        return meta

    gcache = CACHE / "voice"
    gcache.mkdir(parents=True, exist_ok=True)
    cached_mp3, cached_meta = gcache / f"{digest}.mp3", gcache / f"{digest}.json"
    cm = read_json(cached_meta, {}) or {}
    if not force_voice and cached_mp3.exists() and cm and not (cm.get("engine") == "edge-tts" and eleven_ready):
        shutil.copyfile(cached_mp3, mp3)
        write_json(timings_p, relabel(cm["timings"]))
        meta = {k: v for k, v in cm.items() if k != "timings"}
        write_json(meta_p, meta)
        log("  voiceover restored from script-hash cache — zero TTS credits used")
        return meta

    raw = out / "voiceover_raw.mp3"
    engine, anchors, tts_text, tok_starts, rate = None, [], text, [], None
    if eleven_ready:
        log(f"  ElevenLabs {ELEVEN_MODEL}: {len(text)} chars (cap {MAX_SCRIPT_CHARS})")
        try:
            # Normalized text: rupees spelled number-first, % left for ElevenLabs to read natively.
            anchors = eleven_tts(text, raw)
            engine = "elevenlabs"
            tok_starts = [min(st, len(text)) for st in eleven_starts]
        except TTSFallback as e:
            log(f"  {e} — falling back to free edge-tts")
    if engine is None:
        tts_text, tok_starts = spoken_form(tokens, expand_symbols=True)
        # First guess from word count, then re-solve from the measured length so the voice lands at 52-57.5s
        # (too fast sounds rushed; too slow breaks the 58s cap).
        target = 55.5
        n_words = len(tokens)
        pct = max(0, min(45, int(math.ceil((n_words / (1.84 * 56.5) - 1) * 100))))
        for _ in range(3):
            rate = f"+{pct}%"
            log(f"  edge-tts {EDGE_VOICE} rate {rate}")
            anchors = edge_tts_synth(tts_text, raw, rate)
            dur = media_duration(raw)
            if dur <= MAX_AUDIO_S and (dur >= 52.0 or pct == 0):
                break
            new = max(0, min(45, int(round(((1 + pct / 100) * dur / target - 1) * 100))))
            if new == pct:
                break
            log(f"  {dur:.1f}s at +{pct}% is {'too long' if dur > MAX_AUDIO_S else 'rushed'}; re-voicing at +{new}%")
            pct = new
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
            "chars": len(text), "tempo": round(factor, 3), "anchors": len(anchors), "rate": rate}
    write_json(meta_p, meta)
    shutil.copyfile(mp3, cached_mp3)
    write_json(cached_meta, {**meta, "timings": timings})
    log(f"  voiceover ready: {engine}, {dur:.1f}s, {len(anchors)} timing anchors")
    return meta


# ====================================================================== Hook B (A/B test)
def _speech_end(mp3: Path) -> float:
    """Seconds until the last audible sample (TTS files carry trailing silence)."""
    tmp = mp3.with_suffix(".probe.wav")
    r = run_cmd([ffmpeg_bin(), "-y", "-i", str(mp3), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(tmp)])
    if r.returncode != 0:
        return media_duration(mp3)
    sr, x = wavfile.read(str(tmp))
    tmp.unlink(missing_ok=True)
    x = np.abs(x.astype(np.float32))
    win = sr // 100
    env_ = x[: len(x) // win * win].reshape(-1, win).mean(axis=1)
    loud = np.nonzero(env_ > env_.max() * 0.04)[0]
    return float((loud[-1] + 1) * win / sr) if len(loud) else media_duration(mp3)


def make_hook_b(date_str: str, main_meta: dict, force: bool = False) -> dict | None:
    """Voice ONLY the ~3s Hook B line (~60 TTS characters) with the same engine/voice/rate as the main
    voiceover. The renderer splices it in front of the main narration for final_short_hookB.mp4."""
    out = day_dir(date_str)
    s = read_json(out / "script.json", {}) or {}
    hook_b = str(s.get("hook_b") or "").strip()
    if not hook_b:
        return None
    tokens = [{"w": w, "beat": "hook"} for w in hook_b.split()]
    engine = main_meta.get("engine") or "edge-tts"
    rate = main_meta.get("rate") or "+5%"
    use_eleven = engine == "elevenlabs" and bool(env("ELEVENLABS_API_KEY"))
    text, starts = spoken_form(tokens, expand_symbols=not use_eleven)
    digest = hashlib.sha256(f"{engine}|{rate}|{text}".encode("utf-8")).hexdigest()[:20]
    mp3, meta_p = out / "voice_hookB.mp3", out / "hookB_meta.json"
    meta = read_json(meta_p, {}) or {}
    if not force and mp3.exists() and meta.get("hash") == digest:
        log("  Hook B voice cached — zero TTS credits used")
        return meta
    anchors = []
    if use_eleven:
        try:
            anchors = eleven_tts(text, mp3)
        except TTSFallback as e:
            log(f"  Hook B: {e} — using edge-tts")
            use_eleven = False
            text, starts = spoken_form(tokens, expand_symbols=True)
    if not use_eleven:
        anchors = edge_tts_synth(text, mp3, rate)
    dur = media_duration(mp3)
    timings = build_timings(tokens, starts, len(text), anchors, dur)
    meta = {"hash": digest, "engine": "elevenlabs" if use_eleven else "edge-tts", "rate": rate,
            "text": hook_b, "chars": len(text), "duration": round(dur, 3),
            "speech_end": round(_speech_end(mp3), 3), "timings": timings}
    write_json(meta_p, meta)
    log(f"  Hook B voiced: \"{hook_b}\" ({len(text)} chars, {meta['speech_end']:.1f}s)")
    return meta


def run(date_str: str | None = None, force_voice: bool = False) -> dict:
    """Main voiceover (cached) + Hook B voice + 1-page PDF lead magnet."""
    date_str = date_str or today_ist()
    meta = _main_voice(date_str, force_voice)
    try:
        make_hook_b(date_str, meta, force_voice)
    except Exception as e:                   # the A/B variant must never block the main video
        log(f"  Hook B voice skipped: {e}")
    try:
        from lead_magnet import make_lead_magnet

        pdf = make_lead_magnet(date_str)
        log(f"  lead magnet exported: {pdf.name}")
    except Exception as e:
        log(f"  lead magnet skipped: {e}")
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
