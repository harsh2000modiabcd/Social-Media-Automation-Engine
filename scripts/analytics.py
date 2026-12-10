"""Self-learning retention loop.

``data/analytics.json`` holds what each video actually did, logged by hand 48h after posting
(from the History view's "Log Performance" bar):

    {"version": 1, "entries": [{"date", "platform", "variant", "views", "avg_viewed",
                                "topic", "category", "hook", "hook_words", "logged_at"}]}

``engine_runner`` reads it back: the Gemini prompt gets the top-retaining angles and hook structures,
and the offline writer gives a small scoring bonus to story categories that retain better than average.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DATA, day_dir, now_ist, read_json, write_json  # noqa: E402

ANALYTICS = DATA / "analytics.json"
PLATFORMS = ("youtube", "instagram", "facebook", "other")
HOOK_STYLE = {"A": "shock number", "B": "fear/loophole question"}


def load() -> dict:
    d = read_json(ANALYTICS, None)
    if not isinstance(d, dict) or not isinstance(d.get("entries"), list):
        d = {"version": 1, "entries": []}
    return d


def init() -> Path:
    if not ANALYTICS.exists():
        write_json(ANALYTICS, {"version": 1, "entries": []})
    return ANALYTICS


def log_entry(date: str, views: int, avg_viewed: float, platform: str = "youtube", variant: str = "A") -> dict:
    """Add or replace the numbers for one video (date + platform + hook variant)."""
    if views < 0 or not (0 <= avg_viewed <= 100):
        raise ValueError("views must be >= 0 and avg % viewed between 0 and 100")
    platform = platform if platform in PLATFORMS else "other"
    variant = "B" if str(variant).upper() == "B" else "A"
    sc = read_json(day_dir(date) / "script.json", {}) or {}
    hook = sc.get("hook_b") if variant == "B" else (sc.get("beats") or {}).get("hook", "")
    entry = {"date": date, "platform": platform, "variant": variant, "views": int(views),
             "avg_viewed": round(float(avg_viewed), 1), "topic": sc.get("topic", ""),
             "category": sc.get("category", ""), "hook": hook or "",
             "hook_words": sc.get("hook_words_b") if variant == "B" else sc.get("hook_words", ""),
             "logged_at": now_ist().isoformat(timespec="seconds")}
    d = load()
    d["entries"] = [e for e in d["entries"]
                    if not (e.get("date") == date and e.get("platform") == platform and e.get("variant") == variant)]
    d["entries"].append(entry)
    d["entries"].sort(key=lambda e: (e["date"], e["platform"], e["variant"]))
    write_json(ANALYTICS, d)
    return entry


def _valid(d: dict | None = None) -> list[dict]:
    return [e for e in (d or load())["entries"] if e.get("views", 0) > 0 and e.get("avg_viewed", 0) > 0]


def score(e: dict) -> float:
    """Retention first; views only break ties (log scale)."""
    return e["avg_viewed"] * (1 + math.log10(max(1, e["views"])) / 6)


def by_date() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in load()["entries"]:
        out.setdefault(e["date"], []).append(e)
    return out


def category_bonus() -> dict[str, float]:
    """Offline-writer scoring bonus (-4..+4) for categories that retain better/worse than average."""
    es = _valid()
    if len(es) < 2:
        return {}
    overall = sum(e["avg_viewed"] for e in es) / len(es)
    cats: dict[str, list[float]] = {}
    for e in es:
        if e.get("category"):
            cats.setdefault(e["category"], []).append(e["avg_viewed"])
    bonus = {}
    for c, v in cats.items():
        weight = min(1.0, len(v) / 2)                       # one data point counts half
        bonus[c] = round(max(-4.0, min(4.0, (sum(v) / len(v) - overall) / 4)) * weight, 2)
    return bonus


def summary(limit: int = 5) -> str:
    """Plain-text block for the Gemini scoring prompt."""
    es = _valid()
    if not es:
        return "(no performance data logged yet — score on the 4 triggers alone)"
    lines = ["Top performers (avg % viewed · views · category · hook style · hook):"]
    for e in sorted(es, key=score, reverse=True)[:limit]:
        lines.append(f"- {e['avg_viewed']:.0f}% · {e['views']:,} views · {e.get('category') or '?'} · "
                     f"Hook {e['variant']} ({HOOK_STYLE[e['variant']]}) · \"{e.get('hook', '')}\" · {e.get('topic', '')}")
    cats: dict[str, list[float]] = {}
    for e in es:
        cats.setdefault(e.get("category") or "?", []).append(e["avg_viewed"])
    lines.append("Average % viewed by story category: " + ", ".join(
        f"{c} {sum(v) / len(v):.0f}% (n={len(v)})" for c, v in sorted(cats.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))))
    hooks = {k: [e["avg_viewed"] for e in es if e["variant"] == k] for k in ("A", "B")}
    if hooks["A"] and hooks["B"]:
        a, b = (sum(hooks[k]) / len(hooks[k]) for k in ("A", "B"))
        better = "A (shock number)" if a >= b else "B (fear/loophole question)"
        lines.append(f"Hook A avg {a:.0f}% vs Hook B avg {b:.0f}% -> hooks built like {better} retain better here.")
    return "\n".join(lines)


if __name__ == "__main__":
    print(init())
    print(summary())
