"""24-Hour Viral Finance Documentary Studio — FastAPI backend.

Launch:  start_app.bat   (or: uvicorn app:app --host 127.0.0.1 --port 8000)
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import re
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
from common import (DATA, DATE_RE, ENV_FILE, IST, OUTPUT, SCRIPTS, day_dir, env, load_env, now_ist,  # noqa: E402
                    read_json, set_status, today_ist, write_json)
import analytics as AN  # noqa: E402

WEB = ROOT / "web"
STATE_FILE = DATA / "state.json"
LOCK = DATA / "pipeline.lock"
TASK_NAME = "FinanceDocDaily9AM"
SECRET_KEYS = ["GEMINI_API_KEY", "ELEVENLABS_API_KEY", "TELEGRAM_BOT_TOKEN"]
PLAIN_KEYS = ["ELEVENLABS_VOICE_ID", "TELEGRAM_CHAT_ID", "CHANNEL_HANDLE", "YOUTUBE_PRIVACY"]
YT_LOCK = threading.Lock()
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

load_env()
JOB: dict = {"proc": None, "date": None, "mode": None, "started": None}
JOB_LOCK = threading.Lock()
scheduler = BackgroundScheduler(timezone=IST)


# ====================================================================== helpers
def _state() -> dict:
    return read_json(STATE_FILE, {}) or {"schedule_enabled": False, "windows_task": False}


def _save_state(**kw) -> dict:
    st = _state()
    st.update(kw)
    write_json(STATE_FILE, st)
    return st


def _check_date(date: str) -> str:
    if not DATE_RE.match(date or ""):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    return date


def _script_mod(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _engine_mod():
    return _script_mod("engine_runner.py", "engine_runner")


def _yt_mod():
    return _script_mod("5_youtube_upload.py", "youtube_upload")


def _external_running() -> bool:
    """True if a pipeline started outside this server (e.g. the Windows task) holds the lock."""
    if not LOCK.exists():
        return False
    try:
        pid = int(LOCK.read_text().strip() or 0)
    except ValueError:
        return False
    if os.name == "nt":
        import ctypes

        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def job_running() -> bool:
    p = JOB.get("proc")
    return (p is not None and p.poll() is None) or _external_running()


def start_job(mode: str, date: str, skip_if_exists: bool = False) -> dict:
    with JOB_LOCK:
        if job_running():
            raise HTTPException(409, "A pipeline run is already in progress")
        out = day_dir(date)
        logf = open(out / "run.log", "a", encoding="utf-8")
        logf.write(f"\n===== {mode.upper()} run started {now_ist():%Y-%m-%d %H:%M:%S} IST =====\n")
        logf.flush()
        cmd = [sys.executable, "-u", str(SCRIPTS / "pipeline.py"), "--mode", mode, "--date", date]
        if skip_if_exists:
            cmd.append("--skip-if-exists")
        set_status(date, state="running", mode=mode, stage="start", progress=1, message="Starting…", error=None)
        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT, creationflags=NOWIN,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
        JOB.update(proc=proc, date=date, mode=mode, started=now_ist().isoformat(timespec="seconds"))
        threading.Thread(target=_reap, args=(proc, logf, date), daemon=True).start()
        return {"started": True, "mode": mode, "date": date, "pid": proc.pid}


def _reap(proc: subprocess.Popen, logf, date: str) -> None:
    rc = proc.wait()
    logf.close()
    st = read_json(OUTPUT / date / "status.json", {}) or {}
    if rc != 0 and st.get("state") == "running":
        set_status(date, state="error", message=f"Pipeline exited with code {rc}", error=f"exit {rc}")


def _tail(path: Path, n: int = 60) -> list[str]:
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 24000))
        data = f.read().decode("utf-8", errors="replace")
    return data.splitlines()[-n:]


def _file_url(date: str, name: str) -> str | None:
    p = OUTPUT / date / name
    if not p.exists():
        return None
    return f"/output/{date}/{name}?v={int(p.stat().st_mtime)}"


# ====================================================================== schedule
def scheduled_run() -> None:
    date = today_ist()
    if (OUTPUT / date / "final_short.mp4").exists():
        _save_state(last_scheduled=f"{now_ist():%Y-%m-%d %H:%M} skipped — today's video already exists")
        return
    if job_running():
        _save_state(last_scheduled=f"{now_ist():%Y-%m-%d %H:%M} skipped — a run was already in progress")
        return
    try:
        start_job("auto", date, skip_if_exists=True)
        _save_state(last_scheduled=f"{now_ist():%Y-%m-%d %H:%M} started")
    except Exception as e:
        _save_state(last_scheduled=f"{now_ist():%Y-%m-%d %H:%M} failed: {e}")


def apply_schedule(enabled: bool) -> None:
    if scheduler.get_job("daily9am"):
        scheduler.remove_job("daily9am")
    if enabled:
        scheduler.add_job(scheduled_run, CronTrigger(hour=9, minute=0, timezone=IST), id="daily9am",
                          misfire_grace_time=3 * 3600, coalesce=True, max_instances=1)


def next_9am_ist() -> dt.datetime:
    now = now_ist()
    nxt = now.replace(hour=9, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += dt.timedelta(days=1)
    return nxt


def win_task_status() -> bool:
    if os.name != "nt":
        return False
    r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME], capture_output=True, text=True, creationflags=NOWIN)
    return r.returncode == 0


def win_task_register() -> tuple[bool, str]:
    if os.name != "nt":
        return False, "Windows Task Scheduler is only available on Windows"
    nine = next_9am_ist().astimezone()  # 09:00 IST in this PC's local timezone
    bat = ROOT / "run_daily.bat"
    r = subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", f'"{bat}"', "/SC", "DAILY",
                        "/ST", nine.strftime("%H:%M"), "/F"], capture_output=True, text=True, creationflags=NOWIN)
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def win_task_delete() -> tuple[bool, str]:
    if os.name != "nt" or not win_task_status():
        return True, "not registered"
    r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True,
                       creationflags=NOWIN)
    return r.returncode == 0, (r.stdout or r.stderr).strip()


def schedule_info() -> dict:
    st = _state()
    job = scheduler.get_job("daily9am") if scheduler.running else None
    nxt = job.next_run_time if job else None
    target = nxt or next_9am_ist()
    secs = max(0, int((target - now_ist()).total_seconds()))
    today_done = (OUTPUT / today_ist() / "final_short.mp4").exists()
    return {
        "enabled": bool(st.get("schedule_enabled")),
        "time": "09:00", "timezone": "Asia/Kolkata",
        "next_run": target.isoformat() if st.get("schedule_enabled") else None,
        "seconds_until": secs if st.get("schedule_enabled") else None,
        "countdown": f"Next run in {secs // 3600}h {(secs % 3600) // 60}m" if st.get("schedule_enabled") else "Off",
        "today_already_done": today_done,
        "will_skip_next": today_done and target.date() == now_ist().date(),
        "windows_task": win_task_status(),
        "windows_task_name": TASK_NAME,
        "last_scheduled": st.get("last_scheduled"),
    }


# ====================================================================== app
@asynccontextmanager
async def lifespan(_app: FastAPI):
    scheduler.start()
    apply_schedule(bool(_state().get("schedule_enabled")))
    AN.init()
    if LOCK.exists() and not _external_running():
        LOCK.unlink(missing_ok=True)
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Finance Doc Studio", lifespan=lifespan)
app.mount("/output", StaticFiles(directory=str(OUTPUT)), name="output")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def api_health():
    return {"app": "finance-doc-studio", "ok": True}


@app.get("/api/status")
def api_status(date: str | None = None):
    load_env()
    today = today_ist()
    date = _check_date(date) if date else (JOB.get("date") if job_running() and JOB.get("date") else today)
    st = read_json(OUTPUT / date / "status.json", {}) or {}
    running = job_running()
    if not running and st.get("state") == "running":
        st["state"] = "error"
        st["message"] = st.get("message", "") + " (interrupted)"
    return {
        "ok": True,
        "today": today,
        "now_ist": now_ist().isoformat(timespec="seconds"),
        "date": date,
        "running": running,
        "job": {k: JOB[k] for k in ("date", "mode", "started")} if running else None,
        "status": st,
        "log": _tail(OUTPUT / date / "run.log"),
        "has_video": (OUTPUT / date / "final_short.mp4").exists(),
        "has_draft": (OUTPUT / date / "script.json").exists(),
        "keys": {"gemini": bool(env("GEMINI_API_KEY")), "elevenlabs": bool(env("ELEVENLABS_API_KEY")),
                 "telegram": bool(env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID"))},
        "schedule": schedule_info(),
    }


@app.post("/api/generate")
def api_generate(body: dict = Body(default={})):
    mode = body.get("mode", "auto")
    if mode not in ("auto", "draft"):
        raise HTTPException(400, "mode must be auto or draft")
    date = _check_date(body.get("date") or today_ist())
    return start_job(mode, date)


def _merge_edits(date: str, body: dict) -> dict:
    out = OUTPUT / date
    sc = read_json(out / "script.json")
    if not sc:
        raise HTTPException(404, "No draft for this date")
    b = body.get("beats")
    if b:
        ev = [str(x).strip() for x in (b.get("evidence") or [])][:3]
        if len(ev) != 3 or not all(ev) or not b.get("hook") or not b.get("open_loop") or not b.get("payoff"):
            raise HTTPException(400, "All 6 script beats (hook, open loop, 3 evidence, payoff) are required")
        sc["beats"] = {"hook": str(b["hook"]).strip(), "open_loop": str(b["open_loop"]).strip(), "evidence": ev,
                       "payoff": str(b["payoff"]).strip()}
    for k in ("caption_hook", "comment_trigger", "hook_words"):
        if k in body and body[k] is not None:
            sc[k] = str(body[k]).strip()
    if body.get("titles"):
        sc["titles"] = [str(t).strip()[:54] for t in body["titles"]][:3]
    if body.get("takeaways"):
        sc["takeaways"] = [str(t).strip() for t in body["takeaways"]][:3]
    if body.get("hashtags"):
        tags = []
        for t in body["hashtags"]:
            t = "#" + re.sub(r"[^0-9A-Za-z_]", "", str(t))
            if len(t) > 2 and t not in tags:
                tags.append(t)
        sc["hashtags"] = tags[:6]
    sc["comment_trigger"] = re.sub(r"[^A-Za-z0-9]", "", sc.get("comment_trigger", "SCAM")).upper() or "SCAM"
    sc["hook_words"] = " ".join(str(sc.get("hook_words", "")).upper().split()[:3])
    return _engine_mod().save_script(date, sc)


@app.post("/api/draft/save")
def api_draft_save(body: dict = Body(...)):
    date = _check_date(body.get("date") or today_ist())
    if job_running():
        raise HTTPException(409, "Wait for the current run to finish")
    sc = _merge_edits(date, body)
    return {"saved": True, "word_count": sc["word_count"], "char_count": sc["char_count"]}


@app.post("/api/approve")
def api_approve(body: dict = Body(...)):
    date = _check_date(body.get("date") or today_ist())
    if job_running():
        raise HTTPException(409, "A pipeline run is already in progress")
    _merge_edits(date, body)
    return start_job("render", date)


@app.post("/api/cancel")
def api_cancel():
    p = JOB.get("proc")
    if p is None or p.poll() is not None:
        raise HTTPException(409, "Nothing running from this studio")
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=NOWIN)
    else:
        p.terminate()
    LOCK.unlink(missing_ok=True)
    set_status(JOB["date"], state="error", message="Cancelled by user", error="cancelled")
    return {"cancelled": True}


@app.get("/api/day/{date}")
def api_day(date: str):
    _check_date(date)
    out = OUTPUT / date
    if not out.exists():
        raise HTTPException(404, "No output for this date")
    sc = read_json(out / "script.json")
    caption = (out / "caption.txt").read_text(encoding="utf-8") if (out / "caption.txt").exists() else ""
    qc = read_json(out / "qc_report.json")
    frames = sorted(p.name for p in (out / "qc_frames").glob("*.jpg")) if (out / "qc_frames").exists() else []
    return {
        "date": date,
        "script": sc,
        "caption": caption,
        "metadata_md": (out / "metadata.md").read_text(encoding="utf-8") if (out / "metadata.md").exists() else "",
        "status": read_json(out / "status.json", {}),
        "voice": read_json(out / "voiceover_meta.json"),
        "qc": qc,
        "hooks": {"A": (sc or {}).get("beats", {}).get("hook", ""), "B": (sc or {}).get("hook_b", ""),
                  "A_words": (sc or {}).get("hook_words", ""), "B_words": (sc or {}).get("hook_words_b", "")},
        "analytics": AN.by_date().get(date, []),
        "youtube": read_json(out / "youtube.json", {}) or {},
        "files": {
            "video": _file_url(date, "final_short.mp4"),
            "video_b": _file_url(date, "final_short_hookB.mp4"),
            "lead_magnet": _file_url(date, "lead_magnet.pdf"),
            "storyboard": _file_url(date, "storyboard.json"),
            "cover": _file_url(date, "cover.jpg"),
            "voiceover": _file_url(date, "voiceover.mp3"),
            "metadata": _file_url(date, "metadata.md"),
            "qc_frames": [_file_url(date, f"qc_frames/{f}") for f in frames],
        },
    }


@app.get("/api/history")
def api_history():
    days = []
    perf = AN.by_date()
    for d in sorted((p for p in OUTPUT.iterdir() if p.is_dir() and DATE_RE.match(p.name)), reverse=True):
        sc = read_json(d / "script.json", {}) or {}
        st = read_json(d / "status.json", {}) or {}
        days.append({"date": d.name, "topic": sc.get("topic") or sc.get("headline", ""),
                     "hook": sc.get("hook_words", ""), "has_video": (d / "final_short.mp4").exists(),
                     "has_draft": bool(sc), "state": st.get("state", ""), "cover": _file_url(d.name, "cover.jpg"),
                     "perf": perf.get(d.name, [])})
    return {"days": days, "today": today_ist()}


@app.get("/api/schedule")
def api_schedule_get():
    return schedule_info()


@app.post("/api/schedule")
def api_schedule_set(body: dict = Body(...)):
    enabled = bool(body.get("enabled"))
    want_win = bool(body.get("windows_task", _state().get("windows_task", False))) and enabled
    _save_state(schedule_enabled=enabled, windows_task=want_win)
    apply_schedule(enabled)
    note = ""
    if want_win:
        ok, msg = win_task_register()
        note = ("Windows task registered" if ok else f"Windows task failed: {msg}")
    else:
        ok, msg = win_task_delete()
        note = "Windows task removed" if ok and msg != "not registered" else ""
    info = schedule_info()
    info["note"] = note
    return info


def _read_env_lines() -> list[str]:
    return ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []


def _write_env(updates: dict[str, str]) -> None:
    lines = _read_env_lines()
    seen = set()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*([A-Z0-9_]+)\s*=", line)
        if m and m.group(1) in updates:
            k = m.group(1)
            lines[i] = f"{k}={_quote(updates[k])}"
            seen.add(k)
    for k, v in updates.items():
        if k not in seen:
            lines.append(f"{k}={_quote(v)}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _quote(v: str) -> str:
    return f'"{v}"' if re.search(r"[\s#'\"]", v) else v


@app.get("/api/settings")
def api_settings_get():
    load_env()
    res = {}
    for k in SECRET_KEYS:
        v = env(k)
        res[k] = {"set": bool(v), "preview": ("••••" + v[-4:]) if len(v) > 8 else ("••••" if v else "")}
    for k in PLAIN_KEYS:
        res[k] = {"set": bool(env(k)), "value": env(k)}
    return res


@app.post("/api/settings")
def api_settings_set(body: dict = Body(...)):
    updates = {}
    clear = set(body.get("clear") or [])
    for k in SECRET_KEYS + PLAIN_KEYS:
        if k in clear:
            updates[k] = ""
            continue
        v = body.get(k)
        if v is None:
            continue
        v = str(v).strip()
        if "\n" in v or "\r" in v:
            raise HTTPException(400, f"{k} must be a single line")
        if k == "YOUTUBE_PRIVACY" and v.lower() not in ("", "private", "unlisted"):
            raise HTTPException(400, "YOUTUBE_PRIVACY must be private or unlisted (drafts are never public)")
        if k == "YOUTUBE_PRIVACY":
            v = v.lower()
        if v == "" and k in SECRET_KEYS:
            continue  # blank secret field = keep the existing value
        updates[k] = v
    if updates:
        _write_env(updates)
        for k, v in updates.items():
            os.environ[k] = v
    load_env()
    return {"saved": sorted(updates), **api_settings_get()}


@app.post("/api/telegram/test")
def api_telegram_test():
    import requests

    load_env()
    tok, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        raise HTTPException(400, "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first")
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": "✅ Finance Doc Studio connected."}, timeout=20)
    if r.status_code != 200:
        raise HTTPException(400, f"Telegram error: {r.text[:200]}")
    return {"sent": True}


# ====================================================================== analytics (self-learning loop)
@app.get("/api/analytics")
def api_analytics():
    d = AN.load()
    return {"entries": d["entries"], "summary": AN.summary(), "category_bonus": AN.category_bonus(),
            "file": str(AN.ANALYTICS.relative_to(ROOT))}


@app.post("/api/analytics")
def api_analytics_log(body: dict = Body(...)):
    date = _check_date(body.get("date") or "")
    if not (OUTPUT / date / "script.json").exists():
        raise HTTPException(404, "No video for this date")
    try:
        views = int(str(body.get("views", "")).replace(",", "").strip())
        avg = float(str(body.get("avg_viewed", "")).replace("%", "").strip())
        entry = AN.log_entry(date, views, avg, str(body.get("platform") or "youtube").lower(),
                             str(body.get("variant") or "A"))
    except ValueError as e:
        raise HTTPException(400, f"Invalid numbers: {e}")
    return {"logged": entry, "summary": AN.summary()}


# ====================================================================== YouTube draft uploader
@app.get("/api/youtube/status")
def api_youtube_status():
    load_env()
    return _yt_mod().status()


@app.post("/api/youtube/upload")
def api_youtube_upload(body: dict = Body(...)):
    """Upload a rendered variant as a PRIVATE/UNLISTED draft. Runs in the request thread; the very first call
    opens Google sign-in in the browser and waits (max 5 min)."""
    load_env()
    date = _check_date(body.get("date") or today_ist())
    ym = _yt_mod()
    st = ym.status()
    if not st["configured"]:
        return JSONResponse({"needs_setup": True, **st}, status_code=412)
    if not YT_LOCK.acquire(blocking=False):
        raise HTTPException(409, "An upload is already in progress")
    try:
        rec = ym.upload(date, str(body.get("variant") or "A"), force=bool(body.get("force")))
    except ym.NotConfigured as e:
        return JSONResponse({"needs_setup": True, "detail": str(e), **st}, status_code=412)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    finally:
        YT_LOCK.release()
    return rec


@app.exception_handler(Exception)
async def _err(_req, exc: Exception):
    return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)
