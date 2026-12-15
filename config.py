"""Конфигурация: читается один раз при импорте, падает сразу если чего-то не хватает."""
import os
from pathlib import Path

from dotenv import load_dotenv

import overrides

# BOT_ENV_FILE — свой файл настроек для отдельного экземпляра юзербота (чужой аккаунт со своими ключами).
load_dotenv(os.getenv("BOT_ENV_FILE") or None)

TELEGRAM_TOKEN = os.getenv("TELEGRAM")
if not TELEGRAM_TOKEN:
    raise RuntimeError("В .env нет переменной TELEGRAM")

# Порядок важен: ключи пробуются сверху вниз при ошибках квоты.
def collect_keys(prefix: str) -> list[str]:
    """Собирает из .env все ключи с общим префиксом — сколько бы их ни было.

    Подходит любое имя, начинающееся с префикса: GEMINI_API_KEY,
    GEMINI_API_KEY_2, GEMINI_API_KEY_SECONDARY, GEMINI_API_KEY_VASYA.
    Порядок: сначала ключ без суффикса, дальше по возрастанию номера,
    остальные по алфавиту — чтобы перебор был предсказуемым.
    Дубликаты отбрасываем: один и тот же ключ под двумя именами не даёт
    двойной квоты, зато удваивает время на его перебор.
    """

    def sort_key(name: str) -> tuple:
        suffix = name[len(prefix):].lstrip("_")
        if not suffix:
            return (0, 0, "")
        return (1, int(suffix), "") if suffix.isdigit() else (2, 0, suffix)

    keys, seen = [], set()
    for name in sorted((n for n in os.environ if n.startswith(prefix)), key=sort_key):
        value = (os.getenv(name) or "").strip()
        if value and value not in seen:
            seen.add(value)
            keys.append(value)
    return keys


GEMINI_KEYS = collect_keys("GEMINI_API_KEY")
if not GEMINI_KEYS:
    raise RuntimeError("В .env нет ни одного GEMINI_API_KEY")

# Модели от самой сильной к самой дешёвой/живучей.
# Перебор идёт по кругу: если модель легла на ВСЕХ ключах — берём следующую.
# Переопределить можно в .env: GEMINI_MODELS=model-a,model-b
_models_env = os.getenv("GEMINI_MODELS", "")
# Порядок выверен по реальным лимитам free tier (AI Studio, Rate Limit):
# сначала сильные flash (5 RPM / 20 запросов в сутки),
# затем lite-модели — рабочая лошадка на 15 RPM / 500 запросов в сутки.
# Pro-модели (3.1 Pro, 2.5 Pro) и Gemini 2 на free tier имеют лимит 0 — в список не входят.
MODELS = [m.strip() for m in _models_env.split(",") if m.strip()] or [
    # Лимиты сверены с Google 14.11.2026 (Service Usage API, тот же список, что на
    # странице Rate Limit): у всех этих моделей 5 запросов в минуту и 20 в сутки на проект.
    "gemini-4-hydrogen",       # новая, отвечает за 4–7 c
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    # 3.8 и 3.7 в день проверки часто отдавали 503 и зависали — поэтому в конце:
    # до них доходит, только когда остальные исчерпаны.
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    # gemini-2.5-flash убрана: API отвечает 404, хотя квота на неё ещё числится.
]

