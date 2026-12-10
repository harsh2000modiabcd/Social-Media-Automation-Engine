"""Offline one-story explainers (used when no GEMINI_API_KEY is set, or Gemini fails).

Each explainer takes ONE headline, pulls the real facts out of it (₹ amount, %, points,
regulator, bank) and explains HOW the thing works in plain Hinglish: cause -> effect ->
concrete twist + action. The headline itself is never read out; it only appears on the
newspaper-cutout card. Worked examples are plain arithmetic and are framed as
"maan lijiye" so no statistic is invented.
"""
from __future__ import annotations

import re

MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|" \
         r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_RE = re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTHS}\b(?:,?\s*\d{{4}})?|\b{MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s*\d{{4}})?",
                     re.I)
MONEY_RE = re.compile(r"(?:₹|\brs\.?|\binr)\s?(\d[\d,]*(?:\.\d+)?)\s?(lakh crore|crores?|cr\b|lakhs?|billion|million|bn\b)?",
                      re.I)
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|per ?cent)", re.I)
BPS_RE = re.compile(r"(\d+)\s?(?:bps|basis points?)", re.I)
POINTS_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s?(?:points|pts)\b", re.I)
BANK_RE = re.compile(r"\b((?:SBI|HDFC|ICICI|Axis|Kotak|Yes|IndusInd|PNB|Canara|IDFC First|Bandhan|DBS|Federal|"
                     r"RBL|AU Small Finance|Union Bank of India|Bank of Baroda|Bank of India|Central Bank of India|"
                     r"Punjab National|Indian Overseas|UCO)(?: Bank)?)\b")
DANGLING = {"while", "and", "after", "as", "with", "of", "to", "the", "for", "amid", "but", "or", "in", "on",
            "at", "by", "from", "a", "an", "is", "are", "what", "how", "why"}

CATEGORIES = [
    ("gold_loan", r"gold loans?\b"),            # before cyber: "fake gold ... gold loan fraud" is a gold-loan story
    ("cyber", r"cyber|digital arrest|credit card.*(?:scam|fraud)|(?:scam|fraud).*credit card|upi fraud|phishing|"
              r"\botp\b|mule account|technical support|online fraud|fake call|investment scam|whatsapp|sextortion|"
              r"(?:loses|lost|duped|cheated|conned)\b.*(?:scam|fraud)|(?:trading|crypto|stock|task|job) scam|"
              r"fake (?:gold|trading|investment|app)"),
    ("raid", r"\bed\b|enforcement directorate|\bcbi\b|\braids?\b|seiz|attach|money laundering"),
    ("regulator", r"(?:\brbi\b|\bsebi\b).*(?:penalt|fine|imposes|bars|bans?\b|order|cancel)|"
                  r"(?:penalt|fine|imposes|bars|bans?\b).*(?:\brbi\b|\bsebi\b)|monetary penalty"),
    ("upi_fee", r"\bupi\b.*(?:mdr|charge|fee)|(?:mdr|charge|fee).*\bupi\b"),
    ("rate", r"\brepo\b|rate hike|rate cut|home loan|\bemis?\b|interest rate|lending rate|\bmclr\b|\bbps\b"),
    ("deposit", r"\bfds?\b|fixed deposit|deposit rate|tax saver deposit|dicgc|savings account"),
    ("gold", r"\bgold\b"),
    ("market", r"sensex|nifty|stock market|market crash|dalal street"),
]


# ---------------------------------------------------------------- facts
def categorize(title: str) -> str:
    t = title.lower()
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return "generic"


def fmt_inr(n: float) -> str:
    """Indian grouping: 2169600 -> ₹21,69,600 ; >= 1 lakh rendered as '₹1.9 lakh'."""
    n = round(n)
    if n >= 100000:
        v = n / 100000
        return f"₹{v:.1f} lakh".replace(".0 lakh", " lakh")
    s = str(int(n))
    if len(s) <= 3:
        return "₹" + s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return "₹" + ",".join(parts + [tail])


def _money(title: str) -> str | None:
    m = MONEY_RE.search(title)
    if not m:
        return None
    num, unit = m.group(1).rstrip(".,"), (m.group(2) or "").lower()
    unit = {"cr": "crore", "crores": "crore", "lakhs": "lakh", "bn": "billion"}.get(unit, unit)
    return f"₹{num}" + (f" {unit}" if unit else "")


def extract_facts(title: str) -> dict:
    t = title
    actor = None
    if re.search(r"\bED\b|Enforcement Directorate", t):
        actor = "ED"
    elif re.search(r"\bCBI\b", t):
        actor = "CBI"
    elif re.search(r"\bSEBI\b|\bSebi\b", t):
        actor = "SEBI"
    elif re.search(r"\bRBI\b", t):
        actor = "RBI"
    bank = BANK_RE.search(t)
    nbanks = re.search(r"(\d+)\s+(?:co-?operative\s+|urban\s+|cooperative\s+)?banks", t, re.I)
    entity = bank.group(1) if bank else (f"{nbanks.group(1)} banks" if nbanks else None)
    bps = BPS_RE.search(t)
    pct = PCT_RE.search(t)
    change = None
    if bps:
        change = int(bps.group(1)) / 100
    elif pct and float(pct.group(1)) <= 2:
        change = float(pct.group(1))
    pts = POINTS_RE.search(t)
    return {
        "money": _money(t),
        "pct": pct.group(1) + "%" if pct else None,
        "change": change,
        "down": bool(re.search(r"\b(?:cut|cuts|reduce[sd]?|lower(?:s|ed)?|slash|ease[sd]?)\b", t, re.I)),
        "points": pts.group(1) if pts else None,
        "actor": actor,
        "entity": entity,
        # a ₹ figure only counts as "money lost" when the headline says so (not seized/attached assets)
        "loss": bool(re.search(r"\blos(?:e|es|t|ing)\b|duped|cheated|defrauded|swindled|robbed|siphoned", t, re.I)),
    }


PREPS = {"over", "for", "after", "amid", "as", "with", "in", "on", "to", "of", "from", "by", "while", "ahead"}
LABELS = re.compile(r"(?i)^(?:explained|report|reports|breaking|watch|live|exclusive|opinion|analysis|update|"
                    r"latest|news)$")


