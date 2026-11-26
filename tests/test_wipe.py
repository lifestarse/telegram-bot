"""Очистка аккаунта (wipe.py) на поддельном аккаунте Telegram: подтверждение, что удаляется и что нет, флуд, отмена,
продолжение после перезапуска. В сеть не ходит."""
import ast
import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon import errors, functions, types

import wipe

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
ME = {"id": 1000, "username": "LireBy", "name": "Лир"}


def user(uid, **kw):
    return types.User(id=uid, access_hash=1, first_name=f"u{uid}", **kw)


def chat(cid, **kw):
    return types.Chat(id=cid, title=f"chat{cid}", photo=types.ChatPhotoEmpty(), participants_count=3, date=NOW,
                      version=1, **kw)


def channel(cid, **kw):
    return types.Channel(id=cid, title=f"chan{cid}", photo=types.ChatPhotoEmpty(), date=NOW, access_hash=1, **kw)


ADMIN = types.ChatAdminRights(delete_messages=True)


class FakeClient:
    """То немногое из Telethon, чем пользуется wipe.py. Сообщения: {peer_id: [{"id", "out"}]}."""

    def __init__(self, entities, msgs):
        self.entities = entities
        self.msgs = {k: [dict(m) for m in v] for k, v in msgs.items()}
        self.calls, self.left, self.saved, self.flood_once = [], [], [], {}
        self.history_rounds = {}
        self.fail_once = {}   # имя запроса → исключение, которое он бросит один раз

    def pid(self, ent):
        from telethon import utils
        if isinstance(ent, types.InputPeerSelf):
            return ME["id"]
        return utils.get_peer_id(ent)

    async def get_dialogs(self, limit=None, **kw):
        return [SimpleNamespace(entity=e, id=self.pid(e)) for e in self.entities]

    current = None

    async def get_messages(self, ent, limit=100, offset_id=0, from_user=None):
        """Одна страница истории: свежие первыми, старше offset_id (как messages.getHistory/search)."""
        self.current = self.pid(ent)
        rows = sorted(self.msgs.get(self.pid(ent), []), key=lambda m: -m["id"])
        rows = [m for m in rows if (not offset_id or m["id"] < offset_id) and (from_user != "me" or m["out"])]
        return [SimpleNamespace(id=m["id"], out=m["out"], action=None) for m in rows[:limit]]

    def _delete(self, key, ids, revoke):
        if self.flood_once.pop("delete_messages", None):
            raise errors.FloodWaitError(request=None, capture=120)
        exc = self.fail_once.pop("delete_messages", None)
        if exc:
            raise exc
        self.calls.append(("delete_messages", key, sorted(ids), revoke))
        gone = set(ids)
        before = len(self.msgs.get(key, []))
        self.msgs[key] = [m for m in self.msgs.get(key, []) if m["id"] not in gone]
        return types.messages.AffectedMessages(pts=1, pts_count=before - len(self.msgs[key]))

    async def delete_dialog(self, ent):
        self.left.append(self.pid(ent))

    async def send_message(self, to, text, **kw):
        self.saved.append(text)
        return SimpleNamespace(id=500 + len(self.saved))

    async def get_profile_photos(self, who, limit=None):
        return []

    async def __call__(self, req):
        name = type(req).__module__.rsplit(".", 1)[-1] + "." + type(req).__name__
        peer = getattr(req, "peer", None) or getattr(req, "channel", None)
        if name == "channels.DeleteMessagesRequest":
            return self._delete(self.pid(peer), req.id, True)
        if name == "messages.DeleteMessagesRequest":
            # общий ящик: личка или обычная группа — ищем, где лежат эти id (в тесте у разных чатов они не пересекаются)
            key = self.current
            return self._delete(key, req.id, req.revoke)
        exc = self.fail_once.pop(name, None)
        if exc:
            raise exc
        self.calls.append((name, self.pid(peer) if peer is not None else None))
        if name == "messages.DeleteHistoryRequest":
            # Telegram удаляет длинную историю порциями: первый ответ с offset > 0, надо повторить.
            key = self.pid(peer)
            n = self.history_rounds.get(key, 0)
            self.history_rounds[key] = n + 1
            if n == 0:
                return types.messages.AffectedHistory(pts=1, pts_count=2, offset=5)
            count = len(self.msgs.get(key, []))
            self.msgs[key] = []
            return types.messages.AffectedHistory(pts=2, pts_count=count, offset=0)
        if name == "channels.DeleteHistoryRequest":
            if req.for_everyone:
                self.msgs[self.pid(peer)] = []
            return types.Updates(updates=[], users=[], chats=[], date=NOW, seq=0)
        if name == "channels.DeleteParticipantHistoryRequest":
            key = self.pid(peer)
            mine = [m for m in self.msgs.get(key, []) if m["out"]]
            self.msgs[key] = [m for m in self.msgs.get(key, []) if not m["out"]]
            return types.messages.AffectedHistory(pts=1, pts_count=len(mine), offset=0)
        if name == "channels.LeaveChannelRequest":
            self.left.append(self.pid(peer))
            return types.Updates(updates=[], users=[], chats=[], date=NOW, seq=0)
        if name == "messages.GetScheduledHistoryRequest":
            return SimpleNamespace(messages=[])
        if name == "contacts.GetContactsRequest":
            return SimpleNamespace(users=[user(77), user(78)])
        return True


