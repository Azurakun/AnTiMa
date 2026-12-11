"""Cost-related behaviour: token usage tracking and a prompt layout that prefix caching can reuse."""
import asyncio
import logging
from types import SimpleNamespace

from cogs.rpg_system import memory as memory_mod
from cogs.rpg_system import prompts
from cogs.rpg_system.memory import RPGContextManager
from utils import ai_client


# --- Usage tracking ---------------------------------------------------------------

def fake_response(**usage):
    return SimpleNamespace(model="deepseek-flash", usage=SimpleNamespace(**usage) if usage else None)


async def gm_turn():
    """A named call site that awaits throttled_create the way real callers do."""
    async def create():
        return fake_response(prompt_tokens=1000, completion_tokens=200,
                             prompt_cache_hit_tokens=800, prompt_cache_miss_tokens=200)
    return await ai_client.throttled_create(lambda: create())


def test_usage_is_recorded_per_call_site_with_deepseek_cache_fields(caplog):
    ai_client._usage_totals.clear()
    with caplog.at_level(logging.INFO, logger="utils.ai_client"):
        asyncio.run(gm_turn())
        asyncio.run(gm_turn())

    totals = ai_client.usage_summary()["test_prompt_cost.gm_turn"]
    assert totals == {"calls": 2, "prompt": 2000, "completion": 400, "cache_hit": 1600, "cache_miss": 400}
    assert "cache 800/1000 (80%)" in caplog.text


def test_openai_style_cached_tokens_are_understood():
    usage = SimpleNamespace(prompt_tokens=500, completion_tokens=10,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=300))
    assert ai_client._cache_split(usage) == (300, 200)


def test_missing_usage_is_ignored():
    ai_client._usage_totals.clear()
    ai_client.record_usage(fake_response(), "x.y")  # no usage object
    ai_client.record_usage(object(), "x.y")         # not even a response
    assert ai_client.usage_summary() == {}


# --- Prompt layout ------------------------------------------------------------------

def common_prefix_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def test_consecutive_turns_share_rules_lore_and_transcript_as_prefix(monkeypatch):
    mgr = RPGContextManager()
    state = {"hp": 80, "npcs": "Guard"}

    monkeypatch.setattr(memory_mod, "get_local_time", lambda *a, **k: "2026-11-27 10:00 UTC")
    monkeypatch.setattr(mgr, "_format_player_profiles", lambda s: f"Alice HP {state['hp']}/100")
    monkeypatch.setattr(mgr, "_format_world_sheet",
                        lambda tid, inp: (f"NPCs: {state['npcs']} (picked for: {inp})", {}))

    async def no_memories(*a, **k):
        return ["an old memory"]

    monkeypatch.setattr(mgr, "retrieve_relevant_memories", no_memories)

    def system_prompt(history, user_input):
        session = {"thread_id": 1, "owner_id": 5, "lore": "LORE TEXT", "scenario_type": "Fantasy",
                   "turn_history": history}
        block, _ = asyncio.run(mgr.build_context_block(session, user_input))
        return prompts.build_system_prompt(session, block)

    t1 = {"turn_id": 1, "user_name": "Alice", "input": "open the door", "output": "It creaks open."}
    t2 = {"turn_id": 2, "user_name": "Alice", "input": "step inside", "output": "Dust swirls."}

    first = system_prompt([t1], "step inside")
    state.update(hp=60, npcs="Guard, Thief")  # stats and world changed between turns
    second = system_prompt([t1, t2], "look around")

    shared = second[:common_prefix_len(first, second)]
    # Everything that did not change is reused: the fixed rules, the lore and the earlier turn.
    assert "NPC AGENCY" in shared
    assert "LORE TEXT" in shared
    assert "It creaks open." in shared
    # What changes every turn sits after the transcript.
    assert second.index("Dust swirls.") < second.index("Alice HP 60/100") < second.index("Guard, Thief")
