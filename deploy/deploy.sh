#!/usr/bin/env bash
# Выкатка бота на сервер: код из origin/main → тесты → перезапуск → проверка → откат при сбое.
#
#   bash deploy/deploy.sh              выкатить
#   bash deploy/deploy.sh --check      только показать, что приедет, ничего не меняя
#   bash deploy/deploy.sh --deps-done  зависимости или образ песочницы уже обновлены вручную
#   bash deploy/deploy.sh --force      не ждать, пока в песочнице закончится код
#
# Меняет только файлы, которые отслеживает git. .env, сессии, базы и userbot_data
# не трогает: никаких reset --hard и git clean здесь быть не должно.
set -euo pipefail

BOT_DIR="${BOT_DIR:-/opt/telegram-bot}"
PYTHON="${PYTHON:-$BOT_DIR/.venv/bin/python}"
WAIT="${DEPLOY_WAIT:-45}"          # столько сервис должен проработать после старта
SERVICES=(telegram-bot userbot userbot-bezz)
# Админка (botadmin) живёт в процессе сайта ecoflow-web и импортирует admin/ отсюда. Пока её не перезапустить,
# она работает на старом коде: например, пишет правки LONA прямо в файлы из git и снова блокирует выкатку.
ADMIN_SERVICE="${ADMIN_SERVICE:-ecoflow-web}"

CHECK=0
DEPS_DONE=0
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    --deps-done) DEPS_DONE=1 ;;
    --force) FORCE=1 ;;
    *) echo "Неизвестный параметр: $arg" >&2; exit 64 ;;
  esac
done

die() { echo "СТОП: $*" >&2; exit 1; }

cd "$BOT_DIR"
exec 9>"${TMPDIR:-/tmp}/telegram-bot-deploy.lock"
flock -n 9 || die "выкатка уже идёт"

dirty=$(git status --porcelain --untracked-files=no)
if [ -n "$dirty" ]; then
  echo "$dirty" >&2
  # Админка LONA пишет правки в state/, а не в файлы из git. Если здесь всё же правлены промпты,
  # очередь моделей, MCP-серверы или tool_docs (старая админка или руками) — подсказываем, как перенести.
  if grep -qE ' (prompt\.md|secretary_prompt\.md|lona_providers\.json|mcp_servers\.json|tool_docs/)' <<<"$dirty"; then
    echo "Правки промптов и настроек LONA должны лежать в state/ (файлы в git — умолчания). Перенести:" >&2
    echo "  for f in \$(git diff --name-only -- prompt.md secretary_prompt.md lona_providers.json tool_docs); do" >&2
    echo "    mkdir -p \"state/\$(dirname \"\$f\")\" && cp -p \"\$f\" \"state/\$f\" && git checkout -- \"\$f\"; done" >&2
    # mcp_servers.json не копируем целиком: админка хранит только вкл/выкл (state/mcp_servers_on.json),
    # а полная копия заслонила бы новые серверы и адреса из git
    echo "  git diff -- mcp_servers.json; git checkout -- mcp_servers.json   # затем повтори вкл/выкл в админке" >&2
  fi
  die "на сервере есть правки в отслеживаемых файлах. Сначала перенеси их в GitHub."
fi

git fetch -q origin
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
if [ "$OLD" = "$NEW" ]; then
  echo "Нечего выкатывать: сервер уже на $(git rev-parse --short HEAD)."
  exit 0
fi
git merge-base --is-ancestor "$OLD" "$NEW" || die "история сервера и GitHub разошлась, нужен разбор вручную"

echo "Приедет $(git rev-parse --short "$OLD") → $(git rev-parse --short "$NEW"):"
git log --oneline "$OLD..$NEW"
git diff --stat "$OLD" "$NEW" | tail -n 15

needs=$(git diff --name-only "$OLD" "$NEW" -- requirements.txt requirements-lock.txt sandbox.Dockerfile deploy/systemd)
if [ -n "$needs" ] && [ "$DEPS_DONE" -eq 0 ]; then
  echo "Изменились файлы окружения:" >&2
  echo "$needs" >&2
  if [ "$CHECK" -eq 1 ]; then
    echo "Перед выкаткой обнови их вручную (см. README) и запусти с --deps-done."
  else
    die "обнови зависимости, образ или юниты по README и запусти с --deps-done"
  fi
fi

