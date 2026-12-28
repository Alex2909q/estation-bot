import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import render
import sources
from bot import Bot, Store, TelegramError
from gitstate import GitState
from sources import SourceError

NOW = 1798373314.0
ISO = datetime.fromtimestamp(NOW, timezone.utc).isoformat().replace("+00:00", "Z")
OLD = datetime.fromtimestamp(NOW - 3600, timezone.utc).isoformat().replace("+00:00", "Z")


def threat(**kw):
    return {"id": "t", "type": "uav", "region": "Київська область", "district": "Броварський район",
            "locality": "Бровари", "lat": 50.5, "lon": 30.8, "heading": 270, "count": 2,
            "status": "active", "updatedAt": ISO, "confidenceLevel": "high", **kw}


def targets(*items):
    return sources.parse_neptun_threats({"serverTime": ISO, "threats": list(items)})


def raion(name, level=None, oblast="Київська область"):
    r = {"key": "x", "name": name, "oblast": oblast, "since": ISO}
    return {**r, "level": level} if level else r


class FakeTelegram:
    def __init__(self):
        self.sent, self.edits, self.fail = [], [], None

    def send(self, chat, text, silent=False, keyboard=None):
        if self.fail:
            raise self.fail
        self.sent.append((chat, text))
        return len(self.sent)

    def edit(self, chat, message, text):
        self.edits.append((chat, message, text))

    def call(self, *a, **k):
        pass


class Parsing(unittest.TestCase):
    def test_neptun_levels(self):
        got = sources.parse_neptun_alerts({"oblasts": [], "raions": [
            raion("Броварський район", "yellow"), raion("Бучанський район", "red"),
            raion("Обухівський район"), raion("Одеський район", "red", "Одеська область")]})
        self.assertEqual(got, {"brovary": "yellow", "bucha": "red", "obukhiv": "unknown"})

    def test_oblast_record_fills_all_raions(self):
        got = sources.parse_neptun_alerts({"raions": [raion("Бучанський район", "red")],
                                           "oblasts": [{"key": "kyivska", "name": "Київська область", "level": "yellow"}]})
        self.assertEqual(len(got), 7)
        self.assertEqual((got["bucha"], got["bila"]), ("red", "yellow"))

    def test_bad_format_is_error_not_clear(self):
        for bad in ({}, [], None, {"raions": []}, {"error": "x"}):
            with self.assertRaises(SourceError):
                sources.parse_neptun_alerts(bad)
        with self.assertRaises(SourceError):
            sources.parse_alerts_in_ua({"message": "no"})
        with self.assertRaises(SourceError):
            sources.parse_neptun_threats({})

    def test_alerts_in_ua(self):
        base = {"alert_type": "air_raid", "finished_at": None, "location_oblast": "Київська область",
                "location_type": "raion", "alert_level": "yellow"}
        got = sources.parse_alerts_in_ua({"alerts": [
            {**base, "location_title": "Фастівський район"},
            {**base, "location_title": "Якась громада", "location_type": "hromada",
             "location_raion": "Фастівський район", "alert_level": "red"},
            {**base, "location_title": "м. Київ", "location_oblast": "м. Київ"},
            {**base, "location_title": "Бучанський район", "alert_type": "artillery_shelling"}]})
        self.assertEqual(got, {"fastiv": "red"})

    def test_target_filters(self):
        self.assertEqual(targets(threat(status="resolved"), threat(status="stale"), threat(advisory=True),
                                 threat(updatedAt=OLD), threat(region="Одеська область", lat=46.5, lon=30.7, heading=0)), [])

    def test_approach_uses_heading(self):
        chernihiv = dict(region="Чернігівська область", lat=51.0, lon=31.2)
        self.assertEqual(targets(threat(**chernihiv, heading=215))[0].zone, "approach")
        self.assertEqual(targets(threat(**chernihiv, heading=35)), [])
        self.assertEqual(targets(threat(**chernihiv, heading=None)), [])

    def test_near_target_without_region_or_heading_is_shown(self):
        self.assertEqual(targets(threat(region="", heading=None))[0].zone, "approach")

    def test_area_only_has_no_heading(self):
        t = targets(threat(areaOnly=True, heading=90))[0]
        self.assertIsNone(t.heading)
        self.assertIn("місце не уточнено", render.target_line(t))


class Rendering(unittest.TestCase):
    def snap(self, levels, items=()):
        return sources.Snapshot(levels, NOW, "NEPTUN", list(items), NOW)

    def test_counts_are_honest(self):
        self.assertEqual(render.count_text(targets(threat(count=3), threat(count=2))), "5")
        self.assertEqual(render.count_text(targets(threat(count=3), threat(count=0))), "щонайменше 4")

    def test_stale_never_says_clear(self):
        text = render.status(self.snap({}), now=NOW + 600)
        self.assertNotIn("тривоги немає", text)
        self.assertIn("Це не відбій", text)
        self.assertIn("Це не означає, що їх немає", text)

    def test_unknown_level_is_treated_as_red(self):
        text = render.status(self.snap({"bucha": "unknown"}), now=NOW)
        self.assertIn("рівень не вказано", text)
        self.assertIn("Негайно пройдіть в укриття", text)

    def test_html_escaped_and_fits(self):
        text = render.status(self.snap({"bucha": "red"}, targets(*[threat(locality="<b>" + "Д" * 60)] * 60)), now=NOW)
        self.assertNotIn("<b>Д", text)
        self.assertLess(len(text), 4096)


