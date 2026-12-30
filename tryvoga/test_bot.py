import json
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import bot
import source
from bot import Bot, TelegramError
from gitstate import GitState
from source import CLEAR, RED, UNKNOWN, YELLOW, SourceError

NOW = 1798664424.0


def report(section, now=NOW):
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    return (f"LOCAL TIME x (Europe/Kyiv, {stamp})\n\n## 3. CURRENT WARNING STATUS\n\n{section}\n\n"
            "## 4. THREAT ACTIVITY\n\nФастівський\n")


def parse(section):
    return source.parse_report(report(section), NOW)


KYIV = "**Kyivska oblast (Київська область)** — air raid alert in effect since 05:28, ongoing for 5 h. "


class Report(unittest.TestCase):
    def test_one_level_for_all(self):
        text = KYIV + "2 areas affected: Buchanskyi (Бучанський), Fastivskyi (Фастівський) [yellow (drone level)]."
        self.assertEqual(parse(text), YELLOW)

    def test_mixed_levels(self):
        text = KYIV + ("3 areas affected: red (missile / mass-strike level): Buchanskyi (Бучанський); yellow (drone level): "
                       "Fastivskyi (Фастівський), Obukhivskyi (Обухівський). The most recent to go under alert was X at 1.")
        self.assertEqual(parse(text), YELLOW)
        self.assertEqual(parse(text.replace("Бучанський", "Фастівський")), RED)

    def test_other_raion_only(self):
        self.assertEqual(parse(KYIV + "1 area affected: Buchanskyi (Бучанський) [red (missile / mass-strike level)]."), CLEAR)

    def test_most_recent_note_is_not_an_area(self):
        self.assertEqual(parse(KYIV + "1 area affected: Buchanskyi (Бучанський) [yellow (drone level)]. "
                               "The most recent to go under alert was Fastivskyi (Фастівський) at 09:45."), CLEAR)

    def test_whole_oblast(self):
        self.assertEqual(parse(KYIV + "Alert level: red (missile / mass-strike level)."), RED)
        self.assertEqual(parse(KYIV), UNKNOWN)

    def test_level_missing(self):
        self.assertEqual(parse(KYIV + "1 area affected: Fastivskyi (Фастівський)."), UNKNOWN)

    def test_quiet_and_other_oblasts(self):
        self.assertEqual(parse("NSTR"), CLEAR)
        self.assertEqual(parse("**Kharkivska oblast (Харківська область)** — air raid alert. Alert level: red (x)."), CLEAR)

    def test_bad_or_old_report_is_error(self):
        for text in ("", "<html>", report("NSTR").replace("## 3.", "## 9."), report("NSTR", NOW - 3600)):
            with self.assertRaises(SourceError):
                source.parse_report(text, NOW)


class Api(unittest.TestCase):
    def test_levels(self):
        a = {"alert_type": "air_raid", "finished_at": None, "location_oblast": "Київська область",
             "location_type": "raion", "location_title": "Фастівський район", "alert_level": "yellow"}
        api = lambda *x: source.parse_api(json.dumps({"alerts": x}))
        self.assertEqual(api(a), YELLOW)
        self.assertEqual(api({**a, "location_title": "Бучанський район"}), CLEAR)
        self.assertEqual(api({**a, "location_type": "oblast", "location_title": "x", "alert_level": "red"}), RED)
        with self.assertRaises(SourceError):
            source.parse_api('{"message": "x"}')


class Neptun(unittest.TestCase):
    F = {"name": "Фастівський район", "oblast": "Київська область", "level": "yellow"}

    def raw(self, raions=(), oblasts=()):
        return json.dumps({"raions": raions, "oblasts": oblasts})

    def test_levels(self):
        p = lambda *a: source.parse_neptun(self.raw(*a))
        whole = {"name": "Київська область", "oblast": "Київська область", "level": "red"}
        self.assertEqual(p([self.F]), YELLOW)
        self.assertEqual(p([{**self.F, "name": "Бучанський район"}]), CLEAR)
        self.assertEqual(p([{**self.F, "level": None}]), UNKNOWN)
        self.assertEqual(p([], [whole]), RED)
        for bad in ("{}", "[]", "<html>", '{"raions": []}'):
            with self.assertRaises(SourceError):
                source.parse_neptun(bad)

    def test_fallback_only_after_a_minute(self):
        s, calls = source.Source(), []

        def fetch(url, token=""):
            calls.append(url)
            if url == source.NEPTUN:
                raise SourceError("x")
            return report("NSTR", time.time())
        with mock.patch.object(source, "fetch", fetch):
            with self.assertRaises(SourceError):
                s.current()
            s.main_ok -= 61
            self.assertEqual((s.current(), s.current()), (CLEAR, CLEAR))
        self.assertEqual(calls.count(source.REPORT), 1)