# Lite-модели вынесены в самый конец очереди — уже ПОСЛЕ резервных провайдеров.
# У них щедрый лимит (500 запросов в сутки против 20), но качество заметно ниже:
# именно на lite приходились ответы, где модель выдумывала причины неудач вместо
# работы инструментами. DeepSeek у SambaNova в этом смысле надёжнее, хоть и
# медленнее. Так что lite — не второй эшелон, а последний рубеж.
_weak_env = os.getenv("WEAK_MODELS", "")
WEAK_MODELS = [m.strip() for m in _weak_env.split(",") if m.strip()] or [
    # Квота считается ОТДЕЛЬНО на каждое имя модели, поэтому алиасы и preview —
    # это не дубли, а самостоятельный запас. Проверено: когда обычная
    # 3.1-flash-lite упирается в суточный лимит, latest и preview ещё живы.
    "gemini-3.1-flash-lite",         # 15 RPM / 500 RPD
    "gemini-3.5-flash-lite",         # 15 RPM / 500 RPD
    "gemini-flash-lite-latest",      # алиас со своей квотой
    "gemini-3.1-flash-lite-preview", # preview со своей квотой
    # Gemma: 30 RPM / 14400 RPD — на порядок щедрее всего остального.
    # Инструменты вызывает, русский чистый — проверено генерацией.
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
]

# Через сколько секунд снова пробовать модель, которая упала по квоте.
# 0 — отключить паузы совсем: каждый запрос будет заново обходить весь список
# сверху, включая заведомо мёртвые модели (медленнее, но всегда пробует лучшую).
MODEL_COOLDOWN_SECONDS = int(os.getenv("GEMINI_MODEL_COOLDOWN", "300"))

# Глубина рассуждений: LOW / MEDIUM / HIGH. На free tier это бесплатно —
# рассуждения расходуют токены в минуту (250K, в переписке недостижимо),
# а не суточные запросы (их всего 20). Слабым моделям особенно помогает.
THINKING_LEVEL = os.getenv("THINKING_LEVEL", "HIGH").upper()


# Пауза для модели, исчерпавшей СУТОЧНУЮ квоту. Google в таком случае всё
# равно присылает retryDelay в 1-2 секунды (он про минутный лимит), и без
# этой отдельной паузы бот каждую секунду заново перебирает мёртвые модели.
# Полчаса — компромисс: не долбим впустую, но и не ждём до полуночи, если
# квота освободится раньше.
DAILY_COOLDOWN_SECONDS = int(os.getenv("DAILY_COOLDOWN", "1800"))

# Отдельные (дешёвые) модели для шагов с инструментами. По умолчанию выключено:
# всё — и вызовы инструментов, и финальный ответ — делает лучшая доступная
# модель из MODELS. Чтобы экономить её суточный лимит, можно перенести
# tool-вызовы на lite: TOOL_MODELS=gemini-3.1-flash-lite,gemini-3.5-flash-lite
TOOL_MODELS = [m.strip() for m in os.getenv("TOOL_MODELS", "").split(",") if m.strip()]

# --- Резервные провайдеры (OpenAI-совместимые) ---
# Включаются, только когда весь каскад Gemini лёг: и модели, и ключи.
# Порядок моделей — по замеренной скорости ответа с tool calling.
# GLM-5.2 намеренно не включён: уходит в таймаут (reasoning-модель).