def _trim_truncated(text: str) -> str:
    """RSS titles are often cut mid-phrase ('...Banks Over Regulatory and'). Drop the broken tail."""
    words = text.split()
    truncated = False
    while words and words[-1].lower().strip(".,?!…") in DANGLING:
        words.pop()
        truncated = True
    if text.rstrip().endswith("…") or text.rstrip().endswith("..."):
        truncated = True
    if truncated:
        for i in range(len(words) - 1, max(-1, len(words) - 4), -1):   # cut the half-finished trailing phrase
            if words[i].lower() in PREPS and i >= 4:
                words = words[:i]
                break
    return " ".join(words).rstrip(",;:-–—…. ")


def clean_display_headline(title: str) -> str:
    """Tidy an RSS title for the newspaper cutout: no dates, no 'Report:' labels, no dangling endings."""
    t = re.sub(r"\s+", " ", title or "").strip()
    t = re.split(r"\s+[|–]\s+", t)[0]
    t = DATE_RE.sub("", t)
    t = re.sub(r",\s*,", ",", t)
    parts = [p.strip(" ,;-–—") for p in t.split(":")]
    parts = [p for p in parts if p and not LABELS.match(p)]
    t = ": ".join(parts)
    if len(t) > 90 and len(parts) > 1:       # too long for a cutout: keep the clause carrying the news
        long_parts = [p for p in parts if len(p.split()) >= 5] or parts
        t = max(long_parts, key=lambda p: (bool(re.search(r"\d", p)), len(p.split())))
    t = re.sub(r"\s{2,}", " ", t).strip(" ,;:-–—")
    t = _trim_truncated(t)
    return (t[:1].upper() + t[1:]) if t else title


# ---------------------------------------------------------------- cards
def stat(value, label, tone="gold"):
    return {"type": "stat", "value": str(value)[:18], "label": label, "tone": tone}


def breakdown(title, points):
    return {"type": "breakdown", "title": title, "points": points[:3]}


def action(title, steps):
    return {"type": "action", "title": title, "steps": steps[:3]}


def emi(p: float, rate_pct: float, years: int = 20) -> float:
    r, n = rate_pct / 1200, years * 12
    return p * r * (1 + r) ** n / ((1 + r) ** n - 1)


# ---------------------------------------------------------------- explainers
def _cyber(f, head):
    lost = f["money"] if f["loss"] else None
    f = {**f, "money": lost}
    amt = lost or "lakhon rupaye"
    return {
        "topic": "Phone call scam ka tareeka",
        "hook_words": "OTP KA JAAL",
        "hook": f"Ek phone call, aur kuch hi minute mein {amt} account se gayab.",
        "open_loop": "Ajeeb baat yeh hai ki zyadatar log hack nahi hote, khud paisa bhejte hain. Kyun, aur ise "
                     "kaise rokein, woh end mein.",
        "evidence": [
            "Shuruaat darr se hoti hai. Caller khud ko bank, police ya customer care batata hai, aur kehta hai "
            "card block ho raha hai ya refund atka hai.",
            "Phir jaldi ka pressure. Ek link, screen-share app ya OTP maanga jaata hai, aur sochne ka waqt "
            "nahi diya jaata.",
            "Aakhir mein paisa doosron ke naam par khule mule accounts mein jaata hai, aur minutes mein aage "
            "nikal jaata hai.",
        ],
        "payoff": "Twist yeh hai: koi bhi asli bank phone par OTP ya screen-share nahi maangta. Fraud ho jaaye toh "
                  "pehle ghante mein hi 1930 par call kijiye.",
        "pad": ["Isiliye recovery mushkil hoti hai.", "Aur padhe-likhe log bhi isme phaste hain."],
        "impacts": ([stat(f["money"], "EK CALL MEIN NUKSAAN", "pink")] if f["money"] else [])
                   + [stat("1930", "CYBER FRAUD HELPLINE", "gold"), stat("0", "ASLI BANK KITNI BAAR OTP MAANGTA HAI")],
        "breakdowns": [breakdown("SCAM KE 3 STEP", ["Darr: card block ya refund ka jhooth",
                                                     "Jaldi: link, screen-share, OTP",
                                                     "Mule account: paisa minutes mein gayab"])],
        "extras": [{"type": "contrast", "left_label": "Caller kehta hai", "left_value": "BANK",
                    "right_label": "Asal mein", "right_value": "FRAUD"}],
        "actions": [action("FRAUD HO JAAYE TOH", ["Turant 1930 par call", "Bank se card / UPI block karwao",
                                                  "cybercrime.gov.in par complaint"])],
        "titles": ["Ek call aur paisa gayab: scam ka asli tareeka", "Bank kabhi OTP nahi maangta, phir bhi log phaste",
                   "1930: fraud ke baad pehla ghanta kyun zaroori"],
        "caption_hook": "Hack nahi hote log — khud paisa bhejte hain. Yeh tareeka samajh lo.",
        "takeaways": ["Asli bank phone par OTP ya screen-share nahi maangta",
                      "Scam darr aur jaldi ke pressure par chalta hai", "Fraud ke turant baad 1930 par call karein"],
        "trigger": "SCAM",
        "tags": ["#CyberFraud", "#ScamAlert", "#UPIFraud", "#PaisaKiBaat", "#FinanceNews", "#MoneyTips"],
    }


