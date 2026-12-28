"""Telegram-бот тривог Київської області. Лише стандартна бібліотека Python 3.11+."""
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

import render
import sources
from sources import RAIONS, SEVERITY, SourceError

POLL_SECONDS = 10        # NEPTUN: не частіше 5 с; alerts.in.ua: до 8-10 запитів/хв
LIVE_EDIT_SECONDS = 30   # як часто оновлюємо "живе" повідомлення
CLEAR_CONFIRMATIONS = 2  # відбій лише після двох однакових відповідей поспіль


class TelegramError(Exception):
    def __init__(self, code, text, retry_after=0):
        super().__init__(f"{code}: {text}")
        self.code, self.text, self.retry_after = code, text, retry_after


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, http_timeout=20, **params):
        req = urllib.request.Request(self.base + method, json.dumps(params).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
            except ValueError:
                body = {}
            raise TelegramError(e.code, body.get("description", ""),
                                body.get("parameters", {}).get("retry_after", 0)) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise TelegramError(0, type(e).__name__) from None

    def send(self, chat, text, silent=False, keyboard=None):
        params = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                  "disable_notification": silent, "link_preview_options": {"is_disabled": True}}
        if keyboard:
            params["reply_markup"] = keyboard
        for attempt in range(3):
            try:
                return self.call("sendMessage", **params)["message_id"]
            except TelegramError as e:
                if attempt == 2 or e.code not in (0, 429, 500, 502, 503, 504):
                    raise
                time.sleep(min(e.retry_after or 1 + attempt, 30))

    def edit(self, chat, message, text):
        self.call("editMessageText", chat_id=chat, message_id=message, text=text,
                  parse_mode="HTML", link_preview_options={"is_disabled": True})