FALLBACK_PROVIDERS = [
    {
        "name": "sambanova",
        "base_url": "https://api.sambanova.ai/v1",
        "keys": collect_keys("SAMBANOVA_API_KEY"),
        # Замер (ответ / вызов инструмента): V3.2 — 2.2/1.2 c, V3.1 — 1.5/0.6 c,
        # Llama-3.3 — 0.9/1.6 c. gpt-oss-120b убран: быстро отвечает текстом,
        # но уходит в таймаут на инструментах, а они нужны почти всегда.
        # 03.12.2026: DeepSeek-V3.2/V3.1 и Llama-3.3 с витрины SambaNova сняты; сейчас там GLM-5.3,
        # MiniMax-M3.1-Flash, gemma-4-31B-it, gpt-oss-120b. Список ниже — по витрине, БЕЗ замера: ключ
        # в .env недействителен (401 на любой запрос), проверить нечем. MiniMax первым: на витрине NVIDIA
        # он прошёл оба теста (русский текст и два инструмента сразу).
        "models": ["MiniMax-M3.1-Flash", "GLM-5.3", "gemma-4-31B-it"],
    },
    {
        "name": "nvidia",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "keys": collect_keys("NVIDIA_API_KEY"),
        # Отобраны прогоном всех 99 моделей витрины: 18 держат tool calling,
        # но на составном запросе (два инструмента сразу) справились немногие.
        # Замер (время / вызовов из двух нужных):
        #   inkling 1.4 c / 2 | step-3.7-flash 1.6 c / 2 | deepseek-v4 2.2 c / 2
        #   nemotron-3-super-120b 2.1 c / 1 — теряет часть задачи, потому ниже
        # Исключены: llama-3.3-nemotron-super-49b-v1.5 (18 c!), gpt-oss-20b
        # (не вызывает инструменты), llama-3.1-70b (таймаут).
        # Порядок по качеству русского, а не только по скорости: на русском
        # step-3.7-flash возвращает пустой ответ, а nemotron подмешивает
        # латиницу в текст (отсюда мусорные слова вроде «Мужиках»).
        # Проверено генерацией: у первых двух примеси латиницы 0%.
        # deepseek-v4 стоит последним намеренно: замер на безобидных задачах
        # (учебник с сайта вуза, документация Python, Чехов) дал 4 отказа
        # из 4 — «не могу присылать файлы», хотя инструменты для этого у него
        # есть. У inkling и nemotron на тех же задачах отказов ноль.
        # 03.12.2026: прежние три модели (inkling, nemotron-3-super-120b, deepseek-v4-flash-0731) сняты
        # NVIDIA с витрины — на любой запрос 410 Gone. Замена отобрана тем же замером на живой витрине
        # (ответ по-русски / два инструмента сразу): nemotron-3.5-super-vl 4.8 c / 1.5 c, оба вызова;
        # inkling-2-small 5.2 / 3.1, оба; minimax-m3.1-flash 6.9 / 4.4, оба; nemotron-3.5-bolt 0.9 / 0.6,
        # оба, но модель маленькая (4B) — последней. Не взяты: glm-5.3-flash (таймаут), kimi-k3.1-pro (503),
        # nemotron-3-ultra и laguna (один вызов из двух), nemotron-3.5-lightning (пустой текст).
        "models": [
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "thinkingmachines/inkling-2-small",
            "minimaxai/minimax-m3.1-flash",
            "nvidia/nemotron-3.5-bolt-e4b",
        ],
    },
]
# DeepSeek напрямую (платно, без суточных квот): OpenAI-совместимый, инструменты умеет. Появляется в
# очереди, только если в .env есть DEEPSEEK_API_KEY; место в очереди и вкл/выкл — в админке LONA.
FALLBACK_PROVIDERS.append({
    "name": "deepseek",
    "base_url": "https://api.deepseek.com",
    "keys": collect_keys("DEEPSEEK_API_KEY"),
    "models": [os.getenv("DEEPSEEK_MODEL", "deepseek-flash")],
})
FALLBACK_PROVIDERS = [p for p in FALLBACK_PROVIDERS if p["keys"]]
FALLBACK_TIMEOUT_SECONDS = int(os.getenv("FALLBACK_TIMEOUT", "45"))
# Сколько контекста давать резервным моделям. Они разбирают длинную историю
# заметно медленнее Gemini: без этого предела nemotron тратил по 48 секунд
# на один вызов инструмента.
FALLBACK_CONTEXT_TOKENS = int(os.getenv("FALLBACK_CONTEXT", "8000"))
# Резерв отвечает по 5-7 секунд на шаг, поэтому длинные цепочки инструментов
# у него дороже, чем у Gemini: шесть шагов — это уже около минуты ожидания.
FALLBACK_MAX_TOOL_CALLS = int(os.getenv("FALLBACK_MAX_TOOL_CALLS", "6"))

# --- Файлы, которые бот отправляет в чат ---
FILES_DIR = Path(__file__).parent / "generated"