def _raid(f, head):
    actor = f["actor"] if f["actor"] in ("ED", "CBI") else "ED"
    amt = f["money"] or "crore-on ki sampatti"
    return {
        "topic": "Loan fraud ka ghaata kaun bharta hai",
        "hook_words": f"{f['money'].upper()} ZABT" if f["money"] and len(f["money"]) <= 12 else "FRAUD KA BILL",
        "hook": f"{actor} ne {amt} zabt kiye. Lekin is fraud ki keemat aam customer chukaata hai.",
        "open_loop": "Jab koi loan lekar gayab hota hai, toh ghaata aakhir bharta kaun hai? Jawab end mein.",
        "evidence": [
            "Tareeka aksar ek jaisa hota hai: fake ya badha-chadha business dikhakar bada loan, phir paisa "
            "doosre accounts mein ghumaana.",
            f"Paisa ghuma kar chhupana money laundering hai. Isliye {actor} cash, property aur accounts zabt karti "
            "hai, taaki paisa aage na bhaage.",
            "Jo loan wapas nahi aata, bank use NPA maankar apne munafe se cover karta hai. Munafa ghata, toh sasta "
            "loan aur achha FD rate dene ki gunjaish bhi ghatti hai.",
        ],
        "payoff": "Twist yeh hai: zabt paisa bank ko turant wapas nahi milta, case saalon chalta hai. Isliye bada "
                  "paisa ek bank mein mat rakhiye, ₹5 lakh tak hi DICGC insurance hai.",
        "pad": ["Aur yeh sab kaagaz par bilkul legal dikhta hai.", "Ek case mein kai companies judi hoti hain."],
        "impacts": ([stat(f["money"], f"{actor} NE ZABT KIYA", "pink")] if f["money"] else [])
                   + [stat("₹5 lakh", "EK BANK MEIN DICGC INSURANCE LIMIT", "gold")],
        "breakdowns": [breakdown("LOAN FRAUD KAISE HOTA HAI", ["Fake ya badha-chadha business", "Bada loan sanction",
                                                                "Paisa doosre accounts mein ghumaana"]),
                       breakdown("GHAATA KAUN BHARTA HAI", ["Loan NPA bana", "Bank ka munafa ghata",
                                                            "Customer ko kam FD rate, mehenga loan"])],
        "extras": [{"type": "contrast", "left_label": "Zabt hua", "left_value": (f["money"] or "CRORES")[:12],
                    "right_label": "Bank ko wapas", "right_value": "SAALON BAAD"}],
        "actions": [action("APNA PAISA BACHAAO", ["Bada paisa 2-3 banks mein baanto", "₹5 lakh DICGC limit yaad rakho",
                                                  "Bank ki NPA khabar par nazar"])],
        "titles": [f"{(f['money'] or 'Crores')} zabt, par ghaata kaun bharta hai?", "Loan fraud ka bill aapke bank par?",
                   f"{actor} raid ke baad paisa kahan jaata hai"],
        "caption_hook": "Fraud koi karta hai, bill aam customer bharta hai. Kaise? Yeh dekho.",
        "takeaways": ["Loan fraud ka ghaata bank ke munafe aur customers par aata hai",
                      "Zabt paisa bank ko saalon baad milta hai", "Ek bank mein sirf ₹5 lakh tak DICGC insurance"],
        "trigger": "LOOT",
        "tags": ["#BankFraud", "#EDRaid", "#ScamAlert", "#PaisaKiBaat", "#BankingNews", "#FinanceNews"],
    }


def _regulator(f, head):
    actor = "SEBI" if f["actor"] == "SEBI" else "RBI"
    entity = f["entity"] or ("ek company" if actor == "SEBI" else "ek bank")
    fine = f"{f['money']} ka jurmana" if f["money"] else "jurmana"
    rbi = actor == "RBI"
    return {
        "topic": f"{actor} penalty ka asli matlab",
        "hook_words": "BANK PAR JURMANA" if rbi else "SEBI KA HATHODA",
        "hook": f"{actor} ne {entity} par {fine} lagaya. Kya aapka paisa khatre mein hai?",
        "open_loop": "Log yahin galat samajhte hain. Penalty ka asli matlab kya hai, aur kab ghabrana chahiye, "
                     "woh end mein.",
        "evidence": [
            ("Penalty tab lagti hai jab bank KYC, loan ya customer ke niyam theek se follow nahi karta. "
             if rbi else "Penalty tab lagti hai jab koi company ya broker disclosure ya trading ke niyam todta hai. ")
            + "Yeh saza hai, diwaliyapan ka signal nahi.",
            "Jurmana bank bharta hai, customer nahi. Aur aise orders mein aksar likha hota hai ki customers "
            "ke transactions par asar nahi padega." if rbi else
            "Jurmana company ya broker bharta hai, investor nahi. Aapke demat mein pade shares aapke hi naam par "
            "rehte hain.",
            "Asli khatre ka signal alag hai: jab RBI withdrawal par limit lagaye, ya bank ka license radd kare. Tab "
            "paisa nikalna mushkil hota hai." if rbi else
            "Asli khatre ka signal alag hai: jab SEBI kisi share ki trading rok de, ya broker ka registration radd "
            "kare. Tab paisa phas sakta hai.",
        ],
        "payoff": "Twist yeh hai: penalty warning hai, emergency nahi. Phir bhi bada paisa do-teen banks mein "
                  "baantiye, kyunki ₹5 lakh tak hi DICGC insurance milta hai." if rbi else
                  "Twist yeh hai: penalty warning hai, emergency nahi. Lekin ek hi company par baar-baar order aaye, "
                  "toh us share ya broker se doori banana samajhdaari hai.",
        "pad": ["Isliye headline dekhkar ghabraiye mat.", "Order ki poori copy regulator ki website par hoti hai."],
        "impacts": ([stat(f["money"], "JURMANA", "pink")] if f["money"] else [])
                   + [stat("₹5 lakh", "DICGC INSURANCE, PER BANK", "gold") if rbi
                      else stat("WARNING", "PENALTY = EMERGENCY NAHI", "gold")],
        "breakdowns": [breakdown("PENALTY KA MATLAB", ["Niyam toda, saza mili", "Jurmana bank / company bharti hai",
                                                       "Customer ka paisa nahi katta"]),
                       breakdown("ASLI KHATRE KE SIGNAL", ["Withdrawal limit" if rbi else "Trading par rok",
                                                           "License / registration radd", "Baar-baar orders"])],
        "extras": [{"type": "contrast", "left_label": "Penalty", "left_value": "WARNING",
                    "right_label": "License radd", "right_value": "KHATRA"}],
        "actions": [action("AAPKA ACTION", ["Bada paisa 2-3 banks mein", "₹5 lakh DICGC limit yaad rakho",
                                            "Withdrawal limit ki khabar par nazar"] if rbi else
                           ["Order padho, headline nahi", "Baar-baar order = doori", "Sirf registered broker"])],
        "titles": [f"{actor} penalty: aapka paisa safe hai ya nahi?", "Jurmana bank par, asar aap par?",
                   "Penalty vs license cancel: farak samjho"],
        "caption_hook": f"{actor} ka jurmana dekhkar ghabraye? Pehle yeh farak samjho.",
        "takeaways": ["Penalty niyam todne ki saza hai, diwaliyapan nahi", "Jurmana bank / company bharti hai, customer nahi",
                      "Withdrawal limit ya license cancel asli khatra hai"],
        "trigger": "SAFE",
        "tags": ["#RBI" if rbi else "#SEBI", "#BankingNews", "#PaisaKiBaat", "#FinanceNews", "#MoneyTips",
                 "#InvestorAwareness"],
    }


