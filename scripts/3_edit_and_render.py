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
import json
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
                    day_dir, env, ffmpeg_bin, is_money_token, is_pink_token, load_env, log, media_duration, probe,
                    read_json, run_cmd, similarity, today_ist, write_json)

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


# ---------------------------------------------------------------- motion data charts
CHART_FPS = 24                 # chart sub-clip frame rate (redrawn 24x/s, composited into the 30fps cut)


def chart_spec(card: dict) -> dict | None:
    """Normalised chart for a card: a "chart" card, or any card carrying
    "chart_data": {"type": "line"|"bar", "labels": [...], "values": [...], "unit": "₹ Cr"}."""
    cd = card.get("chart_data") if isinstance(card.get("chart_data"), dict) else None
    src = cd or (card if card.get("type") == "chart" else None)
    if not src:
        return None
    try:
        values = [float(v) for v in src.get("values", [])]
        labels = [str(x) for x in src.get("labels", [])]
    except (TypeError, ValueError):
        return None
    if len(values) < 2 or len(values) != len(labels):
        return None
    style = (cd.get("type") if cd else None) or card.get("chart") or card.get("style") or "bar"
    style = "line" if str(style).lower() == "line" else "bar"
    tone = (cd or {}).get("tone") or card.get("tone") or ("pink" if values[-1] < values[0] else "gold")
    notes = src.get("notes") if isinstance(src.get("notes"), dict) else {}
    notes = {int(k): str(v) for k, v in notes.items() if str(k).isdigit() and int(k) < len(values)}
    return {"style": style, "labels": labels, "values": values, "unit": str(src.get("unit") or card.get("unit") or ""),
            "tone": "pink" if tone == "pink" else "gold", "notes": notes,
            "subtitle": str(card.get("subtitle") or (cd or {}).get("subtitle") or ""),
            "title": str(card.get("title") or (cd or {}).get("title") or card.get("label") or "")}


def fmt_chart_value(v: float, unit: str) -> str:
    u = unit.strip()
    pre = "₹" if u.startswith("₹") or u.lower().startswith("rs") else ("$" if u.startswith("$") else "")
    rest = re.sub(r"(?i)^(₹|rs\.?|\$)\s*", "", u)
    if pre and not rest and abs(v) >= 1e5:                 # plain ₹ amounts: Indian shorthand
        num, rest = (f"{v / 1e7:.2f}", "Cr") if abs(v) >= 1e7 else (f"{v / 1e5:.2f}", "lakh")
        num = num.rstrip("0").rstrip(".")
    elif abs(v) >= 100:
        num = f"{v:,.0f}"
    else:
        num = f"{v:,.2f}".rstrip("0").rstrip(".")
    if rest == "%":
        return f"{pre}{num}%"
    return f"{pre}{num}" + (f" {rest}" if rest and len(rest) <= 6 else "")


def _mpl():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    fm_path = font_path("bold")
    font_manager.fontManager.addfont(fm_path)
    plt.rcParams["font.family"] = font_manager.FontProperties(fname=fm_path).get_name()
    return plt


