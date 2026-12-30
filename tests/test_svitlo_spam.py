"""Бот не має надсилати зайвих повідомлень, коли дзеркала графіка віддають різні версії."""
import asyncio, io, json, os, sys, tempfile, time, unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "svitlo"))
os.environ.setdefault("SVITLO_BOT_TOKEN", "1:a")
import run


class FakeBot:
    def __init__(self): self.sent, self.edit = [], {"ok": True}
    async def call(self, m, p=None, timeout=30):
        return self.edit if m == "editMessageText" else {"ok": True, "result": {"message_id": 1}}
    async def send(self, c, t, buttons=None, silent=False):
        self.sent.append(t); return {"ok": True, "result": {"message_id": 1}}
    photo_ok = True
    async def send_photo(self, c, png, caption):
        assert png[:4] == b"\x89PNG" and len(caption) < 4096
        if not self.photo_ok: return {"ok": False, "description": "Bad Request"}
        self.photos = getattr(self, "photos", 0) + 1
        if caption: self.sent.append(caption)
        return {"ok": True, "result": {"message_id": 1}}


def no_upd(d, text=None):
    """Дані без часу оновлення на сайті ДТЕК — так було 30.12.2026 при екстрених відключеннях."""
    d["fact"]["update"] = None
    d["attention"] = {"text": text} if text else None
    return d