# Файловые инструменты (read_file, grep_file, write_file, edit_file) работают
# только внутри FILES_DIR. Исключение одно: владелец в личке (чат из OWNER_IDS)
# может ЧИТАТЬ исходники и логи бота в пределах FILE_ROOT — кроме того, что
# перечислено ниже. Писать и править файлы вне FILES_DIR нельзя никому:
# после отправки файл удаляется, и так однажды можно было стереть bot.py.
FILE_ROOT = Path(os.getenv("FILE_ROOT", str(Path(__file__).parent))).resolve()
# Что не отдавать никогда, даже владельцу: ключи (.env и его копии), сессии
# Telegram, базы с перепиской всех чатов, ключи SSH.
PROTECTED_FILES = {"bot.pid", "code_hash", "qr_status", ".netrc"}
# Шаблоны широкие — со звёздочкой и в конце: бэкапы здесь называют
# «history.db.bak-тег», «account.session.bak», и их нужно закрыть тоже.
PROTECTED_PATTERNS = (".env*", "*.env*", "*.session*", "*.db*", "*.sqlite*", "*.pem*", "*.key*",
                      "id_rsa*", "id_ed25519*", "*secret*", "*token*", "*credential*", "*.out")
# instances/ и userbot_data/ — ключи и данные других экземпляров (instances/<имя>/env под шаблоны .env* не попадал).
PROTECTED_DIRS = {".venv", ".git", ".ssh", "__pycache__", "instances", "userbot_data"}

# База с историей диалогов: контекст переживает перезапуск бота.
DB_PATH = str(Path(__file__).parent / os.getenv("DB_FILE", "history.db"))
# Архив переписки: отдельный файл, который не обрезается по HISTORY_DB_LIMIT.
# /clear стирает из него переписку чата — иначе «История очищена» была бы неправдой.
ARCHIVE_DB_PATH = str(Path(__file__).parent / os.getenv("ARCHIVE_DB_FILE", "archive.db"))

# Владельцы: без лимитов антиспама, им же служебные команды (/model, /reload, общая /stats).
# Зашитого по умолчанию id больше нет: экземпляр с чужим .env без OWNER_IDS считал бы
# владельцем чужой аккаунт и слал бы ему служебное (например, QR входа). Пусто — значит
# владельческие функции выключены, о чём громко пишем в журнал.
OWNER_IDS = {
    int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x
}
if not OWNER_IDS:
    import sys
    print("ВНИМАНИЕ: OWNER_IDS не задан в .env — владельческие функции (служебные команды, "
          "QR входа, помощник владельца) выключены. Добавьте OWNER_IDS=<ваш id> в .env.",
          file=sys.stderr)
# Не больше ANTISPAM_BURST сообщений за ANTISPAM_BURST_WINDOW секунд, иначе бан.
ANTISPAM_BURST = int(os.getenv("ANTISPAM_BURST", "5"))
ANTISPAM_BURST_WINDOW = int(os.getenv("ANTISPAM_BURST_WINDOW", "30"))
# Не больше стольких сообщений в час (без бана — просто ждать).
ANTISPAM_HOURLY = int(os.getenv("ANTISPAM_HOURLY", "40"))
# Длительность банов по нарастающей: 5 мин, 1 ч, 24 ч.
ANTISPAM_BAN_STEPS = [
    int(x) for x in os.getenv("ANTISPAM_BAN_STEPS", "300,3600,86400").split(",")
]
# Режим секретаря (Telegram Business, secretary.py).
# Сколько секунд ждать ответа владельца, прежде чем ответит бот (0 — сразу).
SECRETARY_DELAY = int(os.getenv("SECRETARY_DELAY", "120"))
SECRETARY_PROMPT_FILE = Path(__file__).parent / os.getenv(
    "SECRETARY_PROMPT_FILE", "secretary_prompt.md"
)


def load_secretary_prompt() -> str:
    """Читается на каждый ответ — правки файла действуют без перезапуска.
    Правка из админки лежит в state/ и важнее умолчания из git (см. overrides.py)."""
    return overrides.path(SECRETARY_PROMPT_FILE).read_text(encoding="utf-8")