class Notifications(unittest.TestCase):
    def setUp(self):
        self.tg, self.store = FakeTelegram(), Store(":memory:")
        self.bot = Bot(self.tg, self.store)
        self.bot.started = NOW
        self.store.subscribe(1, "", {})
        self.store.subscribe(2, "bila", {})
        self.now = NOW

    def step(self, levels):
        self.now += 10
        self.bot.accept_levels(levels, "NEPTUN", self.now)
        self.bot.snap.targets_at = self.now
        self.bot.notify(self.now)

    def heads(self, chat):
        return [t.split("\n")[0] for c, t in self.tg.sent if c == chat]

    def test_lifecycle(self):
        self.step({"bucha": "yellow"})
        self.step({"bucha": "yellow"})
        self.step({"bucha": "red"})
        self.step({"bucha": "yellow"})
        self.step({})
        self.assertEqual(len(self.heads(1)), 3)   # перша порожня відповідь ще не відбій
        self.step({})
        heads = self.heads(1)
        for part, head in zip(("Повітряна тривога", "зріс", "знизився", "Відбій"), heads, strict=True):
            self.assertIn(part, head)
        self.assertEqual(self.heads(2), [])       # інший район не турбуємо

    def test_one_lost_reply_does_not_clear(self):
        self.step({"bila": "red"})
        self.step({})
        self.step({"bila": "red"})
        self.step({})
        self.assertEqual(len(self.heads(2)), 1)

    def test_restart_keeps_state_and_confirms_clear(self):
        self.step({"bila": "red"})
        self.bot = Bot(self.tg, self.store)
        self.step({})
        self.assertEqual(len(self.heads(2)), 1)
        self.step({})
        self.assertIn("Відбій", self.heads(2)[1])

    def test_git_state_roundtrip(self):
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("немає cryptography")
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True)
            git("init", "-q", "--bare", f"{d}/r.git")
            git("clone", "-q", f"{d}/r.git", f"{d}/w")
            self.assertEqual(GitState("t", f"{d}/w").load(), [])
            GitState("t", f"{d}/w").save(self.store.all())
            self.assertEqual([tuple(r) for r in GitState("t", f"{d}/w").load()], self.store.all())
            raw = subprocess.run(["git", "-C", f"{d}/r.git", "show", "tryvoga-state:state.enc"],
                                 check=True, capture_output=True).stdout
            self.assertNotIn(b"bila", raw)
            with self.assertRaises(Exception):
                GitState("other", f"{d}/w").load()

    def test_run_ends_at_deadline(self):
        class Polls(FakeTelegram):
            def call(self, method, **k):
                return []
        with mock.patch.object(sources, "fetch_json", side_effect=SourceError("x")), \
                mock.patch("bot.POLL_SECONDS", 1):
            Bot(Polls(), self.store, run_seconds=1).serve()

    def test_outage_and_restore(self):
        self.step({"bila": "red"})
        self.bot.notify(self.now + 200)
        self.bot.notify(self.now + 210)
        self.assertEqual(len(self.heads(2)), 2)
        self.assertIn("втратив зв'язок", self.heads(2)[1])
        self.now += 300
        self.step({"bila": "red"})
        self.assertIn("відновлено", self.heads(2)[2])

    def test_failed_delivery_is_retried(self):
        self.tg.fail = TelegramError(500, "x")
        self.step({"bila": "red"})
        self.tg.fail = None
        self.step({"bila": "red"})
        self.assertEqual(len(self.heads(2)), 1)

    def test_blocked_user_removed(self):
        self.tg.fail = TelegramError(403, "blocked")
        self.step({"bila": "red"})
        self.assertEqual(self.store.all(), [])

    def test_live_message_edited(self):
        self.step({"bila": "red"})
        self.now += 30
        self.step({"bila": "red"})
        self.assertEqual({c for c, *_ in self.tg.edits}, {1, 2})

    def test_source_failure_keeps_levels(self):
        self.step({"bila": "red"})
        with mock.patch.object(sources, "fetch_json", side_effect=SourceError("x")):
            self.bot.refresh()
        self.assertEqual(self.bot.snap.levels, {"bila": "red"})

    def test_commands(self):
        say = lambda t: self.bot.handle({"message": {"text": t, "chat": {"id": 9, "type": "private"}}})
        say("/start")
        self.assertEqual(self.store.get(9), "")
        self.bot.handle({"callback_query": {"id": "1", "data": "r:bucha", "message": {"chat": {"id": 9}}}})
        self.assertEqual(self.store.get(9), "bucha")
        say("📡 Що зараз")
        say("🔕 Вимкнути сповіщення")
        self.assertIsNone(self.store.get(9))


if __name__ == "__main__":
    unittest.main()
