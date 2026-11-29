"""ИИ-помощник для Telegram: текст, голосовые и фото. Работает через webhook на Render."""
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
PUBLIC_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))

TG_BASE = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
AI_BASE = os.environ.get("AI_API", "https://api.groq.com/openai/v1")

# Названия моделей меняются: их можно заменить в настройках Render без правки кода
TEXT_MODEL = os.environ.get("TEXT_MODEL", "openai/gpt-oss-120b")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")
VOICE_MODEL = os.environ.get("VOICE_MODEL", "whisper-large-v3-turbo")

BOT_NAME = os.environ.get("BOT_NAME", "Помощник")
SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT") or (
    f"Ты {BOT_NAME}, дружелюбный личный помощник в Telegram. Отвечай на русском языке, "
    "если пользователь не просит другой. Пиши кратко и по делу, простым текстом без "
    "Markdown-разметки и таблиц. Если чего-то не знаешь, так и скажи."
)
# ID через запятую. Пусто = бот отвечает всем
ALLOWED_USERS = {x.strip() for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()}

HISTORY_LIMIT = 12  # сколько последних сообщений помнить в каждом чате
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

history = collections.defaultdict(lambda: collections.deque(maxlen=HISTORY_LIMIT))
chat_locks = collections.defaultdict(threading.Lock)
seen_updates = collections.deque(maxlen=500)
seen_lock = threading.Lock()


class BotError(Exception):
    """Ошибка с понятным текстом для пользователя."""


def tg(method, **params):
    r = requests.post(f"{TG_BASE}/bot{BOT_TOKEN}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")
    return data["result"]


def download(file_id):
    path = tg("getFile", file_id=file_id)["file_path"]
    r = requests.get(f"{TG_BASE}/file/bot{BOT_TOKEN}/{path}", timeout=60)
    r.raise_for_status()
    return r.content


def ai_post(path, **kwargs):
    r = requests.post(f"{AI_BASE}/{path}", headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                      timeout=120, **kwargs)
    if r.status_code == 429:
        raise BotError("Достигнут бесплатный лимит запросов. Подождите немного и повторите.")
    if not r.ok:
        log.error("AI %s: %s %s", path, r.status_code, r.text[:500])
        if r.status_code in (401, 403):
            raise BotError("ИИ-сервис отклонил ключ. Проверьте GROQ_API_KEY.")
        raise BotError(f"ИИ-сервис вернул ошибку {r.status_code}. Подробности в логах Render.")
    return r.json()


def chat(model, messages):
    data = ai_post("chat/completions", json={"model": model, "messages": messages})
    text = data["choices"][0]["message"].get("content") or ""
    # некоторые модели присылают рассуждения в тегах <think>
    text = re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S).strip()
    if not text:
        raise BotError("Пустой ответ от ИИ. Попробуйте переформулировать.")
    return text


def transcribe(audio):
    data = ai_post("audio/transcriptions", data={"model": VOICE_MODEL},
                   files={"file": ("voice.ogg", audio, "audio/ogg")})
    text = data.get("text", "").strip()
    if not text:
        raise BotError("Не удалось разобрать речь.")
    return text


def send(chat_id, text):
    # лимит Telegram 4096 символов; берём с запасом, т.к. эмодзи считаются за два
    while text:
        cut = len(text)
        if cut > 2000:
            cut = text.rfind("\n", 0, 2000)
            if cut < 1000:
                cut = 2000
        tg("sendMessage", chat_id=chat_id, text=text[:cut])
        text = text[cut:].lstrip()


def answer(chat_id, msg):
    text = msg.get("text", "")
    command = text.split()[0].split("@")[0] if text.startswith("/") else ""
    if command in ("/start", "/help"):
        return (f"Привет! Я {BOT_NAME}, ИИ-помощник.\n\n"
                "Напишите вопрос, отправьте голосовое или фото (можно с подписью).\n"
                "/reset — очистить память диалога")
    if command == "/reset":
        history[chat_id].clear()
        return "Память диалога очищена."

    tg("sendChatAction", chat_id=chat_id, action="typing")
    photo, voice = msg.get("photo"), msg.get("voice") or msg.get("audio")

    if photo:
        question = msg.get("caption") or "Опиши, что на фото. Если там задание, реши его."
        image = base64.b64encode(download(photo[-1]["file_id"])).decode()
        content = [{"type": "text", "text": question},
                   {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}}]
        reply = chat(VISION_MODEL, [{"role": "system", "content": SYSTEM_PROMPT},
                                    {"role": "user", "content": content}])
        remembered = f"[фото] {question}"
    else:
        if voice:
            if voice.get("file_size", 0) > 20 * 1024 * 1024:
                raise BotError("Запись слишком большая, максимум 20 МБ.")
            text = transcribe(download(voice["file_id"]))
        if not text:
            return "Я понимаю текст, голосовые и фото."
        reply = chat(TEXT_MODEL, [{"role": "system", "content": SYSTEM_PROMPT},
                                  *history[chat_id],
                                  {"role": "user", "content": text}])
        remembered = text

    history[chat_id].append({"role": "user", "content": remembered})
    history[chat_id].append({"role": "assistant", "content": reply})
    return reply


def handle_update(update):
    msg = update.get("message")
    if not msg or msg["chat"]["type"] != "private":
        return
    chat_id = msg["chat"]["id"]
    user_id = str(msg.get("from", {}).get("id", ""))
    try:
        if ALLOWED_USERS and user_id not in ALLOWED_USERS:
            send(chat_id, f"Это личный бот. Ваш ID: {user_id}")
            return
        with chat_locks[chat_id]:  # сообщения одного чата обрабатываются по очереди
            send(chat_id, answer(chat_id, msg))
    except BotError as e:
        send(chat_id, str(e))
    except Exception as e:
        # в тексте сетевых ошибок есть URL с токеном, поэтому скрываем его
        log.error("Ошибка: %s", str(e).replace(BOT_TOKEN, "***"))
        try:
            send(chat_id, "Что-то пошло не так. Попробуйте ещё раз.")
        except Exception:
            log.error("Не удалось отправить сообщение об ошибке")


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body=b"OK"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.reply(200)

    do_HEAD = do_GET

    def do_POST(self):
        secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if self.path != "/webhook" or not hmac.compare_digest(secret.encode(), WEBHOOK_SECRET.encode()):
            return self.reply(403, b"Forbidden")
        try:
            update = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            update_id = update["update_id"]
        except (ValueError, KeyError, TypeError):
            return self.reply(400, b"Bad request")
        with seen_lock:
            new = update_id not in seen_updates
            if new:
                seen_updates.append(update_id)
        self.reply(200)  # отвечаем сразу, чтобы Telegram не слал повторы
        if new:
            threading.Thread(target=handle_update, args=(update,), daemon=True).start()

    def log_message(self, *args):
        pass


def main():
    missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("GROQ_API_KEY", GROQ_API_KEY),
                              ("WEBHOOK_URL или RENDER_EXTERNAL_URL", PUBLIC_URL)) if not v]
    if missing:
        raise SystemExit("Не заданы переменные окружения: " + ", ".join(missing))
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    try:
        tg("setWebhook", url=f"{PUBLIC_URL}/webhook", secret_token=WEBHOOK_SECRET,
           allowed_updates=["message"])
    except Exception as e:
        raise SystemExit("Не удалось установить webhook: " + str(e).replace(BOT_TOKEN, "***"))
    log.info("Бот запущен, порт %s", PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