# Через сколько секунд без нарушений счётчик банов обнуляется (сутки).
ANTISPAM_STRIKE_RESET = int(os.getenv("ANTISPAM_STRIKE_RESET", "86400"))

# Сюда бот пишет свой PID — чтобы останавливать именно его, а не все
# python-процессы в системе.
PID_FILE = Path(__file__).parent / "bot.pid"

# --- Вложения от пользователя ---
# Telegram отдаёт ботам файлы не больше 20 МБ (getFile), выше не поднять.
INCOMING_MAX_BYTES = int(os.getenv("INCOMING_MAX_BYTES", str(19 * 1024 * 1024)))
# Сколько текста из документа сразу класть в контекст. Остальное модель
# дочитает через read_file — незачем забивать окно целой книгой.
INCOMING_PREVIEW_CHARS = int(os.getenv("INCOMING_PREVIEW_CHARS", "6000"))
# Голосовые: расшифровываем через Gemini, отдельный сервис не нужен.
VOICE_MODEL = os.getenv("VOICE_MODEL", "gemini-3.1-flash-lite")

# --- Напоминания ---
DEFAULT_TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")
MAX_REMINDER_DAYS = int(os.getenv("MAX_REMINDER_DAYS", "365"))
# Как часто проверяем, не пора ли напомнить. 20 секунд — точность в пределах
# полуминуты при копеечной нагрузке на базу.
REMINDER_TICK_SECONDS = int(os.getenv("REMINDER_TICK", "20"))
# Telegram гасит статус «печатает» через 5 секунд — обновляем чуть чаще,
# чтобы индикатор не мигал между обновлениями.
TYPING_REFRESH_SECONDS = int(os.getenv("TYPING_REFRESH", "4"))

# --- Подагенты ---
# Сколько подзадач можно запустить разом. Каждая тратит запросы из квоты,
# поэтому предел небольшой.
AGENT_MAX_COUNT = int(os.getenv("AGENT_MAX_COUNT", "5"))
# Шагов с инструментами на одного агента.
AGENT_MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "8"))
# Общий таймаут агента: зависший не должен держать весь ответ.
AGENT_TIMEOUT_SECONDS = int(os.getenv("AGENT_TIMEOUT", "180"))
FILE_MAX_CHARS = int(os.getenv("FILE_MAX_CHARS", "200000"))

# --- Выполнение Python-кода ---
# Позволяет модели порождать данные программой, а не печатать их токенами:
# файл с миллионом чисел — это 3 строки кода вместо миллионов токенов.
# ВНИМАНИЕ: код выполняется на этой машине. Отключить: RUN_PYTHON=0
RUN_PYTHON_ENABLED = os.getenv("RUN_PYTHON", "1") not in ("0", "false", "no")

