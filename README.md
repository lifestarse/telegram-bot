# Telegram-бот на Gemini и юзербот

Приватный проект. Работает на сервере `ecoflow` в папке `/opt/telegram-bot`.

## Что внутри

| Сервис | Запуск | Что делает |
|---|---|---|
| `telegram-bot` | `bot.py` | бот @gemenidickbot: ответы Gemini, инструменты, файлы |
| `userbot` | `userbot.py run` | второй аккаунт Telegram общается в группах, выполняет задачи хозяина |
| `userbot-bezz` | `userbot.py run` с `BOT_ENV_FILE=instances/bezz/env` | отдельный экземпляр юзербота со своим аккаунтом |
| Docker-образ `telegram-bot-sandbox` | запускается на каждый `run_python` | песочница для кода модели: без сети, с лимитом памяти и времени |

Основные файлы:

| Файл | За что отвечает |
|---|---|
| `config.py` | все настройки из `.env` |
| `gemini_client.py`, `fallback.py` | запросы к моделям, ротация ключей, резервные провайдеры |
| `tools.py` | инструменты модели: поиск, файлы, `run_python` и другие |
| `sandbox.py`, `sandbox.Dockerfile` | запуск кода в контейнере и его библиотеки |
| `longtext.py` | большие тексты по частям (только для владельца) |
| `userbot.py`, `ub*.py` | юзербот, его база, поиск и справочники |
| `prompt.md`, `group_prompt.md`, `secretary_prompt.md` | системные промпты |
| `deploy/` | выкатка, systemd-юниты, снимок настроек чатов |

## Что не хранится в Git

Эти файлы живут только на сервере. **Никогда не добавляй их в репозиторий.**

| Что | Где | Почему |
|---|---|---|
| Ключи и токены | `.env`, `instances/*/env` | доступ к ботам и API |
| Сессии Telegram | `*.session` | дают полный вход в аккаунт без пароля |
| Базы и логи | `*.db`, `*.log` | личные переписки |
| Данные юзербота | `userbot_data/`, `instances/` | роли, правила, память о людях, книги |
| Временные файлы | `generated/` | результаты инструментов |
| Правки из админки LONA | `state/` | промпты, очередь моделей и `tool_docs`, изменённые в админке, и вкл/выкл MCP-серверов (`mcp_servers_on.json`); файлы в git — умолчания, «Вернуть как в git» в админке убирает правку |

При переезде на новый сервер их нужно перенести отдельно и защищённым способом, например через `scp`.

## Установка с нуля (Ubuntu 24.04)

> **Не запускай копию параллельно с рабочим сервером.** Один токен бота не может работать в двух местах, а одна сессия Telegram с двух IP может привести к потере входа в аккаунт.

1. Поставь системные пакеты:

   ```bash
   apt update
   apt install -y git python3-venv docker.io ffmpeg tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng
   ```

2. Склонируй репозиторий. На сервере используй отдельный deploy-ключ только для чтения:

   ```bash
   git clone git@github.com:lifestarse/telegram-bot.git /opt/telegram-bot
   cd /opt/telegram-bot
   ```

3. Установи Python-зависимости и браузер:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements-lock.txt
   .venv/bin/playwright install --with-deps chromium
   ```

4. Создай настройки и заполни ключи:

   ```bash
   cp .env.example .env
   chmod 600 .env
   nano .env
   ```

   Без `TELEGRAM` и хотя бы одного `GEMINI_API_KEY` бот не стартует. Для юзербота нужны `TG_API_ID`, `TG_API_HASH`, `USERBOT_PHONE`, `USERBOT_GROUP`. Если владелец другой, добавь `OWNER_IDS=<id в Telegram>`.

5. Собери песочницу:

   ```bash
   docker build -t telegram-bot-sandbox - < sandbox.Dockerfile
   ```

6. Разложи настройки чатов:

   ```bash
   mkdir -p userbot_data
   cp deploy/chat-settings/style_*.json userbot_data/
   ```

7. Войди в аккаунт юзербота:

   ```bash
   .venv/bin/python userbot.py send-code
   .venv/bin/python userbot.py sign-in КОД
   ```

   Если включена двухфакторная защита, добавь пароль после кода.

8. Включи сервисы:

   ```bash
   cp deploy/systemd/*.service /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now telegram-bot userbot
   ```

   `userbot-bezz` стартует, только если настроена папка `instances/bezz` и в ней есть файл `ready`.

Логи: `journalctl -u telegram-bot -f`, то же для `userbot` и `userbot-bezz`.

## Как вносить правки

1. Сделай ветку, а если у тебя нет права записи, то форк.
2. Внеси правки и запушь их.
3. Открой pull request в `main`.
4. После слияния выкати на сервер.

**Прямо на сервере код не правим.** Иначе он разойдётся с GitHub, и выкатка откажется работать.

## Тесты

Тесты лежат в `tests/` и написаны на стандартном `unittest`: ставить ничего не нужно. Запуск из корня репозитория:

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

Сейчас они покрывают модерацию юзербота (проверку роликов, команды модератора) и подрезку контекста для Gemma. Обычные тесты не ходят в сеть и не трогают рабочие данные: папку юзербота и учёт квот они уводят во временную папку. Тестам роликов нужен `ffmpeg`, без него они пропускаются.

Тесты на настоящей модели решений запускаются только с `RUN_LIVE_TESTS=1`. Они тратят около 10 её запросов и берут ключи из `.env`. Если тесты запущены не из рабочей папки, путь к нему задаёт `BOT_ENV_FILE`.

## Выкатка

На сервере:

```bash
cd /opt/telegram-bot
bash deploy/deploy.sh --check   # показать, что приедет
bash deploy/deploy.sh           # выкатить
```

Скрипт:

1. Откажется работать, если на сервере есть правки в отслеживаемых файлах.
2. Проверит синтаксис новой версии во временной папке.
3. Подождёт, если в песочнице выполняется код (`--force` отключает ожидание).
4. Обновит код, перезапустит запущенные сервисы и проверит, что они работают 45 секунд.
5. При сбое **сам вернёт прошлую версию** и перезапустит сервисы.

`.env`, сессии, базы и `userbot_data` он не трогает. Перезапуск обрывает задачи, которые боты выполняют в этот момент.

### Если изменилось окружение

Когда меняются зависимости, образ или юниты, скрипт остановится. Выполни нужное и запусти его с `--deps-done`:

```bash
git fetch origin
git show origin/main:requirements-lock.txt > /tmp/requirements-lock.txt
.venv/bin/pip install -r /tmp/requirements-lock.txt      # зависимости
git show origin/main:sandbox.Dockerfile | docker build -t telegram-bot-sandbox -    # песочница
bash deploy/deploy.sh --deps-done
```

Если изменились юниты, после выкатки скопируй их в `/etc/systemd/system/`, выполни `systemctl daemon-reload` и перезапусти сервисы.

### Откат вручную

Сделай revert нужного коммита через pull request, слей его и снова запусти выкатку. Так история на сервере и в GitHub останется одинаковой.

## Настройки чатов

`deploy/chat-settings/` — **снимок** файлов `userbot_data/style_<чат>.json` на 22.11.2026. Он нужен для установки на новый сервер. Рабочие настройки лежат в `userbot_data/`, выкатка их не меняет, а правки на сервере в снимок сами не попадают.

Основные поля: `obey` (id хозяев чата), `lore` (справочник по книге), `loose` (без ограничений тона), `tools_auto`, `draw`, `voice_per_hour`.

> `userbot_data/measure_typos.py` перезаписывает style-файл целиком и стирает эти поля. Без доработки не запускай.
