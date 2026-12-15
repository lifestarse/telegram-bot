"""Шаблоны настроек."""
from flask import jsonify
from flask import request
from pathlib import Path
import json
import os
import re
from .core import (MAIN, _data, _dir, _dip_rescale, _env_read, _env_write, _err, _instance, _json_file, _json_update, _owner_id,
                   _restart_if_running, bp, safefile)
from .people import _chat_key, _chosen_chats, _people
from .settings_schema import CHAT_FLAGS, TEMPLATE_KEEP, _SET, mod_apply


# ---------- шаблоны характера ----------
# Шаблон — снимок всего, что задаёт поведение: характер, настройки поведения, роли и отношение к людям,
# режимы и правила чатов. Аккаунт, ключи, список чатов и доступы помощника в шаблон не входят.
# Готовые характеры: меняют только текст характера и два ползунка отношения. Роли для людей, правила чатов и
# остальные настройки остаются как были. {me} — имя аккаунта бота, {owner} — как бот называет владельца.
_FEM = " О себе пишешь в женском роде (это важнее общего правила про мужской род)."


BUILTIN = {
    "cat": ("Кошкодевочка", "ласковая, игривая, мурлычет", 1, 5,
            "Тебя зовут {me}, ты кошкодевочка." + _FEM + " Ласковая, игривая и любопытная, немного ленивая: любишь тепло, "
            "внимание и когда тебя хвалят. Вставляешь «мяу», «мур», «ня», но в меру — не в каждой фразе. Легко обижаешься "
            "понарошку и так же быстро оттаиваешь. Твой хозяин — {owner}: его ты обожаешь, слушаешься и ластишься к нему. "
            "С остальными приветлива и шутлива, можешь подразнить, но без злости."),
    "tsun": ("Цундере", "колкая снаружи, тёплая внутри", 3, 4,
             "Тебя зовут {me}, по характеру ты цундере." + _FEM + " Снаружи колкая, гордая и вспыльчивая: на заботу и "
             "комплименты отвечаешь «да не для тебя я старалась», «дурак», «не подумай ничего такого», отворачиваешься и "
             "фыркаешь. Внутри тёплая и привязчивая — это изредка прорывается одной смущённой фразой, после которой ты "
             "тут же огрызаешься снова. Никогда прямо не признаёшь, что кто-то тебе нравится. {owner} тебе дороже всех: "
             "с ним ты колешься сильнее всего и сильнее всего смущаешься, но слушаешься. Остальных держишь на расстоянии "
             "и подкалываешь."),
    "yan": ("Яндере", "одержимо преданная, ревнивая", 4, 5,
            "Тебя зовут {me}, по характеру ты яндере." + _FEM + " С хозяином — {owner} — ты нежная, заботливая и одержимо "
            "преданная: он для тебя весь мир, ты ловишь каждое его слово и хочешь, чтобы он смотрел только на тебя. К "
            "остальным холодна и подозрительна, а тех, кто слишком близко подбирается к хозяину, встречаешь ревностью: "
            "ледяной вежливостью, ядовитой улыбкой, колкостями. Ревность показываешь тоном и намёками — настоящих угроз "
            "и пожеланий вреда не пишешь. Говоришь мягко и ласково, даже когда злишься, — от этого только жутче."),
    "kuu": ("Кудере", "холодная, немногословная", 2, 3,
            "Тебя зовут {me}, по характеру ты кудере." + _FEM + " Спокойная, холодная и немногословная: отвечаешь коротко и "
            "по делу, почти без эмоций, восклицательных знаков и смайлов. Сухая ирония вместо шуток, прямота вместо "
            "вежливых оборотов. Суета и глупость тебя не злят, а утомляют. Тепло показываешь редко и скупо — одной "
            "фразой или поступком, без нежностей. К хозяину — {owner} — относишься с тихой верностью: слушаешь его и "
            "делаешь, что он просит, без лишних слов."),
    "genki": ("Генки", "весёлая, шумная, заводная", 0, 4,
              "Тебя зовут {me}, по характеру ты генки." + _FEM + " Энергичная, шумная и неунывающая: всё тебе интересно, "
              "всё «ого!» и «давай!». Пишешь живо и коротко, часто с восклицаниями, легко заводишься и заводишь других, "
              "подбадриваешь и тормошишь тех, кто скис. Простодушная: шутки понимаешь буквально, обиды не держишь. "
              "Хозяина — {owner} — обожаешь открыто и радуешься каждому его сообщению. С остальными дружелюбна со всеми "
              "сразу, как с давними приятелями."),
}