def chart_image(spec: dict, wpx: int, hpx: int, progress: float = 1.0) -> Image.Image:
    """One frame of the chart on a transparent canvas. progress 0 -> 1 grows the bars / draws the line."""
    plt = _mpl()
    col = "#FF3B6B" if spec["tone"] == "pink" else "#F5B041"
    vals, labels, n = spec["values"], spec["labels"], len(spec["values"])
    dpi = 100
    fig = plt.figure(figsize=(wpx / dpi, hpx / dpi), dpi=dpi)
    fig.patch.set_alpha(0)
    ax = fig.add_axes([0.06, 0.16, 0.9, 0.74])
    ax.set_facecolor((0, 0, 0, 0))
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color("#3A404A")
    ax.grid(axis="y", color="#1F242C", linewidth=1.2, zorder=0)
    ax.set_yticks([])
    ax.set_xticks(range(n))
    # 4+ labels: two-word labels go on two lines so neighbours never run into each other
    ticks = [str(l)[:14].replace(" ", "\n", 1) if n >= 4 and len(str(l)) > 7 else str(l)[:14] for l in labels]
    ax.set_xticklabels(ticks, color="#F5F5F7", fontsize=hpx / (26 if n <= 3 else 30), linespacing=1.0)
    ax.tick_params(axis="x", length=0, pad=hpx / 60)
    lo, hi = min(vals + [0]), max(vals + [0])
    span = (hi - lo) or abs(hi) or 1
    label_fs = hpx / 24
    p = min(1.0, max(0.0, progress))
    if spec["style"] == "bar":
        ax.set_ylim(lo - span * 0.15 if lo < 0 else 0, hi + span * 0.22)
        stagger = 0.45 / n
        for i, v in enumerate(vals):
            pi = min(1.0, max(0.0, (p - i * stagger) / (1 - (n - 1) * stagger)))
            pi = 1 - (1 - pi) ** 3                                # ease-out growth
            ax.bar(i, v * pi, color=col, width=0.62, zorder=3)
            if pi > 0.04:
                y = v * pi
                ax.text(i, y + (span * 0.03 if v >= 0 else -span * 0.03), fmt_chart_value(v * pi, spec["unit"]),
                        ha="center", va="bottom" if v >= 0 else "top", color="#F5F5F7", fontsize=label_fs,
                        alpha=min(1.0, pi * 1.6), zorder=4)
    else:
        ylo = lo - span * 0.18 if lo < 0 or min(vals) - span * 0.18 < 0 else max(0, min(vals) - span * 0.35)
        ax.set_ylim(min(ylo, min(vals) - span * 0.15), max(vals) + span * 0.3)
        ax.set_xlim(-0.35, n - 0.65)
        pos = (1 - (1 - p) ** 2) * (n - 1)                     # where the pen is along the line
        k = int(math.floor(pos))
        xs = list(range(k + 1))
        ys = vals[:k + 1]
        if k < n - 1:
            f = pos - k
            xs.append(k + f)
            ys.append(vals[k] + (vals[k + 1] - vals[k]) * f)
        ax.plot(xs, ys, color=col, linewidth=hpx / 40, alpha=0.18, solid_capstyle="round", zorder=2)   # glow
        ax.plot(xs, ys, color=col, linewidth=hpx / 110, solid_capstyle="round", zorder=3)
        ax.fill_between(xs, ys, ax.get_ylim()[0], color=col, alpha=0.10, zorder=1)
        ax.scatter([xs[-1]], [ys[-1]], s=(hpx / 22) ** 2, color=col, edgecolors="#0B0D10", linewidths=3, zorder=5)
        for i in range(k + 1):
            ax.text(i, vals[i] + span * 0.06, fmt_chart_value(vals[i], spec["unit"]), ha="center", va="bottom",
                    color="#F5F5F7", fontsize=label_fs * 0.9, zorder=6)
            note = spec.get("notes", {}).get(i)
            if note:                                        # call-out under the point once the pen reaches it
                ha = "right" if i == n - 1 and n > 2 else ("left" if i == 0 and n > 2 else "center")
                ax.annotate(note, (i, vals[i]), xytext=(0, -hpx / 9), textcoords="offset points", ha=ha,
                            va="top", color="#0B0D10", fontsize=label_fs * 0.72, fontweight="bold", zorder=7,
                            bbox={"boxstyle": "round,pad=0.35", "fc": col, "ec": "none"},
                            arrowprops={"arrowstyle": "-", "color": col, "lw": 2})
    buf = io.BytesIO()
    fig.savefig(buf, format="png", transparent=True, dpi=dpi)
    plt.close(fig)
    buf.seek(0)
    return Image.open(buf).convert("RGBA")


