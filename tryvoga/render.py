"""Тексти повідомлень (HTML для Telegram)."""
import time
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from sources import RAIONS, RED, SEVERITY, UNKNOWN, YELLOW

KYIV = ZoneInfo("Europe/Kyiv")
STALE_AFTER = 90  # секунд без оновлення: дані вважаємо недоступними
MAX_LINES = 12

ICON = {RED: "🔴", YELLOW: "🟡", UNKNOWN: "🔴"}
LEVEL = {
    RED: "червоний рівень",
    YELLOW: "жовтий рівень",
    UNKNOWN: "тривога, рівень не вказано (дійте як при червоному)",
}
ADVICE = {
    RED: "Негайно пройдіть в укриття.",
    UNKNOWN: "Негайно пройдіть в укриття.",
    YELLOW: "Дронова загроза. Будьте готові перейти в укриття.",
}
OTHER = {
    "missile": "🚀 Ракета", "ballistic": "🚀 Балістика", "kab": "💣 Керована авіабомба",
    "mig31k": "✈️ МіГ-31К", "recon": "👁 Розвідувальний дрон", "fpv": "🛩 FPV-дрон",
    "unknown": "❔ Невстановлена ціль",
}
ZONES = (("oblast", "Над областю"), ("city", "Над Києвом"), ("approach", "Поруч або летять у бік області"))
DIRS = ["північ", "північний схід", "схід", "південний схід",
        "південь", "південний захід", "захід", "північний захід"]
FOOTER = ('Дані: <a href="https://neptun.in.ua/">Карта повітряних тривог — NEPTUN</a>{extra}. '
          "Бот неофіційний, дані можуть запізнюватися. Орієнтуйтеся на сирени та офіційні сповіщення.")


def direction(deg):
    return DIRS[round(deg / 45) % 8]


def clock(ts):
    return datetime.fromtimestamp(ts, KYIV).strftime("%H:%M:%S")


def worst(levels):
    return max(levels.values(), key=SEVERITY.get, default=None)


def count_text(targets):
    known = sum(t.count for t in targets if t.count)
    vague = sum(1 for t in targets if not t.count)
    if not vague:
        return str(known)
    # Позначка без числа означає щонайменше один дрон.
    return f"щонайменше {known + vague}"


def target_line(t):
    if t.area_only:
        text = "місце не уточнено"
    else:
        text = escape(t.place) or "місце не вказано"
    if t.count and t.count > 1:
        text += f", {t.count} шт."
    elif not t.count:
        text += ", кількість не вказано"
    if t.heading is not None:
        text += f", курс на {direction(t.heading)}"
    elif not t.area_only:
        text += ", курс невідомий"
    if t.speed:
        text += f", ~{round(t.speed)} км/год"
    if t.low_confidence:
        text += " (непідтверджено)"
    return text


def levels_block(snap, chosen, now):
    if now - snap.levels_at > STALE_AFTER:
        return ("⚠️ <b>Немає свіжих даних про рівень тривоги.</b> "
                "Це не відбій. Перевірте офіційний застосунок «Повітряна тривога».")
    ids = [chosen] if chosen else list(RAIONS)
    active = {r: snap.levels[r] for r in ids if r in snap.levels}
    where = f"{RAIONS[chosen][0]} район" if chosen else "Київська область"
    if not active:
        return f"🟢 <b>{where}: тривоги немає</b>"
    top = worst(active)
    lines = [f"{ICON[top]} <b>{where}: {LEVEL[top]}</b>", ADVICE[top]]
    if not chosen:
        lines.append("")
        lines += [f"{ICON[active[r]]} {RAIONS[r][0]}: {LEVEL[active[r]].split(',')[0]}"
                  if r in active else f"🟢 {RAIONS[r][0]}: немає" for r in ids]
    return "\n".join(lines)


def targets_block(snap, now):
    if now - snap.targets_at > STALE_AFTER:
        return "⚠️ Немає свіжих даних про шахеди. Це не означає, що їх немає."
    out = []
    drones = [t for t in snap.targets if t.type == "uav"]
    others = [t for t in snap.targets if t.type != "uav"]
    if drones:
        out.append(f"🛵 <b>Шахеди та інші ударні дрони: {count_text(drones)}</b>")
    else:
        out.append("🛵 Шахедів у відкритих джерелах зараз не видно.")
    left = MAX_LINES
    for zone, title in ZONES:
        group = [t for t in drones if t.zone == zone]
        if not group:
            continue
        out.append(f"\n{title}: {count_text(group)}")
        shown = group[:max(left, 0)]
        out += ["• " + target_line(t) for t in shown]
        left -= len(shown)
        if len(group) > len(shown):
            out.append(f"• і ще позначок: {len(group) - len(shown)}")
    if others:
        out.append("\n<b>Інші цілі</b>")
        zones = dict(ZONES)
        for t in others[:8]:
            out.append(f"{OTHER.get(t.type, OTHER['unknown'])} ({zones[t.zone].lower()}): {target_line(t)}")
        if len(others) > 8:
            out.append(f"і ще позначок: {len(others) - 8}")
    return "\n".join(out)


def status(snap, chosen=None, now=None, head=""):
    now = now or time.time()
    extra = f", рівень: {snap.levels_source}" if snap.levels_source == "alerts.in.ua" else ""
    seen = min(snap.levels_at, snap.targets_at)
    updated = f"Оновлено о {clock(seen)}" if seen else "Дані ще не отримано"
    parts = [head, levels_block(snap, chosen, now), targets_block(snap, now),
             f"<i>{updated}. {FOOTER.format(extra=extra)}</i>"]
    return "\n\n".join(p for p in parts if p)
