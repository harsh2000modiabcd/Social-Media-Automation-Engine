"""Optional 1-click YouTube Shorts DRAFT uploader.

Uploads ``final_short.mp4`` (Hook A) or ``final_short_hookB.mp4`` (Hook B) with ``youtube.videos.insert``,
always as ``private`` (default) or ``unlisted`` — never public — so you review it in YouTube Studio first.

Setup (one time):
  1. https://console.cloud.google.com -> create a project -> enable "YouTube Data API v3".
  2. APIs & Services -> OAuth consent screen -> External, add your Google account as a Test user.
  3. Credentials -> Create credentials -> OAuth client ID -> "Desktop app" -> Download JSON.
  4. Save it in the project folder as ``youtube_client_secret.json`` (it is git-ignored).
  5. First upload opens a Google sign-in tab; the token is saved to ``data/youtube_token.json``.

Run standalone:  python scripts/5_youtube_upload.py --date YYYY-MM-DD [--variant A|B] [--privacy unlisted]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA, ROOT, day_dir, env, load_env, log, now_ist, read_json, today_ist, write_json  # noqa: E402

CLIENT_SECRET = ROOT / "youtube_client_secret.json"
TOKEN = DATA / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
PRIVACY = ("private", "unlisted")
VIDEOS = {"A": "final_short.mp4", "B": "final_short_hookB.mp4"}
SETUP_STEPS = [
    "Open console.cloud.google.com, create a project and enable “YouTube Data API v3”.",
    "APIs & Services → OAuth consent screen → External → add your own Google account under Test users.",
    "Credentials → Create credentials → OAuth client ID → Application type “Desktop app” → Download JSON.",
    f"Save that file as {CLIENT_SECRET.name} in the project folder ({ROOT}). It is git-ignored.",
    "Click “Push Draft to YouTube” again: a Google sign-in tab opens once; after that uploads are 1 click.",
]


class NotConfigured(RuntimeError):
    pass


def privacy() -> str:
    p = (env("YOUTUBE_PRIVACY") or "private").strip().lower()
    return p if p in PRIVACY else "private"


def status() -> dict:
    return {"configured": CLIENT_SECRET.exists(), "authorized": TOKEN.exists(), "privacy": privacy(),
            "client_secret_file": CLIENT_SECRET.name, "setup_steps": SETUP_STEPS}


def _credentials(interactive: bool = True):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not CLIENT_SECRET.exists():
        raise NotConfigured(f"{CLIENT_SECRET.name} not found in {ROOT}")
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except Exception as e:
            log(f"  YouTube token refresh failed ({e}); signing in again")
    if not interactive:
        raise NotConfigured("YouTube account not connected yet")
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    log("  opening Google sign-in in your browser (one time)…")
    creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=300,
                                  authorization_prompt_message="Sign in to allow draft uploads: {url}",
                                  success_message="Connected. You can close this tab and go back to the studio.")
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _metadata(date_str: str, variant: str) -> dict:
    out = day_dir(date_str)
    sc = read_json(out / "script.json", {}) or {}
    title = ((sc.get("titles") or [sc.get("topic") or "Aaj ki finance khabar"])[0]).strip()
    if "#shorts" not in title.lower() and len(title) + 8 <= 100:
        title += " #Shorts"
    caption = (out / "caption.txt").read_text(encoding="utf-8").strip() if (out / "caption.txt").exists() else ""
    desc = caption + "\n\nComment 'CHECKLIST' to get today's 1-page PDF.\n\nEducational explainer, not financial advice."
    tags = [t.lstrip("#") for t in sc.get("hashtags", []) if t.strip("#")][:15]
    return {"snippet": {"title": title[:100], "description": desc[:4900], "tags": tags, "categoryId": "27",
                        "defaultLanguage": "hi", "defaultAudioLanguage": "hi"},
            "status": {"privacyStatus": privacy(), "selfDeclaredMadeForKids": False}}


def upload(date_str: str, variant: str = "A", privacy_override: str | None = None, force: bool = False) -> dict:
    """Upload one variant as a private/unlisted draft. Returns the saved record (output/<date>/youtube.json)."""
    load_env()
    variant = "B" if str(variant).upper() == "B" else "A"
    out = day_dir(date_str)
    video = out / VIDEOS[variant]
    if not video.exists():
        raise FileNotFoundError(f"{video.name} not found for {date_str} — render the video first")
    rec_p = out / "youtube.json"
    records = read_json(rec_p, {}) or {}
    if records.get(variant) and not force:
        return {**records[variant], "already": True}
    creds = _credentials(interactive=True)
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    body = _metadata(date_str, variant)
    if privacy_override in PRIVACY:
        body["status"]["privacyStatus"] = privacy_override
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp, retries = None, 0
    log(f"  uploading {video.name} to YouTube as {body['status']['privacyStatus']}…")
    while resp is None:
        try:
            _st, resp = req.next_chunk()
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise RuntimeError(f"YouTube API error {e.resp.status}: {e._get_reason()}") from e
    vid = resp["id"]
    rec = {"video_id": vid, "variant": variant, "file": video.name, "privacy": body["status"]["privacyStatus"],
           "title": body["snippet"]["title"], "url": f"https://youtube.com/shorts/{vid}",
           "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
           "uploaded_at": now_ist().isoformat(timespec="seconds")}
    records[variant] = rec
    write_json(rec_p, records)
    log(f"  YouTube draft ready: {rec['studio_url']}")
    return rec


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    ap.add_argument("--variant", default="A", choices=["A", "B"])
    ap.add_argument("--privacy", default=None, choices=list(PRIVACY))
    ap.add_argument("--force", action="store_true", help="upload again even if this variant was uploaded")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    load_env()
    if a.status:
        print(status())
    else:
        try:
            print(upload(a.date or today_ist(), a.variant, a.privacy, a.force))
        except NotConfigured as e:
            print(f"Not configured: {e}\n" + "\n".join(f"  {i}. {s}" for i, s in enumerate(SETUP_STEPS, 1)))
            sys.exit(2)