DM = user(10)              # обычная личка
BOT = user(11, bot=True)
SERVICE = user(777000)     # коды входа
SELF = user(ME["id"], is_self=True)
SG = channel(20, megagroup=True)                      # супергруппа, мы не админ
SG_ADMIN = channel(21, megagroup=True, admin_rights=ADMIN)
SG_SERVED = channel(22, megagroup=True)               # здесь работает бот
SG_OWNED = channel(23, megagroup=True, creator=True)
BASIC = chat(30)
CHAN = channel(40, broadcast=True)


def accounts():
    ents = [DM, BOT, SERVICE, SELF, SG, SG_ADMIN, SG_SERVED, SG_OWNED, BASIC, CHAN]
    from telethon import utils
    pid = utils.get_peer_id
    msgs = {pid(DM): [{"id": 1, "out": True}, {"id": 2, "out": False}, {"id": 3, "out": True}],
            pid(BOT): [{"id": 1, "out": True}, {"id": 2, "out": False}],
            pid(SERVICE): [{"id": 1, "out": False}],
            pid(SG): [{"id": i, "out": i % 2 == 0} for i in range(1, 251)],   # 125 своих — три порции по 100
            pid(SG_ADMIN): [{"id": 1, "out": True}, {"id": 2, "out": False}],
            pid(SG_SERVED): [{"id": 1, "out": True}, {"id": 2, "out": False}],
            pid(SG_OWNED): [{"id": 1, "out": True}],
            pid(BASIC): [{"id": 5, "out": True}, {"id": 6, "out": False}],
            pid(CHAN): [{"id": 1, "out": False}]}
    return FakeClient(ents, msgs)


class WipeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        wipe.setup(Path(self.tmp.name))
        wipe.READY = True
        wipe.PAUSE = 0
        from telethon import utils
        wipe.SERVED.clear()
        wipe.SERVED.add(utils.get_peer_id(SG_SERVED))
        self.stopped = False

    def tearDown(self):
        self.tmp.cleanup()

    async def stop(self):
        self.stopped = True

    async def confirm(self, c, opts):
        r = await wipe.request(c, ME, json.dumps({"opts": opts, "username": "@lireby"}))
        self.assertTrue(r["ok"], r)
        code = wipe.STATE["code"]
        await wipe.on_saved(c, SimpleNamespace(raw_text=f"удалить  {code}", reply_to_msg_id=wipe.STATE["prompt_id"]), self.stop)
        await asyncio.wait_for(wipe._job, 10)
        return wipe.STATE

    def left_msgs(self, c, ent):
        from telethon import utils
        return c.msgs.get(utils.get_peer_id(ent), [])

    def test_account_check(self):
        self.assertTrue(wipe.matches_account("@LIREBY ", ME))
        self.assertFalse(wipe.matches_account("lireby2", ME))
        self.assertFalse(wipe.matches_account("", ME))
        self.assertTrue(wipe.matches_account("1000", {"id": 1000, "username": ""}))
        self.assertFalse(wipe.matches_account("", {"id": 1000, "username": ""}))

    async def test_request_checks_username_and_options(self):
        c = accounts()
        r = await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "@someone"}))
        self.assertFalse(r["ok"])
        r = await wipe.request(c, ME, json.dumps({"opts": ["stop_after", "leave_owned"], "username": "lireby"}))
        self.assertFalse(r["ok"], "одни уточнения — это не выбор, что удалять")
        self.assertEqual(c.saved, [], "без верного ника в «Избранное» ничего не пишем")
        r = await wipe.request(c, ME, json.dumps({"opts": ["out_private", "bogus"], "username": "lireby"}))
        self.assertTrue(r["ok"])
        self.assertEqual(wipe.STATE["opts"], ["out_private"])
        self.assertIn(f"УДАЛИТЬ {wipe.STATE['code']}", c.saved[-1])
        self.assertNotIn("code", r["state"])
        self.assertNotIn("prompt_id", r["state"])
        saved = json.loads((Path(self.tmp.name) / "wipe.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "waiting")

    async def test_wrong_or_late_confirmation_does_nothing(self):
        c = accounts()
        await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "lireby"}))
        pid, code = wipe.STATE["prompt_id"], wipe.STATE["code"]
        await wipe.on_saved(c, SimpleNamespace(raw_text=f"УДАЛИТЬ {code}", reply_to_msg_id=None), self.stop)
        self.assertEqual(wipe.STATE["status"], "waiting", "не ответом на запрос — не считается")
        await wipe.on_saved(c, SimpleNamespace(raw_text="УДАЛИТЬ 0000" if code != "0000" else "УДАЛИТЬ 1111",
                                               reply_to_msg_id=pid), self.stop)
        self.assertEqual(wipe.STATE["status"], "waiting")
        self.assertIn("Не то", c.saved[-1])
        wipe.STATE["expires"] = 0
        await wipe.on_saved(c, SimpleNamespace(raw_text=f"УДАЛИТЬ {code}", reply_to_msg_id=pid), self.stop)
        self.assertEqual(wipe.STATE["status"], "expired")
        self.assertIsNone(wipe._job)
        self.assertEqual([x for x in c.calls if x[0] == "delete_messages"], [])

    async def test_only_own_private_messages(self):
        c = accounts()
        st = await self.confirm(c, ["out_private"])
        self.assertEqual(st["status"], "done")
        self.assertEqual(self.left_msgs(c, DM), [{"id": 2, "out": False}], "чужое в личке осталось")
        self.assertEqual(len(self.left_msgs(c, BOT)), 2, "чат с ботом без своей галочки не трогаем")
        self.assertEqual(self.left_msgs(c, SERVICE), [{"id": 1, "out": False}], "коды входа не трогаем")
        self.assertEqual(len(self.left_msgs(c, SG)), 250, "группы не выбраны")
        self.assertEqual(c.left, [])
        self.assertIn("Очистка аккаунта закончена", c.saved[-1])

    async def test_whole_private_chats_both_sides(self):
        c = accounts()
        await self.confirm(c, ["out_private", "in_private", "bots"])
        self.assertEqual(self.left_msgs(c, DM), [])
        self.assertEqual(self.left_msgs(c, BOT), [])
        from telethon import utils
        dm_hist = [x for x in c.calls if x == ("messages.DeleteHistoryRequest", utils.get_peer_id(DM))]
        self.assertEqual(len(dm_hist), 2, "удаление истории повторяется, пока Telegram отдаёт offset")
        self.assertEqual(wipe.STATE["counts"]["bots"], 1)

    async def test_incoming_only_in_private(self):
        c = accounts()
        await self.confirm(c, ["in_private"])
        self.assertEqual(self.left_msgs(c, DM), [{"id": 1, "out": True}, {"id": 3, "out": True}])

    async def test_groups_own_messages_and_leaving(self):
        c = accounts()
        st = await self.confirm(c, ["out_groups", "leave_groups"])
        self.assertTrue(all(not m["out"] for m in self.left_msgs(c, SG)), "свои сообщения в супергруппе удалены")
        self.assertEqual(len(self.left_msgs(c, SG)), 125, "чужие остались")
        batches = [x for x in c.calls if x[0] == "delete_messages" and x[1] == -1000000000020]
        self.assertTrue(all(len(x[2]) <= 100 for x in batches) and sum(len(x[2]) for x in batches) == 125, batches)
        self.assertEqual(self.left_msgs(c, SG_ADMIN), [{"id": 2, "out": False}], "админ: своё через историю участника")
        self.assertEqual(self.left_msgs(c, BASIC), [{"id": 6, "out": False}])
        from telethon import utils
        pid = utils.get_peer_id
        self.assertIn(pid(SG), c.left)
        self.assertIn(pid(BASIC), c.left)
        self.assertNotIn(pid(SG_SERVED), c.left, "из рабочего чата бота не выходим")
        self.assertNotIn(pid(SG_OWNED), c.left, "свою группу без галочки не бросаем")
        self.assertNotIn(pid(CHAN), c.left, "каналы — отдельная галочка")
        self.assertEqual(self.left_msgs(c, SG_SERVED), [{"id": 2, "out": False}], "но свои сообщения там удалены")
        self.assertEqual(st["counts"]["kept_served"], 1)
        self.assertEqual(st["counts"]["kept_owned"], 1)

    async def test_owned_and_channels(self):
        c = accounts()
        await self.confirm(c, ["leave_channels", "leave_groups", "leave_owned"])
        from telethon import utils
        pid = utils.get_peer_id
        self.assertIn(pid(SG_OWNED), c.left)
        self.assertIn(pid(CHAN), c.left)
        self.assertEqual(len(self.left_msgs(c, SG)), 250, "только выход, сообщения не трогали")

    async def test_whole_group_for_everyone_only_where_admin(self):
        c = accounts()
        await self.confirm(c, ["in_groups_all"])
        self.assertEqual(self.left_msgs(c, SG_ADMIN), [])
        self.assertEqual(len(self.left_msgs(c, SG)), 250, "без прав админа у всех не стираем")

    async def test_flood_wait_then_cancel(self):
        c = accounts()
        c.flood_once["delete_messages"] = True
        await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "lireby"}))
        await wipe.on_saved(c, SimpleNamespace(raw_text=f"УДАЛИТЬ {wipe.STATE['code']}",
                                               reply_to_msg_id=wipe.STATE["prompt_id"]), self.stop)
        for _ in range(100):
            if wipe.STATE.get("flood_until"):
                break
            await asyncio.sleep(0.01)
        self.assertTrue(wipe.STATE.get("flood_until"), "пауза от Telegram видна в админке")
        self.assertTrue(wipe.busy(), "пока идёт очистка, бот молчит")
        await wipe.on_saved(c, SimpleNamespace(raw_text="стоп", reply_to_msg_id=None), self.stop)
        await asyncio.wait_for(wipe._job, 5)
        self.assertEqual(wipe.STATE["status"], "cancelled")
        self.assertFalse(wipe.busy())
        self.assertIn("остановлена", c.saved[-1])
        self.assertEqual(len(self.left_msgs(c, DM)), 3, "после отмены дальше не удаляли")

    async def test_resume_after_restart_skips_done_chats(self):
        c = accounts()
        from telethon import utils
        (Path(self.tmp.name) / "wipe.json").write_text(json.dumps(
            {"status": "running", "opts": ["out_private"], "done": [utils.get_peer_id(DM)], "counts": {}}), encoding="utf-8")
        wipe.setup(Path(self.tmp.name))
        wipe.resume(c, self.stop)
        await asyncio.wait_for(wipe._job, 10)
        self.assertEqual(wipe.STATE["status"], "done")
        self.assertEqual(len(self.left_msgs(c, DM)), 3, "готовый до перезапуска чат повторно не трогали")
        self.assertEqual(self.left_msgs(c, BASIC), [{"id": 5, "out": True}, {"id": 6, "out": False}], "группы не выбраны")

    async def test_saved_contacts_and_stop_after(self):
        c = accounts()
        await self.confirm(c, ["saved", "contacts", "drafts", "stop_after"])
        self.assertIn(("messages.DeleteHistoryRequest", ME["id"]), c.calls)
        self.assertIn(("contacts.DeleteContactsRequest", None), c.calls)
        self.assertIn(("messages.ClearAllDraftsRequest", None), c.calls)
        self.assertEqual(wipe.STATE["counts"]["contacts"], 2)
        self.assertTrue(self.stopped, "просили выключить бота после очистки")
        self.assertIn("закончена", c.saved[-1], "итог пишется уже после очистки «Избранного»")

    async def test_multierror_and_refusal_do_not_stop_the_job(self):
        c = accounts()
        c.fail_once["delete_messages"] = errors.MultiError([errors.MessageDeleteForbiddenError(request=None)], [None], [functions.channels.DeleteMessagesRequest(channel=types.InputChannel(20, 1), id=[2])])
        st = await self.confirm(c, ["out_groups", "leave_groups"])
        self.assertEqual(st["status"], "done")
        self.assertGreaterEqual(st["counts"].get("skipped", 0), 1)
        from telethon import utils
        self.assertIn(utils.get_peer_id(SG), c.left, "отказ в одном шаге не отменяет выход из группы")

    async def test_network_error_is_retried_not_skipped(self):
        c = accounts()
        c.fail_once["delete_messages"] = ConnectionError("Cannot send requests while disconnected")
        st = await self.confirm(c, ["out_private"])
        self.assertEqual(st["status"], "done")
        self.assertEqual(self.left_msgs(c, DM), [{"id": 2, "out": False}], "после сбоя связи повторили и удалили")
        self.assertFalse(st["counts"].get("skipped"))

    async def test_stop_before_bot_ready_is_not_lost(self):
        c = accounts()
        (Path(self.tmp.name) / "wipe.json").write_text(json.dumps(
            {"status": "running", "opts": ["out_private"], "done": [], "counts": {}}), encoding="utf-8")
        wipe.setup(Path(self.tmp.name))          # бот перезапустился, чаты ещё подключаются
        await wipe.on_saved(c, SimpleNamespace(raw_text="СТОП", reply_to_msg_id=None), self.stop)
        self.assertEqual(wipe.STATE["status"], "cancelled")
        wipe.resume(c, self.stop)
        self.assertIsNone(wipe._job, "остановленная очистка после запуска не продолжилась")
        self.assertEqual(len(self.left_msgs(c, DM)), 3)

    async def test_confirmation_during_startup_waits_for_ready(self):
        c = accounts()
        wipe.READY = False
        await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "1000"}))
        await wipe.on_saved(c, SimpleNamespace(raw_text=f"УДАЛИТЬ {wipe.STATE['code']}",
                                               reply_to_msg_id=wipe.STATE["prompt_id"]), self.stop)
        self.assertEqual(wipe.STATE["status"], "running")
        self.assertIsNone(wipe._job, "пока чаты не подключены, не начинаем")
        wipe.resume(c, self.stop)
        await asyncio.wait_for(wipe._job, 10)
        self.assertEqual(wipe.STATE["status"], "done")

    async def test_configured_group_kept_even_if_not_started(self):
        c = accounts()
        wipe.SERVED.clear()
        wipe.setup(Path(self.tmp.name), ["https://t.me/served_group", "-1000000000022", "https://t.me/+abcdef"])
        wipe.READY = True
        named = channel(24, megagroup=True, username="Served_Group")
        c.entities.append(named)
        await self.confirm(c, ["leave_groups"])
        from telethon import utils
        self.assertNotIn(utils.get_peer_id(named), c.left, "по @нику из настройки")
        self.assertNotIn(utils.get_peer_id(SG_SERVED), c.left, "по id из настройки")
        self.assertIn(utils.get_peer_id(SG), c.left)

    async def test_forbidden_chats_follow_their_own_checkbox(self):
        c = accounts()
        gone_group = types.ChatForbidden(id=31, title="kicked")
        gone_chan = types.ChannelForbidden(id=41, access_hash=1, title="banned", broadcast=True)
        c.entities += [gone_group, gone_chan]
        await self.confirm(c, ["leave_channels"])
        from telethon import utils
        self.assertIn(utils.get_peer_id(gone_chan), c.left)
        self.assertNotIn(utils.get_peer_id(gone_group), c.left, "группа — не по галочке каналов")

    async def test_rerun_after_stop_continues(self):
        c = accounts()
        from telethon import utils
        (Path(self.tmp.name) / "wipe.json").write_text(json.dumps(
            {"status": "cancelled", "opts": ["out_private"], "done": [utils.get_peer_id(DM)], "counts": {"msgs_private": 2}}),
            encoding="utf-8")
        wipe.setup(Path(self.tmp.name))
        wipe.READY = True
        st = await self.confirm(c, ["out_private"])
        self.assertEqual(len(self.left_msgs(c, DM)), 3, "готовый чат не проходили заново")
        self.assertEqual(st["counts"]["msgs_private"], 2, "счётчики продолжились")

    async def test_old_group_history_follows_group_options(self):
        c = accounts()
        old = chat(32, deactivated=True)
        c.entities.append(old)
        from telethon import utils
        c.msgs[utils.get_peer_id(old)] = [{"id": 1, "out": True}, {"id": 2, "out": False}]
        await self.confirm(c, ["in_groups_self"])
        self.assertIn(("messages.DeleteHistoryRequest", utils.get_peer_id(old)), c.calls)

    async def test_progress_survives_expired_and_cancelled_requests(self):
        c = accounts()
        from telethon import utils
        (Path(self.tmp.name) / "wipe.json").write_text(json.dumps(
            {"status": "error", "opts": ["out_private"], "done": [utils.get_peer_id(DM)], "counts": {"msgs_private": 2}}),
            encoding="utf-8")
        wipe.setup(Path(self.tmp.name))
        wipe.READY = True
        await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "lireby"}))
        wipe.STATE["expires"] = 0
        wipe.expire()                                   # не ответили вовремя
        await wipe.request(c, ME, json.dumps({"opts": ["out_private"], "username": "lireby"}))
        wipe.cancel()                                   # передумали
        st = await self.confirm(c, ["out_private"])     # третий запрос — подтвердили
        self.assertEqual(len(self.left_msgs(c, DM)), 3, "готовый чат так и не проходили заново")
        self.assertEqual(st["counts"]["msgs_private"], 2)

    def test_served_ids_remembered_only_for_configured_groups(self):
        d = Path(self.tmp.name)
        (d / "wipe_served.json").write_text(json.dumps({"https://t.me/+abc": -100555, "old_chat": -100777}), encoding="utf-8")
        wipe.SERVED.clear()
        wipe.setup(d, ["https://t.me/+abc"])
        self.assertIn(-100555, wipe.SERVED, "чат по приглашению узнан по прошлому запуску")
        self.assertNotIn(-100777, wipe.SERVED, "убранный из настройки чат больше не считается рабочим")
        wipe.add_served("https://t.me/+new", -100999)
        self.assertEqual(json.loads((d / "wipe_served.json").read_text(encoding="utf-8"))["https://t.me/+new"], -100999)

    def test_admin_offers_same_options(self):
        tree = ast.parse((ROOT / "admin" / "botadmin" / "wipe.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "WIPE_OPTIONS")
        admin_keys = [e.elts[0].value for e in node.value.elts]
        self.assertEqual(sorted(admin_keys), sorted(wipe.OPTIONS))


if __name__ == "__main__":
    unittest.main()