def _rate(f, head):
    d = f["change"] if f["change"] and 0 < f["change"] <= 2 else 0.25
    down = f["down"]
    base = 8.5
    e0, e1 = emi(2500000, base), emi(2500000, base - d if down else base + d)
    diff, total = abs(e1 - e0), abs(e1 - e0) * 240
    ds = f"{d:g}"
    chart = {"type": "chart", "title": "₹25 lakh loan, 20 saal ki EMI", "labels": [f"{base:g}%", f"{(base - d if down else base + d):g}%"],
             "values": [round(e0), round(e1)], "unit": "₹", "tone": "gold" if down else "pink"}
    common = {
        "pad": ["Aur floating loan wale sabse pehle mehsoos karte hain.", "Yeh seedha aapke ghar ke budget ka sawaal hai."],
        "breakdowns": [breakdown("RATE KA CHAIN REACTION", ["RBI repo rate badla", "Bank ki funding cost badli",
                                                             "Aapka floating loan rate badla"])],
        "actions": [action("BANK SE AAJ HI POOCHIYE", ["Mera naya rate kya hai?", "EMI badli ya tenure?",
                                                       "Prepay ka option kya hai?"])],
        "tags": ["#HomeLoan", "#EMI", "#RBI", "#PaisaKiBaat", "#PersonalFinance", "#FinanceNews"],
    }
    if not down:
        return {**common,
            "topic": "Rate badha toh EMI ka hisaab",
            "hook_words": "EMI KA JHATKA",
            "hook": f"Rate mein sirf {ds}% ka badlaav bhi aapki EMI har mahine {fmt_inr(diff)} badha sakta hai.",
            "open_loop": "Bank ise thoda sa badlaav kehte hain, lekin asli kharcha kahin aur chhupa hota hai. Woh "
                         "chhupa hissa end mein.",
            "evidence": [
                "Chain samjhiye: repo woh rate hai jis par bank RBI se paisa lete hain. Yeh badla, toh floating "
                "home loan ka rate bhi badalta hai.",
                f"Ab hisaab. Maan lijiye ₹25 lakh ka loan, 20 saal, {base:g}% par. EMI lagbhag {fmt_inr(e0)}. Rate "
                f"{ds}% badha, toh EMI ho jaati hai {fmt_inr(e1)}.",
                f"Yani har mahine {fmt_inr(diff)} zyada, aur 20 saal mein lagbhag {fmt_inr(total)} ka extra byaj. "
                "",
            ],
            "payoff": "Twist yeh hai: kai bank EMI nahi, chupchaap tenure badha dete hain, jisse kul byaj aur badhta "
                      "hai. Bank se tenure poochiye, ho sake toh thoda prepay kijiye.",
            "impacts": [stat(fmt_inr(diff), "EMI HAR MAHINE ZYADA", "pink"), stat(fmt_inr(total), "20 SAAL MEIN EXTRA BYAJ", "pink")],
            "extras": [chart, {"type": "contrast", "left_label": "Bank kehta hai", "left_value": "THODA SA",
                               "right_label": "20 saal mein", "right_value": fmt_inr(total)}],
            "titles": [f"{ds}% rate badha = {fmt_inr(diff)} EMI har mahine", "Bank EMI nahi, tenure kyun badhata hai?",
                       "Home loan ka chhupa kharcha samjho"],
            "caption_hook": f"Sirf {ds}% ka farak, 20 saal mein {fmt_inr(total)}. Hisaab dekho.",
            "takeaways": [f"₹25 lakh loan par {ds}% = {fmt_inr(diff)} mahina zyada",
                          "Kai bank EMI ki jagah tenure badha dete hain", "Thoda prepay kul byaj kaafi ghata deta hai"],
            "trigger": "LOOT",
        }
    return {**common,
        "topic": "Rate cut ka fayda kaise lein",
        "hook_words": "EMI KI RAAHAT",
        "hook": f"{ds}% ki rate cut, lekin zaroori nahi ki aapki EMI apne aap ghate.",
        "open_loop": "Rate cut sunkar log khush ho jaate hain, par yeh fayda lena padta hai, apne aap nahi milta. "
                     "Kyun, woh end mein.",
        "evidence": [
            "Chain samjhiye: repo woh rate hai jis par bank RBI se paisa lete hain. Yeh ghata, toh floating "
            "home loan ka rate bhi ghat sakta hai.",
            f"Hisaab dekhiye. ₹25 lakh ka loan, 20 saal, {base:g}% par EMI lagbhag {fmt_inr(e0)}. Rate {ds}% ghata, "
            f"toh EMI ho sakti hai {fmt_inr(e1)}.",
            f"Yani har mahine {fmt_inr(diff)} ki bachat, aur 20 saal mein lagbhag {fmt_inr(total)}. Lekin yeh tabhi, "
            "jab loan sahi benchmark se juda ho.",
        ],
        "payoff": "Twist yeh hai: kai bank EMI wahi rakhkar tenure ghata dete hain, aur purane loan par fayda der se "
                  "milta hai. Naya rate likhit mein maangiye.",
        "impacts": [stat(fmt_inr(diff), "EMI HAR MAHINE KAM", "gold"), stat(fmt_inr(total), "20 SAAL MEIN BACHAT", "gold")],
        "extras": [chart],
        "titles": [f"{ds}% rate cut: aapki EMI kitni ghategi?", "Rate cut ka fayda apne aap nahi milta",
                   "Home loan: naya rate likhit mein maango"],
        "caption_hook": "Rate cut hua, par aapki EMI ghati? Yeh check karo.",
        "takeaways": [f"₹25 lakh loan par {ds}% = {fmt_inr(diff)} mahina kam", "Fayda benchmark se jude loan ko milta hai",
                      "Bank se naya rate likhit mein lein"],
        "trigger": "SAHI",
    }


