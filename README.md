# ИИ-помощник для Telegram

Отвечает на текст, понимает голосовые и фото, помнит последние сообщения диалога.

## 1. Получите два ключа
- **BOT_TOKEN**: в Telegram откройте @BotFather → `/newbot` → задайте имя и username → скопируйте токен.
- **GROQ_API_KEY**: зарегистрируйтесь на https://console.groq.com/keys → Create API Key.

Ключи никому не отправляйте и не записывайте в файлы на GitHub.

## 2. Залейте на GitHub
Создайте репозиторий (лучше Private) → **Add file → Upload files** → загрузите
`bot.py`, `requirements.txt`, `render.yaml`, `README.md` в корень репозитория → **Commit changes**.

## 3. Запустите на Render
1. https://dashboard.render.com → **New → Web Service** → подключите репозиторий.
2. Language: `Python 3`
3. Build Command: `pip install -r requirements.txt`
4. Start Command: `python bot.py`
5. Instance Type: **Free**
6. Environment Variables: добавьте `BOT_TOKEN` и `GROQ_API_KEY`.
7. **Deploy**. Когда в логах появится «Бот запущен», напишите боту `/start`.

(Вместо ручной настройки можно выбрать **New → Blueprint**: Render прочитает `render.yaml`.)

## Необязательные настройки (переменные окружения)
| Переменная | Зачем |
|---|---|
| `BOT_NAME` | имя помощника |
| `SYSTEM_PROMPT` | характер и правила ответов |
| `ALLOWED_USERS` | ID через запятую: отвечать только им. Чтобы узнать свой ID, впишите `0` и напишите боту |
| `TEXT_MODEL` | по умолчанию `openai/gpt-oss-120b` |
| `VISION_MODEL` | по умолчанию `qwen/qwen3.8-27b` (preview-модель, могут отключить) |
| `VOICE_MODEL` | по умолчанию `whisper-large-v3-turbo` |

## Особенности бесплатного тарифа
- Render усыпляет сервис после 15 минут без запросов: первый ответ может идти около минуты.
- Память диалога очищается при перезапуске и засыпании.
- У Groq есть лимиты запросов. Список моделей: https://console.groq.com/docs/models
- Бот работает только в личных чатах.

## Если не отвечает
- Смотрите вкладку **Logs** в Render.
- «Не удалось установить webhook» — проверьте `BOT_TOKEN`.
- «Отклонил ключ» — проверьте `GROQ_API_KEY`.
- Ошибка 404 от ИИ — модель отключена, замените её в переменных окружения.
