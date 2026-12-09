"""Stage 2 — 4-trigger viral scoring + open-loop Hinglish script + metadata.

Scores every fresh headline on (1) Direct Pocket Impact, (2) Hidden Scam/Loophole,
(3) Shocking ₹/% Contrast and (4) Urgency, picks the winner and writes a
120–135 word (<= 850 char) Roman-script Hinglish script in a 4-beat retention
structure:

    0–3s   Shock / paradox hook
    3–12s  Curiosity open loop (answer withheld till the end)
    12–48s 3-step escalating evidence (visual reset every 2.5s)
    48–58s Payoff twist (no like/subscribe outro)

Uses Gemini (``gemini-2.5-flash``) with exponential-backoff retries and an
on-disk response cache. Without a GEMINI_API_KEY it falls back to a
deterministic offline writer so the pipeline still produces a video.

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
from common import (CACHE, MAX_SCRIPT_CHARS, day_dir, env, load_env, log, read_json,  # noqa: E402
                    similarity, today_ist, word_count, write_json)

MIN_WORDS, MAX_WORDS = 120, 135
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-flash-latest"]
DEFAULT_HASHTAGS = ["#FinanceNews", "#PaisaKiBaat", "#StockMarketIndia", "#ScamAlert", "#PersonalFinance",
                    "#MoneyTips", "#IndianEconomy", "#RBI", "#SEBI", "#Shorts"]
CARD_TYPES = {"stat", "chart", "headline", "contrast", "question", "checklist", "quote"}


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


PROMPT = """You are the head writer of a viral Indian finance-documentary Shorts channel
(dark "evidence board" style, like a 60-second investigative documentary).

TODAY (IST): {date}

LAST-24H HEADLINES (index | headline | source):
{headlines}

TRENDING FINANCE SHORTS (last 48h, for format inspiration only — do not copy):
{yt}

ALREADY COVERED IN LAST 14 DAYS (never pick these again):
{history}

TASK 1 — SCORE. Score the most promising headlines (up to 10) from 0-10 on 4 viral triggers:
  pocket  = Direct Pocket Impact (EMI, salary, savings, tax, UPI, bank account, prices)
  scam    = Hidden Scam / Loophole (fraud, mis-selling, hidden charges, regulatory crackdown)
  contrast= Shocking ₹ / % contrast (big numbers, before-vs-after, small vs huge)
  urgency = Urgency (deadline, new rule from date, happening right now)
Pick the single best headline (highest total) as the story.

TASK 2 — SCRIPT. Write a conversational HINGLISH voiceover in ROMAN script (Hindi words in English
letters, e.g. "Aapka paisa safe hai?"), addressed to "aap". STRICT LIMITS: total {min_w}-{max_w} words AND
at most {max_c} characters including spaces (count carefully). 4-beat retention structure:
  hook      (0-3s, 6-12 words): a shock or paradox line. No greetings.
  open_loop (3-12s, 18-25 words): raise a burning question and promise the answer at the END. Do NOT answer it.
  evidence  (12-48s): exactly 3 steps, each 22-28 words, each escalating (step 3 the most shocking),
            each anchored in facts from the headlines.
  payoff    (48-58s, 18-25 words): close the open loop with a twist + one practical action.
            NO "like", "subscribe", "follow" or "comment" in the script.
Write money as ₹ with digits (₹2,500 crore), percentages as digits with %. Short punchy sentences.

FACT RULES: Use only facts and figures that appear in the headlines above, or long-established public
facts. NEVER invent statistics. If a number is unknown, describe it qualitatively. Chart cards must use
only real numbers you are confident about — otherwise use another card type.

TASK 3 — VISUAL CARDS (one card per ~2.5 seconds of narration). Card types:
  {{"type":"stat","value":"₹2,500 Cr","label":"short label","tone":"gold|pink"}}
  {{"type":"chart","title":"...","labels":["A","B","C"],"values":[1,2,3],"unit":"₹ Cr|%|...","tone":"gold|pink"}}
  {{"type":"headline","text":"exact headline from the list","source":"source name"}}
  {{"type":"contrast","left_label":"...","left_value":"...","right_label":"...","right_value":"..."}}
  {{"type":"question","text":"short burning question"}}
  {{"type":"checklist","title":"...","items":["...","...","..."]}}
  {{"type":"quote","text":"short line","source":"who said it"}}