class Store:
    """raion = '' означає всю область; sent = останній рівень, про який повідомили."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS subs(chat INTEGER PRIMARY KEY, "
                        "raion TEXT NOT NULL DEFAULT '', sent TEXT NOT NULL DEFAULT '{}', live INTEGER)")
        self.db.commit()

    def run(self, sql, *args):
        with self.lock, self.db:
            return self.db.execute(sql, args).fetchall()

    def all(self):
        return self.run("SELECT chat, raion, sent, live FROM subs")

    def restore(self, rows):
        for row in rows:
            self.run("INSERT OR REPLACE INTO subs(chat, raion, sent, live) VALUES(?,?,?,?)", *row)

    def get(self, chat):
        rows = self.run("SELECT raion FROM subs WHERE chat=?", chat)
        return rows[0][0] if rows else None

    def subscribe(self, chat, raion, levels):
        self.run("INSERT INTO subs(chat, raion, sent) VALUES(?,?,?) ON CONFLICT(chat) DO UPDATE "
                 "SET raion=excluded.raion, sent=excluded.sent, live=NULL",
                 chat, raion, json.dumps(levels))

    def remove(self, chat):
        self.run("DELETE FROM subs WHERE chat=?", chat)

    def update(self, chat, raion, levels, live):
        # Умова на raion: користувач міг змінити район, поки ми надсилали.
        self.run("UPDATE subs SET sent=?, live=? WHERE chat=? AND raion=?",
                 json.dumps(levels), live, chat, raion)


def relevant(levels, raion):
    return {r: v for r, v in levels.items() if not raion or r == raion}


def change_head(old, new):
    """Заголовок сповіщення або None, якщо нічого не змінилося."""
    if old == new:
        return None
    if not new:
        return "✅ <b>Відбій тривоги</b>"
    if not old:
        return "🚨 <b>Повітряна тривога</b>"
    sev = lambda d, r: SEVERITY.get(d.get(r), 0)
    if any(sev(new, r) > sev(old, r) for r in new):
        return "⬆️ <b>Рівень загрози зріс</b>"
    return "⬇️ <b>Рівень загрози знизився, тривога триває</b>"


class Bot:
    def __init__(self, tg, store, alerts_token="", state=None, run_seconds=0):
        self.tg, self.store, self.alerts_token = tg, store, alerts_token
        self.state = state
        self.deadline = time.monotonic() + run_seconds if run_seconds else float("inf")
        self.snap = sources.Snapshot()
        # Після перезапуску починаємо з рівнів, про які вже повідомили:
        # тоді й відбій одразу після старту потребує двох підтверджень.
        for _, _, sent, _ in store.all():
            for rid, level in json.loads(sent).items():
                sources.raise_level(self.snap.levels, rid, level)
        self.clear_votes = {}
        self.outage_sent = False
        self.started = time.time()
        self.last_live = 0.0

    # --- дані ---

    def accept_levels(self, new, source, now):
        """Підвищення діє одразу, відбій району потребує підтвердження."""
        merged = dict(new)
        for rid, old in self.snap.levels.items():
            if rid in new:
                self.clear_votes.pop(rid, None)
                continue
            self.clear_votes[rid] = self.clear_votes.get(rid, 0) + 1
            if self.clear_votes[rid] < CLEAR_CONFIRMATIONS:
                merged[rid] = old
            else:
                del self.clear_votes[rid]
        self.snap.levels, self.snap.levels_at, self.snap.levels_source = merged, now, source

    def refresh(self):
        try:
            levels, source = sources.fetch_levels(self.alerts_token)
            self.accept_levels(levels, source, time.time())
        except Exception as e:  # будь-який збій = "немає даних", а не "відбій"
            print("рівні недоступні:", e, flush=True)
        try:
            self.snap.targets = sources.fetch_targets()
            self.snap.targets_at = time.time()
        except Exception as e:
            print("цілі недоступні:", e, flush=True)

    # --- сповіщення ---

    def notify(self, now=None):
        now = now or time.time()
        fresh = now - self.snap.levels_at <= render.STALE_AFTER
        if not fresh:
            if not self.outage_sent and now - max(self.snap.levels_at, self.started) > render.STALE_AFTER:
                self.outage_sent = True
                for chat, *_ in self.store.all():
                    self.deliver(chat, "⚠️ <b>Бот втратив зв'язок із джерелом тривог.</b> Це не відбій. "
                                       "Користуйтеся застосунком «Повітряна тривога», поки дані не відновляться.")
            return
        restored, self.outage_sent = self.outage_sent, False
        edit_live = now - self.last_live >= LIVE_EDIT_SECONDS
        if edit_live:
            self.last_live = now
        for chat, raion, sent, live in self.store.all():
            old, new = json.loads(sent), relevant(self.snap.levels, raion)
            head = change_head(old, new)
            if head is None and restored:
                head = "ℹ️ <b>Зв'язок із джерелом відновлено</b>"
            if head:
                message = self.deliver(chat, render.status(self.snap, raion or None, now, head))
                if message:  # не доставлено: спробуємо в наступному циклі
                    self.store.update(chat, raion, new, message if new else None)
            elif new and live and edit_live:
                self.refresh_live(chat, raion, new, live, now)

    def deliver(self, chat, text):
        try:
            return self.tg.send(chat, text)
        except TelegramError as e:
            if e.code == 403:  # користувач заблокував бота
                self.store.remove(chat)
            else:
                print("не надіслано:", e, flush=True)
            return None

    def refresh_live(self, chat, raion, levels, live, now):
        try:
            self.tg.edit(chat, live, render.status(self.snap, raion or None, now, "🔄 <b>Оновлюється наживо</b>"))
        except TelegramError as e:
            if e.code == 403:
                self.store.remove(chat)
            elif e.code == 400 and "not modified" not in e.text:
                self.store.update(chat, raion, levels, None)

    # --- команди ---

    @staticmethod
    def menu():
        return {"keyboard": [["📡 Що зараз"], ["📍 Обрати район", "🔕 Вимкнути сповіщення"]],
                "resize_keyboard": True, "is_persistent": True}

    @staticmethod
    def raion_menu():
        buttons = [{"text": v[0], "callback_data": "r:" + k} for k, v in RAIONS.items()]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        return {"inline_keyboard": [[{"text": "Уся область", "callback_data": "r:"}]] + rows}

    def subscribe(self, chat, raion):
        self.store.subscribe(chat, raion, relevant(self.snap.levels, raion))

    def handle(self, update):
        if "callback_query" in update:
            q = update["callback_query"]
            raion = q.get("data", "")[2:]
            if q.get("message") and (raion == "" or raion in RAIONS):
                chat = q["message"]["chat"]["id"]
                self.subscribe(chat, raion)
                where = f"{RAIONS[raion][0]} район" if raion else "уся Київська область"
                self.tg.send(chat, f"Готово. Сповіщення увімкнено: <b>{where}</b>.", keyboard=self.menu())
                self.tg.send(chat, render.status(self.snap, raion or None))
            self.tg.call("answerCallbackQuery", callback_query_id=q["id"])
            return
        msg = update.get("message") or {}
        text, chat = msg.get("text", ""), msg.get("chat", {}).get("id")
        if not text or chat is None:
            return
        if text.startswith("/start"):
            if self.store.get(chat) is None:
                self.subscribe(chat, "")
            self.tg.send(chat, "Вітаю! Я повідомляю про тривоги в Київській області: рівень (жовтий чи "
                               "червоний), скільки видно шахедів і куди вони летять.\n\nСповіщення вже увімкнено. "
                               "Можна залишити всю область або обрати свій район.", keyboard=self.menu())
            self.tg.send(chat, "За чим стежити?", keyboard=self.raion_menu())
        elif text.startswith("/raion") or "Обрати район" in text:
            self.tg.send(chat, "За чим стежити?", keyboard=self.raion_menu())
        elif text.startswith("/stop") or "Вимкнути сповіщення" in text:
            self.store.remove(chat)
            self.tg.send(chat, "Сповіщення вимкнено. Щоб увімкнути знову, оберіть район або надішліть /start.")
        elif text.startswith("/status") or "Що зараз" in text:
            self.tg.send(chat, render.status(self.snap, self.store.get(chat) or None))
        elif msg["chat"].get("type") == "private":
            self.tg.send(chat, "Скористайтеся кнопками нижче або командою /status.", keyboard=self.menu())

    def save_state(self):
        if self.state:
            try:
                self.state.save(self.store.all())
            except Exception as e:
                print("стан не збережено:", type(e).__name__, flush=True)

    def watch(self):
        while time.monotonic() < self.deadline:
            begin = time.time()
            try:
                self.refresh()
                self.notify()
            except Exception as e:
                print("помилка циклу:", repr(e), flush=True)
            self.save_state()
            time.sleep(max(1, POLL_SECONDS - (time.time() - begin)))

    def serve(self):
        self.tg.call("setMyCommands", commands=[
            {"command": "status", "description": "Що зараз"},
            {"command": "raion", "description": "Обрати район"},
            {"command": "stop", "description": "Вимкнути сповіщення"}])
        # Умови NEPTUN вимагають сказати, що джерело неофіційне. Робимо це один раз, в описі бота.
        self.tg.call("setMyDescription", description=(
            "Тривоги в Київській області: рівень, скільки видно шахедів і куди вони летять.\n\n"
            "Бот неофіційний, дані можуть запізнюватися. Орієнтуйтеся на сирени та офіційні сповіщення."))
        watcher = threading.Thread(target=self.watch, daemon=True)
        watcher.start()
        print("Бот працює", flush=True)
        offset = 0
        while (left := self.deadline - time.monotonic()) > 0:
            try:
                updates = self.tg.call("getUpdates", http_timeout=65, timeout=int(min(50, left)), offset=offset,
                                       allowed_updates=["message", "callback_query"])
            except TelegramError as e:
                print("Telegram недоступний:", e, flush=True)
                time.sleep(max(e.retry_after, 5))
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    self.handle(u)
                except Exception as e:
                    print("помилка команди:", repr(e), flush=True)
        watcher.join(60)
        if offset:  # підтверджуємо оброблені команди, щоб наступний запуск їх не повторив
            self.tg.call("getUpdates", offset=offset, timeout=0)
        self.save_state()
        print("Час запуску вичерпано, працює наступний", flush=True)


def load_env(path=".env"):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def main():
    if sys.version_info < (3, 11):
        raise SystemExit("Потрібен Python 3.11 або новіший")
    load_env()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Додайте BOT_TOKEN (див. README.md)")
    store = Store(os.environ.get("DB_PATH", "bot.db"))
    state = None
    if os.environ.get("GIT_STATE"):
        from gitstate import GitState
        state = GitState(token)
        store.restore(state.load())
    Bot(Telegram(token), store, os.environ.get("ALERTS_TOKEN", "").strip(),
        state, int(os.environ.get("RUN_SECONDS") or 0)).serve()


if __name__ == "__main__":
    main()