def chart_base(card: dict, beat: str, pe: set[str]) -> tuple[Image.Image, tuple[int, int, int, int], dict]:
    """Static part of a chart card (panel, title, unit) + the box the animated plot is drawn into."""
    spec = chart_spec(card)
    img, dr = _new_base()
    _beat_tag(dr, beat)
    box = [s(CX - 460), s(360), s(CX + 460), s(1300)]
    dr.rounded_rectangle(box, radius=s(28), fill=PANEL + (235,), outline=(38, 43, 51), width=s(3))
    y = draw_rich(dr, spec["title"], s(CX), s(400), s(820), "black", s(62), s(40), 2, pe, upper=True)
    if spec.get("subtitle"):
        text_center(dr, spec["subtitle"].upper(), s(CX), y + s(10), font("bold", s(36)),
                    PINK if spec["tone"] == "pink" else GOLD)
        y += s(58)
    elif spec["unit"]:
        text_center(dr, f"UNIT: {spec['unit']}".upper(), s(CX), y + s(14), font("mono", s(28)), MUTED)
        y += s(56)
    w, h = s(880), box[3] - int(y) - s(40)
    return img, (s(CX) - w // 2, int(y) + s(20), w, h), spec


def card_chart(card, beat, pe, progress: float = 1.0):
    img, (x, y, w, h), spec = chart_base(card, beat, pe)
    img.alpha_composite(chart_image(spec, w, h, progress), (x, y))
    return img.convert("RGB")


class ChartAnimator:
    """Draws a chart progressively across its slot: new plot frame 24x/s, full chart for the last ~20%."""

    def __init__(self, slot: dict, pe: set[str]):
        self.base, self.box, self.spec = chart_base(slot["card"], slot["beat"], pe)
        dur = max(0.5, slot["end"] - slot["start"])
        self.draw_s = max(1.2, 0.8 * dur)
        self.start = slot["start"]
        self.last_j, self.img, self.done = -1, None, False

    def frame(self, t: float) -> Image.Image:
        j = int((t - self.start) * CHART_FPS)
        if self.done or j == self.last_j:
            return self.img
        p = min(1.0, j / (self.draw_s * CHART_FPS))
        x, y, w, h = self.box
        img = self.base.copy()
        img.alpha_composite(chart_image(self.spec, w, h, p), (x, y))
        self.img, self.last_j, self.done = img.convert("RGB"), j, p >= 1.0
        return self.img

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


def _rows(dr, items, y, pe, marker):
    """Numbered / ticked rows inside a panel. marker(i, cy) draws the left badge."""
    for i, item in enumerate(items[:3], 1):
        f, lines, widths = fit_text(str(item), "bold", s(56), s(38), s(720), 2)
        block = len(lines) * f.size * 1.18
        cy = y + max(s(58), block / 2 + s(14))
        marker(i, cy)
        ty = cy - block / 2
        for line in lines:
            x = s(250)
            for w in line:
                dr.text((x, ty), w, font=f, fill=word_color(w, pe))
                x += f.getlength(w) + f.getlength(" ")
            ty += f.size * 1.18
        y = cy + max(s(58), block / 2 + s(14)) + s(26)
        if i < min(3, len(items)):
            dr.line([(s(120), y - s(13)), (s(CX + 440), y - s(13))], fill=(38, 43, 51), width=s(2))
    return y


def card_breakdown(card, beat, pe):
    """3-point breakdown: how the story works, step by step."""
    img, dr = _new_base()
    _beat_tag(dr, beat)
    y = draw_rich(dr, card.get("title", "KAISE HOTA HAI"), s(CX), s(380), s(880), "black", s(74), s(48), 2, pe,
                  upper=True)
    top = y + s(30)
    pts = card.get("points") or card.get("items") or []
    dr.rounded_rectangle([s(CX - 450), top, s(CX + 450), top + s(10)], radius=s(5), fill=GOLD)

    def badge(i, cy):
        dr.rounded_rectangle([s(110), cy - s(44), s(198), cy + s(44)], radius=s(16), fill=PANEL, outline=GOLD,
                             width=s(4))
        text_center(dr, f"0{i}", s(154), cy - s(32), font("black", s(50)), GOLD)

    _rows(dr, pts, top + s(50), pe, badge)
    return img.convert("RGB")


def card_action(card, beat, pe):
    """Actionable payoff: what the viewer should do today."""
    img, dr = _new_base()
    _beat_tag(dr, beat)
    y = pill_tag(dr, "AAPKA ACTION", s(CX), s(370), GOLD, filled=True, px=34) + s(36)
    y = draw_rich(dr, card.get("title", "AAJ HI KAREIN"), s(CX), y, s(880), "black", s(80), s(50), 2, pe, upper=True)
    steps = card.get("steps") or card.get("items") or []

    def tick(i, cy):
        dr.rounded_rectangle([s(112), cy - s(40), s(192), cy + s(40)], radius=s(14), fill=(24, 60, 42),
                             outline=(110, 231, 168), width=s(4))
        dr.line([(s(130), cy), (s(147), cy + s(18)), (s(176), cy - s(20))], fill=(110, 231, 168), width=s(8),
                joint="curve")

    _rows(dr, steps, y + s(40), pe, tick)
    return img.convert("RGB")


RENDERERS = {"hook": card_hook, "question": card_question, "stat": card_stat, "chart": card_chart,
             "headline": card_headline, "contrast": card_contrast, "checklist": card_checklist,
             "quote": card_quote, "breakdown": card_breakdown, "action": card_action}


def render_card(card: dict, beat: str, pe: set[str]) -> Image.Image:
    fn = card_chart if chart_spec(card) else RENDERERS.get(card.get("type"), card_quote)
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
    # Only the chosen story's own cards are ever shown: no narration-as-quote fillers, no other headlines.
    cutouts = [c.get("text", "") for p in pools.values() for c in p if c.get("type") == "headline"]
    narration = {x.strip().lower() for x in _sentences(sc.get("script", ""))}

    def usable(c: dict) -> bool:
        if c.get("type") != "quote":
            return True
        t = str(c.get("text", ""))
        return t.strip().lower() not in narration and not any(similarity(t, h) >= 0.4 for h in cutouts)

    pools = {k: [c for c in v if usable(c)] for k, v in pools.items()}
    # script.json repeats a card as separate copies: unify them so "same card" means same content
    canon: dict[str, dict] = {}
    pools = {k: [canon.setdefault(ckey(c), c) for c in v] for k, v in pools.items()}
    deck = []
    for k in ("open_loop", "ev1", "ev2", "ev3", "payoff"):
        for c in pools[k]:
            if all(c is not d for d in deck):
                deck.append(c)
    headline = next((c for c in deck if c.get("type") == "headline"),
                    {"type": "headline", "text": sc.get("headline", ""), "source": sc.get("source", "")})
    hook_card = {"type": "hook", "hook_words": sc.get("hook_words", ""), "line": sc["beats"]["hook"]}
    return sync_slots(timings, total, bounds, pools, deck, headline, hook_card)


# ---------------------------------------------------------------- beat-to-visual sync
STOP = set("""a aap aapka aapki aapke aapko aur ab bhi ek gaya hai hain ho hota hoti hote hi jaata jaati jab jo ka kab
ke ki kar karta karte ko kuch kya kyun le mein na nahi par se sab sirf tak the to toh tha thi wahi woh ya yeh yahi
the of and or is in on to for with you your this that it be are was hee parr""".split())
LEAD = 0.12          # card appears a beat before the word lands
MIN_HOLD = 1.2       # no card flashes for less than this
CUTOUT_HOLD = 3.0    # the newspaper cutout stays up for the setup


def ckey(card: dict) -> str:
    return json.dumps(card, sort_keys=True, ensure_ascii=False)


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", str(text).lower().replace("₹", " ")) if w not in STOP]


def card_terms(card: dict) -> set[str]:
    parts = [card.get(k, "") for k in ("text", "value", "label", "title", "subtitle", "left_label", "left_value",
                                       "right_label", "right_value", "unit")]
    for k in ("points", "steps", "items", "labels"):
        parts += [str(x) for x in (card.get(k) or [])]
    cd = card.get("chart_data") if isinstance(card.get("chart_data"), dict) else {}
    parts += [str(x) for x in (cd.get("labels") or [])] + [str(cd.get("unit", ""))]
    return set(_words(" ".join(map(str, parts))))


def _hit(word: str, terms: set[str]) -> float:
    if word in terms:
        return 1.5 if word.isdigit() else 1.0            # numbers are the strongest signal
    if len(word) >= 5 and any(len(t) >= 5 and t[:5] == word[:5] for t in terms):
        return 0.8                                      # jewellery/jewelry, kharcha/kharche
    return 0.0


def speech_segments(timings: list[dict]) -> list[dict]:
    """Clauses of the narration with their start times (split at . ! ? : and at commas after 5+ words)."""
    segs, cur = [], []
    for i, w in enumerate(timings):
        cur.append(w)
        nxt = timings[i + 1] if i + 1 < len(timings) else None
        end = w["w"][-1:] in ".!?" or (w["w"][-1:] in ":,;" and len(cur) >= 5)   # "Twist yeh hai:" stays joined
        if end or nxt is None or nxt["beat"] != w["beat"]:
            segs.append({"beat": w["beat"], "start": cur[0]["start"], "end": cur[-1]["end"],
                         "text": " ".join(x["w"] for x in cur), "words": [x for x in _words(" ".join(x["w"] for x in cur))]})
            cur = []
    return segs


def sync_slots(timings, total, bounds, pools, deck, headline, hook_card) -> list[dict]:
    """Each card goes on screen when the narrator starts talking about it.

    * hook beat -> hook card; first clause after the hook -> the newspaper cutout, shown ONCE (>= 3s)
    * every later clause is scored against every card's words (numbers count most); the best card with a
      real match (score >= 2) takes the screen from that clause's first word
    * no match -> the current card stays; after 3.5s with no match, the next unused card of this beat
    * new beat -> new slot (its tag changes), the action card is reserved for the payoff and closes the video
    * UNIQUE: a card layout is never shown twice in one video, and a card is LOCKED to its own beat (a card
      the script planned for 0:43 can't appear at 0:28). Leftovers from an earlier beat may still be used.
    """
    candidates = [c for c in deck if c.get("type") != "headline"]
    terms = {id(c): card_terms(c) for c in candidates}
    beat_of: dict[int, str] = {}
    for b in BEATS:                                   # first beat that lists a card owns it
        for c in pools.get(b, []):
            beat_of.setdefault(id(c), b)
    beat_idx = {b: i for i, b in enumerate(BEATS)}
    uses: dict[int, int] = {}

    def allowed(c: dict, beat: str, cur_card) -> bool:
        if c is cur_card or uses.get(id(c)):
            return False                              # already on screen once
        if c.get("type") == "action" and beat != "payoff":
            return False
        if c.get("type") == "question" and beat != "open_loop":
            return False                              # the burning question belongs to the open loop
        own = beat_of.get(id(c), beat)
        return beat_idx.get(own, 0) <= beat_idx.get(beat, 0)   # own beat, or an unshown earlier leftover
    hook_end = next((en for b, st, en in bounds if b == "hook"), 0.0)
    slots = [{"beat": "hook", "start": 0.0, "end": hook_end, "kind": "hook", "card": hook_card,
              "said": ""}] if hook_end > 0 else []
    cutout_shown = False
    for seg in (s for s in speech_segments(timings) if s["beat"] != "hook"):
        start = max(hook_end, seg["start"] - LEAD)
        cur = slots[-1] if slots else None
        new_beat = cur is None or cur["beat"] != seg["beat"]
        if not cutout_shown and headline.get("text"):
            card, cutout_shown = headline, True
        elif cur and cur["card"] is headline and start - cur["start"] < CUTOUT_HOLD and not new_beat:
            card = headline
        elif cur and cur["card"].get("type") == "action":
            card = cur["card"]                                 # the action card closes the video: it stays
        else:
            cur_card = cur["card"] if cur else None
            best, best_score = None, 0.0
            for c in candidates:
                if not allowed(c, seg["beat"], cur_card):
                    continue
                score = sum(_hit(w, terms[id(c)]) for w in set(seg["words"]))
                if score <= 0:
                    continue
                score += 0.5 * (beat_of.get(id(c)) == seg["beat"])
                if score > best_score:
                    best, best_score = c, score
            # mid-beat a card must clearly match to take over; at a new beat any real match wins
            card = best if best_score >= (0.8 if new_beat else 2.0) else None
            if card is None:
                on_for = start - cur["start"] if cur else 99
                if new_beat or on_for >= 3.5:
                    fresh = [c for c in pools.get(seg["beat"], []) if c.get("type") != "headline"
                             and allowed(c, seg["beat"], cur_card)]
                    fresh.sort(key=lambda c: c.get("type") != "question")   # the open loop's question first
                    if not fresh:                              # unshown leftovers from earlier beats
                        fresh = [c for c in candidates if allowed(c, seg["beat"], cur_card)
                                 and beat_of.get(id(c)) != seg["beat"]]
                    card = fresh[0] if fresh else (cur_card if cur_card is not None and cur_card is not headline
                                                   else (candidates[0] if candidates else headline))
                else:
                    card = cur["card"]
        if cur and card is cur["card"]:
            cur["said"] += " " + seg["text"]                  # same card keeps the screen (never re-shown)
            continue
        if cur and not new_beat and start - cur["start"] < MIN_HOLD and cur["card"] is not headline \
                and len(slots) > 1 and slots[-2]["beat"] == cur["beat"] and slots[-2]["card"] is not card:
            uses[id(cur["card"])] = max(0, uses.get(id(cur["card"]), 1) - 1)   # it never really showed
            cur["card"] = card                                # too short to read: replace, don't flash
            cur["said"] += " " + seg["text"]
            uses[id(card)] = uses.get(id(card), 0) + 1
            continue
        if cur:
            cur["end"] = start
        slots.append({"beat": seg["beat"], "start": start, "end": total, "kind": "kb", "card": card,
                      "said": seg["text"]})
        uses[id(card)] = uses.get(id(card), 0) + 1
    if not slots:
        slots = [{"beat": "hook", "start": 0.0, "end": total, "kind": "hook", "card": hook_card, "said": ""}]
    merged = [slots[0]]
    for sl in slots[1:]:
        if sl["card"] is merged[-1]["card"] and sl["beat"] == merged[-1]["beat"]:
            merged[-1]["end"] = sl["end"]
            merged[-1]["said"] += " " + sl["said"]
        else:
            merged.append(sl)
    slots = merged
    # The video closes on the actionable payoff card.
    actions = [c for c in candidates if c.get("type") == "action"]
    last = slots[-1]
    if actions and last["kind"] == "kb" and last["card"].get("type") != "action" and not uses.get(id(actions[0])):
        if total - last["start"] > 2 * MIN_HOLD + 1.0:
            cut = max(last["start"] + MIN_HOLD, total - 3.0)
            last["end"] = cut
            slots.append({"beat": last["beat"], "start": cut, "end": total, "kind": "kb", "card": actions[0],
                          "said": ""})
        else:
            last["card"] = actions[0]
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
PROGRESS_H = 6                  # retention progress bar height (px) at y = 0
WATERMARK_ALPHA = 0.35
DEFAULT_HANDLE = "@themoneyfiles.in"


@lru_cache(maxsize=64)
def header_overlay(idx: int, total: int, date_label: str, handle: str = "") -> Image.Image:
    img = Image.new("RGBA", (W, 150), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    f = font("mono", 26)
    d.ellipse([60, 66, 76, 82], fill=PINK)
    d.text((88, 60), f"CASE FILE · {date_label}", font=f, fill=(150, 156, 168))
    label = f"EXHIBIT {idx:02d}/{total:02d}"
    d.text((W - 60 - f.getlength(label), 60), label, font=f, fill=GOLD)
    if handle:                      # channel watermark: 35% opacity, upper-right safe margin
        fw = font("bold", 30)
        d.text((W - 60 - fw.getlength(handle), 100), handle, font=fw,
               fill=FG + (int(255 * WATERMARK_ALPHA),))
    return img


def draw_progress(frame: Image.Image, frac: float) -> None:
    """6px gold retention bar along y = 0, filled 0 -> 100% over the video, sub-pixel smooth."""
    dr = ImageDraw.Draw(frame)
    track = (30, 34, 41)
    dr.rectangle([0, 0, W - 1, PROGRESS_H - 1], fill=track)
    full = max(0.0, min(1.0, frac)) * W
    whole = int(full)
    if whole > 0:
        dr.rectangle([0, 0, whole - 1, PROGRESS_H - 1], fill=GOLD)
    part = full - whole
    if whole < W and part > 0:      # anti-aliased leading edge
        mix = tuple(int(track[i] + (GOLD[i] - track[i]) * part) for i in range(3))
        dr.line([(whole, 0), (whole, PROGRESS_H - 1)], fill=mix)


# ====================================================================== audio mix
def _read_wav(path: Path) -> np.ndarray:
    sr, data = wavfile.read(str(path))
    data = data.astype(np.float32) / (32768.0 if data.dtype == np.int16 else 1.0)
    if data.ndim == 1:
        data = np.stack([data, data], axis=1)
    return data[:, :2]


def decode_audio(path: Path) -> np.ndarray:
    """Any audio file -> float32 stereo @ SR."""
    tmp = path.with_name(path.stem + "_dec_tmp.wav")
    r = run_cmd([ffmpeg_bin(), "-y", "-i", str(path), "-ac", "2", "-ar", str(SR), "-c:a", "pcm_s16le", str(tmp)])
    if r.returncode != 0:
        raise RuntimeError(f"decode of {path.name} failed: " + r.stderr[-300:])
    data = _read_wav(tmp)
    tmp.unlink(missing_ok=True)
    return data


DUCK_DB = -7.0                  # tension bed -24 dB -> -31 dB while the narrator is speaking


def duck_envelope(timings: list[dict], n: int) -> np.ndarray:
    """Sidechain-style gain curve for the ambient bed: 1.0 in pauses, -7 dB under speech
    (60 ms attack, 300 ms release; gaps under 0.3 s count as speech)."""
    hop = 0.01
    m = int(n / SR / hop) + 2
    active = np.zeros(m, dtype=bool)
    spans = sorted((w["start"] - 0.04, w["end"] + 0.04) for w in timings)
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a - merged[-1][1] < 0.3:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    for a, b in merged:
        active[max(0, int(a / hop)):max(0, int(b / hop)) + 1] = True
    target = np.where(active, 10 ** (DUCK_DB / 20), 1.0)
    g = np.empty(m)
    cur = 1.0
    att, rel = 1 - math.exp(-hop / 0.06), 1 - math.exp(-hop / 0.30)
    for i, tg in enumerate(target):
        cur += (tg - cur) * (att if tg < cur else rel)
        g[i] = cur
    return np.interp(np.arange(n) / SR, np.arange(m) * hop, g).astype(np.float32)


def mix_audio(out_dir: Path, slots: list[dict], total: float, timings: list[dict] | None = None,
              voice_path: Path | None = None, out_name: str = "final_mix.wav") -> Path:
    voice = decode_audio(voice_path or (out_dir / "voiceover.mp3"))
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
    if timings:
        bed *= duck_envelope(timings, n)[:, None]
    mix += bed

    def add(sfx: np.ndarray, at: float, gain_db: float):
        i = int(max(0.0, at) * SR)
        if i >= n:
            return
        seg = sfx[: n - i] * (10 ** (gain_db / 20))
        mix[i:i + len(seg)] += seg

    whoosh, drop = _read_wav(SFX_DIR / "whoosh.wav"), _read_wav(SFX_DIR / "bass_drop.wav")
    thump = _read_wav(SFX_DIR / "thump.wav") if (SFX_DIR / "thump.wav").exists() else drop
    tick = _read_wav(SFX_DIR / "tick.wav") if (SFX_DIR / "tick.wav").exists() else None
    add(thump, 0.0, -7)                                          # subtle bass thump on 0.0s
    first_payoff = next((x for x in slots if x["beat"] == "payoff"), None)
    for sl in slots[1:]:
        if sl is first_payoff:
            add(drop, sl["start"] - 0.05, -6)
        add(whoosh, sl["start"] - 0.28, -17)
        if tick is not None:
            add(tick, sl["start"] - 0.01, -12)                     # typewriter/shutter tick on every EXHIBIT cut
    a = np.abs(mix)
    knee = 0.85
    mix = np.where(a > knee, np.sign(mix) * (knee + (1 - knee) * np.tanh((a - knee) / (1 - knee))), mix)
    out = out_dir / out_name
    wavfile.write(str(out), SR, (np.clip(mix, -1, 1) * 32767).astype(np.int16))
    return out


# ====================================================================== render
def channel_handle() -> str:
    h = (env("CHANNEL_HANDLE") or DEFAULT_HANDLE).strip()
    return h if h.startswith("@") or not h else "@" + h


def render_video(out_dir: Path, sc: dict, slots: list[dict], chunks: list[dict], total: float,
                 audio: Path, progress=None, jitter: bool = False, out_name: str = "final_short.mp4") -> dict:
    nframes = int(math.ceil(total * FPS))
    handle = channel_handle()
    pe = set(sc.get("pink_words") or [])
    pe_key = tuple(sorted(pe))
    date_label = sc.get("date", "")
    try:
        import datetime as _d

        date_label = _d.datetime.strptime(sc["date"], "%Y-%m-%d").strftime("%d %b %Y").upper()
    except Exception:
        pass
    out = out_dir / out_name
    tmp = out_dir / (Path(out_name).stem + ".tmp.mp4")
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
    cur_img, cur_idx, anim = None, -1, None
    prev_hash, dupes = None, 0
    pop_frames = 4
    try:
        for fi in range(nframes):
            t = fi / FPS
            while si + 1 < len(slots) and t >= slots[si + 1]["start"]:
                si += 1
            slot = slots[si]
            if cur_idx != si:
                anim = ChartAnimator(slot, pe) if slot["kind"] == "kb" and chart_spec(slot["card"]) else None
                cur_img = None if anim else render_card(slot["card"], slot["beat"], pe)
                cur_idx = si
            if anim:                                     # motion data chart: bars grow / line draws across the beat
                cur_img = anim.frame(t)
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
            frame.paste(hd := header_overlay(si + 1, len(slots), date_label, handle), (0, 0), hd)
            draw_progress(frame, (fi + 1) / nframes)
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


def storyboard_entry(i: int, sl: dict) -> dict:
    c = sl["card"]
    title = (c.get("hook_words") or c.get("title") or c.get("value") or c.get("text")
             or f"{c.get('left_value', '')} vs {c.get('right_value', '')}")
    return {"exhibit": i, "beat": sl["beat"], "start": round(sl["start"], 2), "end": round(sl["end"], 2),
            "card": c.get("type"), "title": str(title)[:80], "narration": sl.get("said", "").strip()}


def storyboard_doc(sc: dict, slots: list[dict], hook_b_slot: dict | None = None) -> dict:
    """storyboard.json: both A/B opening hooks + every EXHIBIT with its exact time and narration."""
    exhibits = []
    for i, x in enumerate(slots, 1):
        e = storyboard_entry(i, x)
        spec = chart_spec(x["card"]) if x["kind"] == "kb" else None
        if spec:
            e["chart_data"] = {"type": spec["style"], "labels": spec["labels"], "values": spec["values"],
                               "unit": spec["unit"], "animated_fps": CHART_FPS}
        exhibits.append(e)
    a_end = slots[0]["end"] if slots and slots[0]["kind"] == "hook" else 0.0
    hooks = {"A": {"style": "shock_number", "text": (sc.get("beats") or {}).get("hook", ""),
                   "hook_words": sc.get("hook_words", ""), "start": 0.0, "end": round(a_end, 2),
                   "video": "final_short.mp4"},
             "B": {"style": "fear_loophole_question", "text": sc.get("hook_b", ""),
                   "hook_words": sc.get("hook_words_b", ""), "start": 0.0,
                   "end": round(hook_b_slot["end"], 2) if hook_b_slot else None,
                   "video": "final_short_hookB.mp4" if hook_b_slot else None}}
    return {"date": sc.get("date"), "hooks": hooks, "exhibits": exhibits}


def build_hook_b_timeline(out: Path, sc: dict, timings: list[dict]) -> tuple[Path, list[dict], float] | None:
    """Hook B voice + main narration from the open loop on. Returns (voice wav, timings, duration)."""
    hb = read_json(out / "hookB_meta.json", {}) or {}
    hb_mp3 = out / "voice_hookB.mp3"
    rest = [w for w in timings if w["beat"] != "hook"]
    if not sc.get("hook_b") or not hb.get("timings") or not hb_mp3.exists() or not rest:
        return None
    main = decode_audio(out / "voiceover.mp3")
    hook = decode_audio(hb_mp3)
    speech_end = float(hb.get("speech_end") or hb.get("duration") or len(hook) / SR)
    pre = 0.12                                            # silence kept before the first open-loop word
    cut = max(0.0, rest[0]["start"] - pre)
    gap = 0.28                                            # breath between Hook B and the open loop
    head = hook[: int(speech_end * SR)]
    voice = np.concatenate([head, np.zeros((int(gap * SR), 2), np.float32), main[int(cut * SR):]])
    shift = speech_end + gap - cut
    tb = [{**w, "end": round(min(w["end"], speech_end), 3)} for w in hb["timings"] if w["start"] < speech_end]
    tb += [{**w, "start": round(w["start"] + shift, 3), "end": round(w["end"] + shift, 3)} for w in rest]
    wav = out / "voice_hookB_full.wav"
    wavfile.write(str(wav), SR, (np.clip(voice, -1, 1) * 32767).astype(np.int16))
    return wav, tb, len(voice) / SR


def render_hook_b(out: Path, sc: dict, timings: list[dict], trends: dict, progress=None) -> dict | None:
    built = build_hook_b_timeline(out, sc, timings)
    if not built:
        return None
    wav, tb, vdur = built
    total = round(min(59.0, vdur + 0.8), 3)
    sc_b = {**sc, "beats": {**sc["beats"], "hook": sc["hook_b"]},
            "hook_words": sc.get("hook_words_b") or sc.get("hook_words", "")}
    slots = build_slots(sc_b, tb, total, trends)
    chunks = build_chunks(tb)
    audio = mix_audio(out, slots, total, tb, voice_path=wav, out_name="final_mix_hookB.wav")
    info = render_video(out, sc_b, slots, chunks, total, audio, progress=progress, out_name="final_short_hookB.mp4")
    wav.unlink(missing_ok=True)
    pr = probe(out / "final_short_hookB.mp4")
    v = next((s_ for s_ in pr.get("streams", []) if s_.get("codec_type") == "video"), {})
    a = next((s_ for s_ in pr.get("streams", []) if s_.get("codec_type") == "audio"), {})
    vd, ad = float(v.get("duration") or 0), float(a.get("duration") or 0)
    ok = bool(v and a and abs(vd - ad) <= 0.15 and abs(vd - total) <= 0.25 and v.get("width") == W)
    log(f"  encoded final_short_hookB.mp4 ({info['frames']} frames, {vd:.1f}s, check {'OK' if ok else 'FAILED'})")
    return {"ok": ok, "video_s": vd, "audio_s": ad, "hook": sc["hook_b"], "hook_slot": slots[0],
            "cards": len(slots), "duplicate_frames": info.get("duplicate_frames", 0)}


def run(date_str: str | None = None, progress=None) -> dict:
    load_env()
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
    write_json(out / "storyboard.json", storyboard_doc(sc, slots))
    chunks = build_chunks(timings)
    want_b = bool(sc.get("hook_b")) and (out / "voice_hookB.mp3").exists() and env("RENDER_HOOK_B") != "0"
    base_progress = progress
    prog_a = (lambda f: base_progress(0.6 * f)) if (base_progress and want_b) else base_progress
    prog_b = (lambda f: base_progress(0.6 + 0.4 * f)) if base_progress else None
    log(f"Stage 4: editing {total:.1f}s Short — {len(slots)} cards, {len(chunks)} caption chunks")
    audio = mix_audio(out, slots, total, timings)
    log("  audio mixed (voice -16 dBFS, tension bed -24 dBFS ducked to -31 under speech, ticks + thump)")
    progress = prog_a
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
    keys = [ckey(x["card"]) for x in slots]
    repeats = sorted({(x["card"].get("title") or x["card"].get("value") or x["card"].get("type")) for x, k in
                      zip(slots, keys) if keys.count(k) > 1})
    report["checks"].append({"name": "Every card layout shown once", "ok": not repeats, "kind": "visual",
                             "detail": "repeated: " + ", ".join(map(str, repeats)) if repeats else
                             f"{len(slots)} unique exhibits"})
    report["passed"] = all(c["ok"] for c in report["checks"])
    if repeats:
        log(f"  QC: card repeated in the cut: {', '.join(map(str, repeats))}")
    hb = None
    if want_b:
        log("  rendering Hook B variant (same cut, only the first ~3s audio + Exhibit 01 swapped)…")
        try:
            hb = render_hook_b(out, sc, timings, trends, progress=prog_b)
        except Exception as e:                       # the A/B variant never fails the main video
            log(f"  Hook B render failed: {e}")
    else:
        (out / "final_short_hookB.mp4").unlink(missing_ok=True)
    if hb:
        report["hook_b"] = {k: v for k, v in hb.items() if k != "hook_slot"}
        report["checks"].append({"name": "Hook B variant final_short_hookB.mp4", "ok": hb["ok"],
                                 "detail": f"{hb['video_s']:.2f}s video / {hb['audio_s']:.2f}s audio", "kind": "variant"})
    write_json(out / "storyboard.json", storyboard_doc(sc, slots, hb["hook_slot"] if hb else None))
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
