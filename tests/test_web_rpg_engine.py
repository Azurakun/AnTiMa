"""Turn-flow tests for the web RPG engine (/play), using fake model and database objects."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from cogs.rpg_system import web_engine as web_mod
from cogs.rpg_system.web_engine import WebRPGEngine

THREAD_ID = 4243
ALICE, BOB = 111111111111111111, 222222222222222222


def make_session(total_turns=3):
    return {
        "thread_id": THREAD_ID, "owner_id": ALICE, "total_turns": total_turns, "story_mode": False,
        "player_stats": {
            str(ALICE): {"name": "Alice", "hp": 80, "max_hp": 100, "mp": 20, "max_mp": 50},
            str(BOB): {"name": "Bob", "hp": 35, "max_hp": 100, "mp": 50, "max_mp": 50},
        },
        "turn_history": [
            {"turn_id": 3, "user_name": "Alice", "input": "earlier", "output": "earlier reply"},
        ],
    }


def tool_call(name, args, call_id="call_1"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def model_reply(content=None, tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)

    def model_dump(exclude_none=True):
        d = {"role": "assistant", "content": content}
        if tool_calls:
            d["tool_calls"] = [{"id": tc.id, "type": "function",
                                "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                               for tc in tool_calls]
        return {k: v for k, v in d.items() if v is not None} if exclude_none else d

    msg.model_dump = model_dump
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def narrative(text):
    return f"<narrative>{text}</narrative><suggested_actions>- Look around</suggested_actions>"


@pytest.fixture
def rig(monkeypatch):
    """A web engine wired to fakes. Returns (engine, state) where state records what the model saw."""
    state = {"session": make_session(), "world_version": 0, "calls": [], "replies": [], "tool_targets": []}

    class FakeSessions:
        def find_one(self, query, *args, **kwargs):
            return state["session"]

    class FakeWorld:
        def find_one(self, query, *args, **kwargs):
            return {"locations": {}, "quests": {}, "npcs": {}, "environment": {"time": "10:00"}}

    class FakeInventory:
        def find_one(self, query, *args, **kwargs):
            return None

    async def create(**kwargs):
        state["calls"].append(json.loads(json.dumps(kwargs["messages"], default=str)))
        await asyncio.sleep(0)  # yield like a real request, so concurrent turns could interleave
        return state["replies"].pop(0)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    async def fake_throttled(fn):
        return await (fn() if callable(fn) else fn)

    monkeypatch.setattr(web_mod, "rpg_sessions_collection", FakeSessions())
    monkeypatch.setattr(web_mod, "rpg_world_state_collection", FakeWorld())
    monkeypatch.setattr(web_mod, "rpg_inventory_collection", FakeInventory())
    monkeypatch.setattr(web_mod, "get_client", lambda: fake_client)
    monkeypatch.setattr(web_mod, "throttled_create", fake_throttled)

    def fake_modify(thread_id, user_id, **kwargs):
        state["tool_targets"].append(user_id)
        return "ok"

    monkeypatch.setattr(web_mod.tools, "modify_player_stats", fake_modify)

    async def build_context_block(session_db, user_input, logger=None):
        return f"WORLD SHEET v{state['world_version']}", {}

    async def archive_old_turns(thread_id, session_db):
        return False

    async def snapshot(thread_id, turn_id):
        pass

    def save_turn(*args, current_turn_id=None, **kwargs):
        state["session"]["total_turns"] = current_turn_id

    eng = WebRPGEngine()
    eng.memory_manager = SimpleNamespace(
        build_context_block=build_context_block,
        archive_old_turns=archive_old_turns,
        save_turn=save_turn,
        snapshot_world_state=snapshot,
    )

    async def no_scribe(*args, **kwargs):
        pass

    monkeypatch.setattr(eng, "_run_scribe_web", no_scribe)
    return eng, state


def turn(eng, prompt, uid=ALICE, name="Alice"):
    return eng.process_web_turn(THREAD_ID, prompt, uid, name)


def test_context_is_rebuilt_every_turn_without_prime_or_repeated_history(rig):
    eng, state = rig
    state["replies"] = [model_reply(narrative("Turn one."))]
    asyncio.run(turn(eng, "open the door"))

    state["world_version"] = 1  # e.g. the Scribe added an NPC after turn one
    state["replies"] = [model_reply(narrative("Turn two."))]
    asyncio.run(turn(eng, "talk to the guard"))

    first, second = state["calls"]  # no warm-up "prime" call
    assert "WORLD SHEET v0" in first[0]["content"]
    assert "WORLD SHEET v1" in second[0]["content"]
    # Earlier turns live in the system context; they are not repeated as messages.
    assert [m["role"] for m in second] == ["system", "user"]


def test_tool_messages_stay_paired(rig):
    eng, state = rig
    state["replies"] = [
        model_reply(tool_calls=[tool_call("roll_d20", {"check_type": "Stealth", "difficulty": 12})]),
        model_reply(narrative("You slip past.")),
    ]
    result = asyncio.run(turn(eng, "sneak past"))
    assert [m["role"] for m in state["calls"][1]] == ["system", "user", "assistant", "tool"]
    assert len(result["roll_events"]) == 1


def test_status_lists_every_player_with_ids(rig):
    eng, state = rig
    state["replies"] = [model_reply(narrative("Bob acts."))]
    asyncio.run(turn(eng, "heal", uid=BOB, name="Bob"))

    user_prompt = state["calls"][0][1]["content"]
    lines = [line for line in user_prompt.splitlines() if line.startswith(("[ACTING", "[PARTY"))]
    assert lines[0] == f"[ACTING: Bob (user_id {BOB}) - HP 35/100 | MP 50/50]"
    assert lines[1] == f"[PARTY: Alice (user_id {ALICE}) - HP 80/100 | MP 20/50]"


def test_stat_tools_target_party_members_only(rig):
    eng, state = rig
    state["replies"] = [
        model_reply(tool_calls=[
            tool_call("modify_player_stats", {"user_id": str(BOB), "hp_change": 10}, "c1"),
            tool_call("modify_player_stats", {"user_id": "999", "hp_change": -50}, "c2"),
        ]),
        model_reply(narrative("Healed.")),
    ]
    asyncio.run(turn(eng, "heal Bob"))
    # A party member can be targeted; an unknown id falls back to the acting player.
    assert state["tool_targets"] == [str(BOB), str(ALICE)]


def test_simultaneous_turns_queue_and_get_distinct_turn_numbers(rig):
    eng, state = rig
    state["replies"] = [model_reply(narrative("One.")), model_reply(narrative("Two."))]

    async def both():
        return await asyncio.gather(turn(eng, "a"), turn(eng, "b", uid=BOB, name="Bob"))

    results = asyncio.run(both())
    assert [r["turn_id"] for r in results] == [4, 5]