def feed(upd, off):
    """off: {черга: набір годин без світла} на завтра."""
    day = (run.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    g = {"GPV" + q: {str(h): "no" if h in off.get(q, ()) else "yes" for h in range(1, 25)} for q in run.QUEUES}
    return {"fact": {"data": {str(int(day.timestamp())): g}, "update": upd.strftime("%d.%m.%Y %H:%M")},
            "lastUpdated": upd.astimezone().isoformat()}


class T(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(run.Store, "load", lambda s: {}):
            self.app = run.App()
        self.app.bot = FakeBot()
        self.app.st.update(owner=1, welcomed=True)
        self.app.st["users"]["1"] = {"queues": ["2.2", "2.1"], "announced": {}, "pin_id": 5}
        self.now = run.now().replace(second=0, microsecond=0)

    def tick(self, *feeds):
        it = iter(list(feeds) + [None] * 3)
        def opener(req, timeout=0):
            d = next(it)
            if d is None: raise OSError("down")
            return io.BytesIO(json.dumps(d).encode())
        async def one():
            with mock.patch.object(run.urllib.request, "urlopen", opener), \
                 mock.patch.object(run.asyncio, "sleep", side_effect=asyncio.CancelledError):
                try: await self.app.official_loop()
                except asyncio.CancelledError: pass
        n = len(self.app.bot.sent); asyncio.run(one()); asyncio.run(self.app.notify_schedules())
        return self.app.bot.sent[n:]

    def hour_passed(self):
        self.app.st["users"]["1"]["sched_sent"] -= 3601

    def test_flip_flop_between_mirrors(self):
        old = feed(self.now - timedelta(hours=9), {"2.1": {15, 16, 17}, "2.2": {15, 16}})
        new = feed(self.now - timedelta(hours=1), {"2.1": {15, 16}, "2.2": {15}})
        self.assertEqual(len(self.tick(new, old)), 1)          # одне повідомлення на обидві черги
        for _ in range(5):
            self.assertEqual(self.tick(None, old), [])         # свіже дзеркало мовчить
            self.assertEqual(self.tick(new, old), [])          # повернулося
        self.hour_passed()
        self.assertEqual(self.tick(None, old), [])
        newer = feed(self.now, {"2.1": {15, 16}, "2.2": {15, 16, 17}})
        got = self.tick(newer, old)
        self.assertEqual(len(got), 1)                          # справжня зміна приходить
        self.assertIn("2.2", got[0]); self.assertNotIn("Черга 2.1", got[0])

    def test_once_an_hour_only_latest(self):
        f = lambda m, off: feed(self.now - timedelta(minutes=m), {"2.2": off})
        self.assertEqual(len(self.tick(f(50, {10}))), 1)
        for m, off in ((40, {11}), (30, {12}), (20, {13, 14})):
            self.assertEqual(self.tick(f(m, off)), [])         # протягом години мовчимо
        self.assertIn("12:00–14:00", self.app.schedule_text("1"))   # а закріплене вже актуальне
        self.hour_passed()
        got = self.tick(f(20, {13, 14}))
        self.assertEqual(len(got), 1)                          # одне, найсвіжіше
        self.assertIn("🔴 12:00–14:00", got[0]); self.assertIn("Було: 09:00–10:00", got[0])
        self.assertNotIn("11:00–12:00", got[0])
        self.tick(f(10, {15})); self.tick(f(5, {13, 14}))      # змінився й повернувся
        self.hour_passed()
        self.assertEqual(self.tick(f(5, {13, 14})), [])

    def test_no_source_line_and_grafik_counts(self):
        self.tick(feed(self.now - timedelta(minutes=9), {"2.2": {10}}))
        self.tick(feed(self.now, {"2.2": {11}}))
        asyncio.run(self.app.send_current("1"))                # /grafik показав найсвіжіше
        self.hour_passed()
        self.assertEqual(self.tick(feed(self.now, {"2.2": {11}})), [])
        for m in self.app.bot.sent + [self.app.schedule_text("1")]:
            self.assertNotIn("Джерело", m); self.assertNotIn("ДТЕК", m)

    def test_failed_send_is_retried(self):
        ok, self.app.send_schedule = self.app.send_schedule, mock.AsyncMock(return_value={"ok": False})
        d = feed(self.now, {"2.2": {10}}); self.tick(d)
        self.app.send_schedule = ok
        self.assertEqual(self.tick(d), [])
        self.app.st["users"]["1"]["sched_sent"] -= 301
        self.assertEqual(len(self.tick(d)), 1)

    def test_missing_site_time_is_not_old(self):
        h = lambda n: self.now - timedelta(hours=n)
        self.tick(feed(h(24), {"2.2": {10}}))
        self.hour_passed()
        old = feed(h(30), {"2.2": {3}})
        got = self.tick(no_upd(feed(h(1), {"2.2": {11}}), "Екстрені відключення. Плановий графік не діє."), old)
        self.assertEqual(len(got), 2)                          # екстрені + новий графік
        self.assertIn("графіки зараз не діють", got[0])
        self.assertIn("10:00–11:00", got[1]); self.assertIn("🚨", got[1])
        self.hour_passed()
        self.assertEqual(self.tick(None, old), [])             # стара копія графік не повертає
        got = self.tick(feed(self.now, {"2.2": {12}}), old)    # час на сайті знову є
        self.assertEqual(len(got), 2)                          # екстрені скасовано + графік
        self.assertIn("11:00–12:00", got[1])

    def test_rejected_too_long_alerts_owner(self):
        self.tick(feed(self.now, {"2.2": {10}}))
        self.app.accept_at = time.time() - 4 * 3600
        self.assertIn("не оновлюється", self.tick(feed(self.now - timedelta(hours=9), {"2.2": {9}}))[0])

    def test_quiet_hours_no_stale_alert(self):
        d = feed(self.now - timedelta(hours=21), {"2.2": {3}})
        self.tick(d)
        self.assertEqual(self.tick(d), [])
        self.app.accept_at = time.time() - 4 * 3600
        self.assertEqual(len(self.tick(None)), 1)              # джерела справді мовчать
        self.assertEqual(self.tick(None), [])                  # і лише раз

    def test_past_hours_change_is_silent(self):
        iso = run.now().date().isoformat()
        class N(datetime): pass
        noon = self.now.replace(hour=12, minute=0)
        with mock.patch.object(run, "now", lambda: noon):
            self.app.st["users"]["1"]["announced"] = {"2.2": {iso: [[60, 120], [900, 960]]}}
            self.app.st["best"] = {"2.2": {iso: {"iv": [[60, 180], [900, 960]], "pub": 1, "src": "x", "link": None}}}
            asyncio.run(self.app.notify_schedules())
            self.assertEqual(self.app.bot.sent, [])

    def test_picture_with_text_and_fallback(self):
        d = feed(self.now, {"2.1": {15}, "2.2": {15, 16}})
        got = self.tick(d)
        self.assertEqual((len(got), self.app.bot.photos), (1, 1))   # одне фото з підписом
        self.app.bot.photo_ok = False
        self.app.bot.sent.clear()
        asyncio.run(self.app.send_current("1"))
        self.assertEqual(len(self.app.bot.sent), 1)                 # фото не пішло — є текст
        self.app.bot.photo_ok = True
        self.app.st["users"]["1"]["queues"] = list(run.QUEUES)      # довгий текст — окремо від фото
        self.app.bot.sent.clear()
        asyncio.run(self.app.send_current("1"))
        self.assertEqual((len(self.app.bot.sent), self.app.bot.photos), (1, 2))

    def test_pin_network_error_no_new_message(self):
        self.app.bot.edit = {"ok": False, "description": "network"}
        asyncio.run(self.app.refresh_pin("1"))
        self.assertEqual(self.app.bot.sent, [])
        self.app.bot.edit = {"ok": False, "description": "Bad Request: message to edit not found"}
        asyncio.run(self.app.refresh_pin("1"))
        self.assertEqual(len(self.app.bot.sent), 1)


if __name__ == "__main__":
    unittest.main()
