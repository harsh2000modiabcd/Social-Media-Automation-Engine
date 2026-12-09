"""Stage 4 — autonomous video editor, cover generator and self-QC.

Style: #0B0D10 dark evidence board with a subtle grid, #F5F5F7 type,
#F5B041 gold for money/numbers, #FF3B6B crimson pink for scams/losses.

* 0–3s hook card gets a 1.15x punch-in; every ~2.5s evidence card gets a 1.07x
  Ken Burns push-in (visual reset + whoosh on each cut).
* Kinetic Hinglish captions burned above the 440px bottom safe zone
  (pill bottom edge at y = H - 440), dark pill backing, gold/pink keywords,
  active-word emphasis, never a duplicate consecutive frame.
* 1080x1920 ``cover.jpg`` with the 3-word shock hook.
* Self-QC: frames at 00:01 / 00:15 / 00:35 / 00:52 -> ``qc_frames/``,
  ffprobe A/V sync + frame-integrity checks, auto-fix and re-render on failure.

Outputs: ``final_short.mp4``, ``cover.jpg``, ``qc_frames/*.jpg``, ``qc_report.json``
Run standalone:  python scripts/3_edit_and_render.py [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import math
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from scipy.io import wavfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (BG, CAPTION_BOTTOM, FG, FPS, GOLD, GRID, MUTED, PANEL, PINK, SFX_DIR, H, W,  # noqa: E402
                    day_dir, ffmpeg_bin, is_money_token, is_pink_token, log, media_duration, probe,
                    read_json, run_cmd, today_ist, write_json)

S = 1.15                      # supersample factor = zoom headroom (crisp up to 1.15x)
BW, BH = round(W * S), round(H * S)
CX = 520                      # content centre (shifted left of the Shorts/Reels button column)
SR = 44100
QC_TIMES = [1, 15, 35, 52]
SLOT = 2.5                    # seconds per evidence card (visual reset)
HOOK_ZOOM, KB_ZOOM = 1.15, 1.07

# ====================================================================== fonts
_WIN = Path("C:/Windows/Fonts")


def _mpl_font(name: str) -> Path:
    import matplotlib

    return Path(matplotlib.get_data_path()) / "fonts" / "ttf" / name


FONT_FILES = {
    "black": [_WIN / "seguibl.ttf", _WIN / "segoeuib.ttf", _WIN / "arialbd.ttf"],
    "bold": [_WIN / "segoeuib.ttf", _WIN / "arialbd.ttf"],
    "regular": [_WIN / "segoeui.ttf", _WIN / "arial.ttf"],
    "mono": [_WIN / "consolab.ttf", _WIN / "consola.ttf"],
    "serif": [_WIN / "georgiab.ttf", _WIN / "segoeuib.ttf"],
}
_FALLBACK = {"black": "DejaVuSans-Bold.ttf", "bold": "DejaVuSans-Bold.ttf", "regular": "DejaVuSans.ttf",
             "mono": "DejaVuSansMono-Bold.ttf", "serif": "DejaVuSerif-Bold.ttf"}


@lru_cache(maxsize=None)
def font_path(kind: str) -> str:
    for p in FONT_FILES[kind]:
        if p.exists():
            return str(p)
    return str(_mpl_font(_FALLBACK[kind]))


@lru_cache(maxsize=512)
def font(kind: str, px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(font_path(kind), max(8, int(px)))


def s(v: float) -> int:
    """Design (1080x1920) coordinate -> supersampled base coordinate."""
    return int(round(v * S))


# ====================================================================== background
@lru_cache(maxsize=2)
def board_background(scale: float = S) -> Image.Image:
    w, h = round(W * scale), round(H * scale)
    arr = np.zeros((h, w, 3), dtype=np.float32)
    arr[:] = BG
    step = 54 * scale
    for i, x in enumerate(np.arange(0, w, step)):
        col = 30 if i % 4 == 0 else 20
        arr[:, int(x):int(x) + max(1, int(scale)), :] += (col - 11) * 0.55
    for i, y in enumerate(np.arange(0, h, step)):
        col = 30 if i % 4 == 0 else 20
        arr[int(y):int(y) + max(1, int(scale)), :, :] += (col - 11) * 0.55
    yy, xx = np.mgrid[0:h, 0:w]
    d = np.sqrt(((xx - w * 0.48) / (w * 0.75)) ** 2 + ((yy - h * 0.42) / (h * 0.62)) ** 2)
    arr *= np.clip(1.08 - 0.55 * d ** 2, 0.35, 1.08)[..., None]
    rng = np.random.default_rng(5)
    arr += rng.normal(0, 2.2, (h, w, 1))
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    dr = ImageDraw.Draw(img)
    m, L = int(40 * scale), int(36 * scale)
    for (cx, cy, sx, sy) in [(m, m, 1, 1), (w - m, m, -1, 1), (m, h - m, 1, -1), (w - m, h - m, -1, -1)]:
        dr.line([(cx, cy), (cx + sx * L, cy)], fill=(70, 76, 88), width=max(2, int(2 * scale)))
        dr.line([(cx, cy), (cx, cy + sy * L)], fill=(70, 76, 88), width=max(2, int(2 * scale)))
    return img


# ====================================================================== rich text
def word_color(word: str, pink_extra: set[str], default=FG):
    if is_pink_token(word, pink_extra):
        return PINK
    if is_money_token(word):
        return GOLD
    return default


def layout(words: list[str], f: ImageFont.FreeTypeFont, max_w: float):
    space = f.getlength(" ")
    lines, widths = [[]], [0.0]
    for w in words:
        ww = f.getlength(w)
        if lines[-1] and widths[-1] + space + ww > max_w:
            lines.append([])
            widths.append(0.0)
        if lines[-1]:
            widths[-1] += space
        lines[-1].append(w)
        widths[-1] += ww
    return lines, widths


def fit_text(text: str, kind: str, max_px: int, min_px: int, max_w: float, max_lines: int):
    words = text.split()
    size = max_px
    while True:
        f = font(kind, size)
        lines, widths = layout(words, f, max_w)
        if (len(lines) <= max_lines and max(widths, default=0) <= max_w) or size <= min_px:
            return f, lines, widths
        size = max(min_px, size - 4)


def draw_rich(dr: ImageDraw.ImageDraw, text: str, cx: float, y: float, max_w: float, kind: str, max_px: int,
              min_px: int, max_lines: int, pink_extra: set[str], default=FG, align="center",
              line_gap: float = 1.16, upper: bool = False) -> float:
    """Draw word-colored wrapped text in base coords. Returns bottom y."""
    t = text.upper() if upper else text
    f, lines, widths = fit_text(t, kind, max_px, min_px, max_w, max_lines)
    lh = f.size * line_gap
    space = f.getlength(" ")
    for line, lw in zip(lines, widths):
        x = cx - lw / 2 if align == "center" else cx
        for w in line:
            dr.text((x, y), w, font=f, fill=word_color(w, pink_extra, default))
            x += f.getlength(w) + space
        y += lh
    return y


def text_center(dr, txt, cx, y, f, fill):
    w = f.getlength(txt)
    dr.text((cx - w / 2, y), txt, font=f, fill=fill)
    return w


def pill_tag(dr, text: str, cx: float, y: float, color, filled: bool = False, px: int = 30):
    f = font("mono", s(px))
    tw = f.getlength(text)
    pad_x, pad_y = s(22), s(12)
    box = [cx - tw / 2 - pad_x, y, cx + tw / 2 + pad_x, y + f.size + 2 * pad_y]
    if filled:
        dr.rounded_rectangle(box, radius=s(8), fill=color)
        dr.text((cx - tw / 2, y + pad_y - s(2)), text, font=f, fill=BG)
    else:
        dr.rounded_rectangle(box, radius=s(8), outline=color, width=s(3))
        dr.text((cx - tw / 2, y + pad_y - s(2)), text, font=f, fill=color)
    return box[3]


def glow_text(base: Image.Image, txt: str, cx: float, y: float, f, color, radius: int = 22):
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    text_center(ld, txt, cx, y, f, color + (170,))
    layer = layer.filter(ImageFilter.GaussianBlur(radius))
    base.alpha_composite(layer)
    text_center(ImageDraw.Draw(base), txt, cx, y, f, color)


def fit_single(txt: str, kind: str, max_px: int, max_w: float) -> ImageFont.FreeTypeFont:
    size = max_px
    while size > 20 and font(kind, size).getlength(txt) > max_w:
        size -= 4
    return font(kind, size)


# ====================================================================== cards
BEAT_TAGS = {"hook": "BREAKING", "open_loop": "THE QUESTION", "ev1": "EVIDENCE 01", "ev2": "EVIDENCE 02",
             "ev3": "EVIDENCE 03", "payoff": "THE TWIST"}


def _new_base() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = board_background().convert("RGBA")
    return img, ImageDraw.Draw(img)


def _beat_tag(dr, beat: str):
    color = PINK if beat in ("hook", "payoff", "ev3") else GOLD
    pill_tag(dr, BEAT_TAGS.get(beat, "EXHIBIT"), s(CX), s(250), color, filled=beat in ("payoff",))


def card_hook(card: dict, beat: str, pe: set[str]) -> Image.Image:
    img, dr = _new_base()
    words = (card.get("hook_words") or "PAISA KHATRE MEIN").upper().split()
    # stamp
    stamp = Image.new("RGBA", (s(420), s(110)), (0, 0, 0, 0))
    sd = ImageDraw.Draw(stamp)
    sd.rounded_rectangle([s(4), s(4), s(416), s(106)], radius=s(10), outline=PINK, width=s(6))
    text_center(sd, "BREAKING", s(210), s(18), font("black", s(64)), PINK)
    stamp = stamp.rotate(-5, expand=True, resample=Image.BICUBIC)
    img.alpha_composite(stamp, (s(CX) - stamp.width // 2, s(300)))
    colors = []
    for w in words:
        c = word_color(w, pe, FG)
        colors.append(c)
    if all(c == FG for c in colors) and len(words) > 1:
        colors[-1] = PINK
        colors[len(words) // 2 - (1 if len(words) == 2 else 0)] = GOLD if len(words) > 2 else colors[0]
    # stack fits between the stamp and y=1200 so the 1.15x punch-in never pushes it into the caption pill
    sizes = [fit_single(w, "black", s(205), s(900)).size for w in words]
    total_h = sum(int(sz * 1.02) for sz in sizes)
    scale = min(1.0, s(640) / max(1, total_h))
    y = s(500)
    for w, c, sz in zip(words, colors, sizes):
        f = font("black", int(sz * scale))
        if c == FG:
            text_center(dr, w, s(CX), y, f, c)
        else:
            glow_text(img, w, s(CX), y, f, c, radius=s(24))
            dr = ImageDraw.Draw(img)
        y += int(f.size * 1.02)
    dr.rectangle([s(CX - 160), y + s(36), s(CX + 160), y + s(46)], fill=GOLD)
    text_center(dr, "LAST 24 HOURS  ·  INDIA", s(CX), y + s(76), font("mono", s(30)), MUTED)
    return img.convert("RGB")


def card_question(card, beat, pe):
    img, dr = _new_base()
    qlayer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    text_center(ImageDraw.Draw(qlayer), "?", s(CX + 40), s(280), font("black", s(1100)), PINK + (26,))
    img.alpha_composite(qlayer)
    dr = ImageDraw.Draw(img)
    _beat_tag(dr, beat)
    y = draw_rich(dr, card.get("text", ""), s(CX), s(640), s(880), "black", s(108), s(64), 5, pe, upper=True)
    if beat == "open_loop":
        pill_tag(dr, "JAWAB  →  END MEIN", s(CX), y + s(70), PINK, px=32)
    return img.convert("RGB")


def card_stat(card, beat, pe):
    img, dr = _new_base()
    _beat_tag(dr, beat)
    tone = PINK if card.get("tone") == "pink" else GOLD
    label = str(card.get("label", ""))
    y = draw_rich(dr, label, s(CX), s(470), s(860), "bold", s(52), s(36), 3, pe, default=MUTED, upper=True)
    val = str(card.get("value", ""))
    f = fit_single(val, "black", s(250), s(920))
    vy = max(y + s(70), s(700))
    glow_text(img, val, s(CX), vy, f, tone, radius=s(30))
    dr = ImageDraw.Draw(img)
    by = vy + int(f.size * 1.25)
    dr.rectangle([s(CX - 220), by, s(CX + 220), by + s(12)], fill=tone)
    note = card.get("note")
    if note:
        draw_rich(dr, note, s(CX), by + s(60), s(860), "bold", s(44), s(32), 2, pe, default=(200, 203, 210))
    return img.convert("RGB")


@lru_cache(maxsize=32)
def _chart_png(title: str, labels: tuple, values: tuple, unit: str, tone: str, wpx: int, hpx: int) -> Image.Image:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    fm_path = font_path("bold")
    font_manager.fontManager.addfont(fm_path)
    fam = font_manager.FontProperties(fname=fm_path).get_name()
    plt.rcParams["font.family"] = fam
    col = "#FF3B6B" if tone == "pink" else "#F5B041"
    dpi = 100
    fig = plt.figure(figsize=(wpx / dpi, hpx / dpi), dpi=dpi)
    fig.patch.set_alpha(0)
    ax = fig.add_axes([0.06, 0.16, 0.9, 0.74])
    ax.set_facecolor((0, 0, 0, 0))
    vals = list(values)
    colors = [col] * len(vals)
    if tone != "pink" and len(vals) > 1:
        colors[-1] = "#FF3B6B" if vals[-1] < vals[0] else col
    bars = ax.bar(range(len(vals)), vals, color=colors, width=0.62, zorder=3)
    ax.set_xticks(range(len(vals)))
    ax.set_xticklabels([str(l)[:14] for l in labels], color="#F5F5F7", fontsize=hpx / 26)
    ax.tick_params(axis="y", colors="#8A919E", labelsize=hpx / 34)
    ax.tick_params(axis="x", length=0, pad=hpx / 60)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color("#3A404A")
    ax.grid(axis="y", color="#1F242C", linewidth=1.2, zorder=0)
    ax.set_yticks([])
    top = max(vals + [0]) or 1
    ax.set_ylim(min(0, min(vals)) * 1.15, top * 1.22)
    for b, v in zip(bars, vals):
        txt = f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.1f}".rstrip("0").rstrip(".")
        u = unit.strip()
        if u in ("₹", "$", "Rs", "Rs."):
            txt = ("₹" if u != "$" else "$") + txt
        elif u == "%":
            txt += "%"
        elif u and len(u) <= 4:
            txt += f" {u}"
        ax.text(b.get_x() + b.get_width() / 2, b.get_height() + top * 0.03, txt,
                ha="center", va="bottom", color="#F5F5F7", fontsize=hpx / 24, zorder=4)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", transparent=True, dpi=dpi)
    plt.close(fig)
    buf.seek(0)
    return Image.open(buf).convert("RGBA")


def card_chart(card, beat, pe):
    img, dr = _new_base()
    _beat_tag(dr, beat)
    box = [s(CX - 460), s(360), s(CX + 460), s(1300)]
    dr.rounded_rectangle(box, radius=s(28), fill=PANEL + (235,), outline=(38, 43, 51), width=s(3))
    y = draw_rich(dr, card.get("title", ""), s(CX), s(400), s(820), "black", s(62), s(40), 2, pe, upper=True)
    unit = str(card.get("unit", ""))
    if unit:
        f = font("mono", s(28))
        text_center(dr, f"UNIT: {unit}".upper(), s(CX), y + s(14), f, MUTED)
        y += s(56)
    ch = _chart_png(str(card.get("title", "")), tuple(card["labels"]), tuple(card["values"]), unit,
                    card.get("tone", "gold"), s(880), box[3] - int(y) - s(40))
    img.alpha_composite(ch, (s(CX) - ch.width // 2, int(y) + s(20)))
    return img.convert("RGB")


def card_headline(card, beat, pe):
    img, _ = _new_base()
    _beat_tag(ImageDraw.Draw(img), beat)
    pw, ph = s(900), s(760)
    paper = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    pd = ImageDraw.Draw(paper)
    pd.rectangle([0, 0, pw, ph], fill=(236, 233, 224, 255))
    rng = np.random.default_rng(len(card.get("text", "")))
    for _ in range(14):  # faint print lines texture
        yy = int(rng.integers(s(40), ph - s(40)))
        pd.line([(s(30), yy), (pw - s(30), yy)], fill=(226, 222, 212, 255), width=1)
    src = (card.get("source") or "NEWS REPORT").upper()[:34]
    fsrc = font("mono", s(30))
    pd.text((s(48), s(46)), src, font=fsrc, fill=(140, 30, 50))
    pd.text((pw - s(48) - fsrc.getlength("LAST 24H"), s(46)), "LAST 24H", font=fsrc, fill=(120, 120, 120))
    pd.rectangle([s(48), s(98), pw - s(48), s(102)], fill=(30, 30, 30))
    f, lines, widths = fit_text(card.get("text", ""), "serif", s(76), s(42), pw - s(110), 6)
    yy = s(140)
    for line, lw in zip(lines, widths):
        x = s(52)
        for w in line:
            c = (200, 20, 60) if is_pink_token(w, pe) else (150, 95, 0) if is_money_token(w) else (22, 22, 24)
            pd.text((x, yy), w, font=f, fill=c)
            x += f.getlength(w) + f.getlength(" ")
        yy += int(f.size * 1.2)
    paper = paper.crop((0, 0, pw, min(ph, yy + s(60))))
    angle = -2.2 if len(card.get("text", "")) % 2 else 1.8
    shadow = Image.new("RGBA", (paper.width + s(80), paper.height + s(80)), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle([s(40), s(52), s(40) + paper.width, s(52) + paper.height], fill=(0, 0, 0, 200))
    shadow = shadow.filter(ImageFilter.GaussianBlur(s(22))).rotate(angle, expand=True, resample=Image.BICUBIC)
    rp = paper.rotate(angle, expand=True, resample=Image.BICUBIC)
    top = s(780) - rp.height // 2
    img.alpha_composite(shadow, (s(CX) - shadow.width // 2, top - s(30)))
    img.alpha_composite(rp, (s(CX) - rp.width // 2, top))
    dr = ImageDraw.Draw(img)
    px, py = s(CX), top + s(10)
    dr.ellipse([px - s(24), py - s(24), px + s(24), py + s(24)], fill=PINK, outline=(120, 10, 40), width=s(3))
    dr.ellipse([px - s(9), py - s(14), px + s(3), py - s(4)], fill=(255, 170, 190))
    return img.convert("RGB")


def card_contrast(card, beat, pe):
    img, dr = _new_base()
    _beat_tag(dr, beat)
    colw = 420
    for side, (lab, val, tone) in enumerate([(card.get("left_label", ""), card.get("left_value", ""), GOLD),
                                              (card.get("right_label", ""), card.get("right_value", ""), PINK)]):
        cx = CX - 228 if side == 0 else CX + 228
        box = [s(cx - colw / 2), s(430), s(cx + colw / 2), s(1180)]
        dr.rounded_rectangle(box, radius=s(26), fill=PANEL + (240,), outline=tone, width=s(4))
        draw_rich(dr, str(lab), s(cx), s(480), s(colw - 60), "bold", s(46), s(30), 4, pe, default=MUTED, upper=True)
        f = fit_single(str(val), "black", s(130), s(colw - 50))
        glow_text(img, str(val), s(cx), s(850) - f.size // 2, f, tone, radius=s(18))
        dr = ImageDraw.Draw(img)
    dr.ellipse([s(CX - 62), s(745), s(CX + 62), s(869)], fill=BG, outline=FG, width=s(4))
    text_center(dr, "VS", s(CX), s(768), font("black", s(58)), FG)
    return img.convert("RGB")


def card_checklist(card, beat, pe):
    img, dr = _new_base()
    _beat_tag(dr, beat)
    y = draw_rich(dr, card.get("title", "AAJ HI KAREIN"), s(CX), s(400), s(880), "black", s(80), s(50), 2, pe,
                  upper=True)
    y += s(50)
    for i, item in enumerate((card.get("items") or [])[:4], 1):
        cy = y + s(50)
        dr.ellipse([s(110), cy - s(42), s(194), cy + s(42)], outline=GOLD, width=s(5))
        text_center(dr, str(i), s(152), cy - s(34), font("black", s(54)), GOLD)
        f, lines, widths = fit_text(str(item), "bold", s(54), s(38), s(740), 2)
        ty = cy - (len(lines) * f.size * 1.15) / 2
        for line in lines:
            x = s(230)
            for w in line:
                dr.text((x, ty), w, font=f, fill=word_color(w, pe))
                x += f.getlength(w) + f.getlength(" ")
            ty += f.size * 1.15
        y = max(cy + s(70), ty + s(30))
    return img.convert("RGB")


def card_quote(card, beat, pe):
    img, dr = _new_base()
    _beat_tag(dr, beat)
    text_center(dr, "\u201C", s(CX), s(330), font("serif", s(340)), GOLD)
    y = draw_rich(dr, card.get("text", ""), s(CX), s(640), s(880), "black", s(88), s(52), 6, pe)
    src = card.get("source")
    if src:
        text_center(dr, f"— {src}".upper()[:40], s(CX), y + s(40), font("mono", s(32)), MUTED)
    return img.convert("RGB")


RENDERERS = {"hook": card_hook, "question": card_question, "stat": card_stat, "chart": card_chart,
             "headline": card_headline, "contrast": card_contrast, "checklist": card_checklist,
             "quote": card_quote}


def render_card(card: dict, beat: str, pe: set[str]) -> Image.Image:
    fn = RENDERERS.get(card.get("type"), card_quote)
    try:
        return fn(card, beat, pe)
    except Exception as e:  # a bad card must never kill the render
        log(f"  card {card.get('type')} failed ({e}); using quote card")
        return card_quote({"text": str(card.get("text") or card.get("title") or card.get("value") or "")}, beat, pe)


# ====================================================================== timeline
BEATS = ["hook", "open_loop", "ev1", "ev2", "ev3", "payoff"]


def _sentences(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if len(x.strip().split()) >= 3]


def build_slots(sc: dict, timings: list[dict], total: float, trends: dict) -> list[dict]:
    first: dict[str, float] = {}
    for w in timings:
        first.setdefault(w["beat"], w["start"])
    present = [b for b in BEATS if b in first]
    bounds = []
    for i, b in enumerate(present):
        st = 0.0 if i == 0 else max(0.0, first[b] - 0.12)
        en = total if i == len(present) - 1 else max(st + 0.5, first[present[i + 1]] - 0.12)
        bounds.append((b, st, en))
    cards = sc.get("cards") or {}
    ev = cards.get("evidence") or [[], [], []]
    pools = {"open_loop": list(cards.get("open_loop") or []), "payoff": list(cards.get("payoff") or [])}
    for i in range(3):
        pools[f"ev{i + 1}"] = list(ev[i] if i < len(ev) else [])
    beat_text = {"open_loop": sc["beats"]["open_loop"], "payoff": sc["beats"]["payoff"]}
    for i in range(3):
        beat_text[f"ev{i + 1}"] = sc["beats"]["evidence"][i]
    used_heads = {c.get("text") for p in pools.values() for c in p if c.get("type") == "headline"}
    spare_heads = [h for h in (trends or {}).get("headlines", []) if h["title"] not in used_heads][:12]
    slots = []
    for beat, st, en in bounds:
        if beat == "hook":
            slots.append({"beat": beat, "start": st, "end": en, "kind": "hook",
                          "card": {"type": "hook", "hook_words": sc.get("hook_words", ""),
                                   "line": sc["beats"]["hook"]}})
            continue
        dur = en - st
        n = max(1, round(dur / SLOT))
        pool = pools.get(beat, [])
        extras = [{"type": "quote", "text": t, "source": ""} for t in _sentences(beat_text.get(beat, ""))]
        while len(pool) < n and (extras or spare_heads):
            if extras:
                pool.append(extras.pop(0))
            if len(pool) < n and spare_heads:
                h = spare_heads.pop(0)
                pool.append({"type": "headline", "text": h["title"], "source": h["source"]})
        if not pool:
            pool = [{"type": "question", "text": beat_text.get(beat, "")[:80]}]
        for k in range(n):
            card = pool[k % len(pool)]
            if slots and slots[-1]["card"] is card and len(pool) > 1:
                card = pool[(k + 1) % len(pool)]
            slots.append({"beat": beat, "start": st + dur * k / n, "end": st + dur * (k + 1) / n,
                          "kind": "kb", "card": card})
    slots[-1]["end"] = total
    return slots


def ease_out(x: float) -> float:
    return 1 - (1 - min(1.0, max(0.0, x))) ** 3


def ease_in_out(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def zoom_at(slot: dict, t: float) -> float:
    p = (t - slot["start"]) / max(0.001, slot["end"] - slot["start"])
    if slot["kind"] == "hook":
        # punch-in: snap to 1.12x in 0.35s, then creep to exactly 1.15x by the end of the hook
        punch = 1 + 0.12 * ease_out((t - slot["start"]) / 0.35)
        return punch + 0.03 * ease_in_out(p)
    return 1 + (KB_ZOOM - 1) * ease_in_out(p)


# ====================================================================== captions
def build_chunks(timings: list[dict]) -> list[dict]:
    chunks, cur = [], []
    for i, w in enumerate(timings):
        cur.append(w)
        txt = " ".join(x["w"] for x in cur)
        end_punct = w["w"][-1:] in ".?!,:;"
        nxt_beat = timings[i + 1]["beat"] if i + 1 < len(timings) else None
        if len(cur) >= 3 or len(txt) >= 16 or end_punct or nxt_beat != w["beat"]:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    out = []
    for i, c in enumerate(chunks):
        start = c[0]["start"]
        end = chunks[i + 1][0]["start"] if i + 1 < len(chunks) else c[-1]["end"] + 0.4
        words = [re.sub(r"[,;:]+$", "", x["w"]) for x in c]
        if out and [w.upper() for w in words] == [w.upper() for w in out[-1]["words"]]:
            out[-1]["end"] = end          # never two identical consecutive captions
            out[-1]["starts"] += [x["start"] for x in c]
            continue
        out.append({"words": words, "starts": [x["start"] for x in c], "start": start, "end": end})
    return out


@lru_cache(maxsize=256)
def caption_image(words: tuple, active: int, pe_key: tuple) -> Image.Image:
    pe = set(pe_key)
    up = [w.upper() for w in words]
    size = 76
    while True:
        f = font("black", size)
        space = f.getlength(" ")
        widths = [f.getlength(w) for w in up]
        total = sum(widths) + space * (len(up) - 1)
        if total <= 860 or size <= 44:
            break
        size -= 4
    pad_x, pad_y = 38, 24
    asc, desc = f.getmetrics()
    th = asc + desc
    cw, ch = int(total + 2 * pad_x), int(th + 2 * pad_y)
    img = Image.new("RGBA", (cw, ch + 8), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, cw - 1, ch - 1], radius=28, fill=(6, 7, 10, 200))
    d.rounded_rectangle([0, 0, cw - 1, ch - 1], radius=28, outline=(255, 255, 255, 28), width=2)
    x = pad_x
    for i, (w, ww) in enumerate(zip(up, widths)):
        kw = word_color(words[i], pe, None)
        if i == active:
            col = kw or FG
            d.rectangle([x, ch - pad_y + 2, x + ww, ch - pad_y + 8], fill=(kw or GOLD) + (255,))
        else:
            col = kw or (196, 199, 207)
        d.text((x, pad_y - 2), w, font=f, fill=col + (255,) if len(col) == 3 else col)
        x += ww + space
    return img


# ====================================================================== header overlay
@lru_cache(maxsize=64)
def header_overlay(idx: int, total: int, date_label: str) -> Image.Image:
    img = Image.new("RGBA", (W, 130), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    f = font("mono", 26)
    d.ellipse([60, 66, 76, 82], fill=PINK)
    d.text((88, 60), f"CASE FILE · {date_label}", font=f, fill=(150, 156, 168))
    label = f"EXHIBIT {idx:02d}/{total:02d}"
    d.text((W - 60 - f.getlength(label), 60), label, font=f, fill=GOLD)
    return img


# ====================================================================== audio mix
def _read_wav(path: Path) -> np.ndarray:
    sr, data = wavfile.read(str(path))
    data = data.astype(np.float32) / (32768.0 if data.dtype == np.int16 else 1.0)
    if data.ndim == 1:
        data = np.stack([data, data], axis=1)
    return data[:, :2]


def mix_audio(out_dir: Path, slots: list[dict], total: float) -> Path:
    voice_wav = out_dir / "voice_tmp.wav"
    r = run_cmd([ffmpeg_bin(), "-y", "-i", str(out_dir / "voiceover.mp3"), "-ac", "2", "-ar", str(SR),
                 "-c:a", "pcm_s16le", str(voice_wav)])
    if r.returncode != 0:
        raise RuntimeError("voice decode failed: " + r.stderr[-300:])
    voice = _read_wav(voice_wav)
    voice_wav.unlink(missing_ok=True)
    n = int(round(total * SR))
    mix = np.zeros((n, 2), dtype=np.float32)
    rms = float(np.sqrt(np.mean(voice ** 2))) + 1e-9
    voice *= (10 ** (-16 / 20)) / rms                       # voice at -16 dBFS RMS
    m = min(n, len(voice))
    mix[:m] += voice[:m]
    bed = _read_wav(SFX_DIR / "tension_bed.wav")           # already -24 dBFS RMS
    if len(bed) < n:
        bed = np.concatenate([bed] * (n // len(bed) + 1))
    bed = bed[:n].copy()
    fade = int(1.2 * SR)
    bed[-fade:] *= np.linspace(1, 0, fade)[:, None]
    mix += bed

    def add(sfx: np.ndarray, at: float, gain_db: float):
        i = int(max(0.0, at) * SR)
        if i >= n:
            return
        seg = sfx[: n - i] * (10 ** (gain_db / 20))
        mix[i:i + len(seg)] += seg

    whoosh, drop = _read_wav(SFX_DIR / "whoosh.wav"), _read_wav(SFX_DIR / "bass_drop.wav")
    add(drop, 0.0, -5)
    for sl in slots[1:]:
        if sl["beat"] == "payoff" and (sl is next(x for x in slots if x["beat"] == "payoff")):
            add(drop, sl["start"] - 0.05, -6)
        add(whoosh, sl["start"] - 0.28, -13)
    a = np.abs(mix)
    knee = 0.85
    mix = np.where(a > knee, np.sign(mix) * (knee + (1 - knee) * np.tanh((a - knee) / (1 - knee))), mix)
    out = out_dir / "final_mix.wav"
    wavfile.write(str(out), SR, (np.clip(mix, -1, 1) * 32767).astype(np.int16))
    return out


# ====================================================================== render
def render_video(out_dir: Path, sc: dict, slots: list[dict], chunks: list[dict], total: float,
                 audio: Path, progress=None, jitter: bool = False) -> dict:
    nframes = int(math.ceil(total * FPS))
    pe = set(sc.get("pink_words") or [])
    pe_key = tuple(sorted(pe))
    date_label = sc.get("date", "")
    try:
        import datetime as _d

        date_label = _d.datetime.strptime(sc["date"], "%Y-%m-%d").strftime("%d %b %Y").upper()
    except Exception:
        pass
    out = out_dir / "final_short.mp4"
    tmp = out_dir / "final_short.tmp.mp4"
    errlog = open(out_dir / "ffmpeg_render.log", "w", encoding="utf-8")
    cmd = [ffmpeg_bin(), "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
           "-i", "-", "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p", "-profile:v", "high",
           "-r", str(FPS), "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-t", f"{nframes / FPS:.3f}",
           "-movflags", "+faststart", str(tmp)]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errlog, stdout=subprocess.DEVNULL,
                            creationflags=flags)
    si, ci = 0, 0
    cur_img, cur_idx = None, -1
    prev_hash, dupes = None, 0
    pop_frames = 4
    try:
        for fi in range(nframes):
            t = fi / FPS
            while si + 1 < len(slots) and t >= slots[si + 1]["start"]:
                si += 1
            slot = slots[si]
            if cur_idx != si:
                cur_img = render_card(slot["card"], slot["beat"], pe)
                cur_idx = si
            z = zoom_at(slot, t)
            cw, ch = BW / z, BH / z
            p = ease_in_out((t - slot["start"]) / max(0.001, slot["end"] - slot["start"]))
            drift = (1 if si % 2 else -1) * 0.25 * p
            x0 = (BW - cw) / 2 * (1 + drift)
            y0 = (BH - ch) / 2 * (1 - 0.35 * p)
            k = fi - int(round(slot["start"] * FPS))
            if slot["kind"] == "kb" and 0 <= k < 3:      # visual reset: quick slide-up into the new card
                y0 = min(BH - ch, y0 + (3 - k) * s(14))
            if jitter:
                x0 += (fi % 2) * 0.6
            frame = cur_img.resize((W, H), Image.BILINEAR, box=(x0, y0, x0 + cw, y0 + ch))
            if slot["kind"] == "kb" and 0 <= k < 2:
                frame = Image.blend(frame, Image.new("RGB", (W, H), FG), 0.16 if k == 0 else 0.07)
            frame.paste(hd := header_overlay(si + 1, len(slots), date_label), (0, 0), hd)
            dr = ImageDraw.Draw(frame)
            dr.rectangle([0, 0, int(W * (fi + 1) / nframes), 7], fill=GOLD)
            # captions
            while ci + 1 < len(chunks) and t >= chunks[ci + 1]["start"]:
                ci += 1
            c = chunks[ci] if chunks else None
            if c and c["start"] - 0.05 <= t < c["end"] + 0.05:
                active = 0
                for j, st in enumerate(c["starts"][:len(c["words"])]):
                    if t >= st:
                        active = j
                cap = caption_image(tuple(c["words"]), active, pe_key)
                kc = fi - int(round(c["start"] * FPS))
                if 0 <= kc < pop_frames:
                    sc_ = 0.86 + 0.14 * ease_out((kc + 1) / pop_frames)
                    cap = cap.resize((max(1, int(cap.width * sc_)), max(1, int(cap.height * sc_))), Image.BILINEAR)
                frame.paste(cap, (CX - cap.width // 2, CAPTION_BOTTOM - cap.height), cap)
            data = frame.tobytes()
            hsh = hashlib.blake2b(data[::4099], digest_size=8).digest()
            if hsh == prev_hash:
                dupes += 1
            prev_hash = hsh
            proc.stdin.write(data)
            if progress and fi % 30 == 0:
                progress(fi / nframes)
        proc.stdin.close()
        rc = proc.wait(timeout=600)
    except Exception:
        proc.kill()
        raise
    finally:
        errlog.close()
    if rc != 0:
        raise RuntimeError("ffmpeg encode failed: " + (out_dir / "ffmpeg_render.log").read_text(errors="replace")[-600:])
    tmp.replace(out)
    return {"frames": nframes, "duplicate_frames": dupes}


# ====================================================================== cover
def make_cover(out_dir: Path, sc: dict) -> Path:
    img = board_background(1.0).convert("RGBA")
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([CX - 520, 520, CX + 520, 1380], fill=GOLD + (70,))
    gd.ellipse([CX - 300, 900, CX + 400, 1500], fill=PINK + (60,))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(160)))
    wm = Image.new("RGBA", img.size, (0, 0, 0, 0))
    text_center(ImageDraw.Draw(wm), "₹", CX + 120, 260, font("black", 1150), GOLD + (22,))
    img.alpha_composite(wm)
    d = ImageDraw.Draw(img)
    f = font("mono", 34)
    tag = "₹ FINANCE FILES  ·  " + sc.get("date", "")
    tw = f.getlength(tag)
    d.rounded_rectangle([CX - tw / 2 - 28, 150, CX + tw / 2 + 28, 222], radius=10, fill=GOLD)
    d.text((CX - tw / 2, 164), tag, font=f, fill=BG)
    stamp = Image.new("RGBA", (520, 130), (0, 0, 0, 0))
    sd = ImageDraw.Draw(stamp)
    sd.rounded_rectangle([5, 5, 515, 125], radius=12, outline=PINK, width=8)
    text_center(sd, "EXPOSED", 260, 18, font("black", 82), PINK)
    stamp = stamp.rotate(-6, expand=True, resample=Image.BICUBIC)
    img.alpha_composite(stamp, (CX - stamp.width // 2, 300))
    words = (sc.get("hook_words") or "PAISA KHATRE MEIN").upper().split()[:3]
    pe = set(sc.get("pink_words") or [])
    cols = [word_color(w, pe, FG) for w in words]
    if all(c == FG for c in cols):
        cols = [FG, GOLD, PINK][-len(words):] if len(words) > 1 else [GOLD]
    y = 560
    d = ImageDraw.Draw(img)
    for w, c in zip(words, cols):
        fsz = fit_single(w, "black", 270, 980)
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        text_center(ImageDraw.Draw(sh), w, CX + 8, y + 12, fsz, (0, 0, 0, 230))
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)))
        d = ImageDraw.Draw(img)
        wdt = fsz.getlength(w)
        d.text((CX - wdt / 2, y), w, font=fsz, fill=c, stroke_width=6, stroke_fill=(0, 0, 0))
        y += int(fsz.size * 1.06)
    d.rectangle([CX - 200, y + 20, CX + 200, y + 34], fill=GOLD)
    teaser = sc.get("topic") or ""
    if teaser:
        draw_rich(d, teaser, CX, y + 80, 900, "bold", 56, 40, 2, pe, default=(225, 227, 232), upper=True)
    p = out_dir / "cover.jpg"
    img.convert("RGB").save(p, "JPEG", quality=93, optimize=True)
    return p


# ====================================================================== QC
def qc_check(out_dir: Path, expected: float, render_info: dict) -> dict:
    final = out_dir / "final_short.mp4"
    checks = []
    info = probe(final)
    v = next((st for st in info.get("streams", []) if st.get("codec_type") == "video"), {})
    a = next((st for st in info.get("streams", []) if st.get("codec_type") == "audio"), {})
    vd = float(v.get("duration") or 0)
    ad = float(a.get("duration") or 0)
    checks.append({"name": "video stream 1080x1920 h264", "ok": v.get("width") == W and v.get("height") == H
                   and v.get("codec_name") == "h264", "detail": f"{v.get('codec_name')} {v.get('width')}x{v.get('height')}"})
    checks.append({"name": "audio stream present", "ok": bool(a), "detail": a.get("codec_name", "missing")})
    checks.append({"name": "A/V sync (|video-audio| <= 0.15s)", "ok": bool(vd and ad and abs(vd - ad) <= 0.15),
                   "detail": f"video {vd:.2f}s / audio {ad:.2f}s", "kind": "sync"})
    checks.append({"name": "duration matches timeline (<=59s Short)", "ok": abs(vd - expected) <= 0.25 and vd <= 59.5,
                   "detail": f"{vd:.2f}s vs expected {expected:.2f}s", "kind": "sync"})
    checks.append({"name": "zero duplicate consecutive frames", "ok": render_info.get("duplicate_frames", 0) == 0,
                   "detail": f"{render_info.get('duplicate_frames', 0)} duplicates in {render_info.get('frames')} frames",
                   "kind": "frames"})
    qdir = out_dir / "qc_frames"
    qdir.mkdir(exist_ok=True)
    for old in qdir.glob("*.jpg"):
        old.unlink()
    hashes = []
    for ts in QC_TIMES:
        t = min(ts, max(0.0, vd - 0.5))
        p = qdir / f"qc_{ts:02d}s.jpg"
        r = run_cmd([ffmpeg_bin(), "-y", "-ss", f"{t:.2f}", "-i", str(final), "-frames:v", "1", "-q:v", "2", str(p)])
        ok, detail = False, "extract failed"
        if r.returncode == 0 and p.exists():
            try:
                im = Image.open(p).convert("L")
                arr = np.asarray(im, dtype=np.float32)
                cap = arr[CAPTION_BOTTOM - 140:CAPTION_BOTTOM, 80:1000]
                ok = im.size == (W, H) and arr.std() > 8 and 4 < arr.mean() < 200
                detail = f"{im.size[0]}x{im.size[1]} mean {arr.mean():.0f} std {arr.std():.0f} caption-zone std {cap.std():.0f}"
                hashes.append(hashlib.md5(arr[::16, ::16].tobytes()).hexdigest())
            except Exception as e:
                detail = f"unreadable: {e}"
        checks.append({"name": f"frame @00:{ts:02d} integrity", "ok": ok, "detail": detail, "kind": "frames",
                       "file": f"qc_frames/{p.name}"})
    checks.append({"name": "QC frames are distinct", "ok": len(set(hashes)) == len(hashes) == len(QC_TIMES),
                   "detail": f"{len(set(hashes))} unique of {len(QC_TIMES)}", "kind": "frames"})
    for c in checks:
        c["ok"] = bool(c["ok"])
    return {"passed": all(c["ok"] for c in checks), "checks": checks, "video_s": vd, "audio_s": ad}


def fix_sync(out_dir: Path, audio: Path, total: float) -> None:
    final = out_dir / "final_short.mp4"
    tmp = out_dir / "final_short.fix.mp4"
    r = run_cmd([ffmpeg_bin(), "-y", "-i", str(final), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", "copy", "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
                 "-movflags", "+faststart", str(tmp)])
    if r.returncode == 0:
        tmp.replace(final)


def run(date_str: str | None = None, progress=None) -> dict:
    date_str = date_str or today_ist()
    out = day_dir(date_str)
    sc = read_json(out / "script.json")
    timings = read_json(out / "word_timings.json")
    if not sc or not timings:
        raise RuntimeError("script.json / word_timings.json missing — run earlier stages first")
    trends = read_json(out / "trends.json", {}) or {}
    vdur = media_duration(out / "voiceover.mp3")
    total = round(min(59.0, vdur + 0.8), 3)
    slots = build_slots(sc, timings, total, trends)
    chunks = build_chunks(timings)
    log(f"Stage 4: editing {total:.1f}s Short — {len(slots)} cards, {len(chunks)} caption chunks")
    audio = mix_audio(out, slots, total)
    log("  audio mixed (voice -16 dBFS, tension bed -24 dBFS, whooshes + bass drops)")
    cover = make_cover(out, sc)
    log(f"  cover exported: {cover.name}")
    attempts, report, jitter = 0, None, False
    info = {}
    while attempts < 3:
        attempts += 1
        info = render_video(out, sc, slots, chunks, total, audio, progress=progress, jitter=jitter)
        log(f"  encoded final_short.mp4 ({info['frames']} frames, attempt {attempts})")
        report = qc_check(out, total, info)
        if report["passed"]:
            break
        bad = [c for c in report["checks"] if not c["ok"]]
        log("  QC issues: " + "; ".join(f"{c['name']} ({c['detail']})" for c in bad))
        if all(c.get("kind") == "sync" for c in bad):
            log("  auto-fix: re-muxing audio to video length")
            fix_sync(out, audio, total)
            report = qc_check(out, total, info)
            if report["passed"]:
                break
        log("  auto-fix: re-rendering with frame jitter")
        jitter = True
    report["attempts"] = attempts
    report["slots"] = [{"beat": x["beat"], "type": x["card"].get("type"), "start": round(x["start"], 2),
                        "end": round(x["end"], 2)} for x in slots]
    write_json(out / "qc_report.json", report)
    log(f"  QC {'PASSED' if report['passed'] else 'FAILED'} after {attempts} attempt(s)")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    a = ap.parse_args()
    rep = run(a.date)
    for c in rep["checks"]:
        print(("PASS " if c["ok"] else "FAIL ") + c["name"] + " — " + c["detail"])