def _gold(f, head):
    # Only a per-10g style figure is a price; market sizes ("₹22 lakh crore") must never be read as one.
    # A loss / scam amount ("loses Rs 19.7 lakh") is never a gold price either.
    price = f["money"] if (f["money"] and "crore" not in f["money"]
                           and re.search(r"(?i)price|rate|costs?|trading at|per 10", head)
                           and not re.search(r"(?i)scam|fraud|loses|lost|duped|cheat|con(?:ned|man)", head)) else None
    return {
        "topic": "Sona khareedne ka chhupa kharcha",
        "hook_words": f"SONA {price.upper()}" if price and len(price) <= 11 else "SONE KA SACH",
        "hook": (f"Sona {price} ke upar hai, phir bhi log ise khareedte hi nuksaan mein aa jaate hain."
                 if price else "Sona record bana raha hai, phir bhi kai log ise khareedte hi nuksaan mein aa jaate hain."),
        "open_loop": "Sawaal yeh nahi ki sona mehenga kyun hai, balki yeh ki aap use kis roop mein khareedte ho. "
                     "Sasta tareeka end mein.",
        "evidence": [
            "Daam kyun hilte hain? Dollar kamzor ho ya duniya mein darr badhe, toh investors sona khareedte hain, "
            "isliye US Fed ke faisle se pehle bechaini rehti hai.",
            "Ab chhupa kharcha. Jewellery par 3% GST, aur alag se making charge, jo kai baar 10% se bhi zyada "
            "hota hai.",
            "Bechte waqt yeh paisa wapas nahi milta. Yani khareedte hi aap kuch percent neeche se shuru karte ho.",
        ],
        "payoff": "Twist yeh hai: investment ke liye jewellery nahi, gold ETF ya gold mutual fund dekhiye, jisme making "
                  "charge nahi lagta. Aur saari bachat ek hi cheez mein mat daaliye.",
        "pad": ["Daam girne se pehle hi nuksaan ho chuka hota hai.", "Shaadi ki khareed alag baat hai, investment alag."],
        "impacts": ([stat(price, "SONE KA DAAM", "gold")] if price else []) + [stat("3% GST", "PLUS MAKING CHARGE", "pink")],
        "breakdowns": [breakdown("DAAM KYUN HILTE HAIN", ["Dollar kamzor", "Duniya mein darr", "US Fed ka faisla"])],
        "extras": [{"type": "contrast", "left_label": "Jewellery", "left_value": "GST+MAKING",
                    "right_label": "Gold ETF", "right_value": "NO MAKING"}],
        "actions": [action("SMART TAREEKA", ["Investment: gold ETF / fund", "Jewellery: sirf pehnne ke liye",
                                             "Saari bachat ek jagah nahi"])],
        "titles": ["Sona mehenga, phir bhi log nuksaan mein kyun?", "Jewellery vs gold ETF: asli farak",
                   "Sone ka chhupa kharcha: 3% GST + making"],
        "caption_hook": "Sona khareedte hi aap nuksaan mein ho sakte ho. Kaise? Dekho.",
        "takeaways": ["Jewellery par 3% GST aur making charge lagta hai", "Bechte waqt making charge wapas nahi milta",
                      "Investment ke liye gold ETF / fund behtar"],
        "trigger": "SONA",
        "tags": ["#GoldPrice", "#GoldInvestment", "#PaisaKiBaat", "#PersonalFinance", "#FinanceNews", "#MoneyTips"],
    }


def _gold_loan(f, head):
    size = f["money"] if f["money"] and ("crore" in f["money"] or "lakh crore" in head.lower()) else None
    return {
        "topic": "Gold loan ka chhupa khatra",
        "hook_words": "GOLD LOAN FRAUD",
        "hook": (f"Gold loan {size} ka bazaar hai, aur fraud wahin chhupa hai jahan sona rakha jaata hai."
                 if size else "Gold loan sabse safe loan lagta hai, par fraud wahin chhupa hai jahan sona rakha jaata hai."),
        "open_loop": "Aapka girvi rakha sona kitna safe hai, aur kab aap use kho sakte ho? Jawab end mein.",
        "evidence": [
            "Bank sone ki keemat ka ek hissa hi loan deta hai, aam taur par 75 se 85% tak. Sona locker mein "
            "jaata hai, wahi guarantee hai.",
            "Fraud teen tarah se hota hai: nakli sona girvi, chori ki jewellery par loan, aur branch ke andar "
            "weight ya purity mein gadbad.",
            "Bank ka ghaata aakhir sabke loan mehenge karta hai. Aur interest ruka, toh notice ke baad aapka "
            "sona auction ho sakta hai.",
        ],
        "payoff": "Twist yeh hai: aapki asli suraksha ek kaagaz hai. Receipt par weight aur purity likhwaiye, "
                  "aur test apne saamne karwaiye.",
        "pad": ["Sirf regulated bank ya NBFC se hi loan lijiye.", "Receipt sambhaal kar rakhiye."],
        "impacts": ([stat(size.upper(), "GOLD LOAN BAZAAR", "gold")] if size else [])
                   + [stat("75-85%", "SONE KI KEEMAT KA LOAN", "gold")],
        "breakdowns": [breakdown("GOLD LOAN KAISE CHALTA HAI", ["Sona locker mein girvi", "Keemat ka 75-85% loan",
                                                                "Interest + mool chukao, sona wapas"]),
                       breakdown("FRAUD KAISE HOTA HAI", ["Nakli sona asli bata kar", "Chori ki jewellery par loan",
                                                          "Branch mein weight ki gadbad"])],
        "extras": [{"type": "contrast", "left_label": "Interest bhara", "left_value": "SONA WAPAS",
                    "right_label": "Interest ruka", "right_value": "AUCTION"},
                   {"type": "stat", "value": "NOTICE", "label": "AUCTION SE PEHLE ZAROORI", "tone": "pink"},
                   {"type": "stat", "value": "GHAATA", "label": "BANK KA NUKSAAN = MEHENGE LOAN", "tone": "pink"},
                   {"type": "chart", "title": "₹1 lakh ke sone par loan", "tone": "gold",
                    "chart_data": {"type": "bar", "labels": ["Sone ki keemat", "Loan @85%", "Loan @75%"],
                                   "values": [100000, 85000, 75000], "unit": "₹"}}],
        "actions": [action("APNA SONA BACHAIYE", ["Receipt par weight + purity", "Test apne saamne karwaiye",
                                                  "Sirf regulated lender"])],
        "titles": ["Gold loan mein fraud kaise hota hai?", "Girvi rakha sona kitna safe hai?",
                   "Gold loan lene se pehle yeh kaagaz lijiye"],
        "caption_hook": "Gold loan safe lagta hai. Par aapka sona kitna safe hai?",
        "takeaways": ["Loan sone ki keemat ka 75-85% tak milta hai", "Interest ruka toh notice ke baad auction",
                      "Receipt par weight aur purity zaroor likhwaiye"],
        "trigger": "SONA",
        "tags": ["#GoldLoan", "#ScamAlert", "#PaisaKiBaat", "#PersonalFinance", "#FinanceNews", "#MoneyTips"],
    }


