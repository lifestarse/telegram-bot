"""Должностные лица чата по сообщениям бота-модератора (Iris): список званий, назначения и разжалования.

Модерация их не наказывает: Iris всё равно откажет («ранг модератора недостаточен»), а наказывать своих — не дело.
Источники:
  • список званий («⭐⭐⭐ Главные подсосы / 🏐 Саша …») — полный снимок на свой момент, заменяет прежний;
  • «✅ X назначен(а) <звание> [N]» и «❎ Модератор X разжалован(а)» — изменения после снимка.
Кого именно назначили, узнаём по ссылке на человека в сообщении Iris, по цепочке ответов (событие → команда
модератора → сообщение того, кого назначили) или по имени среди тех, кто писал в чат. От наказаний освобождает только
узнанный id: имя, которое не удалось связать с одним человеком, лишь показывается в админке — иначе от варна ушёл бы
любой тёзка или тот, кто взял имя модератора. Если такого всё же накажут, Iris откажет, и бот запомнит его по id.
"""
import re
import unicodedata

_STAR = "⭐"
_LIST_HEAD = re.compile(r"^((?:⭐️?)+)\s*(.+?)\s*$")
_LIST_ITEM = re.compile(r"^(?:\U0001f3d0|➖)️?\s*(.+?)\s*$")   # 🏐 — в чате, ➖ — нет
_ADDED = re.compile(r"^✅️?\s*(.+?)⁬?\s+назначен\(а\)\s+(.+?)\s*\[(\d+)\]\s*$")
_REMOVED = re.compile(r"^❎️?\s*Модератор\s+(.+?)⁬?\s+разжалован\(а\)\s*$")


def norm(name) -> str:
    """Имя для сравнения: без «(@ник)» в конце, эмодзи, знаков и регистра. Iris пишет имена по-своему: эмодзи
    выбрасывает, а флаг превращает в буквы («LarpLas🇦🇫» → «LarpLasaf») — так же делаем и мы."""
    s = re.sub(r"\s*\(@\w+\)\s*$", "", str(name or ""))
    s = "".join(chr(ord(ch) - 0x1F1E6 + ord("a")) if 0x1F1E6 <= ord(ch) <= 0x1F1FF else ch for ch in s)
    s = "".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in s)
    return re.sub(r"\s+", " ", s).strip().lower()


def parse_list(text) -> list[tuple[int, str, str]] | None:
    """Список званий: [(ранг — число звёзд, звание, имя)], или None, если это не он."""
    lines = [x.strip() for x in str(text or "").splitlines() if x.strip()]
    if not lines or not _LIST_HEAD.match(lines[0]):
        return None
    out, rank, title = [], 0, ""
    for line in lines:
        head = _LIST_HEAD.match(line)
        if head:
            rank, title = head.group(1).count(_STAR), head.group(2)
            continue
        item = _LIST_ITEM.match(line)
        if not item or not rank:
            return None   # посторонняя строка — это не список званий
        out.append((rank, title, item.group(1)))
    return out or None


def parse_event(text) -> tuple | None:
    """("add", имя, звание, ранг) | ("del", имя) | None."""
    first = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
    m = _ADDED.match(first)
    if m:
        return "add", m.group(1).strip(), m.group(2).strip(), int(m.group(3))
    m = _REMOVED.match(first)
    if m:
        return "del", m.group(1).strip()
    return None


