"""Stage 2 — 4-trigger viral scoring + open-loop Hinglish script + metadata.

Scores every fresh headline on (1) Direct Pocket Impact, (2) Hidden Scam/Loophole,
(3) Shocking ₹/% Contrast and (4) Urgency, picks ONE story and writes a
120–135 word (<= 850 char, measured on the TTS text) Roman-script Hinglish
explainer of how that story actually works, in a 4-beat retention structure:

    0–3s   Shock / paradox hook
    3–12s  Curiosity open loop (answer withheld till the end)
    12–48s 3-step escalating evidence (visual reset every 2.5s)
    48–58s Payoff twist (no like/subscribe outro)

Uses Gemini (``gemini-2.5-flash``) with exponential-backoff retries and an
on-disk response cache. Without a GEMINI_API_KEY it falls back to a
one-story offline explainer (scripts/explainers.py). Scripts that read headlines
out, contain dates, truncated sentences or template filler are rejected.

Outputs: ``output/<date>/script.json``, ``script.txt``, ``metadata.md``
Run standalone:  python scripts/engine_runner.py [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analytics as A  # noqa: E402
import explainers as E  # noqa: E402
from common import (CACHE, MAX_SCRIPT_CHARS, day_dir, env, load_env, log, read_json,  # noqa: E402
                    similarity, today_ist, tts_normalize, word_count, write_json)

MIN_WORDS, MAX_WORDS = 120, 135
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-flash-latest"]
DEFAULT_HASHTAGS = ["#FinanceNews", "#PaisaKiBaat", "#StockMarketIndia", "#ScamAlert", "#PersonalFinance",
                    "#MoneyTips", "#IndianEconomy", "#RBI", "#SEBI", "#Shorts"]
CARD_TYPES = {"stat", "chart", "headline", "contrast", "question", "checklist", "quote", "breakdown", "action"}


def _load_stage1():
    spec = importlib.util.spec_from_file_location("fetch_trends", Path(__file__).with_name("1_fetch_trends.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ====================================================================== Gemini
def _gemini_call(prompt: str, temperature: float = 0.85) -> str:
    from google import genai
    from google.genai import types

    key = env("GEMINI_API_KEY")
    model_pref = env("GEMINI_MODEL")
    models = ([model_pref] if model_pref else []) + [m for m in GEMINI_MODELS if m != model_pref]
    cache_dir = CACHE / "gemini"
    cache_dir.mkdir(parents=True, exist_ok=True)
    ckey = hashlib.sha256((models[0] + "|" + str(temperature) + "|" + prompt).encode("utf-8")).hexdigest()[:32]
    cfile = cache_dir / f"{ckey}.json"
    if cfile.exists():
        log("  Gemini: cache hit (no API call)")
        return json.loads(cfile.read_text(encoding="utf-8"))["text"]

    client = genai.Client(api_key=key)
    last_err: Exception | None = None
    for model in models:
        delay = 2.0
        for attempt in range(1, 6):
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=temperature,
                                                       response_mime_type="application/json"),
                )
                text = (resp.text or "").strip()
                if not text:
                    raise RuntimeError("empty response")
                cfile.write_text(json.dumps({"model": model, "text": text}, ensure_ascii=False), encoding="utf-8")
                return text
            except Exception as e:  # 429 / 503 / transient network
                last_err = e
                msg = str(e).lower()
                if "not found" in msg or "404" in msg or "is not supported" in msg:
                    log(f"  Gemini model {model} unavailable, trying next")
                    break
                if "api key" in msg and ("invalid" in msg or "not valid" in msg):
                    raise RuntimeError("GEMINI_API_KEY is invalid") from e
                wait = delay + random.uniform(0, 1.0)
                log(f"  Gemini attempt {attempt}/5 failed ({type(e).__name__}: {str(e)[:120]}); retry in {wait:.1f}s")
                time.sleep(wait)
                delay = min(delay * 2, 40)
    raise RuntimeError(f"Gemini failed after retries: {last_err}")


def _parse_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


PROMPT = """You are the head writer of a viral Indian finance-explainer Shorts channel
(dark "evidence board" style, like a 60-second investigative documentary).

TODAY (IST): {date}

LAST-24H HEADLINES (index | headline | source):
{headlines}