def _market(f, head):
    pts = f["points"]
    breakdown_card = breakdown("MARKET KYUN GIRTA HAI", ["Foreign investors ki bikwaali", "US Fed ka darr",
                                                         "Bade shares par dabaav"])
    # Sensex weights are approximate (top 5 ≈ 45%: HDFC Bank, ICICI, Reliance, Infosys, Bharti) — labelled "≈".
    sensex_weight = {"type": "chart", "title": "SENSEX = 30 COMPANIES", "subtitle": "TOP 5 SHARES ≈ 45% WEIGHT",
                     "tone": "gold", "chart_data": {"type": "bar", "labels": ["Top 5 shares", "Baaki 25"],
                                                    "values": [45, 55], "unit": "%"}}
    # Illustrative ₹1 lakh portfolio: sold in the dip, missed the rebound.
    panic_trap = {"type": "chart", "title": "PANIC SELLING TRAP", "subtitle": "SELL LOW → MISS REBOUND", "tone": "pink",
                  "chart_data": {"type": "line", "labels": ["Invest", "Girawat", "Bech diya", "Wapas utha", "Recovery"],
                                 "values": [100000, 84000, 80000, 96000, 110000], "unit": "₹",
                                 "notes": {"2": "SELL LOW", "4": "MISS REBOUND"}}}
    versus = {"type": "contrast", "left_label": "Darr mein bechna", "left_value": "LOSS PAKKA",
              "right_label": "SIP jaari", "right_value": "ZYADA UNITS"}
    return {
        "topic": "Girte market mein sahi reaction",
        "hook_words": "GIRAWAT KA SACH",
        "hook": (f"Sensex {pts} points gira. Pehla khayal: SIP rok doon?" if pts
                 else "Market laal hai. Pehla khayal: SIP rok doon?"),
        "open_loop": "Lekin girte market mein sabse bada nuksaan girawat se nahi, ek galat reaction se hota hai. Woh "
                     "galti kaunsi hai, end mein.",
        "evidence": [
            "Pehle wajah. Jab bade foreign investors paisa nikalte hain, ya US Fed jaise faislon ka darr hota hai, toh "
            "bade shares sabse pehle bikte hain.",
            "Sensex sirf 30 badi companies ka index hai. Kuch bade shares gire, toh poora index laal "
            "dikhta hai.",
            "Aur yahin aam investor phasta hai. Darr mein woh neeche bechta hai, aur jab market wapas uthta hai, tab "
            "woh bahar baitha hota hai.",
        ],
        "payoff": "Twist yeh hai: SIP mein girawat ka matlab hai usi paise mein zyada units. Isliye panic mein SIP band "
                  "mat kijiye, bas emergency fund alag rakhiye taaki bechna na pade.",
        "pad": ["Chahe baaki market utna na gira ho.", "Girawat market ka hissa hai, bug nahi."],
        "impacts": [stat(pts, "SENSEX GIRA (POINTS)", "pink")] if pts else [],
        "breakdowns": [breakdown_card],
        "extras": [sensex_weight, panic_trap, versus],
        "actions": [action("GIRTE MARKET MEIN", ["SIP band mat karo", "Emergency fund alag rakho",
                                                 "Roz ki khabar par trade mat karo"])],
        # one card per beat, each shown once: why it falls -> what Sensex is -> the panic trap -> VS at the twist
        "plan": {"ev1": [breakdown_card], "ev2": [sensex_weight], "ev3": [panic_trap], "payoff": [versus]},
        "titles": ["Market gira: SIP rokein ya nahi?", "Girawat se bada nuksaan: galat reaction",
                   "Sensex laal, aapka plan kya ho?"],
        "caption_hook": "Market gira toh SIP rok doge? Pehle yeh hisaab dekho.",
        "takeaways": ["Sensex sirf 30 badi companies ka index hai", "Girte market mein SIP zyada units deta hai",
                      "Emergency fund alag ho toh bechna nahi padta"],
        "trigger": "HOLD",
        "tags": ["#StockMarketIndia", "#Sensex", "#SIP", "#PaisaKiBaat", "#Investing", "#FinanceNews"],
    }


def _upi(f, head):
    amt = f["money"]
    return {
        "topic": "UPI par MDR ka asli matlab",
        "hook_words": "UPI FREE NAHI?",
        "hook": (f"UPI free hai? Ek report kehti hai ki is par fee se {amt} saalana nikal sakte hain." if amt
                 else "UPI free hai? Ab is par fee lagane ki baat ho rahi hai."),
        "open_loop": "Toh kya ab har payment par paisa katega? Jawab end mein, pehle samjhiye UPI chalta kaise hai.",
        "evidence": [
            "Har UPI payment ke peeche bank, app aur NPCI ka system chalta hai, jiska kharcha hai. Abhi yeh "
            "kharcha zyadatar banks aur sarkar uthate hain.",
            "MDR yaani Merchant Discount Rate, woh fee jo dukaandaar se li jaati hai. Card payment par yeh pehle se "
            "lagti hai.",
            "Agar UPI par MDR aaya, toh pehla asar dukaandaar par hoga, aur woh kharcha dheere-dheere daam mein jod "
            "sakta hai.",
        ],
        "payoff": "Twist yeh hai: aapse seedha charge shayad na kate, lekin kharcha ghoom kar daam mein aa sakta hai. "
                  "Isliye bade bill par offers compare kijiye, aur official apps hi use kijiye.",
        "pad": ["Chhote dukaandaar par yeh sabse bhaari padta hai.", "Free cheez ka bill bhi kisi na kisi ko bharna padta hai."],
        "impacts": ([stat(amt, "SAALANA, REPORT KE MUTABIK", "gold")] if amt else []) + [stat("MDR", "DUKAANDAAR KI FEE", "pink")],
        "breakdowns": [breakdown("MDR KYA HAI", ["Dukaandaar se li jaane wali fee", "Card payment par pehle se",
                                                 "UPI par abhi zyadatar zero"])],
        "extras": [{"type": "contrast", "left_label": "Aapse seedha", "left_value": "SHAYAD NAHI",
                    "right_label": "Daam mein", "right_value": "SHAYAD HAAN"}],
        "actions": [action("SMART PAYMENT", ["Bade bill par offers compare", "Sirf official bank apps",
                                             "Har charge ki receipt check"])],
        "titles": ["UPI free rahega? MDR ka asli matlab", "UPI fee aapki jeb tak kaise pahunchegi",
                   "MDR: dukaandaar ki fee, aapka daam?"],
        "caption_hook": "UPI free hai — par kab tak? Aur bill kaun bharega?",
        "takeaways": ["MDR dukaandaar se li jaane wali fee hai", "UPI chalane ka kharcha abhi bank / sarkar uthate hain",
                      "Fee lagi toh daam mein jud sakti hai"],
        "trigger": "FREE",
        "tags": ["#UPI", "#DigitalPayments", "#PaisaKiBaat", "#FinanceNews", "#MoneyTips", "#IndianEconomy"],
    }


