"""Telegram-бот: зміна статусу тривоги у Фастівському районі. Лише це."""
import json
import os
import threading
import time
import urllib.error
import urllib.request

from source import CLEAR, RED, UNKNOWN, YELLOW, Source

CHECK_SECONDS = 15
OUTAGE_SECONDS = 600

TEXT = {
    YELLOW: "🟡 <b>Фастівський район: жовтий рівень тривоги</b>",
    RED: "🔴 <b>Фастівський район: червоний рівень тривоги</b>",
    UNKNOWN: "🔴 <b>Фастівський район: тривога, рівень не вказано</b>",
    CLEAR: "🟢 <b>Фастівський район: відбій тривоги</b>",
}
NOW_CLEAR = "🟢 <b>Фастівський район: тривоги немає</b>"
NO_DATA = "⚠️ Немає свіжих даних про тривогу у Фастівському районі. Це не відбій."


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

    def send(self, chat, text):
        params = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                  "reply_markup": {"remove_keyboard": True}}  # кнопки старої версії
        for attempt in range(3):
            try:
                return self.call("sendMessage", **params)["message_id"]
            except TelegramError as e:
                if attempt == 2 or e.code not in (0, 429, 500, 502, 503, 504):
                    raise
                time.sleep(min(e.retry_after or 1 + attempt, 30))


class Bot:
    def __init__(self, tg, rows=(), state=None, token="", run_seconds=0):
        self.tg, self.state, self.source = tg, state, Source(token)
        self.deadline = time.monotonic() + run_seconds if run_seconds else float("inf")
        self.lock = threading.Lock()
        # chat -> останній статус, про який повідомили
        self.subs = {}
        for row in rows:
            old = row[1] if len(row) == 2 else json.loads(row[2]).get("fastiv", CLEAR)  # 4 поля: стара версія
            self.subs[row[0]] = old
        self.level, self.level_at = None, time.time()
        self.clear_pending = False
        self.outage_sent = False

    def fresh(self, now):
        return self.level is not None and now - self.level_at <= OUTAGE_SECONDS

    def accept(self, level, now):
        """Тривога діє одразу, відбій лише після другої однакової відповіді."""
        alarmed = self.level not in (None, CLEAR) or any(v != CLEAR for v in self.subs.values())
        if level == CLEAR and alarmed and not self.clear_pending and self.level != CLEAR:
            self.clear_pending = True
            return
        self.clear_pending = False
        self.level, self.level_at = level, now

    def check(self, now=None):
        try:
            level = self.source.current()
        except Exception as e:  # збій = "немає даних", а не "відбій"
            print("джерело недоступне:", e, flush=True)
        else:
            with self.lock:
                self.accept(level, now or time.time())
        self.notify(now or time.time())

    def notify(self, now):
        with self.lock:
            subs, level = dict(self.subs), self.level
        if now - self.level_at > OUTAGE_SECONDS:
            if not self.outage_sent:
                self.outage_sent = True
                for chat in subs:
                    self.deliver(chat, NO_DATA)
            return
        if level is None:
            return
        restored, self.outage_sent = self.outage_sent, False
        for chat, sent in subs.items():
            if sent == level and not restored:
                continue
            text = NOW_CLEAR if sent == level == CLEAR else TEXT[level]
            if self.deliver(chat, text):  # не доставлено: повторимо наступного разу
                with self.lock:
                    if chat in self.subs:
                        self.subs[chat] = level

    def deliver(self, chat, text):
        try:
            self.tg.send(chat, text)
            return True
        except TelegramError as e:
            if e.code == 403:  # користувач заблокував бота
                with self.lock:
                    self.subs.pop(chat, None)
                print("підписника прибрано: бот заблокований", flush=True)
            else:
                print("не надіслано:", e, flush=True)
            return False

    def handle(self, update):
        msg = update.get("message") or {}
        text, chat = msg.get("text", ""), msg.get("chat", {})
        if not text or chat.get("type") != "private":
            return
        if text.startswith("/stop"):
            with self.lock:
                self.subs.pop(chat["id"], None)
            self.tg.send(chat["id"], "Сповіщення вимкнено. Увімкнути знову: /start")
            return
        with self.lock:
            fresh, level = self.fresh(time.time()), self.level
            if text.startswith("/start"):
                # Без свіжих даних записуємо "тривоги немає": тоді про тривогу точно повідомимо.
                self.subs[chat["id"]] = level if fresh else CLEAR
        self.tg.send(chat["id"], NO_DATA if not fresh else NOW_CLEAR if level == CLEAR else TEXT[level])

    def save_state(self):
        if self.state:
            try:
                with self.lock:
                    rows = sorted(self.subs.items())
                self.state.save(rows)
            except Exception as e:
                print("стан не збережено:", type(e).__name__, flush=True)

    def watch(self):
        while time.monotonic() < self.deadline:
            time.sleep(min(CHECK_SECONDS, max(0, self.deadline - time.monotonic())))
            try:
                self.check()
            except Exception as e:
                print("помилка циклу:", repr(e), flush=True)
            self.save_state()

    def serve(self):
        self.tg.call("setMyCommands", commands=[
            {"command": "start", "description": "Увімкнути сповіщення"},
            {"command": "stop", "description": "Вимкнути сповіщення"}])
        self.tg.call("setMyDescription", description=(
            "Повідомляю, коли змінюється статус тривоги у Фастівському районі.\n\n"
            "Дані: Карта повітряних тривог — NEPTUN, https://neptun.in.ua/\n"
            "Бот неофіційний, дані можуть запізнюватися. Орієнтуйтеся на сирени та офіційні сповіщення."))
        self.check()  # до перших команд, щоб одразу мати що відповісти
        watcher = threading.Thread(target=self.watch, daemon=True)
        watcher.start()
        print("Бот працює, підписників:", len(self.subs), flush=True)
        offset = 0
        while (left := self.deadline - time.monotonic()) > 0:
            try:
                updates = self.tg.call("getUpdates", http_timeout=65, timeout=int(min(50, left)),
                                       offset=offset, allowed_updates=["message"])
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


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Немає BOT_TOKEN")
    state, rows = None, []
    if os.environ.get("GIT_STATE"):
        from gitstate import GitState
        state = GitState(token)
        rows = state.load()
    Bot(Telegram(token), rows, state, os.environ.get("ALERTS_TOKEN", "").strip(),
        int(os.environ.get("RUN_SECONDS") or 0)).serve()


if __name__ == "__main__":
    main()
