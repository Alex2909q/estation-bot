"""Джерела даних і нормалізація.

Головне правило: якщо даних немає або вони незрозумілі, повертаємо помилку
(SourceError), а не "тривоги немає".
"""
import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

NEPTUN = "https://neptun.in.ua/api/v1"
ALERTS_IN_UA = "https://api.alerts.in.ua/v1/alerts/active.json"
USER_AGENT = "kyiv-oblast-alert-bot/1.0"

# Райони області та їхні центри (наближено): потрібні, щоб назвати орієнтир
# і зрозуміти, чи ціль із сусідньої області летить у наш бік.
RAIONS = {
    "vyshhorod": ("Вишгородський", "вишгородськ", 50.585, 30.490),
    "brovary": ("Броварський", "броварськ", 50.511, 30.790),
    "boryspil": ("Бориспільський", "бориспільськ", 50.350, 30.950),
    "bucha": ("Бучанський", "бучанськ", 50.550, 30.220),
    "fastiv": ("Фастівський", "фастівськ", 50.080, 29.920),
    "obukhiv": ("Обухівський", "обухівськ", 50.110, 30.620),
    "bila": ("Білоцерківський", "білоцерківськ", 49.800, 30.110),
}
APPROACH_KM = 100      # далі від області цілі не показуємо
NEAR_KM = 40           # так близько показуємо і без відомого курсу
APPROACH_ANGLE = 45    # курс має вказувати на область з такою похибкою
FRESH_SECONDS = 15 * 60  # старіші позначки не рахуємо як поточні

RED, YELLOW, UNKNOWN = "red", "yellow", "unknown"
SEVERITY = {YELLOW: 1, UNKNOWN: 2, RED: 3}


class SourceError(Exception):
    pass


@dataclass
class Target:
    id: str
    type: str
    zone: str              # "oblast" | "city" | "approach"
    place: str
    heading: float | None
    speed: float | None
    count: int | None      # None: джерело не вказало кількість
    area_only: bool
    low_confidence: bool


@dataclass
class Snapshot:
    levels: dict = field(default_factory=dict)  # raion id -> level
    levels_at: float = 0.0
    levels_source: str = ""
    targets: list = field(default_factory=list)
    targets_at: float = 0.0


def fetch_json(url, headers=None, timeout=15):
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        # Без тексту запиту: у ньому не має бути токена.
        raise SourceError(f"{url.split('?')[0]}: {type(e).__name__} {getattr(e, 'code', '')}") from None


def parse_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def norm(s):
    return (s or "").strip().lower().replace("’", "'")


def is_oblast(name):
    return norm(name).startswith("київська")


def is_city(name):
    return norm(name) in {"київ", "м. київ", "м.київ", "місто київ"}


def raion_id(name):
    n = norm(name)
    return next((rid for rid, (_, stem, _, _) in RAIONS.items() if stem in n), None)


def clean_level(value):
    v = norm(value) if isinstance(value, str) else ""
    return v if v in (RED, YELLOW) else UNKNOWN


def raise_level(levels, rid, level):
    if SEVERITY[level] > SEVERITY.get(levels.get(rid), 0):
        levels[rid] = level


# ---------- рівні тривоги ----------

def parse_neptun_alerts(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("raions"), list) \
            or not isinstance(raw.get("oblasts"), list):
        raise SourceError("NEPTUN alerts: неочікуваний формат")
    levels = {}
    for r in raw["raions"]:
        if not (is_oblast(r.get("oblast")) or str(r.get("key", "")).startswith("kyivska:")):
            continue
        rid = raion_id(r.get("name"))
        if rid is None:
            raise SourceError(f"NEPTUN alerts: невідомий район {r.get('name')!r}")
        raise_level(levels, rid, clean_level(r.get("level")))
    for o in raw["oblasts"]:
        if is_oblast(o.get("name")) or o.get("key") == "kyivska":
            # Обласний запис лише доповнює райони, яких немає у списку.
            for rid in RAIONS:
                levels.setdefault(rid, clean_level(o.get("level")))
    return levels


