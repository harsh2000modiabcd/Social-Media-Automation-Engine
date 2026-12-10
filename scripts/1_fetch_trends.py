"""Stage 1 — 24h news & trend discovery.

* Google News RSS (``when:1d``) for Indian + global finance, banking, RBI/SEBI,
  market-crash and corporate-scam headlines from the last 24 hours.
* Top 3 trending finance-documentary Shorts from the last 48 hours via yt-dlp
  (gracefully skipped if YouTube blocks or times out).
* Skips anything already covered in ``topic_history.json`` (last 14 days).

Output: ``output/<date>/trends.json``
Run standalone:  python scripts/1_fetch_trends.py [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import calendar
import concurrent.futures as cf
import datetime as dt
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feedparser  # noqa: E402
import requests  # noqa: E402

from common import (TOPIC_HISTORY, clean_headline, day_dir, is_india_story, log, now_ist,  # noqa: E402
                    read_json, similarity, today_ist, write_json)

# India-only: every query is pinned to Indian market context (and the feed to the India edition), and every
# result must pass common.is_india_story — foreign stories (e.g. the Philippine SEC) are never selected.
QUERIES = [
    "RBI", "SEBI", "stock market crash India", "Sensex Nifty fall", "bank fraud India",
    "corporate scam India", "UPI fraud", "loan EMI interest rate India", "income tax India new rule",
    "bank account rule change India", "IPO scam SEBI", "insurance claim rejected India",
    "Sensex global cues sell-off", "FII selling Dalal Street", "bank crisis India depositors",
    "crypto scam India", "gold price India record", "rupee dollar record low", "gold loan RBI",
    "mutual fund SEBI new rule",
]
INDIA_CONTEXT = '(India OR Sensex OR Nifty OR RBI OR SEBI OR "mutual fund")'
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) FinanceDocStudio/1.0"}
HISTORY_DAYS = 14
SIMILARITY_SKIP = 0.45


def _rss_url(q: str) -> str:
    query = f"{q} {INDIA_CONTEXT} when:1d"
    return f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en"


FINANCE_KW = re.compile(
    r"\brbi\b|\bsebi\b|\bbank|\bloans?\b|\bemis?\b|interest|\brepo\b|\brates?\b|\btax|\bgst\b|\bupi\b|scam|fraud|"
    r"\bloot|ponzi|sensex|nifty|\bstocks?\b|\bshares?\b|\bmarkets?\b|\bipo|mutual fund|\bsip\b|crore|lakh|₹|"
    r"\brs\.?\s?\d|rupee|\bgold\b|crypto|bitcoin|insurance|pension|epfo|\bpf\b|salary|deposit|\bfd\b|credit card|"
    r"inflation|economy|\bgdp\b|\bfed\b|recession|crash|default|penalty|\bed\b|investor|wealth|savings|\bprices?\b|"
    r"\bfined?\b|loophole|charges|\bfees?\b",
    re.I,
)


HINDI_FIN = re.compile(r"पैसा|पैसे|बैंक|शेयर|सोना|घोटाला|लोन|टैक्स|रुपय|रुपए|बाजार|निवेश|ठगी|फ्रॉड|आरबीआई|सेबी|scam|paisa", re.I)


def relevance(title: str) -> int:
    return len(FINANCE_KW.findall(title))


def _fetch_query(q: str) -> list[dict]:
    feed = None
    for attempt in range(4):
        try:
            r = requests.get(_rss_url(q), headers=UA, timeout=15)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1) + random.random())
                continue
            r.raise_for_status()
            feed = feedparser.parse(r.content)
            break
        except Exception as e:  # network hiccup for one query must not kill the stage
            if attempt == 3:
                log(f"  RSS '{q}' failed: {e}")
            time.sleep(1.5 * (attempt + 1))
    if feed is None:
        return []
    cutoff = time.time() - 24 * 3600
    items = []
    for e in feed.entries:
        pub = getattr(e, "published_parsed", None)
        ts = calendar.timegm(pub) if pub else time.time()
        if ts < cutoff:
            continue
        head, src = clean_headline(e.get("title", ""))
        if not src:
            src = getattr(getattr(e, "source", None), "title", "") or ""
        items.append({
            "title": head,
            "source": src,
            "link": e.get("link", ""),
            "published": dt.datetime.utcfromtimestamp(ts).replace(tzinfo=dt.timezone.utc).isoformat(),
            "query": q,
        })
    return items


def fetch_news() -> list[dict]:
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        results = list(ex.map(_fetch_query, QUERIES))
    merged: list[dict] = []
    seen: set[str] = set()
    foreign: list[str] = []
    for batch in results:
        for it in batch:
            key = re.sub(r"[^a-z0-9]", "", it["title"].lower())[:80]
            if key in seen or relevance(it["title"]) == 0:
                continue
            seen.add(key)
            if not is_india_story(it["title"], it["source"]):
                foreign.append(f"{it['title']} ({it['source']})")
                continue
            merged.append(it)
    if foreign:
        log(f"  India filter: dropped {len(foreign)} non-India / social-media headlines "
            f"(e.g. {foreign[0][:90]})")
    # most finance-relevant first, then freshest
    merged.sort(key=lambda x: (min(relevance(x["title"]), 4), x["published"]), reverse=True)
    deduped: list[dict] = []
    for it in merged:
        if len(deduped) >= 120:
            break
        if any(similarity(it["title"], m["title"]) > 0.6 for m in deduped):
            continue
        it["relevance"] = relevance(it["title"])
        deduped.append(it)
    return deduped


def fetch_youtube_trends(limit: int = 3, budget_s: int = 75) -> list[dict]:
    """Top finance documentary Shorts uploaded in the last 48h, by views."""
    try:
        import yt_dlp
    except Exception:
        return []

    # YouTube search filters: EgIIAg== -> uploaded today (<24h), EgIIAw== -> this week (verified to 48h below)
    queries = ("finance documentary shorts india", "scam explained shorts hindi", "stock market news shorts india",
               "rbi sebi news shorts")

    def _entry(e: dict, upload_date: str = "") -> dict:
        return {"title": e.get("title", ""), "channel": e.get("channel") or e.get("uploader", ""),
                "views": int(e.get("view_count") or 0), "upload_date": upload_date or e.get("upload_date", ""),
                "url": f"https://www.youtube.com/shorts/{e['id']}"}

    def _work() -> list[dict]:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
                "socket_timeout": 15, "playlistend": 15}
        today: dict[str, dict] = {}
        week: dict[str, dict] = {}
        with yt_dlp.YoutubeDL(opts) as ydl:
            for q in queries:
                for sp, bucket in (("EgIIAg%3D%3D", today), ("EgIIAw%3D%3D", week)):
                    url = f"https://www.youtube.com/results?search_query={quote_plus(q)}&sp={sp}"
                    try:
                        res = ydl.extract_info(url, download=False) or {}
                    except Exception:
                        continue
                    for e in res.get("entries") or []:
                        if e and e.get("id") and 0 < (e.get("duration") or 0) <= 180:
                            bucket.setdefault(e["id"], e)
        is_fin = lambda e: relevance(e.get("title") or "") > 0 or HINDI_FIN.search(e.get("title") or "")  # noqa: E731
        today = {k: e for k, e in today.items() if is_fin(e)}
        week = {k: e for k, e in week.items() if is_fin(e)}
        found = [_entry(e, dt.datetime.utcnow().strftime("%Y%m%d")) for e in today.values()]
        # "This week" results only count if they were uploaded inside the 48h window.
        cutoff = (dt.datetime.utcnow() - dt.timedelta(hours=48)).strftime("%Y%m%d")
        extra = sorted((e for k, e in week.items() if k not in today), key=lambda e: e.get("view_count") or 0,
                       reverse=True)[:5]
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True,
                               "socket_timeout": 15}) as ydl:
            for e in extra:
                try:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={e['id']}", download=False)
                except Exception:
                    continue
                if (info.get("upload_date") or "0") >= cutoff:
                    found.append(_entry({**e, "view_count": info.get("view_count") or e.get("view_count")},
                                        info.get("upload_date", "")))
        found.sort(key=lambda x: x["views"], reverse=True)
        return found[:limit]

    ex = cf.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(_work)
    try:
        return fut.result(timeout=budget_s)
    except Exception as e:
        log(f"  yt-dlp trends skipped ({type(e).__name__})")
        return []
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def load_history(exclude_date: str | None = None) -> list[dict]:
    hist = read_json(TOPIC_HISTORY, []) or []
    cutoff = (now_ist() - dt.timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    return [h for h in hist if h.get("date", "") >= cutoff and h.get("date") != exclude_date]


def record_topic(date_str: str, topic: str, headline: str) -> None:
    hist = read_json(TOPIC_HISTORY, []) or []
    cutoff = (now_ist() - dt.timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    hist = [h for h in hist if h.get("date", "") >= cutoff and h.get("date") != date_str]
    hist.append({"date": date_str, "topic": topic, "headline": headline})
    hist.sort(key=lambda h: h["date"])
    write_json(TOPIC_HISTORY, hist)


def run(date_str: str | None = None) -> dict:
    date_str = date_str or today_ist()
    out = day_dir(date_str)
    log("Stage 1: fetching last-24h finance headlines (Google News RSS)…")
    news = fetch_news()
    log(f"  {len(news)} unique headlines in the last 24h")
    history = load_history(exclude_date=date_str)
    fresh, skipped = [], []
    for it in news:
        hit = next((h for h in history
                    if max(similarity(it["title"], h.get("headline", "")),
                           similarity(it["title"], h.get("topic", ""))) >= SIMILARITY_SKIP), None)
        (skipped if hit else fresh).append(it)
    log(f"  {len(skipped)} skipped as already covered in last {HISTORY_DAYS} days")
    log("Stage 1: checking trending finance Shorts (last 48h) via yt-dlp…")
    yt = fetch_youtube_trends()
    log(f"  {len(yt)} trending Shorts found")
    data = {
        "date": date_str,
        "fetched_at": now_ist().isoformat(timespec="seconds"),
        "headlines": fresh[:60],
        "skipped_duplicates": [s["title"] for s in skipped][:30],
        "youtube_trending": yt,
        "history": history,
    }
    write_json(out / "trends.json", data)
    return data


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    a = ap.parse_args()
    d = run(a.date)
    for h in d["headlines"][:10]:
        print("-", h["title"], f"({h['source']})")