Provide: open_loop 3 cards, evidence 3 lists of 4-5 cards each (one list per step), payoff 3 cards.
Card text must be short (value <= 18 chars, labels <= 40 chars). tone gold = money/gain, pink = scam/loss.

TASK 4 — PACKAGING.
  hook_words: the 3-word SHOCK hook for the thumbnail, uppercase, max 22 chars (e.g. "₹40,000 CR GAYAB").
  titles: 3 YouTube Shorts titles, each under 55 characters, curiosity-driven, no clickbait lies.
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
 "beats":{{"hook":"...","open_loop":"...","evidence":["...","...","..."],"payoff":"..."}},
 "cards":{{"open_loop":[...],"evidence":[[...],[...],[...]],"payoff":[...]}},
 "titles":["...","...","..."],
 "caption_hook":"...",
 "takeaways":["...","...","..."],
 "comment_trigger":"...",
 "hashtags":["#...","#...","#...","#...","#...","#..."],
 "pink_words":["..."]
}}"""

REPAIR = """Your previous JSON broke the limits: {problems}
Rewrite ONLY the "beats" so the total script is {min_w}-{max_w} words and at most {max_c} characters
(currently {words} words, {chars} characters). Keep the same story, structure, facts and Hinglish tone.
Return the FULL JSON object again in the same shape.