def parse_alerts_in_ua(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("alerts"), list):
        raise SourceError("alerts.in.ua: неочікуваний формат")
    levels = {}
    for a in raw["alerts"]:
        if a.get("alert_type") != "air_raid" or a.get("finished_at"):
            continue
        if not is_oblast(a.get("location_oblast")):
            continue
        level = clean_level(a.get("alert_level"))
        # Загроза всередині тривоги буває вищого рівня за саму тривогу.
        # Показуємо офіційний рівень тривоги, не вигадуючи свій.
        if a.get("location_type") == "oblast":
            for rid in RAIONS:
                raise_level(levels, rid, level)
            continue
        rid = raion_id(a.get("location_raion")) or raion_id(a.get("location_title"))
        if rid is None:
            raise SourceError(f"alerts.in.ua: невідома територія {a.get('location_title')!r}")
        raise_level(levels, rid, level)
    return levels


# ---------- цілі ----------

def distance_bearing(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    bearing = math.degrees(math.atan2(
        math.sin(dl) * math.cos(p2),
        math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return 12742 * math.asin(math.sqrt(a)), bearing % 360


def approaching(lat, lon, heading):
    if lat is None or lon is None:
        return False
    for _, _, rlat, rlon in RAIONS.values():
        km, bearing = distance_bearing(lat, lon, rlat, rlon)
        if km <= NEAR_KM:
            return True
        if heading is not None and km <= APPROACH_KM and abs((bearing - heading + 180) % 360 - 180) <= APPROACH_ANGLE:
            return True
    return False


def number(v):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    return v if ok else None


def parse_neptun_threats(raw, now=None):
    if not isinstance(raw, dict) or not isinstance(raw.get("threats"), list):
        raise SourceError("NEPTUN threats: неочікуваний формат")
    now = parse_time(raw.get("serverTime")) or now or time.time()
    out = []
    for t in raw["threats"]:
        if t.get("status") != "active" or t.get("advisory"):
            continue
        updated = parse_time(t.get("updatedAt"))
        if updated is not None and now - updated > FRESH_SECONDS:
            continue
        area_only = bool(t.get("areaOnly"))
        vel = t.get("velocity") or {}
        heading = number(t.get("heading"))
        if heading is None:
            heading = number(vel.get("bearingDeg"))
        if area_only:
            heading = None   # координати умовні, курс рахувати не можна
        region = t.get("region")
        if is_oblast(region):
            zone = "oblast"
        elif is_city(region):
            zone = "city"
        elif not area_only and approaching(number(t.get("lat")), number(t.get("lon")), heading):
            zone = "approach"
        else:
            continue
        parts = [p for p in (t.get("locality"), t.get("district")) if p]
        if zone == "approach" and region:
            parts.append(region)
        count = number(t.get("count"))
        out.append(Target(
            id=str(t.get("id")), type=t.get("type") or "unknown", zone=zone,
            place="" if area_only else ", ".join(dict.fromkeys(parts)),
            heading=heading, speed=number(vel.get("speedKmh")),
            count=int(count) if count and count > 0 else None,
            area_only=area_only, low_confidence=t.get("confidenceLevel") == "low"))
    return out


# ---------- опитування ----------

def fetch_levels(token):
    """Рівні: alerts.in.ua, якщо є токен; якщо він недоступний, то NEPTUN."""
    if token:
        try:
            raw = fetch_json(ALERTS_IN_UA, {"Authorization": f"Bearer {token}"})
            return parse_alerts_in_ua(raw), "alerts.in.ua"
        except SourceError as e:
            print("резервне джерело рівнів:", e, flush=True)
    return parse_neptun_alerts(fetch_json(f"{NEPTUN}/alerts")), "NEPTUN"


def fetch_targets():
    return parse_neptun_threats(fetch_json(f"{NEPTUN}/threats"))
