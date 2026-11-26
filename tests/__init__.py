"""Тесты бота и юзербота. Запуск из корня репозитория:

    .venv/bin/python -m unittest discover -s tests -t . -v

Обычные тесты не ходят в сеть и не трогают рабочие данные: папка юзербота (USERBOT_DATA) и учёт
квот (USAGE_DB) уводятся во временную папку, логи не пишутся в userbot.log. Для роликов нужен ffmpeg,
без него эти тесты пропускаются.

Тесты с пометкой live спрашивают настоящую модель решений (gemini-decision-1) и тратят около
10 её запросов. Они запускаются только с RUN_LIVE_TESTS=1 и берут ключи из .env:

    RUN_LIVE_TESTS=1 .venv/bin/python -m unittest discover -s tests -t . -v

Если тесты запущены не из рабочей папки, путь к .env задаёт BOT_ENV_FILE.
"""
import atexit
import logging
import os
import shutil
import tempfile

LIVE = os.getenv("RUN_LIVE_TESTS") == "1"

# До импорта userbot и gemini_client: они читают эти переменные при загрузке.
TMP = tempfile.mkdtemp(prefix="bot-tests-")
atexit.register(shutil.rmtree, TMP, True)
os.environ["USERBOT_DATA"] = os.path.join(TMP, "userbot_data")
os.environ["USAGE_DB"] = os.path.join(TMP, "usage.db")
if not LIVE:
    # config.py без них не загружается; в сеть обычные тесты всё равно не ходят.
    os.environ.setdefault("TELEGRAM", "0:offline-tests")
    os.environ.setdefault("GEMINI_API_KEY", "offline-tests")

# Свой обработчик логов до userbot: его basicConfig тогда ничего не делает и не открывает userbot.log.
logging.basicConfig(level=logging.WARNING)
# Асинхронные тесты идут в отладочном режиме asyncio, и он предупреждает о каждом шаге дольше 0.1 с
# (база SQLite, разбор кода). Для тестов это шум; ошибки asyncio по-прежнему видны.
logging.getLogger("asyncio").setLevel(logging.ERROR)