def _deposit(f, head):
    return {
        "topic": "FD ka asli return",
        "hook_words": "FD KA SACH",
        "hook": "FD safe hai, lekin tax aur mehngai chupchaap aapka munafa kha rahe hain.",
        "open_loop": "FD safe hai, par kya woh aapka paisa sach mein badha rahi hai? Hisaab end mein.",
        "evidence": [
            "Pehle, rate kyun badalte hain. RBI ke faislon aur bank ke paas paise ki zaroorat ke hisaab se FD rate "
            "upar-neeche hota hai.",
            "Ab tax. FD ka byaj aapki income mein judta hai aur slab ke hisaab se tax lagta hai. 30% slab mein 7% ka "
            "byaj lagbhag 4.9% reh jaata hai.",
            "Aur agar mehngai 5% ke aas-paas ho, toh asli kamaai lagbhag zero. Paisa safe hai, lekin badh nahi raha.",
        ],
        "payoff": "Twist yeh hai: FD emergency fund ke liye sahi hai, wealth banane ke liye nahi. Aur ek bank mein sirf "
                  "₹5 lakh tak DICGC insurance hai, isliye bade FD alag banks mein baantiye.",
        "pad": ["Yeh hisaab bank aapko kabhi nahi dikhata.", "Senior citizens ko thoda zyada rate milta hai."],
        "impacts": [stat("4.9%", "7% FD, 30% SLAB KE BAAD", "pink"), stat("₹5 lakh", "DICGC INSURANCE, PER BANK", "gold")],
        "breakdowns": [breakdown("FD KA HISAAB", ["Byaj income mein judta hai", "Slab ke hisaab se tax",
                                                  "Mehngai asli return khaati hai"])],
        "extras": [{"type": "chart", "title": "7% FD: 30% slab, 5% mehngai", "labels": ["Byaj", "Tax ke baad", "Asli"],
                    "values": [7, 4.9, -0.1], "unit": "%", "tone": "pink"}],
        "actions": [action("FD KA SAHI ISTEMAAL", ["Emergency fund ke liye FD", "Lambe goal ke liye alag plan",
                                                   "Bade FD alag banks mein"])],
        "titles": ["7% FD asal mein kitna deti hai?", "FD safe hai, par paisa badh raha hai?", "FD ka asli return: tax + mehngai"],
        "caption_hook": "7% FD = 7% kamaai? Tax aur mehngai ke baad hisaab dekho.",
        "takeaways": ["FD byaj par slab ke hisaab se tax lagta hai", "30% slab mein 7% FD ≈ 4.9%",
                      "Ek bank mein ₹5 lakh tak DICGC insurance"],
        "trigger": "FD",
        "tags": ["#FixedDeposit", "#FD", "#PaisaKiBaat", "#PersonalFinance", "#TaxSaving", "#FinanceNews"],
    }


def _generic(f, head):
    amt = f["money"]
    return {
        "topic": "Finance khabar ko kaise padhein",
        "hook_words": "PAISE KA SAWAAL",
        "hook": (f"{amt} ki yeh khabar aapke paise se seedha judi hai." if amt
                 else "Aaj ki yeh khabar aapke paise se seedha judi hai."),
        "open_loop": "Headline padhkar log ya toh ghabra jaate hain, ya ignore kar dete hain. Dono galat hain. Sahi "
                     "tareeka end mein.",
        "evidence": [
            "Pehle poochiye: is faisle se paisa kiski jeb se nikalta hai, aur kiski jeb mein jaata hai? Har finance "
            "khabar ka asli matlab yahin hota hai.",
            "Phir dekhiye ki asar kab se hai. Kai niyam turant lagte hain, kai mahino baad, aur beech ka samay hi "
            "tayyari ka mauka hota hai.",
            "Aakhir mein apni sthiti se milaiye: aapka loan, FD, SIP ya insurance is badlaav se kaise judta hai.",
        ],
        "payoff": "Twist yeh hai: ek hi khabar kisi ke liye nuksaan aur kisi ke liye mauka hoti hai. Farak sirf itna hai "
                  "ki hisaab kisne pehle lagaya. Aaj apna hisaab lagaiye.",
        "pad": ["Yahi teen sawaal har baar kaam aate hain.", "Darr se nahi, hisaab se faisla kijiye."],
        "impacts": [stat(amt, "IS KHABAR KA NUMBER", "gold")] if amt else [stat("3", "SAWAAL HAR KHABAR PAR", "gold")],
        "breakdowns": [breakdown("HAR KHABAR KE 3 SAWAAL", ["Paisa kiski jeb se?", "Asar kab se?", "Mere loan / FD / SIP par?"])],
        "extras": [],
        "actions": [action("AAJ KA ACTION", ["Apna loan rate check karo", "FD aur SIP ka hisaab dekho",
                                             "Darr se nahi, hisaab se faisla"])],
        "titles": ["Finance headline ka asli matlab kaise samjhein", "Har khabar par yeh 3 sawaal poochiye",
                   "Darr nahi, hisaab: paise ki khabar"],
        "caption_hook": "Har finance headline par yeh 3 sawaal poochiye.",
        "takeaways": ["Paisa kiski jeb se nikal raha hai?", "Asar kab se lagega?", "Aapke loan / FD / SIP par kya asar?"],
        "trigger": "HISAAB",
        "tags": ["#FinanceNews", "#PaisaKiBaat", "#PersonalFinance", "#MoneyTips", "#IndianEconomy", "#Shorts"],
    }


