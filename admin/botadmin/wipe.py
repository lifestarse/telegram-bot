"""Очистка аккаунта: выбор пунктов, проверка @ника и ход работы. Саму очистку делает бот (wipe.py в корне),
а начинается она только после ответа владельца аккаунта в его «Избранном»."""
from flask import jsonify
from flask import request
import json
import time
from .core import MAIN, _data, _dir, _err, _instance, _json_file, bp
from .core import _running
from .runtime import _ask_bot, _bot_listens


# Те же ключи, что в wipe.py бота (их совпадение проверяет tests/test_wipe.py). Порядок — как на странице.
# (ключ, группа, название, подсказка)
WIPE_OPTIONS = [
    ("out_private", "Личные сообщения", "Мои сообщения в личках", "Удаляются у обоих собеседников."),
    ("in_private", "Личные сообщения", "Сообщения собеседников в личках",
     "Тоже у обоих. Вместе с предыдущим пунктом личные чаты исчезают целиком."),
    ("bots", "Личные сообщения", "Переписки с ботами", "Чаты с ботами удаляются целиком."),
    ("out_groups", "Группы", "Мои сообщения в группах", "У всех участников, за всё время."),
    ("in_groups_self", "Группы", "Чужие сообщения в группах — только у меня",
     "Без прав админа Telegram не даёт удалить чужое у всех, поэтому история просто скрывается у вас."),
    ("in_groups_all", "Группы", "Вся переписка групп, где я админ, — у всех",
     "⚠ Стирает сообщения всех участников в группах, где у вас есть право удалять. Группы при этом остаются."),
    ("leave_groups", "Группы", "Выйти из групп", "Сначала удаляется отмеченное выше, потом выход."),
    ("out_channels", "Каналы", "Мои посты в каналах, где я админ", ""),
    ("leave_channels", "Каналы", "Отписаться от каналов", ""),
    ("leave_owned", "Каналы", "Выходить и из своих групп и каналов",
     "Без этой галочки группы и каналы, которые вы создали, остаются. Выход из своей группы не удаляет её."),
    ("saved", "Остальное", "«Избранное»", "Очищается последним."),
    ("contacts", "Остальное", "Контакты", ""),
    ("photos", "Остальное", "Фото профиля", ""),
    ("stories", "Остальное", "Истории", ""),
    ("drafts", "Остальное", "Черновики", ""),
    ("stop_after", "Остальное", "После очистки выключить бота",
     "Иначе бот продолжит писать в своих рабочих чатах."),
]
_KEYS = {k for k, *_ in WIPE_OPTIONS}
_MODIFIERS = {"leave_owned", "stop_after"}
_last_start: dict[str, float] = {}


def _account(name: str) -> dict:
    """Кто сейчас в аккаунте: бот ведёт me_history.json, у второго экземпляра есть ещё account.json."""
    cur = (_json_file(_data(name) / "me_history.json", {}) or {}).get("current") or {}
    if not cur and name != MAIN:   # бот ещё ни разу не запускался — берём то, что запомнил вход в аккаунт
        cur = _json_file(_dir(name) / "account.json", {})
    # Ник берём только оттуда же, откуда id: у бота в памяти тот же аккаунт, иначе их проверки разойдутся.
    return {"username": str(cur.get("username") or ""), "id": str(cur.get("id") or ""), "name": str(cur.get("name") or "")}


def _state(name: str) -> dict:
    st = _json_file(_data(name) / "wipe.json", {})
    st = {k: v for k, v in st.items() if k not in ("code", "prompt_id")}
    if st.get("status") == "waiting" and time.time() > st.get("expires", 0):
        st["status"] = "expired"
        st.update(st.pop("carry", None) or {})   # бот отметит это сам при следующем сообщении; странице сразу показываем правду
    done = st.pop("done", None) or []
    st.pop("carry", None)
    st["done_n"] = st.get("done_n", len(done))
    return st


@bp.route("/ext/<token>/api/wipe/state")
def wipe_state(token):
    name = _instance(token)
    acc = _account(name)
    return jsonify({"ok": True, "state": _state(name), "listens": _bot_listens(name),
                    "account": acc, "need": ("@" + acc["username"]) if acc["username"] else acc["id"],
                    "options": [{"id": k, "group": g, "title": t, "hint": h} for k, g, t, h in WIPE_OPTIONS]})


@bp.route("/ext/<token>/api/wipe", methods=["POST"])
def wipe_start(token):
    name = _instance(token)
    if not request.is_json:
        return _err("Нужен запрос со страницы админки")
    body = request.get_json(silent=True) or {}
    opts = [k for k, *_ in WIPE_OPTIONS if k in set(body.get("opts") or [])]
    if not [o for o in opts if o not in _MODIFIERS]:
        return _err("Отметьте, что удалить")
    acc = _account(name)
    typed = str(body.get("username", "")).strip().lstrip("@").lower()
    if not (acc["username"] or acc["id"]):
        return _err("Бот ещё не знает свой аккаунт — запустите его и подождите минуту")
    if not typed or typed not in {acc["username"].lower(), acc["id"]}:
        return _err("Введите @ник этого аккаунта: " + (("@" + acc["username"]) if acc["username"] else acc["id"]))
    if _state(name).get("status") == "running":
        return _err("Очистка уже идёт")
    if time.time() - _last_start.get(name, 0) < 20:
        return _err("Запрос только что отправлен — проверьте «Избранное» в Telegram")
    if not _bot_listens(name):
        return _err("Бот не запущен — очистку делает он сам. Запустите его и попробуйте ещё раз")
    _last_start[name] = time.time()
    rc, out = _ask_bot(name, "wipe_start", json.dumps({"opts": opts, "username": typed, "by": "админка"}), timeout=40)
    try:
        res = json.loads(out) if rc == 0 else {"ok": False, "error": out}
    except ValueError:
        res = {"ok": False, "error": "Бот ответил непонятно"}
    if not res.get("ok"):
        _last_start.pop(name, None)
        return _err(res.get("error") or "Не получилось")
    return jsonify({"ok": True, "state": _state(name)})


@bp.route("/ext/<token>/api/wipe/cancel", methods=["POST"])
def wipe_cancel(token):
    name = _instance(token)
    if not _running(name):
        # Бот выключен: файл сейчас никто не пишет — отмечаем остановку сами, и после запуска очистка не продолжится.
        f = _data(name) / "wipe.json"
        st = _json_file(f, {})
        if st.get("status") not in ("running", "waiting"):
            return _err("Очистка не идёт")
        if st.get("status") == "waiting":
            st.update(st.pop("carry", None) or {})   # сделанное раньше остаётся для следующего запуска
        st.update(status="cancelled", current="", finished=int(time.time()))
        st.setdefault("log", []).append([int(time.time()), "остановлено в админке, пока бот был выключен"])
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
        return jsonify({"ok": True, "state": _state(name)})
    if not _bot_listens(name):
        return _err("Бот запускается — подождите полминуты и нажмите ещё раз")
    rc, out = _ask_bot(name, "wipe_cancel", "", timeout=20)
    try:
        res = json.loads(out) if rc == 0 else {"ok": False, "error": out}
    except ValueError:
        res = {"ok": False, "error": "Бот ответил непонятно"}
    if not res.get("ok"):
        return _err(res.get("error") or "Не получилось")
    return jsonify({"ok": True, "state": _state(name)})