class FakeTelegram:
    def __init__(self):
        self.sent, self.fail = [], None

    def send(self, chat, text):
        if self.fail:
            raise self.fail
        self.sent.append((chat, text))

    def call(self, *a, **k):
        return []


class Notifications(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTelegram()
        self.bot = Bot(self.tg, [(1, CLEAR)])
        self.now = NOW
        self.bot.level_at = NOW

    def step(self, level, seconds=120):
        self.now += seconds
        with mock.patch.object(self.bot.source, "current", side_effect=[level]):
            self.bot.check(self.now)

    def texts(self):
        return [t for _, t in self.tg.sent]

    def say(self, text, chat=1):
        self.bot.handle({"message": {"text": text, "chat": {"id": chat, "type": "private"}}})

    def test_only_changes_are_sent(self):
        for level in (CLEAR, YELLOW, YELLOW, RED, RED, YELLOW, CLEAR, CLEAR, CLEAR):
            self.step(level)
        self.assertEqual(self.texts(), [bot.TEXT[x] for x in (YELLOW, RED, YELLOW, CLEAR)])

    def test_single_clear_is_not_enough(self):
        for level in (RED, CLEAR, RED, CLEAR):
            self.step(level)
        self.assertEqual(self.texts(), [bot.TEXT[RED]])

    def test_restart_keeps_status(self):
        self.bot = Bot(self.tg, [(1, RED)])
        self.step(RED)
        self.step(CLEAR)
        self.assertEqual(self.texts(), [])
        self.step(CLEAR)
        self.assertEqual(self.texts(), [bot.TEXT[CLEAR]])

    def test_old_state_rows_move_to_fastiv(self):
        b = Bot(self.tg, [(5, "", '{"fastiv": "yellow", "bucha": "red"}', 7), (6, "bucha", '{"bucha": "red"}', None)])
        self.assertEqual(b.subs, {5: YELLOW, 6: CLEAR})

    def test_outage_is_not_clear(self):
        self.step(RED)
        for _ in range(8):
            self.step(SourceError("x"))
        self.assertEqual(self.texts(), [bot.TEXT[RED], bot.NO_DATA])
        self.step(RED)
        self.assertEqual(self.texts()[-1], bot.TEXT[RED])

    def test_failed_delivery_is_retried(self):
        self.tg.fail = TelegramError(500, "x")
        self.step(RED)
        self.tg.fail = None
        self.step(RED)
        self.assertEqual(self.texts(), [bot.TEXT[RED]])

    def test_commands(self):
        with mock.patch.object(bot.time, "time", return_value=NOW):
            self.say("/start", 9)
            self.assertEqual(self.tg.sent[-1], (9, bot.NO_DATA))
            self.step(YELLOW, 0)
            self.say("/start", 9)
            self.assertEqual(self.tg.sent[-1], (9, bot.TEXT[YELLOW]))
        self.say("/stop", 9)
        self.assertNotIn(9, self.bot.subs)

    def test_blocked_user_removed(self):
        self.tg.fail = TelegramError(403, "blocked")
        self.step(RED)
        self.assertEqual(self.bot.subs, {})

    def test_run_ends_at_deadline(self):
        with mock.patch.object(source.Source, "current", return_value=CLEAR):
            Bot(self.tg, run_seconds=1).serve()


class State(unittest.TestCase):
    def test_roundtrip_is_encrypted(self):
        with tempfile.TemporaryDirectory() as d:
            for args in (["init", "-q", "--bare", f"{d}/r.git"], ["clone", "-q", f"{d}/r.git", f"{d}/w"]):
                subprocess.run(["git", *args], check=True, capture_output=True)
            self.assertEqual(GitState("t", f"{d}/w").load(), [])
            GitState("t", f"{d}/w").save([(123456, RED)])
            self.assertEqual(GitState("t", f"{d}/w").load(), [[123456, RED]])
            raw = subprocess.run(["git", "-C", f"{d}/r.git", "show", "tryvoga-state:state.enc"],
                                 check=True, capture_output=True).stdout
            self.assertNotIn(b"123456", raw)
            with self.assertRaises(Exception):
                GitState("other", f"{d}/w").load()


if __name__ == "__main__":
    unittest.main()
