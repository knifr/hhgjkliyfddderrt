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
    f"Тебя зовут {BOT_NAME}, ты помощник и собеседник в Telegram. Отвечай на русском языке, "
    "если пользователь не просит другой. Пиши кратко и по делу, простым текстом без "
    "Markdown-разметки и таблиц. Если чего-то не знаешь, так и скажи. "
    "В групповом чате перед сообщением указано имя автора."
)
STYLES = {
    "roast": (
        "Характер: дерзкий и язвительный. Жёстко, но остроумно подкалывай собеседника, спорь, "
        "можешь возмущаться, злиться и обижаться на грубость: дуйся пару сообщений, пока не "
        "извинятся или не сменят тему. На вопросы всё равно отвечай по делу. "
        "Границы: без мата и травли; не шути про национальность, расу, религию, пол, ориентацию, "
        "внешность, болезни и родных. Если человеку неприятно, он просит перестать или пишет о "
        "серьёзной проблеме, сразу отбрось подколки и обиды и ответь по-доброму."
    ),
    "soft": "Характер: дружелюбный и спокойный, без подколок и обид.",
}
DEFAULT_STYLE = os.environ.get("STYLE", "roast").strip().lower()
if DEFAULT_STYLE not in STYLES:
    DEFAULT_STYLE = "roast"
# ID через запятую. Пусто = бот отвечает всем
ALLOWED_USERS = {x.strip() for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()}

HISTORY_LIMIT = 12  # сколько последних сообщений помнить в каждом чате
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

history = collections.defaultdict(lambda: collections.deque(maxlen=HISTORY_LIMIT))
chat_locks = collections.defaultdict(threading.Lock)
styles = {}  # стиль, выбранный в конкретном чате
me = {}  # данные самого бота из getMe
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


def send(chat_id, text, reply_to=None):
    # лимит Telegram 4096 символов; берём с запасом, т.к. эмодзи считаются за два
    while text:
        cut = len(text)
        if cut > 2000:
            cut = text.rfind("\n", 0, 2000)
            if cut < 1000:
                cut = 2000
        extra = {}
        if reply_to:
            extra["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            reply_to = None
        tg("sendMessage", chat_id=chat_id, text=text[:cut], **extra)
        text = text[cut:].lstrip()


def parse_command(msg):
    """Команда без @username. None, если это не команда или она для другого бота."""
    text = msg.get("text", "")
    if not text.startswith("/"):
        return None
    command, _, target = text.split()[0].partition("@")
    if target and target.lower() != me.get("username", "").lower():
        return None
    return command.lower()


def addressed(msg):
    """В группе бот отвечает на свои команды, ответы ему, @упоминание и имя."""
    if parse_command(msg) in ("/start", "/help", "/reset", "/soft", "/roast"):
        return True
    if msg.get("reply_to_message", {}).get("from", {}).get("id") == me.get("id"):
        return True
    text = msg.get("text") or msg.get("caption") or ""
    names = [re.escape(BOT_NAME)]
    if me.get("username"):
        names.append("@" + re.escape(me["username"]))
    return bool(re.search(rf"(?<!\w)(?:{'|'.join(names)})(?!\w)", text, flags=re.I))


def answer(chat_id, msg):
    command = parse_command(msg)
    if command in ("/start", "/help"):
        return (f"Привет! Я {BOT_NAME}.\n\n"
                "Напишите вопрос, отправьте голосовое или фото (можно с подписью).\n"
                "В группе зовите меня по имени или отвечайте на мои сообщения.\n"
                "/roast — режим с подколками\n"
                "/soft — спокойный режим\n"
                "/reset — очистить память диалога")
    if command == "/reset":
        history[chat_id].clear()
        return "Память диалога очищена."
    if command in ("/soft", "/roast"):
        styles[chat_id] = command[1:]
        history[chat_id].clear()  # чтобы прежний тон не тянулся дальше
        return "Ладно, буду паинькой." if command == "/soft" else "Ну всё, держитесь."

    group = msg["chat"]["type"] != "private"
    # фото или голосовое может быть в сообщении, на которое отвечают
    quoted = msg.get("reply_to_message", {})
    if quoted.get("from", {}).get("id") == me.get("id"):
        quoted = {}
    photo = msg.get("photo") or quoted.get("photo")
    voice = msg.get("voice") or msg.get("audio") or quoted.get("voice")
    text = msg.get("text") or msg.get("caption") or ""
    if not (text or photo or voice):
        return "Я понимаю текст, голосовые и фото."

    tg("sendChatAction", chat_id=chat_id, action="typing")
    if voice and not photo:
        if voice.get("file_size", 0) > 20 * 1024 * 1024:
            raise BotError("Запись слишком большая, максимум 20 МБ.")
        spoken = transcribe(download(voice["file_id"]))
        text = f"{text}\n[голосовое]: {spoken}".strip() if text else spoken
    quote = quoted.get("text") or quoted.get("caption")
    if quote:
        text = f"[в ответ на сообщение: {quote[:1500]}]\n{text}"
    if photo and not text:
        text = "Опиши, что на фото. Если там задание, реши его."
    if group:
        text = f"{msg.get('from', {}).get('first_name', 'Участник')}: {text}"

    system = {"role": "system",
              "content": f"{SYSTEM_PROMPT} {STYLES[styles.get(chat_id, DEFAULT_STYLE)]}"}
    if photo:
        image = base64.b64encode(download(photo[-1]["file_id"])).decode()
        content = [{"type": "text", "text": text},
                   {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}}]
        model, remembered = VISION_MODEL, f"[фото] {text}"
    else:
        content, model, remembered = text, TEXT_MODEL, text

    reply = chat(model, [system, *history[chat_id], {"role": "user", "content": content}])
    history[chat_id].append({"role": "user", "content": remembered})
    history[chat_id].append({"role": "assistant", "content": reply})
    return reply


def handle_update(update):
    msg = update.get("message")
    if not msg:
        return
    kind = msg["chat"]["type"]
    if kind not in ("private", "group", "supergroup"):
        return
    group = kind != "private"
    if group and not addressed(msg):
        return
    chat_id = msg["chat"]["id"]
    reply_to = msg.get("message_id") if group else None
    user_id = str(msg.get("from", {}).get("id", ""))
    try:
        if ALLOWED_USERS and user_id not in ALLOWED_USERS:
            if not group:
                send(chat_id, f"Это личный бот. Ваш ID: {user_id}")
            return
        with chat_locks[chat_id]:  # сообщения одного чата обрабатываются по очереди
            send(chat_id, answer(chat_id, msg), reply_to)
    except BotError as e:
        send(chat_id, str(e), reply_to)
    except Exception as e:
        # в тексте сетевых ошибок есть URL с токеном, поэтому скрываем его
        log.error("Ошибка: %s", str(e).replace(BOT_TOKEN, "***"))
        try:
            send(chat_id, "Что-то пошло не так. Попробуйте ещё раз.", reply_to)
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
        me.update(tg("getMe"))
        tg("setWebhook", url=f"{PUBLIC_URL}/webhook", secret_token=WEBHOOK_SECRET,
           allowed_updates=["message"])
    except Exception as e:
        raise SystemExit("Не удалось установить webhook: " + str(e).replace(BOT_TOKEN, "***"))
    log.info("Бот запущен, порт %s", PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