TRENDING FINANCE SHORTS (last 48h, for format inspiration only — do not copy):
{yt}

ALREADY COVERED IN LAST 14 DAYS (never pick these again):
{history}

WHAT HAS RETAINED THIS AUDIENCE BEST (from analytics.json, logged 48h after posting; favour similar angles
and hook structures when the story is equally strong, never at the cost of facts):
{performance}

TASK 1 — SCORE. Score the most promising headlines (up to 10) from 0-10 on 4 viral triggers:
  pocket  = Direct Pocket Impact (EMI, salary, savings, tax, UPI, bank account, prices)
  scam    = Hidden Scam / Loophole (fraud, mis-selling, hidden charges, regulatory crackdown)
  contrast= Shocking ₹ / % contrast (big numbers, before-vs-after, small vs huge)
  urgency = Urgency (deadline, new rule from date, happening right now)
Pick ONE single story (highest total). The whole video is about that ONE story only.

TASK 2 — EXPLAIN IT. Write a conversational HINGLISH voiceover in ROMAN script (Hindi words in English
letters, e.g. "Aapka paisa safe hai?"), addressed to "aap", that explains HOW this story actually works:
the mechanism, cause -> effect, who pays and why, with real numbers. A simple worked example is allowed
only if framed as "maan lijiye ..." and the arithmetic is correct.
STRICT LIMITS: total {min_w}-{max_w} words AND at most {max_c} characters including spaces.
  hook      (0-3s, 6-10 words): HOOK A = a SHOCK NUMBER about THIS story (a real ₹ / % figure). No greetings.
  open_loop (3-12s, 15-25 words): the burning question about this story; promise the answer at the END.
  evidence  (12-48s): exactly 3 steps, 20-28 words each, escalating:
            (1) how it works, (2) the numbers / who pays, (3) the hidden consequence most people miss.
  payoff    (48-58s, 18-28 words): answer the open loop with a genuine twist + ONE concrete action the
            viewer can take today. NO "like", "subscribe", "follow" or "comment".
Write money as ₹ with digits (₹2,500 crore), percentages as digits with %. Short punchy sentences.

HARD BANS (the script is rejected if any of these appear):
  * Never read a headline out. Do not copy more than 4 consecutive words from any headline.
  * No dates in the narration ("9 December", "Dec 8", "8/12").
  * No truncated sentences ending in "while.", "and.", "after." and similar.
  * No template filler: "Is kahani ka sabse bada sach", "Saboot number ek/do/teen",
    "Sabse bada risk aapki chuppi hai", "Pehle teen saboot dekhiye".
  * No other news stories, not even as side examples.