# --- Песочница для кода модели ---
# С Docker код изолирован по-настоящему: своя файловая система, без сети,
# с пределами по памяти и процессору. Без Docker код по умолчанию НЕ
# выполняется: обычный процесс бота (на сервере — root) видит все файлы
# машины, включая .env и базы с перепиской. Разрешить такой откат можно
# только явно (например, для разработки на своём компьютере):
# RUN_PYTHON_UNSANDBOXED=1.
SANDBOX_ENABLED = os.getenv("SANDBOX", "1") not in ("0", "false", "no")
RUN_PYTHON_UNSANDBOXED = os.getenv("RUN_PYTHON_UNSANDBOXED", "0") in ("1", "true", "yes")
# Свой образ: внутри контейнера сети нет, поэтому библиотеки нужны заранее.
# Собирается один раз командой из sandbox.Dockerfile.
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "telegram-bot-sandbox")
SANDBOX_MEMORY = os.getenv("SANDBOX_MEMORY", "512m")
SANDBOX_CPUS = os.getenv("SANDBOX_CPUS", "1")
# Сеть по умолчанию отключена: код не должен ни утаскивать данные наружу,
# ни тянуть посторонние пакеты. Для скачивания есть download_file.
SANDBOX_NETWORK = os.getenv("SANDBOX_NETWORK", "none")
RUN_PYTHON_TIMEOUT = int(os.getenv("RUN_PYTHON_TIMEOUT", "30"))
# Жёсткий лимит Telegram Bot API на sendDocument — 50 МБ, поднять его нельзя
# (обходится только своим Bot API сервером, там потолок 2 ГБ).
# 49 МБ — граница минус запас на служебные данные multipart-запроса.
UPLOAD_MAX_BYTES = int(os.getenv("UPLOAD_MAX_BYTES", str(49 * 1024 * 1024)))
# У фото лимит строже, чем у документов: sendPhoto принимает только 10 МБ,
# всё что тяжелее — уходит документом (качество при этом не теряется).
PHOTO_MAX_BYTES = int(os.getenv("PHOTO_MAX_BYTES", str(9 * 1024 * 1024)))
# Сколько всего байт файлов одного запуска run_python уходит в чат (по умолчанию 4 тома по 49 МБ).
# Остальное удаляется: иначе разреженный файл на терабайт превращался в десятки томов в чате.
RESULT_MAX_BYTES = int(os.getenv("RESULT_MAX_BYTES", str(4 * UPLOAD_MAX_BYTES)))
# Предел размера одного файла внутри контейнера (ulimit fsize, байты). Запись сверх него падает
# с ошибкой у самого кода, а не заполняет диск сервера.
SANDBOX_FILE_MAX = int(os.getenv("SANDBOX_FILE_MAX", str(1024 * 1024 * 1024)))
# Сколько контейнеров песочницы работают одновременно; остальные ждут очереди.
SANDBOX_MAX_CONTAINERS = max(1, int(os.getenv("SANDBOX_MAX_CONTAINERS", "4")))
# Сколько ждём загрузку файла из интернета.
DOWNLOAD_TIMEOUT_SECONDS = int(os.getenv("DOWNLOAD_TIMEOUT", "120"))

# Системный промпт живёт в prompt.md — правится без залезания в код.
# Путь от файла, а не от cwd: бот должен находить промпт при запуске из любой папки.
# PROMPT_FILE — умолчание из git; правка из админки лежит в state/ и действует вместо него.
PROMPT_FILE = Path(__file__).parent / os.getenv("PROMPT_FILE", "prompt.md")


def prompt_path() -> Path:
    """Файл промпта, который действует сейчас: state/prompt.md, если его правили в админке, иначе prompt.md."""
    return overrides.path(PROMPT_FILE)


def load_prompt() -> str:
    """Читает промпт с диска. Вызывается при старте и по команде /reload."""
    f = prompt_path()
    if not f.exists():
        raise RuntimeError(f"Нет файла с системным промптом: {f}")
    text = f.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError(f"Файл промпта пуст: {f}")
    return text


SYSTEM_PROMPT = load_prompt()

# Контекст ограничиваем по объёму, а не по числу сообщений: одна длинная
# простыня может весить больше двадцати коротких реплик.
HISTORY_MAX_TOKENS = int(os.getenv("HISTORY_MAX_TOKENS", "50000"))

# Оценка токенов по тексту — без сетевых вызовов count_tokens, иначе каждое
# сообщение тратило бы лишний запрос из минутной квоты.
# Замеры на реальном токенизаторе Gemini (символов на токен) сильно разошлись:
#   английский 5.6 | русский 4.3 | смешанный 3.0 | код 2.3
# Одна константа тут врёт в обе стороны, поэтому считаем раздельно: буквы,
# цифры и пробелы укладываются в токены плотно, а пунктуация и переносы
# строк (их много в коде) стоят примерно по полтора токена каждый.
CHARS_PER_TOKEN = float(os.getenv("CHARS_PER_TOKEN", "4.6"))
TOKENS_PER_SYMBOL = float(os.getenv("TOKENS_PER_SYMBOL", "1.4"))


