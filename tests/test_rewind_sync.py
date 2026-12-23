"""Rewinds, rerolls, syncs and messages deleted or edited in Discord keep the stored story (and so the
dashboard) in step with the thread."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from cogs.rpg_system import memory as memory_mod
from cogs.rpg_system import cog as cog_mod
from cogs.rpg_system.cog import RPGAdventureCog
from cogs.rpg_system.engine import RPGEngine
from cogs.rpg_system.memory import RPGContextManager

mongomock = pytest.importorskip("mongomock")
T0 = datetime(2026, 12, 15, 10, 0, 0)


@pytest.fixture
def db(monkeypatch):
    client = mongomock.MongoClient().db
    cols = SimpleNamespace(sessions=client.sessions, world=client.world, inv=client.inv, vec=client.vec)
    for mod in (memory_mod, cog_mod):
        monkeypatch.setattr(mod, "rpg_sessions_collection", cols.sessions, raising=False)
        monkeypatch.setattr(mod, "rpg_world_state_collection", cols.world, raising=False)
        monkeypatch.setattr(mod, "rpg_inventory_collection", cols.inv, raising=False)
    monkeypatch.setattr(memory_mod, "rpg_vector_memory_collection", cols.vec)
    return cols


def world(npc_mood):
    return {"npcs": {"Lira": {"name": "Lira", "attributes": {"mood": npc_mood}}}, "quests": {}, "story_log": []}


def turn(n, snapshot=True):
    t = {"turn_id": n, "input": f"Azura: action {n}", "output": f"reply {n}", "timestamp": T0 + timedelta(minutes=n),
         "user_message_id": 100 + n, "bot_message_id": [200 + n, 300 + n]}
    if snapshot:
        t["world_snapshot"] = world(f"mood after turn {n}")
    return t


def seed(db, turns, current_mood="mood after the newest turn"):
    db.sessions.insert_one({
        "thread_id": 1, "owner_id": 7, "total_turns": turns[-1]["turn_id"] if turns else 0, "turn_history": turns,
        # The game master writes journal entries while the reply is generated, just before the turn is saved.
        "campaign_log": [{"text": f"journal {t['turn_id']}", "timestamp": (t["timestamp"] - timedelta(seconds=5)).isoformat()}
                         for t in turns]})
    db.world.insert_one({"thread_id": 1, **world(current_mood),
                         "story_log": [{"note": "The scarred man: last chance", "status": "pending"}]})


def test_rewind_restores_the_world_journal_and_count(db):
    seed(db, [turn(1), turn(2), turn(3)])
    removed, cutoff = RPGContextManager().trim_history(1, 1)
    assert [t["turn_id"] for t in removed] == [2, 3] and cutoff == T0 + timedelta(minutes=1)
    s = db.sessions.find_one({"thread_id": 1})
    assert [t["turn_id"] for t in s["turn_history"]] == [1] and s["total_turns"] == 1
    assert [e["text"] for e in s["campaign_log"]] == ["journal 1"]
    w = db.world.find_one({"thread_id": 1})
    assert w["npcs"]["Lira"]["attributes"]["mood"] == "mood after turn 1" and w["story_log"] == []


def test_undoing_the_only_turn_gives_a_fresh_world(db):
    seed(db, [turn(1)])
    assert RPGContextManager().delete_last_turn(1)["turn_id"] == 1
    w = db.world.find_one({"thread_id": 1})
    assert w["npcs"] == {} and w["story_log"] == []
    assert db.sessions.find_one({"thread_id": 1})["total_turns"] == 0


def test_removing_a_middle_turn_keeps_the_present(db):
    seed(db, [turn(1), turn(2), turn(3)])
    removed, cutoff, restored = RPGContextManager().remove_turns(1, {2})
    assert [t["turn_id"] for t in removed] == [2] and cutoff is None and restored is None
    s = db.sessions.find_one({"thread_id": 1})
    assert [t["turn_id"] for t in s["turn_history"]] == [1, 3] and s["total_turns"] == 3
    assert db.world.find_one({"thread_id": 1})["npcs"]["Lira"]["attributes"]["mood"] == "mood after the newest turn"


def test_missing_snapshot_falls_back_to_the_last_one_saved(db):
    seed(db, [turn(1), turn(2, snapshot=False), turn(3)])
    _, _, restored = RPGContextManager().remove_turns(1, {3})
    assert restored == 1
    assert db.world.find_one({"thread_id": 1})["npcs"]["Lira"]["attributes"]["mood"] == "mood after turn 1"


def test_archived_turns_are_not_wiped_by_emptying_the_transcript(db):
    seed(db, [turn(41)])
    RPGContextManager().delete_last_turn(1)
    assert db.world.find_one({"thread_id": 1})["npcs"]  # older, archived turns still shaped this world
    assert db.sessions.find_one({"thread_id": 1})["total_turns"] == 40


class FakeThread:
    def __init__(self):
        self.deleted = []

    async def fetch_message(self, mid):
        async def delete():
            self.deleted.append(mid)
        return SimpleNamespace(delete=delete)


def make_cog(monkeypatch, thread):
    monkeypatch.setattr(cog_mod.discord, "Thread", FakeThread)
    cog = RPGAdventureCog.__new__(RPGAdventureCog)
    cancelled = []

    async def cancel_scribes(tid, from_turn=None):
        cancelled.append(from_turn)

    cog.bot = SimpleNamespace(get_channel=lambda cid: thread if cid == 1 else None)
    cog.engine = SimpleNamespace(turn_locks={}, active_sessions={1: {}}, cancel_scribes=cancel_scribes)
    cog.memory_manager = RPGContextManager()
    cog._own_deletes = set()
    monkeypatch.setattr(cog_mod.RPGLogger, "log", lambda *a, **k: None)
    return cog, cancelled


def test_deleting_the_newest_reply_in_discord_rewinds(db, monkeypatch):
    seed(db, [turn(1), turn(2)])
    thread = FakeThread()
    cog, cancelled = make_cog(monkeypatch, thread)
    asyncio.run(cog._story_messages_deleted(1, {202}))
    s = db.sessions.find_one({"thread_id": 1})
    assert [t["turn_id"] for t in s["turn_history"]] == [1] and s["total_turns"] == 1
    assert db.world.find_one({"thread_id": 1})["npcs"]["Lira"]["attributes"]["mood"] == "mood after turn 1"
    assert thread.deleted == [302]  # the rest of that reply goes too; the player's own message is left alone
    assert cancelled == [2] and 1 not in cog.engine.active_sessions
    # the bot deleting its own message does not count as a second rewind
    asyncio.run(cog._story_messages_deleted(1, {302}))
    assert [t["turn_id"] for t in db.sessions.find_one({"thread_id": 1})["turn_history"]] == [1]


def test_unrelated_deletes_change_nothing(db, monkeypatch):
    seed(db, [turn(1)])
    cog, _ = make_cog(monkeypatch, FakeThread())
    asyncio.run(cog._story_messages_deleted(1, {999}))
    asyncio.run(cog._story_messages_deleted(2, {201}))  # not a story thread
    assert len(db.sessions.find_one({"thread_id": 1})["turn_history"]) == 1


def test_editing_a_message_updates_the_turn(db, monkeypatch):
    seed(db, [turn(1), turn(2)])
    cog, _ = make_cog(monkeypatch, FakeThread())
    payload = SimpleNamespace(channel_id=1, message_id=102, data={"content": "I lower the gun slowly"})
    asyncio.run(cog.on_raw_message_edit(payload))
    inputs = [t["input"] for t in db.sessions.find_one({"thread_id": 1})["turn_history"]]
    assert inputs == ["Azura: action 1", "Azura: I lower the gun slowly"]


def test_snapshot_waits_for_the_scribe_and_rewinds_cancel_only_removed_turns():
    async def go():
        engine = RPGEngine.__new__(RPGEngine)
        engine.bot = SimpleNamespace(loop=asyncio.get_running_loop())
        engine.scribe_tasks, engine.active_sessions = {}, {}
        order, gate = [], asyncio.Event()

        async def scribe(tid, text, player, npcs=None):
            await gate.wait()
            order.append(f"scribe {text}")

        async def snapshot(tid, turn_id):
            order.append(f"snapshot {turn_id}")
        engine._run_scribe = scribe
        engine.memory_manager = SimpleNamespace(snapshot_world_state=snapshot)

        kept = engine.start_scribe(1, "t1", "Azura", snapshot_turn=1)
        removed = engine.start_scribe(1, "t2", "Azura", snapshot_turn=2)
        await asyncio.sleep(0)
        await engine.cancel_scribes(1, from_turn=2)
        assert removed.cancelled() and not kept.done()
        gate.set()
        await kept
        assert order == ["scribe t1", "snapshot 1"]
    asyncio.run(go())