FACT RULES: only facts from the chosen headline, or long-established public facts (e.g. DICGC insures
₹5 lakh per depositor per bank; India's cyber-fraud helpline is 1930). NEVER invent statistics. If a
number is unknown, describe it qualitatively.

TASK 3 — VISUAL CARDS about the SAME story (one card per ~2.5 seconds of narration). Card types:
  {{"type":"headline","text":"the chosen headline, cleaned: no dates, no 'Report:' labels","source":"source name"}}
  {{"type":"stat","value":"₹2,500 Cr","label":"what this number means","tone":"gold|pink"}}
  {{"type":"breakdown","title":"HOW IT WORKS","points":["...","...","..."]}}
  {{"type":"action","title":"WHAT TO DO","steps":["...","...","..."]}}
  {{"type":"contrast","left_label":"...","left_value":"...","right_label":"...","right_value":"..."}}
  {{"type":"chart","title":"...","tone":"gold|pink",
    "chart_data":{{"type":"line|bar","labels":["A","B","C"],"values":[1,2,3],"unit":"₹ Cr|%|₹"}}}}
     -> rendered as an ANIMATED chart (bars grow / line draws across the beat). Use only when the story has
        2-6 real comparable numbers (before/after, trend, worked example). Any stat card may also carry
        "chart_data" to animate its number.
  {{"type":"question","text":"short burning question"}}
Rotate in this rhythm: newspaper cutout (headline) -> big number (stat) -> 3-point breakdown -> action or
contrast. NO "quote" cards. Never put narration sentences on a card. Card text must be short
(value <= 18 chars, labels/points <= 40 chars). tone gold = money/gain, pink = scam/loss.
Provide: open_loop 3 cards, evidence 3 lists of 3-4 cards each, payoff 3 cards ending on an "action" card.

TASK 4 — PACKAGING.
  hook_b: HOOK B for A/B testing = a FEAR / LOOPHOLE QUESTION about the same story, 6-10 words, ~3 seconds
          (e.g. "Aapka girvi sona bhi fraud ho sakta hai?"). It replaces only the first 3 seconds.
  hook_words_b: 3-word thumbnail text for Hook B, uppercase.
  hook_words: the 3-word SHOCK hook for the thumbnail, uppercase, max 22 chars (e.g. "₹40,000 CR GAYAB").
  titles: 3 YouTube Shorts titles about this one story, each under 55 characters, no clickbait lies.
  caption_hook: 1-line scroll-stopper for Instagram/Facebook.
  takeaways: 3 short bullet takeaways.
  comment_trigger: ONE polarizing word viewers comment (e.g. "SCAM", "LOOT", "SAHI").
  hashtags: exactly 6 targeted hashtags.
  pink_words: words from your script to highlight pink (scam/loss words).

Return ONLY JSON with this exact shape:
{{
 "scores":[{{"index":0,"pocket":0,"scam":0,"contrast":0,"urgency":0,"total":0,"why":"..."}}],
 "chosen_index":0,
 "topic":"3-6 word topic label",
 "hook_words":"...",
 "hook_b":"...",
 "hook_words_b":"...",
 "beats":{{"hook":"...","open_loop":"...","evidence":["...","...","..."],"payoff":"..."}},
 "cards":{{"open_loop":[...],"evidence":[[...],[...],[...]],"payoff":[...]}},
 "titles":["...","...","..."],
 "caption_hook":"...",
 "takeaways":["...","...","..."],
 "comment_trigger":"...",
 "hashtags":["#...","#...","#...","#...","#...","#..."],
 "pink_words":["..."]
}}"""

REPAIR = """Your previous JSON was rejected: {problems}
Rewrite the "beats" (and fix any cards that break the rules) so that the script explains the SAME single
story in plain Hinglish, is {min_w}-{max_w} words and at most {max_c} characters (currently {words} words,
{chars} characters), copies no headline phrases, has no dates, no truncated sentences and no template
filler. Keep the same facts. Return the FULL JSON object again in the same shape.

Previous JSON:
{prev}"""

BANNED_PHRASES = ["is kahani ka sabse bada sach", "saboot number", "sabse bada risk", "aapki chuppi",
                  "pehle teen saboot", "subscribe", "like karo", "like kijiye", "follow karo", "follow kijiye"]
DANGLING_END = re.compile(r"\b(?:while|and|after|as|with|of|to|the|for|amid|but|or)\s*[.!?]", re.I)


def _join_beats(b: dict) -> str:
    parts = [b.get("hook", ""), b.get("open_loop", "")] + list(b.get("evidence", [])) + [b.get("payoff", "")]
    return re.sub(r"\s+", " ", " ".join(p.strip() for p in parts if p and p.strip())).strip()


def _ngrams(text: str, n: int = 5) -> set[str]:
    w = re.findall(r"[a-z0-9₹%.]+", (text or "").lower())
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}


def verbatim_hits(script: str, heads: list[dict]) -> list[str]:
    """Phrases of 5+ consecutive words copied from any headline."""
    grams = _ngrams(script)
    hits: list[str] = []
    for h in heads:
        hits += sorted(grams & _ngrams(h.get("title", "")))
    return hits[:5]


def script_problems(beats: dict, heads: list[dict]) -> list[str]:
    probs = []
    if (not beats.get("hook") or not beats.get("open_loop") or not beats.get("payoff")
            or len(beats.get("evidence") or []) != 3):
        probs.append("beats missing or evidence is not exactly 3 steps")
    s = _join_beats(beats)
    wc, cc = word_count(s), len(tts_normalize(s))
    if wc < MIN_WORDS or wc > MAX_WORDS:
        probs.append(f"word count {wc} not in {MIN_WORDS}-{MAX_WORDS}")
    if cc > MAX_SCRIPT_CHARS:
        probs.append(f"{cc} characters > {MAX_SCRIPT_CHARS}")
    low = s.lower()
    for ph in BANNED_PHRASES:
        if ph in low:
            probs.append(f'banned phrase "{ph}"')
    if E.DATE_RE.search(s):
        probs.append(f'date in narration "{E.DATE_RE.search(s).group(0)}"')
    m = DANGLING_END.search(s)
    if m:
        probs.append(f'truncated sentence ending "{m.group(0)}"')
    hits = verbatim_hits(s, heads)
    if hits:
        probs.append("copied headline wording: " + "; ".join(f'"{h}"' for h in hits[:3]))
    return probs


def gemini_write(date_str: str, trends: dict) -> dict:
    heads = trends["headlines"][:40]
    lines = "\n".join(f"{i} | {h['title']} | {h['source']}" for i, h in enumerate(heads))
    yt = "\n".join(f"- {v['title']} ({v['views']:,} views)" for v in trends.get("youtube_trending", [])) or "(none)"
    hist = "\n".join(f"- {h['date']}: {h.get('topic','')} — {h.get('headline','')}" for h in trends.get("history", [])) or "(none)"
    prompt = PROMPT.format(date=date_str, headlines=lines, yt=yt, history=hist, performance=A.summary(),
                           min_w=MIN_WORDS, max_w=MAX_WORDS, max_c=MAX_SCRIPT_CHARS)
    d = _parse_json(_gemini_call(prompt))
    probs = script_problems(d.get("beats") or {}, heads)
    for attempt in range(2):
        if not probs:
            break
        s = _join_beats(d.get("beats") or {})
        log(f"  Script rejected ({'; '.join(probs)}) — asking Gemini to rewrite (try {attempt + 1}/2)")
        rp = REPAIR.format(problems="; ".join(probs), min_w=MIN_WORDS, max_w=MAX_WORDS, max_c=MAX_SCRIPT_CHARS,
                           words=word_count(s), chars=len(s), prev=json.dumps(d, ensure_ascii=False))
        try:
            d = _parse_json(_gemini_call(rp, temperature=0.4))
        except Exception as e:
            log(f"  repair failed: {e}")
            break
        probs = script_problems(d.get("beats") or {}, heads)
    # Length issues are trimmed later; quality issues (copied headlines, dates, filler) are not acceptable.
    serious = [p for p in probs if not p.startswith(("word count", "characters")) and "characters >" not in p]
    if serious:
        raise RuntimeError("Gemini script still breaks the rules: " + "; ".join(serious))
    idx = d.get("chosen_index", 0)
    idx = idx if isinstance(idx, int) and 0 <= idx < len(heads) else 0
    d["headline"] = heads[idx]["title"] if heads else d.get("topic", "")
    d["source"] = heads[idx]["source"] if heads else ""
    d["category"] = E.categorize(d["headline"])
    d["engine"] = "gemini"
    return d


# ====================================================================== offline (one-story explainers)
NUM_RE = re.compile(
    r"(?:₹|rs\.?\s?|inr\s?|\$)\s?[\d][\d,]*(?:\.\d+)?\s?(?:lakh crore|crore|lakh|cr|bn|billion|million|trillion|k)?"
    r"|[\d][\d,]*(?:\.\d+)?\s?(?:%|per ?cent|lakh crore|crore|lakh|billion|million|trillion|bps|basis points)",
    re.I,
)
TRIGGERS = {
    "pocket": r"emi|loan|salary|tax|upi|bank account|savings|deposit|\bfd\b|interest|price|petrol|gold|rupee|insurance|"
              r"pension|\bpf\b|epfo|credit card|atm|charges|fee|gst|home loan|repo",
    "scam": r"scam|fraud|loophole|hidden|probe|raid|penalty|ban|ponzi|insider|manipulat|\bed\b|cbi|cheat|fake|"
            r"mis-?sell|default|siphon|arrest|crackdown|sebi order|bars",
    "contrast": r"record|highest|lowest|biggest|crash|plunge|surge|soar|wipe",
    "urgency": r"today|from (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d)|deadline|new rule|last date|"
               r"effective|immediately|warn|alert|breaking|tomorrow|now|this week",
}


def heuristic_scores(heads: list[dict]) -> list[dict]:
    out = []
    for i, h in enumerate(heads):
        t = h["title"].lower()
        sc = {k: min(10, 3 * len(re.findall(p, t))) for k, p in TRIGGERS.items()}
        sc["contrast"] = min(10, sc["contrast"] + (4 if NUM_RE.search(h["title"]) else 0))
        sc["total"] = sum(sc.values())
        out.append({"index": i, **sc, "why": "keyword heuristic (offline mode)"})
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


def offline_write(date_str: str, trends: dict) -> dict:
    heads = trends["headlines"][:60]
    if not heads:
        raise RuntimeError("No fresh headlines found in the last 24h (check internet connection).")
    scores = heuristic_scores(heads)
    recent = sorted(trends.get("history", []), key=lambda h: h.get("date", ""), reverse=True)[:2]
    recent_cats = {E.categorize(h.get("headline", "")) for h in recent}
    learned = A.category_bonus()          # analytics.json: categories that retained better get a nudge
    if learned:
        log("  learned category bonus from analytics.json: "
            + ", ".join(f"{k} {v:+.1f}" for k, v in sorted(learned.items(), key=lambda kv: -kv[1])))
    for sc in scores:
        title = heads[sc["index"]]["title"]
        cat = E.categorize(title)
        f = E.extract_facts(title)
        has_num = bool(f["money"] or f["change"] or f["points"])
        # explainable story with a real number wins; avoid repeating yesterday's kind of story
        sc["category"] = cat
        sc["pick"] = (sc["total"] + (8 if cat != "generic" else 0) + (3 if has_num else 0)
                      - (5 if cat in recent_cats else 0) + learned.get(cat, 0.0))
        sc["why"] = f"keyword heuristic (offline) · {cat}"
    best = max(scores, key=lambda x: x["pick"])
    main = heads[best["index"]]
    x = E.build(best["category"], main["title"], main["source"])
    beats = {"hook": x["hook"], "open_loop": x["open_loop"], "evidence": list(x["evidence"]), "payoff": x["payoff"]}
    for extra in x.get("pad", []):
        if word_count(_join_beats(beats)) >= MIN_WORDS:
            break
        beats["evidence"][1] = beats["evidence"][1].rstrip() + " " + extra
    return {
        "engine": "offline",
        "category": best["category"],
        "scores": sorted(scores, key=lambda s: s["pick"], reverse=True)[:10],
        "chosen_index": best["index"],
        "topic": x["topic"],
        "headline": main["title"],
        "source": main["source"],
        "hook_words": x["hook_words"],
        "hook_b": x["hook_b"],
        "hook_words_b": x["hook_words_b"],
        "beats": beats,
        "cards": x["cards"],
        "titles": x["titles"],
        "caption_hook": x["caption_hook"],
        "takeaways": x["takeaways"],
        "comment_trigger": x["trigger"],
        "hashtags": x["tags"],
        "pink_words": [],
    }


# ====================================================================== normalise + save
def _fit_beats(beats: dict) -> dict:
    """Last-resort hard enforcement of <=135 words and <=850 characters."""
    beats = json.loads(json.dumps(beats))
    for _ in range(200):
        s = _join_beats(beats)
        if len(tts_normalize(s)) <= MAX_SCRIPT_CHARS and word_count(s) <= MAX_WORDS:
            break
        i = max(range(3), key=lambda k: len(beats["evidence"][k]))
        words = beats["evidence"][i].split()
        if len(words) <= 6:
            break
        new = " ".join(words[:-1]).rstrip(",;:—-")
        if not new.endswith((".", "?", "!")):
            new += "."
        beats["evidence"][i] = new
    return beats


def _clean_card(c: dict) -> dict | None:
    if not isinstance(c, dict) or c.get("type") not in CARD_TYPES:
        return None
    if c["type"] == "headline":
        c["text"] = E.clean_display_headline(str(c.get("text", "")))
        if not c["text"]:
            return None
    if c["type"] in ("breakdown", "action", "checklist"):
        key = {"breakdown": "points", "action": "steps", "checklist": "items"}[c["type"]]
        items = [str(i).strip() for i in (c.get(key) or c.get("items") or c.get("points") or c.get("steps") or [])
                 if str(i).strip()][:3]
        if len(items) < 2:
            return None
        c[key] = items
    if "chart_data" in c:                       # optional motion-chart payload on any card
        cd = c.get("chart_data")
        try:
            vals = [float(v) for v in cd.get("values", [])]
            labels = [str(x) for x in cd.get("labels", [])]
            ok = 2 <= len(vals) <= 6 and len(vals) == len(labels)
        except Exception:
            ok = False
        if ok:
            notes = cd.get("notes") if isinstance(cd.get("notes"), dict) else {}
            notes = {str(k): str(v)[:18] for k, v in notes.items() if str(k).isdigit() and int(k) < len(vals)}
            c["chart_data"] = {"type": "line" if str(cd.get("type")).lower() == "line" else "bar",
                               "labels": labels, "values": vals, "unit": str(cd.get("unit") or "")}
            if notes:
                c["chart_data"]["notes"] = notes
        else:
            c.pop("chart_data", None)
    if c["type"] == "chart" and "chart_data" not in c:
        try:
            vals = [float(v) for v in c.get("values", [])]
            labels = [str(x) for x in c.get("labels", [])]
            if len(vals) < 2 or len(vals) != len(labels):
                return None
            c["values"], c["labels"] = vals, labels
        except Exception:
            return None
    return c


def _story_cards(cards: dict, d: dict, script: str) -> dict:
    """Keep only cards about the chosen story; drop quote cards that repeat a cutout or the narration."""
    story = d.get("headline", "")
    cut_texts = [story] + [c.get("text", "") for grp in [cards["open_loop"], cards["payoff"], *cards["evidence"]]
                           for c in grp if c.get("type") == "headline"]
    sentences = [x.strip().lower() for x in re.split(r"(?<=[.!?])\s+", script) if x.strip()]

    def ok(c: dict) -> bool:
        if c["type"] == "headline" and story and similarity(c["text"], E.clean_display_headline(story)) < 0.5:
            return False                                   # another news story — not allowed
        if c["type"] == "quote":
            t = str(c.get("text", ""))
            if any(similarity(t, x) >= 0.4 for x in cut_texts) or t.strip().lower() in sentences:
                return False
        return True

    seen: set[str] = set()

    def once(c: dict) -> bool:
        """Every card layout is shown once per video: later copies (in any beat) are dropped."""
        k = json.dumps(c, sort_keys=True, ensure_ascii=False)
        if k in seen:
            return False
        seen.add(k)
        return True

    out = {"open_loop": [c for c in cards["open_loop"] if ok(c) and once(c)],
           "evidence": [[c for c in g if ok(c) and once(c)] for g in cards["evidence"]],
           "payoff": [c for c in cards["payoff"] if ok(c) and once(c)]}
    total = len(out["open_loop"]) + len(out["payoff"]) + sum(len(g) for g in out["evidence"])
    if total < 6 and story:                                # too thin -> use the explainer deck for this story
        out = E.build(d.get("category") or E.categorize(story), story, d.get("source", ""))["cards"]
    return out


HOOK_MAX_WORDS = 11            # ~3 seconds of narration
LEAD_MAGNET_WORD = "CHECKLIST"
LEAD_MAGNET_LINE = f"Comment '{LEAD_MAGNET_WORD}' to get today's 1-page PDF 📄"


def split_hook(hook: str, open_loop: str, max_words: int = HOOK_MAX_WORDS) -> tuple[str, str]:
    """Keep the opening hook to ~3s: cut at the last clause break within the first `max_words` words and
    carry the rest into the open loop (no words are lost, so the 120-135 word count is unchanged)."""
    w = hook.split()
    if len(w) <= max_words:
        return hook, open_loop
    for i in range(min(len(w) - 2, max_words - 1), 2, -1):
        if w[i][-1:] in ",;:.!?—":
            head = " ".join(w[:i + 1]).rstrip(",;:—")
            head += "" if head[-1:] in ".!?" else "."
            rest = " ".join(w[i + 1:])
            rest = rest[:1].upper() + rest[1:]
            return head, (rest + " " + open_loop).strip()
    return hook, open_loop


def finalize(d: dict, date_str: str) -> dict:
    beats = d.get("beats") or {}
    ev = list(beats.get("evidence") or [])
    while len(ev) < 3:
        ev.append("")
    beats = {"hook": str(beats.get("hook", "")).strip(), "open_loop": str(beats.get("open_loop", "")).strip(),
             "evidence": [str(e).strip() for e in ev[:3]], "payoff": str(beats.get("payoff", "")).strip()}
    beats["hook"], beats["open_loop"] = split_hook(beats["hook"], beats["open_loop"])
    category = d.get("category") or E.categorize(d.get("headline", ""))
    fb_hook, fb_words = E.HOOK_B.get(category, E.HOOK_B["generic"])
    hook_b = re.sub(r"\s+", " ", str(d.get("hook_b") or fb_hook)).strip()
    if len(hook_b.split()) > HOOK_MAX_WORDS + 1 or hook_b.lower() == beats["hook"].lower():
        hook_b = fb_hook
    hook_words_b = " ".join(str(d.get("hook_words_b") or fb_words).upper().split()[:3])
    beats = _fit_beats(beats)
    script = _join_beats(beats)
    cards_in = d.get("cards") or {}
    ev_cards = cards_in.get("evidence") or [[], [], []]
    ev_cards = [list(filter(None, map(_clean_card, (ev_cards[i] if i < len(ev_cards) else []))))
                for i in range(3)]
    cards = {
        "open_loop": list(filter(None, map(_clean_card, cards_in.get("open_loop") or []))),
        "evidence": ev_cards,
        "payoff": list(filter(None, map(_clean_card, cards_in.get("payoff") or []))),
    }
    cards = _story_cards(cards, d, script)
    titles = [t.strip() for t in (d.get("titles") or []) if t and t.strip()][:3]
    titles = [t if len(t) < 55 else t[:54].rsplit(" ", 1)[0] for t in titles]
    while len(titles) < 3:
        titles.append((d.get("topic") or "Aaj ki finance khabar")[:54])
    tags = []
    for t in list(d.get("hashtags") or []) + DEFAULT_HASHTAGS:
        t = "#" + re.sub(r"[^0-9A-Za-z_]", "", str(t))
        if len(t) > 2 and t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    tags = tags[:6]
    hook_words = re.sub(r"\s+", " ", str(d.get("hook_words") or "PAISA KHATRE MEIN")).strip().upper()
    hw = hook_words.split()
    if len(hw) > 3:
        hook_words = " ".join(hw[:3])
    trig = re.sub(r"[^A-Za-z0-9]", "", str(d.get("comment_trigger") or "SCAM")).upper() or "SCAM"
    return {
        "date": date_str,
        "engine": d.get("engine", "gemini"),
        "topic": d.get("topic", ""),
        "category": category,
        "headline": d.get("headline", ""),
        "source": d.get("source", ""),
        "scores": d.get("scores", [])[:10],
        "hook_words": hook_words,
        "hook_b": hook_b,                    # A/B test: Hook A = beats.hook (shock number), Hook B = fear question
        "hook_words_b": hook_words_b,
        "beats": beats,
        "script": script,
        "word_count": word_count(script),
        "char_count": len(script),
        "cards": cards,
        "titles": titles,
        "caption_hook": str(d.get("caption_hook", "")).strip(),
        "takeaways": [str(x).strip() for x in (d.get("takeaways") or [])][:3],
        "comment_trigger": trig,
        "hashtags": tags,
        "pink_words": [str(w).lower() for w in (d.get("pink_words") or [])][:40],
        "approved": False,
    }


def caption_text(s: dict) -> str:
    bullets = "\n".join(f"• {t}" for t in s.get("takeaways", []))
    return (f"{s.get('caption_hook', '')}\n\n{bullets}\n\n"
            f"Comment karo 👉 \"{s.get('comment_trigger', 'SCAM')}\" — aap kis side ho?\n\n"
            + " ".join(s.get("hashtags", [])))


def write_metadata(date_str: str, s: dict) -> Path:
    out = day_dir(date_str)
    md = [f"# {date_str} — {s.get('topic', '')}", "",
          f"**Story:** {s.get('headline', '')} ({s.get('source', '')})", f"**Engine:** {s.get('engine')}",
          f"**Script:** {s.get('word_count')} words / {s.get('char_count')} chars", "",
          "## YouTube Shorts Titles (<55 chars)"]
    md += [f"{i}. {t}  _({len(t)} chars)_" for i, t in enumerate(s.get("titles", []), 1)]
    md += ["", "## Instagram / Facebook Caption", "", caption_text(s), "",
           "## Hashtags (6)", "", " ".join(s.get("hashtags", [])), "",
           "## Cover Hook", "", s.get("hook_words", ""), "",
           "## A/B Hook Test (first 3 seconds only)", "",
           f"- **Hook A · shock number** → `final_short.mp4`: {(s.get('beats') or {}).get('hook', '')}"
           f"  _(cover: {s.get('hook_words', '')})_",
           f"- **Hook B · fear/loophole question** → `final_short_hookB.mp4`: {s.get('hook_b', '')}"
           f"  _(cover: {s.get('hook_words_b', '')})_",
           "- Post A on one platform and B on the other, then log Views + Avg % Viewed after 48h in the studio.", "",
           "## Lead Magnet (1-page PDF: `lead_magnet.pdf`)", "",
           f"{LEAD_MAGNET_LINE}", "",
           "## Script", ""]
    b = s.get("beats", {})
    md += [f"**[0–3s HOOK]** {b.get('hook', '')}", "", f"**[3–12s OPEN LOOP]** {b.get('open_loop', '')}", ""]
    for i, e in enumerate(b.get("evidence", []), 1):
        md += [f"**[EVIDENCE {i}]** {e}", ""]
    md += [f"**[48–58s PAYOFF]** {b.get('payoff', '')}", ""]
    if s.get("scores"):
        md += ["## Viral Scores (pocket / scam / contrast / urgency)", ""]
        for sc in s["scores"][:5]:
            md.append(f"- #{sc.get('index')}: {sc.get('pocket')}/{sc.get('scam')}/{sc.get('contrast')}/"
                      f"{sc.get('urgency')} = **{sc.get('total')}** — {sc.get('why', '')}")
    p = out / "metadata.md"
    p.write_text("\n".join(md) + "\n", encoding="utf-8")
    (out / "script.txt").write_text(s.get("script", "") + "\n", encoding="utf-8")
    (out / "caption.txt").write_text(caption_text(s) + "\n", encoding="utf-8")
    return p


def save_script(date_str: str, s: dict) -> dict:
    """Re-derive counts from beats, persist script.json + metadata.md (used after browser edits too)."""
    s = dict(s)
    s["beats"] = _fit_beats(s["beats"])
    s["script"] = _join_beats(s["beats"])
    s["word_count"] = word_count(s["script"])
    s["char_count"] = len(s["script"])
    write_json(day_dir(date_str) / "script.json", s)
    write_metadata(date_str, s)
    return s


def run(date_str: str | None = None) -> dict:
    load_env()
    date_str = date_str or today_ist()
    out = day_dir(date_str)
    trends = read_json(out / "trends.json")
    if not trends:
        trends = _load_stage1().run(date_str)
    # Same India-only rule as Stage 1, so an older trends.json can never smuggle in a foreign story.
    from common import is_india_story

    india = [h for h in trends.get("headlines", []) if is_india_story(h.get("title", ""), h.get("source", ""))]
    if len(india) < len(trends.get("headlines", [])):
        log(f"  India filter: {len(trends['headlines']) - len(india)} non-India headline(s) removed from trends.json")
    trends = {**trends, "headlines": india}
    if not trends.get("headlines"):
        raise RuntimeError("No fresh headlines available — cannot write a script.")
    raw = None
    if env("GEMINI_API_KEY"):
        log("Stage 2: scoring headlines + writing Hinglish script with Gemini…")
        try:
            raw = gemini_write(date_str, trends)
        except Exception as e:
            log(f"  Gemini unavailable ({e}); switching to offline writer")
    else:
        log("Stage 2: GEMINI_API_KEY not set — using offline template writer")
    if raw is None:
        raw = offline_write(date_str, trends)
    s = finalize(raw, date_str)
    s = save_script(date_str, s)
    _load_stage1().record_topic(date_str, s["topic"], s["headline"])
    log(f"  Story: {s['headline']}")
    log(f"  Script: {s['word_count']} words, {s['char_count']} chars | hook: {s['hook_words']}")
    return s


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    a = ap.parse_args()
    r = run(a.date)
    print(r["script"])
