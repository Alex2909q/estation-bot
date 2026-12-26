"""Картинка-годинник графіка: циферблат на 24 години, 00:00 угорі, далі за годинниковою стрілкою.

render([(черга, "2026-12-26", [[270, 570], ...]), ...]) → PNG (bytes)
"""
from __future__ import annotations

import io
import math
from datetime import date
from pathlib import Path

import cairocffi as cairo
from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).resolve().parent / "fonts"
BG, HUB = (18, 26, 38), (18, 26, 38)
RED, GREEN = (222, 52, 52), (24, 152, 84)
WHITE, MUTED = (255, 255, 255), (168, 180, 196)
WD = ["понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя"]
W, H, R = 1080, 1236, 366          # одна клітинка й радіус циферблата
CX, CY = W / 2, 660


def _font(bold: bool, size: int):
    return ImageFont.truetype(str(FONTS / ("Manrope-ExtraBold.ttf" if bold else "Manrope-SemiBold.ttf")), size)


def _ang(m: float) -> float:
    return m / 1440 * 2 * math.pi - math.pi / 2


def _hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _segments(iv):
    """Уся доба частками: (початок, кінець, чи без світла)."""
    out, cur = [], 0
    for a, b in iv:
        if a > cur:
            out.append((cur, a, False))
        out.append((a, b, True))
        cur = b
    if cur < 1440:
        out.append((cur, 1440, False))
    return out


def _spread(marks: list[int], gap: float) -> list[float]:
    """Кути підписів часу: близькі розсуваємо, щоб не накладалися."""
    pos, n = [float(m) for m in marks], len(marks)
    for _ in range(500):
        moved = False
        for i in range(n if n > 1 else 0):
            j, wrap = (i + 1) % n, 1440 if i == n - 1 else 0
            d = pos[j] + wrap - pos[i]
            if d < gap - 0.01:
                pos[i] -= (gap - d) / 2
                pos[j] += (gap - d) / 2
                moved = True
        if not moved:
            break
    return pos


def _dial(ctx, draw_text, ox, oy, q, iso, iv):
    cx, cy = ox + CX, oy + CY
    rgb = lambda c: ctx.set_source_rgb(*(x / 255 for x in c))
    segs = _segments(iv)
    for a, b, off in segs:
        ctx.move_to(cx, cy)
        ctx.arc(cx, cy, R, _ang(a), _ang(b))
        ctx.close_path()
        rgb(RED if off else GREEN)
        ctx.fill()
    if len(segs) > 1:                                  # тонкі проміжки між частками
        rgb(BG)
        ctx.set_line_width(8)
        for a, _, _ in segs:
            if a == 0 and segs[0][2] == segs[-1][2]:
                continue                               # північ усередині однієї частки — без шва
            ctx.move_to(cx, cy)
            ctx.line_to(cx + (R + 3) * math.cos(_ang(a)), cy + (R + 3) * math.sin(_ang(a)))
            ctx.stroke()
    edges = {m % 1440 for a, b, _ in segs for m in (a, b)} if len(segs) > 1 else set()
    if segs[0][2] == segs[-1][2]:
        edges.discard(0)                               # північ посеред частки — не межа
    for h in range(24):                                # поділки годин
        if h * 60 in edges:
            continue                                   # на межі вже є підпис часу зовні
        t, big = _ang(h * 60), h % 3 == 0
        ctx.set_source_rgba(1, 1, 1, .9 if big else .5)
        ctx.set_line_width(6 if big else 3)
        r1 = R - (22 if big else 14)
        ctx.move_to(cx + r1 * math.cos(t), cy + r1 * math.sin(t))
        ctx.line_to(cx + (R - 4) * math.cos(t), cy + (R - 4) * math.sin(t))
        ctx.stroke()
    rgb(HUB)
    ctx.arc(cx, cy, 154, 0, 2 * math.pi)
    ctx.fill()

    d = date.fromisoformat(iso)
    draw_text(cx, oy + 74, f"Черга {q}", True, 84, WHITE)
    draw_text(cx, oy + 150, f"{WD[d.weekday()]}, {d:%d.%m}", False, 48, MUTED)
    for h in range(0, 24, 3):                          # цифри годинника
        if h * 60 in edges:
            continue
        t = _ang(h * 60)
        draw_text(cx + (R - 52) * math.cos(t), cy + (R - 52) * math.sin(t), str(h), True, 40, WHITE)
    for a, b, off in segs:                             # тривалість на червоних частках
        if off and 180 <= b - a < 1440:
            t = _ang((a + b) / 2)
            h, mm = divmod(b - a, 60)
            draw_text(cx + 222 * math.cos(t), cy + 222 * math.sin(t),
                      f"{h} год" + (f"\n{mm} хв" if mm else ""), True, 36, WHITE)
    marks = sorted(edges)
    for m, p in zip(marks, _spread(marks, 78)):        # час на межах часток
        t = _ang(p)
        draw_text(cx + (R + 88) * math.cos(t), cy + (R + 50) * math.sin(t), _hm(m), True, 48, WHITE)

    off = sum(b - a for a, b in iv)
    if off:
        draw_text(cx, cy - 42, "без світла", False, 38, MUTED)
        h, mm = divmod(off, 60)
        draw_text(cx, cy + 22, f"{h} год" if h else f"{mm} хв", True, 72, WHITE)
        if h and mm:
            draw_text(cx, cy + 84, f"{mm} хв", True, 44, WHITE)
    else:
        draw_text(cx, cy, "світло\nвесь день", True, 48, WHITE)
    y = oy + H - 62                                    # легенда
    for x, c, label in ((cx - 306, GREEN, "світло є"), (cx + 10, RED, "світла немає")):
        rgb(c)
        ctx.arc(x, y, 18, 0, 2 * math.pi)
        ctx.fill()
        draw_text(x + 34, y, label, False, 44, WHITE, "lm")


def render(items: list[tuple[str, str, list]]) -> bytes:
    cols = 1 if len(items) == 1 else 2
    rows = math.ceil(len(items) / cols)
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, cols * W, rows * H)
    ctx = cairo.Context(surf)
    ctx.set_source_rgb(*(x / 255 for x in BG))
    ctx.paint()
    texts = []
    for i, (q, iso, iv) in enumerate(items):
        last_alone = i == len(items) - 1 and len(items) % cols
        ox = (cols * W - W) / 2 if last_alone else (i % cols) * W
        _dial(ctx, lambda *a: texts.append(a), ox, (i // cols) * H, q, iso, iv)
    surf.flush()
    img = Image.frombuffer("RGB", (cols * W, rows * H), bytes(surf.get_data()), "raw", "BGRX", surf.get_stride(), 1).copy()
    dr = ImageDraw.Draw(img)
    for x, y, s, bold, size, color, *anchor in texts:
        f = _font(bold, size)
        if "\n" in s:
            dr.multiline_text((x, y), s, font=f, fill=color, anchor="mm", align="center", spacing=2)
        else:
            dr.text((x, y), s, font=f, fill=color, anchor=anchor[0] if anchor else "mm")
    if cols > 1:
        img = img.resize((img.width * 2 // 3, img.height * 2 // 3), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