# Новую версию проверяем во временной папке: файлы бота до этого момента не меняются.
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
git archive "$NEW" | tar -x -C "$T"
"$PYTHON" -m compileall -q "$T" >/dev/null || die "в новой версии ошибка синтаксиса, ничего не менял"
echo "Синтаксис новой версии: ок."
# Юнит-тесты новой версии — там же, во временной папке, до любых изменений на сервере.
# Они не ходят в сеть и не трогают рабочие данные (см. tests/__init__.py); живые тесты
# с настоящей моделью здесь не запускаем, даже если RUN_LIVE_TESTS выставлен в окружении.
if ! (cd "$T" && env -u RUN_LIVE_TESTS "$PYTHON" -m unittest discover -s tests -t . >"$T/.tests.log" 2>&1); then
  tail -n 40 "$T/.tests.log" >&2
  die "юнит-тесты новой версии не прошли, ничего не менял"
fi
echo "Тесты новой версии: ок ($(grep -m1 -oE '^Ran [0-9]+ tests?' "$T/.tests.log" || echo 'без счётчика'))."

if [ "$CHECK" -eq 1 ]; then
  echo "Проверка закончена, сервер не менялся."
  exit 0
fi

if [ "$FORCE" -eq 0 ] && command -v docker >/dev/null; then
  busy=$(docker ps --filter name=sbx_ --format '{{.Names}}')
  [ -z "$busy" ] || die "в песочнице сейчас выполняется код. Повтори позже или запусти с --force"
fi

ACTIVE=()
for s in "${SERVICES[@]}"; do
  if systemctl is-active --quiet "$s"; then ACTIVE+=("$s"); fi
done
[ "${#ACTIVE[@]}" -gt 0 ] || die "ни один сервис бота не запущен"

restart_and_check() {
  local s bad=0
  systemctl restart "${ACTIVE[@]}" || bad=1
  declare -A before=()
  for s in "${ACTIVE[@]}"; do
    before[$s]=$(systemctl show "$s" -p NRestarts --value)
  done
  sleep "$WAIT"
  for s in "${ACTIVE[@]}"; do
    local state sub count
    state=$(systemctl show "$s" -p ActiveState --value)
    sub=$(systemctl show "$s" -p SubState --value)
    count=$(systemctl show "$s" -p NRestarts --value)
    if [ "$state" = active ] && [ "$sub" = running ] && [ "$count" = "${before[$s]}" ]; then
      echo "  $s: работает"
    else
      echo "  $s: СБОЙ ($state/$sub, автоперезапусков +$((count - before[$s])))" >&2
      journalctl -u "$s" -n 12 --no-pager -o cat >&2 || true
      bad=1
    fi
  done
  return "$bad"
}

# Перезапуск админки — только если менялась она сама; её падение не повод откатывать бота, но сообщаем громко.
restart_admin() {
  [ -n "$(git diff --name-only "$OLD" "$NEW" -- admin)" ] || return 0
  if ! systemctl is-active --quiet "$ADMIN_SERVICE"; then
    echo "ВНИМАНИЕ: админка ($ADMIN_SERVICE) не запущена — код admin/ изменился, запусти её вручную." >&2
    return 0
  fi
  if systemctl restart "$ADMIN_SERVICE" && sleep 3 && systemctl is-active --quiet "$ADMIN_SERVICE"; then
    echo "  $ADMIN_SERVICE (админка): перезапущена"
  else
    echo "ВНИМАНИЕ: админка ($ADMIN_SERVICE) не поднялась после перезапуска:" >&2
    journalctl -u "$ADMIN_SERVICE" -n 12 --no-pager -o cat >&2 || true
  fi
}

git merge -q --ff-only "$NEW" || die "не удалось обновить код, сервисы не трогал"
echo "Код обновлён, перезапускаю: ${ACTIVE[*]}"
if restart_and_check; then
  restart_admin
  echo "Готово: на сервере $(git rev-parse --short HEAD)."
  exit 0
fi

echo "Новая версия не поднялась, откатываю на $(git rev-parse --short "$OLD")…" >&2
git reset -q --keep "$OLD"
if restart_and_check; then
  restart_admin
  echo "Откат выполнен: сервер снова на $(git rev-parse --short HEAD), сервисы работают." >&2
  exit 1
fi
echo "ВНИМАНИЕ: после отката сервисы тоже не работают, нужен разбор вручную." >&2
exit 2