def estimate_tokens(text: str) -> int:
    """Оценка размера текста в токенах без обращения к API.

    Буквы, цифры и пробелы токенизируются плотно (несколько символов на токен),
    а пунктуация и переносы строк — почти по токену на символ. Разделение
    даёт ошибку в пределах ~10% и на обычном тексте, и на коде.
    """
    words = sum(1 for ch in text if ch.isalnum() or ch == " ")
    symbols = len(text) - words
    return int(words / CHARS_PER_TOKEN + symbols * TOKENS_PER_SYMBOL) + 1


# Сколько контекста давать конкретной модели. Ключ — подстрока в имени.
# Слабые модели тонут в длинной истории: путаются в том, что уже сделали,
# и начинают выдумывать вместо того, чтобы следовать инструментам.
# Порядок важен: ищем первое совпадение, поэтому "lite" стоит раньше "flash".
MODEL_CONTEXT_LIMITS = [
    ("lite", int(os.getenv("CTX_LITE", "10000"))),
    ("flash", int(os.getenv("CTX_FLASH", "30000"))),
    ("pro", int(os.getenv("CTX_PRO", "50000"))),
]


def context_limit(model: str) -> int:
    """Предел контекста для модели в токенах."""
    name = (model or "").lower()
    for marker, limit in MODEL_CONTEXT_LIMITS:
        if marker in name:
            return limit
    return HISTORY_MAX_TOKENS

# Сколько сообщений на чат поднимать из базы при старте — верхняя граница,
# из которой потом отбирается контекст по токенам.
HISTORY_DB_LIMIT = int(os.getenv("HISTORY_DB_LIMIT", "10000"))

# --- Поиск в интернете (DuckDuckGo) ---
SEARCH_MAX_RESULTS = int(os.getenv("SEARCH_MAX_RESULTS", "10"))
# Сколько формулировок (языков) искать за один вызов. Идут параллельно,
# поэтому по времени почти бесплатно, но каждая — отдельная вкладка браузера.
SEARCH_MAX_VARIANTS = int(os.getenv("SEARCH_MAX_VARIANTS", "4"))

# Поисковые API — надёжнее парсинга выдачи браузером: не падают с
# ERR_CONNECTION_REFUSED и не отдают пустую страницу. Задан ключ — работает
# API, нет — браузер. Проверяются в порядке ниже.
#
# Brave: 2000 запросов в месяц бесплатно, свой индекс всего веба.
#   https://api-dashboard.search.brave.com → Subscriptions → Free
BRAVE_SEARCH_KEY = os.getenv("BRAVE_SEARCH_KEY", "")
#
# Serper: 2500 запросов разово, отдаёт выдачу Google.
#   https://serper.dev
SERPER_KEY = os.getenv("SERPER_KEY", "")
#
# Google Custom Search: 100 запросов в сутки, НО с 2026 года новые движки
# не умеют искать по всему вебу — только по списку заданных сайтов.
# Для открытого поиска бесполезен, оставлен на случай старого движка.
GOOGLE_SEARCH_KEY = os.getenv("GOOGLE_SEARCH_KEY", "")
GOOGLE_SEARCH_CX = os.getenv("GOOGLE_SEARCH_CX", "")
# Движки ddgs по одному нестабильны: сегодня brave отдаёт результаты, завтра
# "No results found" из-за лимитов; bing вообще убран из ddgs, yandex уходит
# в таймаут. Поэтому перечисляем несколько — библиотека переберёт их сама.
SEARCH_BACKEND = os.getenv("SEARCH_BACKEND", "startpage, yahoo, brave, google, duckduckgo")
SEARCH_TIMEOUT_SECONDS = int(os.getenv("SEARCH_TIMEOUT", "15"))
# Сколько шагов с инструментами модель может сделать в рамках одного ответа.
# Каждый шаг — отдельный запрос к Gemini, так что это ещё и расход RPM.
MAX_TOOL_CALLS = int(os.getenv("MAX_TOOL_CALLS", "12"))