class Staff:
    """people: id → {"name", "rank", "title"}; names: имя (norm) → то же для не узнанных по id (только для показа);
    upto — id последнего учтённого сообщения бота-модератора."""

    def __init__(self, data: dict | None = None):
        data = data if isinstance(data, dict) else {}
        people = data.get("people") if isinstance(data.get("people"), dict) else {}
        self.people = {int(k): v for k, v in people.items() if str(k).lstrip("-").isdigit() and isinstance(v, dict)}
        self.names = dict(data.get("names")) if isinstance(data.get("names"), dict) else {}
        self.upto = int(data.get("upto") or 0) if str(data.get("upto") or 0).isdigit() else 0
        self.hints: dict = {}   # имя (norm) → id, узнанные точно раньше (по ссылке): при пересборке без ссылок

    def remember(self, old: "Staff") -> None:
        """Пересборка: id, узнанные раньше, остаются подсказкой — если список в Telegram уже удалён, ссылок нет."""
        for sid, v in old.people.items():
            self.hints.setdefault(norm(v.get("name")), set()).add(sid)

    def to_json(self) -> dict:
        return {"people": {str(k): v for k, v in self.people.items()}, "names": self.names, "upto": self.upto}

    def has(self, sender_id) -> bool:
        """Должностное ли лицо — только по узнанному id."""
        return sender_id in self.people

    def __len__(self) -> int:
        return len(self.people) + len(self.names)

    @staticmethod
    def _link(links, name: str) -> int | None:
        """id по ссылке на это имя. Ссылки идут в порядке сообщения: у двух «Саш» — по очереди, каждому своя."""
        ids = links.get(norm(name)) if links else None
        return ids.pop(0) if ids else None

    def _by_name(self, name: str, resolve, links=None) -> int | None:
        if name.strip().lstrip("-").isdigit():
            return int(name)   # Iris пишет id, если имени у человека нет
        sid = self._link(links, name)   # имя в сообщении — ссылка на человека: id точный
        if sid is not None:
            return sid
        hint = self.hints.get(norm(name)) or set()
        if len(hint) == 1:
            return next(iter(hint))   # этот человек под этим именем уже был узнан точно
        sid = resolve(name)
        if sid is None:   # среди писавших не нашёлся или имя не одно — может, он уже был в списке под этим именем
            known = [k for k, v in self.people.items() if norm(v.get("name")) == norm(name)]
            sid = known[0] if len(known) == 1 else None
        return sid

    def _target(self, rec: dict, name: str, find_msg, resolve, links=None) -> int | None:
        """Кого касается событие: по цепочке ответов, если имя сходится, иначе по имени."""
        cmd = find_msg(rec.get("reply_to")) if rec.get("reply_to") else None
        who = find_msg(cmd.get("reply_to")) if cmd and cmd.get("reply_to") else None
        sid = self._link(links, name)
        if sid is not None:
            return sid
        if who and who.get("sender_id") and (norm(who.get("name")) == norm(name) or str(who["sender_id"]) == name):
            return who["sender_id"]
        return self._by_name(name, resolve)

    def feed(self, rec: dict, find_msg, resolve, links=None) -> str | None:
        """Учесть сообщение бота-модератора. links — ссылки на людей в нём по порядку: [(имя norm, id)].
        Возвращает, что изменилось (для журнала), или None."""
        text = rec.get("text") or ""
        if isinstance(rec.get("id"), int):
            self.upto = max(self.upto, rec["id"])
        by_name: dict = {}
        for key, uid in links or []:
            by_name.setdefault(key, []).append(uid)
        links = by_name
        got = parse_list(text)
        if got:
            people, names = {}, {}
            twice = {norm(n) for _r, _t, n in got if [norm(x) for _a, _b, x in got].count(norm(n)) > 1}
            for rank, title, name in got:
                entry = {"name": name, "rank": rank, "title": title}
                linked = self._link(links, name)
                sid = linked if linked is not None else self._by_name(name, resolve)
                if norm(name) in twice and linked is None:
                    sid = None   # два человека с одним именем и без ссылки: по имени не угадываем
                if sid is not None:
                    if rank > people.get(sid, {}).get("rank", 0):
                        people[sid] = entry
                elif rank > names.get(norm(name), {}).get("rank", 0):
                    names[norm(name)] = entry
            self.people, self.names = people, names
            return f"список званий: {len(got)} человек, по id узнано {len(people)}"
        ev = parse_event(text)
        if not ev:
            return None
        sid = self._target(rec, ev[1], find_msg, resolve, links)
        if ev[0] == "add":
            entry = {"name": ev[1], "rank": ev[3], "title": ev[2]}
            if sid is not None:
                self.people[sid] = entry
                self.names.pop(norm(ev[1]), None)
            else:
                self.names[norm(ev[1])] = entry
            return f"{ev[1]} назначен(а) {ev[2]} [{ev[3]}]"
        if sid is not None:
            self.people.pop(sid, None)
        self.names.pop(norm(ev[1]), None)
        return f"{ev[1]} разжалован(а)"