QUESTIONS = {"cyber": "Log khud paisa kyun bhej dete hain?", "raid": "Ghaata aakhir bharta kaun hai?",
             "regulator": "Kya aapka paisa khatre mein hai?", "rate": "Asli kharcha kahan chhupa hai?",
             "gold": "Sona kis roop mein khareedein?", "gold_loan": "Girvi sona kitna safe hai?", "market": "SIP rok doon?",
             "upi_fee": "Kya har payment par paisa katega?", "deposit": "FD paisa badha bhi rahi hai?",
             "generic": "Paisa kiski jeb se nikal raha hai?"}

# Hook B = Fear / Loophole question (~3s), A/B-tested against the shock-number Hook A.
HOOK_B = {
    "cyber": ("Ek call aur poori bachat gayab. Agla number aapka?", "AGLA NUMBER AAPKA?"),
    "raid": ("Kisi aur ka loan fraud, aur bill aapke naam?", "BILL AAPKE NAAM?"),
    "regulator": ("Aapke bank par jurmana laga. Kya aapka paisa phansa?", "PAISA PHANSA?"),
    "rate": ("Aapki EMI chupke se badal rahi hai. Pata hai?", "EMI CHUPKE BADLI"),
    "gold": ("Sona khareedte hi nuksaan? Yeh kharcha kisne chhupaya?", "CHHUPA KHARCHA"),
    "gold_loan": ("Bank ke locker mein rakha sona bhi fraud ho sakta hai?", "LOCKER BHI UNSAFE?"),
    "market": ("Market gira, aur aap SIP rokne wale ho? Ruko.", "SIP MAT ROKO"),
    "upi_fee": ("Free UPI ka zamana khatam? Har payment par charge?", "UPI FREE KHATAM?"),
    "deposit": ("FD safe hai, par kya paisa sach mein badh raha?", "FD KA DHOKHA?"),
    "generic": ("Yeh khabar aapki jeb se paisa toh nahi nikaal rahi?", "JEB PAR ASAR?"),
}

BUILDERS = {"cyber": _cyber, "raid": _raid, "regulator": _regulator, "rate": _rate, "gold": _gold, "gold_loan": _gold_loan,
            "market": _market, "upi_fee": _upi, "deposit": _deposit, "generic": _generic}


_DECK_STOP = set("aap aapka aapki aapke aur hai hain hota hoti hote jaata jaati kya kyun mein nahi par toh yeh woh "
                 "jab sab sirf tak the and for with the this that".split())


def _card_text(c: dict) -> list:
    parts = [c.get(k, "") for k in ("title", "subtitle", "value", "label", "text", "left_label", "left_value",
                                    "right_label", "right_value")]
    cd = c.get("chart_data") if isinstance(c.get("chart_data"), dict) else {}
    return parts + list(c.get("points") or []) + list(c.get("steps") or []) + list(c.get("labels") or []) \
        + list(cd.get("labels") or [])


def _card_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower().replace("₹", " "))
            if (len(w) >= 3 or w.isdigit()) and w not in _DECK_STOP}


def make_deck(x: dict, cutout: dict, question: dict) -> dict:
    """Card deck where EVERY card belongs to exactly one beat and appears once in the whole video.

    open_loop: cutout (shown once, setup) + first impact number + the burning question
    ev1..ev3:  the template's explicit "plan" if it has one, else breakdowns first, then numbers/extras spread
               so each evidence beat gets its own visual
    payoff:    whatever the plan puts there (e.g. the market VS card), then the action card, which closes the video
    """
    imp, brk, ext, act = x["impacts"], x["breakdowns"], x["extras"], x["actions"]
    plan = x.get("plan") or {}
    used: list[dict] = []

    def take(c):
        if c is None or any(c is u or c == u for u in used):
            return None
        used.append(c)
        return c

    open_loop = [take(cutout), take(imp[0] if imp else None), take(question)]
    ev: list[list] = [[take(c) for c in plan.get(f"ev{i}", [])] for i in (1, 2, 3)]
    payoff = [take(c) for c in plan.get("payoff", [])]
    rest = [c for c in brk + imp[1:] + ext if not any(c is u or c == u for u in used)]
    beat_words = [_card_words(t) for t in (x.get("evidence") or [])[:3]] + [set()] * 3
    for c in rest:
        # the evidence beat whose narration talks about this card; no overlap -> the emptiest beat
        cw = _card_words(" ".join(str(v) for v in _card_text(c)))
        fit = [sum((2 if w[:1].isdigit() else 1) for w in cw if any(w == b or (len(w) >= 5 and w[:5] == b[:5])
                                                                     for b in beat_words[i])) for i in range(3)]
        load = [len([z for z in ev[i] if z]) for i in range(3)]
        tgt = max(range(3), key=lambda i: (fit[i] - 0.6 * max(0, load[i] - 1), -load[i], -i))
        ev[tgt].append(take(c))
    payoff += [take(c) for c in act[1:]] + [take(act[0]) if act else None]
    clean = lambda lst: [c for c in lst if c]  # noqa: E731
    return {"open_loop": clean(open_loop), "evidence": [clean(g) for g in ev], "payoff": clean(payoff)}


def build(category: str, title: str, source: str) -> dict:
    """Explainer dict for ONE story: beats + card deck (cutout -> impact -> breakdown -> action) + packaging."""
    f = extract_facts(title)
    x = BUILDERS.get(category, _generic)(f, title)
    cutout = {"type": "headline", "text": clean_display_headline(title), "source": source}
    imp, brk, ext, act = x["impacts"], x["breakdowns"], x["extras"], x["actions"]

    x["cards"] = make_deck(x, cutout, {"type": "question", "text": QUESTIONS.get(category, QUESTIONS["generic"])})
    x["facts"] = f
    x["hook_b"], x["hook_words_b"] = HOOK_B.get(category, HOOK_B["generic"])
    return x
