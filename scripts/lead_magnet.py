"""1-page dark-mode "Actionable Cheat Sheet" PDF for each video (lead magnet).

Built only from the day's own script.json (the same story, numbers and checklist as the video), so it never
adds facts the video didn't state. Output: ``output/<date>/lead_magnet.pdf``.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

sys.path.insert(0, str(Path(__file__).resolve().parent))
import explainers as E  # noqa: E402
from common import day_dir, env, read_json  # noqa: E402

BG, PANEL, LINE = (0x0B, 0x0D, 0x10), (0x12, 0x15, 0x1A), (0x20, 0x25, 0x2D)
FG, MUTED, GOLD, PINK = (0xF5, 0xF5, 0xF7), (0x8A, 0x91, 0x9E), (0xF5, 0xB0, 0x41), (0xFF, 0x3B, 0x6B)
GREEN = (0x6E, 0xE7, 0xA8)
TRIGGER = "CHECKLIST"
_WIN = Path("C:/Windows/Fonts")
FONTS = {  # role -> candidates (first that exists wins)
    "reg": [_WIN / "segoeui.ttf"], "bold": [_WIN / "segoeuib.ttf"], "black": [_WIN / "seguibl.ttf", _WIN / "segoeuib.ttf"],
    "mono": [_WIN / "consolab.ttf", _WIN / "consola.ttf"],
}
_registered: dict[str, str] = {}
_rupee_ok = True


def _rgb(c):
    return tuple(v / 255 for v in c)


def _fonts() -> dict[str, str]:
    """Register TTFs once. Falls back to matplotlib's DejaVu, then to Helvetica (₹ spelled 'Rs')."""
    global _rupee_ok
    if _registered:
        return _registered
    try:
        import matplotlib

        dv = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        extra = {"reg": dv / "DejaVuSans.ttf", "bold": dv / "DejaVuSans-Bold.ttf", "black": dv / "DejaVuSans-Bold.ttf",
                 "mono": dv / "DejaVuSansMono-Bold.ttf"}
    except Exception:
        extra = {}
    for role, cands in FONTS.items():
        for p in cands + ([extra[role]] if role in extra else []):
            if p.exists():
                name = f"LM-{role}"
                f = TTFont(name, str(p))
                pdfmetrics.registerFont(f)
                if role == "bold" and 0x20B9 not in f.face.charToGlyph:
                    _rupee_ok = False
                _registered[role] = name
                break
        else:
            _registered[role] = {"reg": "Helvetica", "bold": "Helvetica-Bold", "black": "Helvetica-Bold",
                                 "mono": "Courier-Bold"}[role]
            _rupee_ok = False
    return _registered


def _t(text: str) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if _rupee_ok else text.replace("₹", "Rs ")


def _cards(sc: dict) -> list[dict]:
    c = sc.get("cards") or {}
    out = list(c.get("open_loop") or [])
    for g in c.get("evidence") or []:
        out += list(g or [])
    return out + list(c.get("payoff") or [])


def _uniq(items: list[str], limit: int) -> list[str]:
    seen, out = set(), []
    for x in items:
        k = re.sub(r"[^a-z0-9]", "", x.lower())
        if x and k not in seen:
            seen.add(k)
            out.append(x)
    return out[:limit]


def content(sc: dict) -> dict:
    cards = _cards(sc)
    stats = []
    for c in cards:
        if c.get("type") == "stat" and c.get("value") and c.get("label"):
            stats.append((str(c["value"]), str(c["label"]), c.get("tone") == "pink"))
    seen, numbers = set(), []
    for v, l, pink in stats:
        if v not in seen:
            seen.add(v)
            numbers.append((v, l, pink))
    how = _uniq([p for c in cards if c.get("type") == "breakdown" for p in (c.get("points") or [])], 6)
    steps = _uniq([p for c in cards if c.get("type") in ("action", "checklist")
                   for p in (c.get("steps") or c.get("items") or [])] + list(sc.get("takeaways") or []), 6)
    return {"title": sc.get("topic") or "Aaj ki paise ki baat",
            "story": E.clean_display_headline(sc.get("headline", "")), "source": sc.get("source", ""),
            "numbers": numbers[:3], "how": how, "steps": steps,
            "twist": (sc.get("beats") or {}).get("payoff", ""), "hook": sc.get("caption_hook", "")}