# --- Остальные инструменты (погода, курсы, страницы, Википедия) ---
HTTP_TIMEOUT_SECONDS = int(os.getenv("HTTP_TIMEOUT", "20"))
# --- Рендеринг страниц в браузере (для сайтов на JavaScript) ---
BROWSER_ENABLED = os.getenv("BROWSER", "1") not in ("0", "false", "no")
# Движок Playwright: webkit, chromium или firefox. У разных движков разные
# отпечатки, и часть сайтов реагирует на них по-разному. Каждый ставится
# отдельно: python -m playwright install webkit
# Firefox на этой машине не запускается — его сборка требует Visual C++
# Redistributable ("параллельная конфигурация неправильна"), его нет в системе.
# Замер на месте: webkit и chromium ведут себя одинаково (Cloudflare блокирует
# оба), но chromium стабильно быстрее — он и остаётся по умолчанию.
BROWSER_ENGINE = os.getenv("BROWSER_ENGINE", "chromium")

# DNS с фильтрацией рекламы и трекеров — только для браузера бота.
# Системный резолвер сервера не трогаем: на нём висят другие сервисы.
# Побочная польза: страницы грузятся быстрее, потому что реклама и счётчики
# не резолвятся вовсе, а в текст страницы не попадает рекламный мусор.
# Пусто (DNS_OVER_HTTPS=) — обычный системный DNS.
DNS_OVER_HTTPS = os.getenv(
    "DNS_OVER_HTTPS", "https://dns.adguard-dns.com/dns-query"
)
BROWSER_TIMEOUT_SECONDS = int(os.getenv("BROWSER_TIMEOUT", "30"))
# Сколько вкладок браузера открыто одновременно: каждая — сотни мегабайт памяти, и пачка
# запросов со ссылками могла уронить сервер. Лишние запросы ждут очереди.
BROWSER_MAX_TABS = max(1, int(os.getenv("BROWSER_MAX_TABS", "3")))
# Браузер открывает чужие ссылки, поэтому на сервере он живёт отдельной временной службой от пользователя
# SANDBOX_USER (без доступа к файлам ботов, с потолком памяти), а бот подключается к нему (см. browser.py).
# 0 — запускать как раньше, прямо из процесса бота.
BROWSER_ISOLATED = os.getenv("BROWSER_ISOLATED", "1") not in ("0", "false", "no")
BROWSER_MEMORY_MAX = os.getenv("BROWSER_MEMORY_MAX", "1536M")
# Сколько ждём дорисовки контента после загрузки документа.
BROWSER_WAIT_MS = int(os.getenv("BROWSER_WAIT_MS", "3000"))
# Сколько ждём прохождения проверки браузера (Cloudflare и подобные).
CHALLENGE_WAIT_MS = int(os.getenv("CHALLENGE_WAIT_MS", "15000"))
# Если обычный HTTP-запрос вернул меньше этого объёма текста, считаем страницу
# пустой болванкой SPA и повторяем через браузер.
BROWSER_FALLBACK_CHARS = int(os.getenv("BROWSER_FALLBACK_CHARS", "600"))
# Ниже этого объёма страница считается пустой болванкой, а не содержимым.
# У RanobeLib меню с подвалом дают ~490 символов — порог должен быть выше.
MIN_PAGE_CHARS = int(os.getenv("MIN_PAGE_CHARS", "900"))
# Сколько номеров тома перебрать, если ссылка на главу дала пустую страницу.
# Каждая проверка — рендер в браузере (~2-3 с), поэтому предел небольшой.
VOLUME_PROBE_LIMIT = int(os.getenv("VOLUME_PROBE_LIMIT", "10"))

# Сколько текста со страницы отдаём модели. У Gemini окно огромное,
# упереться можно скорее в 250K токенов в минуту, чем в размер контекста.
PAGE_MAX_CHARS = int(os.getenv("PAGE_MAX_CHARS", "40000"))

# Telegram режет сообщения длиннее 4096 символов.
TG_MESSAGE_LIMIT = 4000
