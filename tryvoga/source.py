"""Рівень тривоги у Фастівському районі.

Основне джерело NEPTUN. Якщо воно мовчить понад хвилину, читаємо відкритий звіт alerts.in.ua.
З токеном TRYVOGA_ALERTS_TOKEN основним стає API alerts.in.ua.
Якщо даних немає, вони застарілі або незрозумілі, кидаємо SourceError, а не повертаємо "тривоги немає".
"""
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime

NEPTUN = "https://neptun.in.ua/api/v1/alerts"
REPORT = "https://api.alerts.in.ua/v3/alerts/active.md"
API = "https://api.alerts.in.ua/v1/alerts/active.json"
OBLAST = "Київська область"
STEM = "Фастівськ"           # район або однойменна громада
FALLBACK_AFTER = 60
REPORT_SECONDS = 120         # звіт просять читати раз на кілька хвилин
MAX_REPORT_AGE = 20 * 60     # звіт оновлюється кожні кілька хвилин, навіть без змін
CLEAR, YELLOW, RED, UNKNOWN = "clear", "yellow", "red", "unknown"


class SourceError(Exception):
    pass


def fetch(url, token=""):
    headers = {"User-Agent": "fastiv-alert-bot/2.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
            return r.read().decode("utf-8")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SourceError(f"{type(e).__name__} {getattr(e, 'code', '')}") from None


def level_in(text):
    m = re.search(r"\b(red|yellow)\b", text)
    return m.group(1) if m else UNKNOWN


def parse_report(text, now=None):
    stamp = re.search(r"Europe/Kyiv, (\d{4}-[^)\s]+)\)", text)
    section = re.search(r"^## 3\. CURRENT WARNING STATUS$(.*?)^## 4\. ", text, re.S | re.M)
    if not stamp or not section:
        raise SourceError("неочікуваний формат звіту")
    try:
        age = (now or time.time()) - datetime.fromisoformat(stamp.group(1)).timestamp()
    except ValueError:
        raise SourceError("незрозумілий час звіту") from None
    if age > MAX_REPORT_AGE:
        raise SourceError(f"звіт застарів на {round(age / 60)} хв")
    para = next((p for p in section.group(1).split("\n\n")
                 if p.strip().startswith("**") and f"({OBLAST})**" in p.split("—")[0]), None)
    if para is None or "air raid alert" not in para:
        return CLEAR
    areas = re.search(r"\bareas? affected:(.*)", para, re.S)
    if not areas:
        # Без переліку територій тривога стосується всієї області.
        level = re.search(r"Alert level: (red|yellow)", para)
        return level.group(1) if level else UNKNOWN
    listed = areas.group(1).split(" The most recent to go under")[0]
    # "red (...): A, B; yellow (...): C" або "A, B [yellow (drone level)]"
    grouped = re.split(r"(?:^|;)\s*(red|yellow) \([^)]*\):", listed)
    if len(grouped) > 1:
        groups = list(zip(grouped[1::2], grouped[2::2]))
        if grouped[0].strip():
            groups.append((UNKNOWN, grouped[0]))
    else:
        groups = [(level_in(listed.rsplit("[", 1)[-1]) if "[" in listed else UNKNOWN, listed)]
    found = {level for level, names in groups if STEM in names or OBLAST in names}
    return next((level for level in (RED, UNKNOWN, YELLOW) if level in found), CLEAR)


def parse_api(raw):
    try:
        alerts = json.loads(raw)["alerts"]
        found = set()
        for a in alerts:
            if a["alert_type"] != "air_raid" or a.get("finished_at") or a["location_oblast"] != OBLAST:
                continue
            names = f"{a.get('location_title')} {a.get('location_raion')}"
            if a["location_type"] == "oblast" or STEM in names:
                level = a.get("alert_level")
                found.add(level if level in (RED, YELLOW) else UNKNOWN)
    except (ValueError, KeyError, TypeError):
        raise SourceError("неочікуваний формат API") from None
    return next((level for level in (RED, UNKNOWN, YELLOW) if level in found), CLEAR)


def parse_neptun(raw):
    try:
        data = json.loads(raw)
        rows = [r for r in data["raions"] if r["oblast"] == OBLAST and STEM in r["name"]]
        rows += [o for o in data["oblasts"] if o["name"] == OBLAST]
        # Рівень району точніший за обласний, тому беремо перший знайдений запис.
        level = rows[0].get("level") if rows else CLEAR
    except (ValueError, KeyError, TypeError):
        raise SourceError("неочікуваний формат NEPTUN") from None
    return level if level in (RED, YELLOW, CLEAR) else UNKNOWN


class Source:
    def __init__(self, token=""):
        self.token = token
        self.main_ok = time.monotonic()
        self.report_at, self.report = None, None

    def current(self):
        try:
            level = parse_api(fetch(API, self.token)) if self.token else parse_neptun(fetch(NEPTUN))
            self.main_ok = time.monotonic()
            return level
        except SourceError as e:
            if time.monotonic() - self.main_ok < FALLBACK_AFTER:
                raise
            print("основне джерело недоступне, читаю звіт:", e, flush=True)
        if self.report_at is None or time.monotonic() - self.report_at >= REPORT_SECONDS:
            self.report_at, self.report = time.monotonic(), None
            self.report = parse_report(fetch(REPORT))
        if self.report is None:
            raise SourceError("звіт недоступний")
        return self.report