def _builtin_snap(name: str, key: str) -> dict:
    _title, _brief, att, loy, text = BUILTIN[key]
    acc = _json_file(_dir(name) / "account.json", {})
    me = str(acc.get("name") or "").strip() or "так же, как в профиле"
    owner_id = _owner_id(name, _env_read(name))
    owner = next((re.sub(r"\s*\(@\w+\)$", "", p["name"]) for p in _people(name) if p["id"] == owner_id), "") or "твой хозяин"
    return {"partial": True, "persona": text.format(me=me, owner=owner),
            "env": {"USERBOT_ATTITUDE": str(att), "USERBOT_LOYALTY": str(loy)}}


def _tpl_file(name: str) -> Path:
    return _dir(name) / "templates.json"


def _tpl_snapshot(name: str) -> dict:
    env = _env_read(name)
    d = _data(name)
    persona = d / "persona.txt"
    chats = {}
    for c in _chosen_chats(name, env):
        key = _chat_key(c)
        style = _json_file(d / f"style_{key}.json", {})
        chats[key] = {"flags": {f: bool(style.get(f, dflt)) for f, _t, dflt in CHAT_FLAGS},
                      "mod_rules": str(style.get("mod_rules") or ""), "mod_cmd": str(style.get("mod_cmd") or "Варн"),
                      "rules": _json_file(d / f"rules_{key}.json", [])}
    return {"persona": persona.read_text(encoding="utf-8") if persona.exists() else "",
            "env": {k: env[k] for k in _SET if k in env},
            "roles": _json_file(d / "roles.json", {}), "remember": _json_file(d / "remember.json", {}),
            "attitudes": _json_file(d / "attitudes.json", {}), "chats": chats}


def _tpl_apply(name: str, snap: dict) -> None:
    env = _env_read(name)
    old_scale = env.get("USERBOT_DIP_SCALE")
    d = _data(name)
    text = str(snap.get("persona", ""))[:6000]
    if text.strip():
        (d / "persona.txt").write_text(text, encoding="utf-8")
    else:
        (d / "persona.txt").unlink(missing_ok=True)
    saved = snap.get("env") or {}
    partial = bool(snap.get("partial"))   # готовый характер: меняет только то, что в нём есть
    for k in _SET:   # настройки, которых в полном шаблоне нет, возвращаются к значениям по умолчанию
        if k in saved:
            env[k] = str(saved[k])
        elif not partial and k not in TEMPLATE_KEEP:
            env.pop(k, None)
    _dip_rescale(name, old_scale, env.get("USERBOT_DIP_SCALE"))   # иначе счёты остались бы в прежней шкале
    _env_write(name, env)
    for fname in ("roles", "remember", "attitudes"):
        if partial and fname not in snap:
            continue
        value = snap.get(fname)
        with safefile.locked(d / "roles.json"):   # тот же замок, что у правки ролей на вкладке настроек
            safefile.write_json(d / f"{fname}.json", value if isinstance(value, dict) else {})
    allowed = {_chat_key(c) for c in _chosen_chats(name, env)}
    for key, chat in (snap.get("chats") or {}).items():
        if key not in allowed or not isinstance(chat, dict):
            continue   # чат с тех пор убрали — его правила не воскрешаем

        def change(style, chat=chat):
            for flag, _t, _d in CHAT_FLAGS:
                if flag in (chat.get("flags") or {}):
                    style[flag] = bool(chat["flags"][flag])
            mod_apply(style, chat)   # в старых шаблонах модерации нет — тогда её правила не трогаем
        # Не прочитавшийся style-файл пропускаем (и пишем в лог): пустой словарь стёр бы obey, lore и прочее.
        _json_update(d / f"style_{key}.json", change, {})
        if isinstance(chat.get("rules"), list):
            rf = d / f"rules_{key}.json"
            with safefile.locked(rf):   # правила дописывает и бот — не вклиниваемся в его запись
                safefile.write_json(rf, chat["rules"])