Previous JSON:
{prev}"""


def _join_beats(b: dict) -> str:
    parts = [b.get("hook", ""), b.get("open_loop", "")] + list(b.get("evidence", [])) + [b.get("payoff", "")]
    return re.sub(r"\s+", " ", " ".join(p.strip() for p in parts if p and p.strip())).strip()


def _problems(d: dict) -> list[str]:
    b = d.get("beats") or {}
    probs = []
    if not b.get("hook") or not b.get("open_loop") or not b.get("payoff") or len(b.get("evidence") or []) != 3:
        probs.append("beats missing or evidence is not exactly 3 steps")
    s = _join_beats(b)
    wc, cc = word_count(s), len(s)
    if wc < MIN_WORDS or wc > MAX_WORDS:
        probs.append(f"word count {wc} not in {MIN_WORDS}-{MAX_WORDS}")
    if cc > MAX_SCRIPT_CHARS:
        probs.append(f"{cc} characters > {MAX_SCRIPT_CHARS}")
    if re.search(r"\b(like|subscribe|follow)\b", s, re.I):
        probs.append("contains like/subscribe/follow outro")
    return probs


def gemini_write(date_str: str, trends: dict) -> dict:
    heads = trends["headlines"][:40]
    lines = "\n".join(f"{i} | {h['title']} | {h['source']}" for i, h in enumerate(heads))
    yt = "\n".join(f"- {v['title']} ({v['views']:,} views)" for v in trends.get("youtube_trending", [])) or "(none)"
    hist = "\n".join(f"- {h['date']}: {h.get('topic','')} — {h.get('headline','')}" for h in trends.get("history", [])) or "(none)"
    prompt = PROMPT.format(date=date_str, headlines=lines, yt=yt, history=hist,
                           min_w=MIN_WORDS, max_w=MAX_WORDS, max_c=MAX_SCRIPT_CHARS)
    d = _parse_json(_gemini_call(prompt))
    for attempt in range(2):
        probs = _problems(d)
        if not probs:
            break
        s = _join_beats(d.get("beats") or {})
        log(f"  Script needs repair ({'; '.join(probs)}) — asking Gemini to fix (try {attempt + 1}/2)")
        rp = REPAIR.format(problems="; ".join(probs), min_w=MIN_WORDS, max_w=MAX_WORDS, max_c=MAX_SCRIPT_CHARS,
                           words=word_count(s), chars=len(s), prev=json.dumps(d, ensure_ascii=False))
        try:
            d = _parse_json(_gemini_call(rp, temperature=0.4))
        except Exception as e:
            log(f"  repair failed: {e}")
            break
    idx = d.get("chosen_index", 0)
    idx = idx if isinstance(idx, int) and 0 <= idx < len(heads) else 0
    d["headline"] = heads[idx]["title"] if heads else d.get("topic", "")
    d["source"] = heads[idx]["source"] if heads else ""
    d["engine"] = "gemini"
    return d


# ====================================================================== offline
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
    "contrast": r"record|highest|lowest|biggest|crash|plunge|surge|soar|wipe|\d",
    "urgency": r"today|from (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d)|deadline|new rule|last date|"
               r"effective|immediately|warn|alert|breaking|tomorrow|now|this week",
}
HOOKS = [
    (r"scam|fraud|ponzi|cheat|fake", "SCAM KA SACH", "Jis cheez par aap bharosa karte ho, wahi aapko loot rahi hai."),
    (r"crash|plunge|wipe|sensex|nifty|fall", "BAZAAR MEIN BHOOCHAL", "Ek hi din mein crore-pati log bhi ghabra gaye."),
    (r"\brbi\b|repo|bank", "BANK KA JHATKA", "Aapka bank aapko poori baat kabhi nahi batata."),
    (r"sebi|ipo|stock|share", "SEBI KA HATHODA", "Jis share ko log 'safe' samajh rahe the, uspar ab sawaal hai."),
    (r"tax|gst|itr", "TAX KA JHATKA", "Aap tax bhar rahe ho, phir bhi aap nuksaan mein ho."),
    (r"gold|rupee|dollar", "PAISA KHATRE MEIN", "Aapki jeb ka paisa chupchaap chhota ho raha hai."),
]
FILLERS = [
    "Socho, agar yeh aapke saath hota toh?",
    "Aur yeh sab sirf pichhle chaubees ghanton mein hua.",
    "Jo log isko ignore karte hain, wahi baad mein pachhtate hain.",
    "Yeh sirf headline nahi, ek pattern hai.",
    "Ab dhyaan se suniye.",
]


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


def _short(head: str, max_words: int) -> str:
    words = head.split()
    s = " ".join(words[:max_words])
    return s.rstrip(",;:-") if len(words) > max_words else s


def _num_cards(text: str, tone: str) -> list[dict]:
    cards = []
    for m in NUM_RE.findall(text)[:2]:
        v = re.sub(r"\s+", " ", m.strip()).replace("Rs.", "₹").replace("Rs ", "₹").replace("rs ", "₹")
        v = re.sub(r"(?i)\bcrore\b", "Cr", v)
        cards.append({"type": "stat", "value": v[:18], "label": _short(text, 7), "tone": tone})
    return cards


def offline_write(date_str: str, trends: dict) -> dict:
    heads = trends["headlines"][:40]
    if not heads:
        raise RuntimeError("No fresh headlines found in the last 24h (check internet connection).")
    scores = heuristic_scores(heads)
    main = heads[scores[0]["index"]]
    top = scores[0]
    theme = max(("scam", "pocket", "urgency"), key=lambda k: top[k])
    # supporting evidence: same dominant trigger (e.g. more scam stories for a scam lead), then overall score
    ranked = sorted(scores[1:], key=lambda x: (x[theme], x["total"]), reverse=True)
    support = [heads[x["index"]] for x in ranked if similarity(heads[x["index"]]["title"], main["title"]) < 0.5][:2]
    while len(support) < 2:
        support.append(main)
    ev_heads = [main] + support
    t = main["title"].lower()
    hook_words, hook_line = "PAISA KHATRE MEIN", "Aapka paisa safe hai? Aaj ki khabar kuch aur hi kehti hai."
    for pat, hw, hl in HOOKS:
        if re.search(pat, t):
            hook_words, hook_line = hw, hl
            break

    def build(hmax: int, fillers: int) -> dict:
        ev = [
            f"Saboot number ek: {_short(ev_heads[0]['title'], hmax)}. Matlab seedha asar aam aadmi ki jeb par.",
            f"Saboot number do: {_short(ev_heads[1]['title'], hmax)}. Yeh koi akeli ghatna nahi hai.",
            f"Saboot number teen, aur yeh sabse bada hai: {_short(ev_heads[2]['title'], hmax)}.",
        ]
        for i in range(fillers):
            ev[i % 3] += " " + FILLERS[i % len(FILLERS)]
        return {
            "hook": hook_line,
            "open_loop": "Is kahani ka sabse bada sach main aapko end mein bataunga, kyunki wahi ek baat "
                         "aapka nuksaan bacha sakti hai. Pehle teen saboot dekhiye.",
            "evidence": ev,
            "payoff": "Aur twist yeh hai: sabse bada risk market nahi, aapki chuppi hai. Rules badalte hain, "
                      "jo padhte nahi wahi paisa ganwate hain. Aaj hi apne bank, loan aur investments ke naye "
                      "rules check kijiye.",
        }

    beats = None
    for hmax in (16, 14, 12, 10, 8):
        for fillers in range(0, 6):
            cand = build(hmax, fillers)
            s = _join_beats(cand)
            wc = word_count(s)
            if len(s) <= MAX_SCRIPT_CHARS and MIN_WORDS <= wc <= MAX_WORDS:
                beats = cand
                break
            if wc > MAX_WORDS or len(s) > MAX_SCRIPT_CHARS:
                break
        if beats:
            break
    if beats is None:
        beats = build(8, 2)

    tone = "pink" if re.search(TRIGGERS["scam"] + "|crash|fall|plunge|loss", t) else "gold"
    cards = {
        "open_loop": [{"type": "question", "text": "Aapka paisa kitna safe hai?"},
                      {"type": "headline", "text": main["title"], "source": main["source"]}]
                     + _num_cards(main["title"], tone)[:1]
                     + [{"type": "question", "text": "Asli sach? End mein."}],
        "evidence": [
            [{"type": "headline", "text": h["title"], "source": h["source"]}] + _num_cards(h["title"], tone)
            + [{"type": "quote", "text": _short(h["title"], 9), "source": h["source"] or "News report"}]
            for h in ev_heads
        ],
        "payoff": [{"type": "question", "text": "Sabse bada risk? Aapki chuppi."},
                   {"type": "checklist", "title": "AAJ HI KAREIN",
                    "items": ["Bank aur loan ke naye rules padhein", "Har 'guaranteed' offer verify karein",
                              "Panic mein koi decision na lein"]}],
    }
    topic = _short(main["title"], 6)
    titles = [
        f"{hook_words.title()}: {_short(main['title'], 5)}",
        f"Yeh khabar aapki jeb se judi hai",
        f"{_short(main['title'], 6)} — asli sach?",
    ]
    tag_pool = ["#FinanceNews", "#PaisaKiBaat", "#IndianEconomy", "#PersonalFinance",
                "#ScamAlert" if tone == "pink" else "#MoneyTips", "#StockMarketIndia"]
    return {
        "engine": "offline",
        "scores": scores[:10],
        "chosen_index": scores[0]["index"],
        "topic": topic,
        "headline": main["title"],
        "source": main["source"],
        "hook_words": hook_words,
        "beats": beats,
        "cards": cards,
        "titles": titles,
        "caption_hook": "Yeh khabar aapki jeb se judi hai — skip mat karna.",
        "takeaways": [_short(h["title"], 12) for h in ev_heads],
        "comment_trigger": "SCAM" if tone == "pink" else "SAHI",
        "hashtags": tag_pool,
        "pink_words": [],
    }


# ====================================================================== normalise + save
def _fit_beats(beats: dict) -> dict:
    """Last-resort hard enforcement of <=135 words and <=850 characters."""
    beats = json.loads(json.dumps(beats))
    for _ in range(200):
        s = _join_beats(beats)
        if len(s) <= MAX_SCRIPT_CHARS and word_count(s) <= MAX_WORDS:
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
    if c["type"] == "chart":
        try:
            vals = [float(v) for v in c.get("values", [])]
            labels = [str(x) for x in c.get("labels", [])]
            if len(vals) < 2 or len(vals) != len(labels):
                return None
            c["values"], c["labels"] = vals, labels
        except Exception:
            return None
    return c


def finalize(d: dict, date_str: str) -> dict:
    beats = d.get("beats") or {}
    ev = list(beats.get("evidence") or [])
    while len(ev) < 3:
        ev.append("")
    beats = {"hook": str(beats.get("hook", "")).strip(), "open_loop": str(beats.get("open_loop", "")).strip(),
             "evidence": [str(e).strip() for e in ev[:3]], "payoff": str(beats.get("payoff", "")).strip()}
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
        "headline": d.get("headline", ""),
        "source": d.get("source", ""),
        "scores": d.get("scores", [])[:10],
        "hook_words": hook_words,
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
           "## Cover Hook", "", s.get("hook_words", ""), "", "## Script", ""]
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