def make_lead_magnet(date_str: str) -> Path:
    out = day_dir(date_str)
    sc = read_json(out / "script.json")
    if not sc:
        raise RuntimeError("script.json missing")
    f = _fonts()
    d = content(sc)
    handle = (env("CHANNEL_HANDLE") or "@themoneyfiles.in").strip()
    pdf = out / "lead_magnet.pdf"
    W, H = A4
    M = 40
    c = canvas.Canvas(str(pdf), pagesize=A4)
    c.setTitle(f"{d['title']} — 1-page cheat sheet ({date_str})")
    c.setAuthor(handle)

    # background + grid + gold strip
    c.setFillColorRGB(*_rgb(BG))
    c.rect(0, 0, W, H, stroke=0, fill=1)
    c.setStrokeColorRGB(0x14 / 255, 0x18 / 255, 0x1E / 255)
    c.setLineWidth(0.5)
    for x in range(0, int(W), 28):
        c.line(x, 0, x, H)
    for y in range(0, int(H), 28):
        c.line(0, y, W, y)
    c.setFillColorRGB(*_rgb(GOLD))
    c.rect(0, H - 6, W, 6, stroke=0, fill=1)

    def text(x, y, s, font, size, color, anchor="l"):
        c.setFont(font, size)
        c.setFillColorRGB(*_rgb(color))
        s = _t(s)
        if anchor == "r":
            c.drawRightString(x, y, s)
        elif anchor == "c":
            c.drawCentredString(x, y, s)
        else:
            c.drawString(x, y, s)

    def para(x, y, s, font, size, color, width, lead=1.32, max_lines=99):
        lines = simpleSplit(_t(s), font, size, width)[:max_lines]
        for ln in lines:
            text(x, y, ln, font, size, color)
            y -= size * lead
        return y

    def panel(x, y_top, w, h, accent=None):
        c.setFillColorRGB(*_rgb(PANEL))
        c.setStrokeColorRGB(*_rgb(LINE))
        c.setLineWidth(1)
        c.roundRect(x, y_top - h, w, h, 8, stroke=1, fill=1)
        if accent:
            c.setFillColorRGB(*_rgb(accent))
            c.rect(x, y_top - h, 4, h, stroke=0, fill=1)

    def section(y, label, color=GOLD):
        text(M, y, label, f["mono"], 9, color)
        c.setStrokeColorRGB(*_rgb(LINE))
        c.line(M + c.stringWidth(label, f["mono"], 9) + 10, y + 3, W - M, y + 3)
        return y - 20

    # header
    y = H - 34
    text(M, y, "● 1-PAGE CHEAT SHEET", f["mono"], 9, PINK)
    text(W - M, y, f"{handle}  ·  {date_str}", f["mono"], 9, MUTED, "r")
    y -= 38
    y = para(M, y, d["title"].upper(), f["black"], 25, FG, W - 2 * M, lead=1.1, max_lines=2) - 4
    if d["story"]:
        y = para(M, y, f"Story: {d['story']}" + (f"  ({d['source']})" if d["source"] else ""), f["reg"], 9.5, MUTED,
                 W - 2 * M, max_lines=2)
    y -= 14

    # key numbers
    if d["numbers"]:
        y = section(y, "KEY NUMBERS")
        n = len(d["numbers"])
        gap = 10
        bw = (W - 2 * M - gap * (n - 1)) / n
        bh = 68
        for i, (v, l, pink) in enumerate(d["numbers"]):
            x = M + i * (bw + gap)
            panel(x, y + 6, bw, bh)
            size = 22 if len(v) <= 10 else 17
            text(x + bw / 2, y - 24, v, f["black"], size, PINK if pink else GOLD, "c")
            for j, ln in enumerate(simpleSplit(_t(l.upper()), f["bold"], 8, bw - 16)[:2]):
                text(x + bw / 2, y - 42 - j * 10, ln, f["bold"], 8, MUTED, "c")
        y -= bh + 14

    # how it works
    if d["how"]:
        y = section(y, "HOW IT WORKS")
        for i, p in enumerate(d["how"], 1):
            text(M, y, f"{i:02d}", f["mono"], 11, GOLD)
            y = para(M + 30, y, p, f["bold"], 11.5, FG, W - 2 * M - 30, max_lines=2) - 5
        y -= 8

    # checklist
    if d["steps"]:
        y = section(y, "YOUR ACTION CHECKLIST", GREEN)
        for s_ in d["steps"]:
            c.setStrokeColorRGB(*_rgb(GREEN))
            c.setLineWidth(1.4)
            c.roundRect(M, y - 3, 12, 12, 2.5, stroke=1, fill=0)
            y = para(M + 24, y, s_, f["bold"], 11.5, FG, W - 2 * M - 24, max_lines=2) - 7
        y -= 8

    # twist
    if d["twist"]:
        lines = simpleSplit(_t(d["twist"]), f["reg"], 11, W - 2 * M - 34)[:5]
        h = 30 + len(lines) * 15
        y = section(y, "THE TWIST", PINK)
        panel(M, y + 8, W - 2 * M, h, accent=PINK)
        yy = y - 12
        for ln in lines:
            text(M + 20, yy, ln, f["reg"], 11, FG)
            yy -= 15
        y -= h + 10

    # footer
    c.setStrokeColorRGB(*_rgb(LINE))
    c.line(M, 64, W - M, 64)
    text(M, 46, f"Got this from {handle}? Comment '{TRIGGER}' on the video for tomorrow's sheet too.", f["bold"], 9.5, GOLD)
    text(M, 31, "Educational explainer, not financial advice. Check current rules with your bank / RBI / SEBI before acting.",
         f["reg"], 8, MUTED)
    c.showPage()
    c.save()
    return pdf


if __name__ == "__main__":
    import argparse

    from common import today_ist

    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    print(make_lead_magnet(ap.parse_args().date or today_ist()))