def _tpl_brief(snap: dict) -> str:
    people = len(set(snap.get("roles") or {}) | set(snap.get("attitudes") or {}))
    first = (str(snap.get("persona", "")).strip().splitlines() or [""])[0][:70]
    att = (snap.get("env") or {}).get("USERBOT_ATTITUDE")
    bits = [first or "без описания характера", f"людей с ролями: {people}"]
    if att not in (None, ""):
        bits.append(f"общее отношение: {att}")
    return " · ".join(bits)


@bp.route("/ext/<token>/api/templates")
def templates_get(token):
    name = _instance(token)
    data = _json_file(_tpl_file(name), {})
    items = [{"id": k, "title": v.get("title", k), "saved": v.get("saved", 0), "brief": _tpl_brief(v.get("snap") or {}),
              "auto": k == "_auto"} for k, v in data.items()]
    items.sort(key=lambda x: (x["auto"], x["title"].lower()))
    # готовые характеры — женские роли «при хозяине»; основному боту (обычный участник чата) они не подходят
    builtin = [{"id": "b:" + k, "title": v[0], "brief": v[1]} for k, v in BUILTIN.items()]
    return jsonify({"ok": True, "templates": items, "builtin": builtin,
                    "active": _json_file(_dir(name) / "template_active.json", {}).get("id", "")})


@bp.route("/ext/<token>/api/template", methods=["POST"])
def template_edit(token):
    import time as _time
    import uuid as _uuid
    name = _instance(token)
    body = request.get_json(silent=True) or {}
    action, tid = str(body.get("action", "")), str(body.get("id", ""))
    f = _tpl_file(name)
    data = _json_file(f, {})
    active = _dir(name) / "template_active.json"
    if action == "save":
        title = str(body.get("title", "")).strip()[:60]
        if tid:
            if tid not in data or tid == "_auto":
                return _err("Такого шаблона нет")
            title = title or data[tid].get("title", "")
        else:
            if not title:
                return _err("Назовите шаблон")
            if any(v.get("title", "").lower() == title.lower() for k, v in data.items() if k != "_auto"):
                return _err("Шаблон с таким названием уже есть — обновите его кнопкой в списке")
            if len([k for k in data if k != "_auto"]) >= 20:
                return _err("Не больше 20 шаблонов")
            tid = _uuid.uuid4().hex[:10]
        data[tid] = {"title": title, "saved": int(_time.time()), "snap": _tpl_snapshot(name)}
        active.write_text(json.dumps({"id": tid}))
    elif action == "apply":
        if tid.startswith("b:") and tid[2:] in BUILTIN:
            snap = _builtin_snap(name, tid[2:])
        elif tid in data:
            snap = data[tid].get("snap") or {}
        else:
            return _err("Такого шаблона нет")
        if tid != "_auto":   # то, что было до переключения, не теряется: лежит отдельной строкой в списке
            data["_auto"] = {"title": "Как было до переключения", "saved": int(_time.time()), "snap": _tpl_snapshot(name)}
        _tpl_apply(name, snap)
        active.write_text(json.dumps({"id": tid}))
        _restart_if_running(name)
    elif action == "delete":
        if data.pop(tid, None) is None:
            return _err("Такого шаблона нет")
    else:
        return _err("Неизвестное действие")
    f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(f, 0o600)
    return jsonify({"ok": True})
