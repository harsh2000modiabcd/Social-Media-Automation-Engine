"""Pipeline orchestrator used by the web studio, the 9 AM scheduler and the Windows task.

Modes
  auto   : trends -> script -> voice + SFX -> render + cover + QC -> Telegram
  draft  : trends -> script/metadata only (no TTS credits spent), state = draft_ready
  render : (after browser approval) voice + SFX -> render + cover + QC -> Telegram

  python scripts/pipeline.py --mode auto [--date YYYY-MM-DD] [--skip-if-exists]
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import time
import traceback
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (DATA, SCRIPTS, day_dir, env, load_env, log, read_json, set_status, today_ist,  # noqa: E402
                    write_json)

LOCK = DATA / "pipeline.lock"


def _mod(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock() -> bool:
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip() or 0)
        except ValueError:
            pid = 0
        if _pid_alive(pid):
            return False
    LOCK.write_text(str(os.getpid()))
    return True


def release_lock() -> None:
    try:
        if LOCK.exists() and LOCK.read_text().strip() == str(os.getpid()):
            LOCK.unlink()
    except Exception:
        pass


def send_telegram(date_str: str) -> str:
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return "skipped (not configured)"
    out = day_dir(date_str)
    sc = read_json(out / "script.json", {}) or {}
    cap_file = out / "caption.txt"
    caption = cap_file.read_text(encoding="utf-8") if cap_file.exists() else ""
    title = (sc.get("titles") or [""])[0]
    text = f"🎬 {title}\n\n{caption}".strip()[:1024]
    video = out / "final_short.mp4"
    try:
        with open(video, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendVideo",
                              data={"chat_id": chat, "caption": text, "supports_streaming": "true"},
                              files={"video": ("final_short.mp4", f, "video/mp4")}, timeout=180)
        if r.status_code != 200:
            return f"failed: HTTP {r.status_code} {r.text[:120]}"
        cover = out / "cover.jpg"
        if cover.exists():
            with open(cover, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{token}/sendPhoto",
                              data={"chat_id": chat, "caption": "Cover / thumbnail"},
                              files={"photo": ("cover.jpg", f, "image/jpeg")}, timeout=60)
        return "sent"
    except Exception as e:
        return f"failed: {e}"


def run(mode: str, date_str: str, skip_if_exists: bool = False) -> int:
    load_env()
    out = day_dir(date_str)
    if skip_if_exists and (out / "final_short.mp4").exists() and mode == "auto":
        log(f"Today's video already exists for {date_str} — smart skip.")
        st = read_json(out / "status.json", {}) or {}
        if st.get("state") != "done":
            set_status(date_str, state="done", stage="done", progress=100, message="Already rendered (skipped)")
        return 0
    if not acquire_lock():
        log("Another pipeline run is in progress — exiting.")
        return 2
    t0 = time.time()
    try:
        set_status(date_str, state="running", mode=mode, stage="start", progress=1, message="Starting…",
                   error=None, started=time.strftime("%Y-%m-%d %H:%M:%S"))
        if mode in ("auto", "draft"):
            set_status(date_str, stage="trends", progress=5, message="Fetching last-24h finance news + trends")
            _mod("1_fetch_trends.py", "fetch_trends").run(date_str)
            set_status(date_str, stage="script", progress=20, message="Scoring topics + writing Hinglish script")
            _mod("engine_runner.py", "engine_runner").run(date_str)
            if mode == "draft":
                set_status(date_str, state="draft_ready", stage="draft", progress=100,
                           message="Draft ready — review & edit, then Approve & Render")
                log(f"Draft ready in {time.time() - t0:.0f}s")
                return 0
        if not (out / "script.json").exists():
            raise RuntimeError("No script for this date — run a draft first")
        set_status(date_str, stage="voice", progress=35, message="Generating voiceover + SFX")
        meta = _mod("2_generate_assets.py", "gen_assets").run(date_str)
        set_status(date_str, stage="render", progress=45, voice_engine=meta.get("engine"),
                   message=f"Editing video ({meta.get('engine')} voice)")

        def prog(fr: float):
            set_status(date_str, progress=int(45 + 45 * fr), message=f"Rendering frames {int(fr * 100)}%")

        rep = _mod("3_edit_and_render.py", "edit_render").run(date_str, progress=prog)
        set_status(date_str, stage="deliver", progress=95, message="Delivering", qc_passed=rep["passed"])
        tg = send_telegram(date_str)
        log(f"Telegram: {tg}")
        sc = read_json(out / "script.json", {}) or {}
        sc["approved"] = True
        write_json(out / "script.json", sc)
        set_status(date_str, state="done", stage="done", progress=100, telegram=tg,
                   message=f"Done in {time.time() - t0:.0f}s — QC {'passed' if rep['passed'] else 'FAILED'}")
        log(f"Pipeline finished in {time.time() - t0:.0f}s")
        return 0
    except Exception as e:
        log("ERROR: " + str(e))
        traceback.print_exc()
        set_status(date_str, state="error", message=str(e)[:400], error=str(e)[:400])
        return 1
    finally:
        release_lock()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["auto", "draft", "render"], default="auto")
    ap.add_argument("--date", default=None)
    ap.add_argument("--skip-if-exists", action="store_true")
    a = ap.parse_args()
    sys.exit(run(a.mode, a.date or today_ist(), a.skip_if_exists))
