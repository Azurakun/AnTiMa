"""Reroll with a hint, a sync that fails, and what the world remembers between turns (scene, languages, fear)."""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from cogs.rpg_system import cog as cog_mod, engine as engine_mod, memory as memory_mod, tools as tools_mod
from cogs.rpg_system import npcs, player_input, prompts, style_check
from cogs.rpg_system.cog import RPGAdventureCog
from cogs.rpg_system.engine import RPGEngine
from cogs.rpg_system.memory import RPGContextManager, turn_text

mongomock = pytest.importorskip("mongomock")
T0 = datetime(2026, 12, 15, 10, 0, 0)
NAMES = ["Azura"]


@pytest.fixture
def db(monkeypatch):
    client = mongomock.MongoClient().db
    for mod in (memory_mod, cog_mod, engine_mod, tools_mod):
        for name, col in (("rpg_sessions_collection", client.sessions), ("rpg_world_state_collection", client.world),
                          ("rpg_inventory_collection", client.inv), ("rpg_vector_memory_collection", client.vec)):
            monkeypatch.setattr(mod, name, col, raising=False)
        monkeypatch.setattr(mod, "RPGLogger", SimpleNamespace(log=lambda *a, **k: None, broadcast=_none), raising=False)
    return client


async def _none(*a, **k):
    return None


def turn(n):
    return {"turn_id": n, "user_name": "azura", "input": f"azura: act {n}", "output": f"reply {n}",
            "timestamp": T0 + timedelta(minutes=n), "user_message_id": 100 + n, "bot_message_id": [200 + n],
            "world_snapshot": {"npcs": {}, "story_log": []}}


def seed(db, first, last, **extra):
    db.sessions.insert_one({"thread_id": 1, "owner_id": 7, "total_turns": last, "campaign_log": [],
                            "turn_history": [turn(i) for i in range(first, last + 1)], **extra})
    db.world.insert_one({"thread_id": 1, "npcs": {"Mia": {"name": "Mia"}}, "story_log": []})


class Channel:
    id = 1

    async def fetch_message(self, mid):
        return SimpleNamespace(delete=_none)


def rig():
    mem = RPGContextManager()
    eng = RPGEngine(SimpleNamespace(loop=None, user=SimpleNamespace(id=1)), memory_manager=mem)
    cog = RPGAdventureCog.__new__(RPGAdventureCog)
    cog.bot, cog.engine, cog.memory_manager, cog._own_deletes = eng.bot, eng, mem, set()
    said = []

    async def followup(text, **k):
        said.append(text)

    who = SimpleNamespace(user=SimpleNamespace(id=7, name="azura"), channel=Channel(),
                          followup=SimpleNamespace(send=followup))
    return cog, eng, mem, who, said


def click(cog, who, message_id, method, *args):
    who.message = SimpleNamespace(id=message_id, embeds=[], components=[])
    return getattr(cog, method)(who, *args)


def story_rig(db, replies):
    """The real engine with the AI replaced: each reply is a text, or an error to raise. Returns the thread's messages
    as {id: (text, button labels)} too."""
    cog, eng, mem, who, said = rig()
    shown = who.channel.shown = {}

    def put(mid, embed, view):
        shown[mid] = (embed.description, [c.label for c in view.children])

    def message(mid):
        async def edit(embed=None, view=None):
            text = embed.description if embed else shown[mid][0]
            shown[mid] = (text, [c.label for c in view.children])

        async def delete():
            shown.pop(mid, None)
        return SimpleNamespace(id=mid, edit=edit, delete=delete)

    async def send(content=None, embed=None, view=None):
        mid = 1000 + len(shown) + len(said) + send.count
        send.count += 1
        if embed:
            put(mid, embed, view)
        else:
            said.append(content)
        return message(mid)

    send.count = 0

    async def fetch(mid):
        return message(mid)

    who.channel.send, who.channel.fetch_message, who.channel.get_partial_message = send, fetch, message
    who.user.display_name = "Azura"
    eng.bot.user.avatar = SimpleNamespace(url="https://x/y.png")

    async def turn_locked(channel, prompt, user, is_reroll, message_id, hint="", rejected=""):
        text = replies.pop(0)
        if isinstance(text, BaseException):
            if isinstance(text, asyncio.CancelledError):
                raise text  # the bot is being stopped
            return  # the real one reports the error itself and saves nothing
        n = db.sessions.find_one()["total_turns"] + 1
        ids = await eng._send_narrative(channel, text, [], n, [f"Do {text}"])
        mem.save_turn(1, "azura", prompt, text, user_message_id=message_id, bot_message_id=ids, current_turn_id=n, actions=[f"Do {text}"])
        db.world.update_one({"thread_id": 1}, {"$set": {"npcs": {text: {"name": text}}}})
        if text != "unread":
            await mem.snapshot_world_state(1, n)

    eng._process_turn_locked = turn_locked
    read = []
    eng.start_scribe = lambda thread, scene, *a, **k: read.append((scene, k["snapshot_turn"]))
    return cog, who, said, shown, read


def newest(db):
    last = db.sessions.find_one()["turn_history"][-1]
    return last["output"], last["bot_message_id"][-1], list(db.world.find_one()["npcs"])


def test_reroll_passes_the_hint_keeps_the_dice_and_survives_a_double_click(db):
    seed(db, 1, 3)
    cog, who, said, shown, _ = story_rig(db, ["second"])
    eng, inner, calls = cog.engine, cog.engine._process_turn_locked, []

    async def run(channel, prompt, user, is_reroll, message_id, hint="", rejected=""):
        calls.append((prompt, user.id, is_reroll, message_id, hint, rejected, dict(eng.active_sessions[1])))
        await inner(channel, prompt, user, is_reroll, message_id)

    eng._process_turn_locked = run
    eng.active_sessions[1] = {"last_roll_result": "Roll: 2"}

    async def clicks():
        await asyncio.gather(click(cog, who, 203, "reroll_turn", "less talk"), click(cog, who, 203, "reroll_turn", ""))

    asyncio.run(clicks())
    assert calls == [("azura: act 3", 7, True, 103, "less talk", "reply 3", {"last_roll_result": "Roll: 2"})]
    assert [t["turn_id"] for t in db.sessions.find_one()["turn_history"]] == [1, 2, 3]
    assert "newest reply" in said[0]
    line = prompts.reroll_line("less talk", "reply 3")
    assert "less talk" in line and "reply 3" in line and "less talk" not in prompts.reroll_line()


def test_going_back_to_an_older_version_also_after_a_restart(db):
    seed(db, 1, 3)
    db.sessions.update_one({}, {"$set": {"turn_history.2.world_snapshot.npcs": {"first": {}}}})
    cog, who, said, shown, _ = story_rig(db, ["second", "third"])
    asyncio.run(click(cog, who, 203, "reroll_turn"))
    asyncio.run(click(cog, who, newest(db)[1], "reroll_turn"))
    mid = newest(db)[1]
    assert shown == {mid: ("third", ["Do third", "Previous", "3/3", "Next", "Reroll"])}

    old_messages = who.channel
    cog, who, said, _, _ = story_rig(db, ["next"])  # a new bot: nothing left in memory
    fresh, who.channel = who.channel, old_messages
    asyncio.run(click(cog, who, mid, "switch_version", -1))
    assert newest(db) == ("second", mid, ["second"]) and shown[mid] == ("second", ["Do second", "Previous", "2/3", "Next", "Reroll"])
    asyncio.run(click(cog, who, mid, "switch_version", -1))
    asyncio.run(click(cog, who, mid, "switch_version", -1))  # already at the first one
    assert newest(db) == ("reply 3", mid, ["first"]) and "no other version" in said[-1]
    asyncio.run(click(cog, who, mid, "switch_version", 1))
    session = db.sessions.find_one()
    assert newest(db)[0] == "second" and session["total_turns"] == 3 and len(session["turn_history"]) == 3

    # Going on from here makes it final. The suggested action works after a restart too.
    asyncio.run(click(cog, who, mid, "choose_action", "rpg_action_0"))
    session = db.sessions.find_one()
    assert [t["output"] for t in session["turn_history"]] == ["reply 1", "reply 2", "second", "next"]
    assert session["turn_history"][-1]["input"] == "azura: Do second" and not session["reply_versions"]
    asyncio.run(click(cog, who, mid, "switch_version", 1))
    assert "newest reply" in said[-1] and newest(db)[0] == "next"


def test_only_the_last_five_versions_are_kept_and_others_cannot_click(db):
    seed(db, 1, 1)
    cog, who, said, shown, _ = story_rig(db, list("abcdef"))
    for _ in range(6):
        asyncio.run(click(cog, who, newest(db)[1], "reroll_turn"))
    assert [i["output"] for i in db.sessions.find_one()["reply_versions"]["items"]] == list("bcdef") and len(shown) == 1
    who.user.id = 8
    asyncio.run(click(cog, who, newest(db)[1], "switch_version", -1))
    assert newest(db)[0] == "f" and "Only the adventure's player" in said[-1]


def test_a_failed_or_interrupted_reroll_keeps_the_old_reply(db):
    seed(db, 1, 3, ooc_rules=[{"rule": "no magic", "turn_id": 3}])
    before = db.sessions.find_one()["turn_history"]
    cog, who, said, _, _ = story_rig(db, [RuntimeError("402"), asyncio.CancelledError(), "second"])
    asyncio.run(click(cog, who, 203, "reroll_turn"))
    after = db.sessions.find_one()
    assert after["turn_history"] == before and after["ooc_rules"] and after["total_turns"] == 3 and "kept" in said[-1]

    async def stopped():
        with pytest.raises(asyncio.CancelledError):
            await click(cog, who, 203, "reroll_turn")

    asyncio.run(stopped())
    assert len(db.sessions.find_one()["turn_history"]) == 2  # stopped half-way
    asyncio.run(click(cog, who, 203, "reroll_turn"))  # the next click finds the reply back in the story
    assert newest(db)[0] == "second" and [i["output"] for i in db.sessions.find_one()["reply_versions"]["items"]] == ["reply 3", "second"]


def test_a_version_rerolled_before_its_notes_were_written_is_read_when_chosen(db):
    seed(db, 1, 1)
    cog, who, _, _, read = story_rig(db, ["unread", "third"])
    for _ in range(2):
        asyncio.run(click(cog, who, newest(db)[1], "reroll_turn"))
    asyncio.run(click(cog, who, newest(db)[1], "switch_version", -1))
    assert newest(db)[0] == "unread" and newest(db)[2] == []  # not the other version's people
    assert len(read) == 1 and "unread" in read[0][0] and read[0][1] == 1


def test_story_buttons_never_expire_and_survive_a_restart():
    from cogs.rpg_system.ui import StoryView

    async def ids():
        full = StoryView(["-"] * 5, shown=1, total=3)  # what the cog registers at startup
        some = StoryView(["Open the door", "x" * 100], shown=0, total=2)
        assert full.is_persistent() and some.timeout is None and len(some.children[1].label) == 80
        assert [c.disabled for c in some.children[2:]] == [True, True, False, False]
        assert [c.custom_id for c in StoryView().children] == ["rpg_reroll_btn"]
        return {c.custom_id for c in full.children}, {c.custom_id for c in some.children}

    full, some = asyncio.run(ids())
    assert some < full and "rpg_action_4" in full


def test_a_failed_sync_leaves_story_and_world_alone(db, monkeypatch):
    seed(db, 1, 3)
    _, eng, _, _, _ = rig()

    async def fail(*a, **k):
        raise RuntimeError("402: more credits")

    monkeypatch.setattr(engine_mod, "throttled_create", fail)
    monkeypatch.setattr(engine_mod, "get_client",
                        lambda: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None))))

    def msg(i, bot, text):
        return SimpleNamespace(id=i, author=SimpleNamespace(bot=bot, id=1 if bot else 7, name="azura"), content=text,
                               embeds=[], created_at=T0.astimezone())

    class Thread(Channel):
        async def history(self, **k):
            for m in (msg(1, False, "I look around"), msg(2, True, "Mia nods.")):
                yield m

    with pytest.raises(RuntimeError, match="left as they were"):
        asyncio.run(eng.sync_session(Thread(), SimpleNamespace(edit=_none)))
    assert "Mia" in db.world.find_one()["npcs"] and len(db.sessions.find_one()["turn_history"]) == 3


def test_removing_every_live_turn_keeps_older_summaries(db):
    seed(db, 6, 8)
    db.vec.insert_one({"thread_id": 1, "timestamp": T0 + timedelta(hours=2), "metadata": {"max_turn_id": 5}})
    db.vec.insert_one({"thread_id": 1, "timestamp": T0 + timedelta(hours=2), "metadata": {"max_turn_id": 7}})
    mem = RPGContextManager()
    _, cutoff, _ = mem.remove_turns(1, {6, 7, 8})
    asyncio.run(mem.purge_memories(1, cutoff, from_turn_id=5))
    assert [d["metadata"]["max_turn_id"] for d in db.vec.find()] == [5]


def test_tools_close_entries_and_places_and_set_the_clock(db):
    db.world.insert_one({"thread_id": 1})
    tools_mod.manage_story_log("1", "The debt", "Pay by Friday")
    tools_mod.manage_story_log("1", "the debt", "Paid", "resolved")
    assert [(e["note"], e["status"]) for e in db.world.find_one()["story_log"]] == [("Paid", "resolved")]
    tools_mod.update_world_entity("1", "location", "Harbour", status="active")
    tools_mod.update_world_entity("1", "location", "Inn", status="active")
    assert {k: v["status"] for k, v in db.world.find_one()["locations"].items()} == {"Harbour": "background", "Inn": "active"}
    _, eng, _, _, _ = rig()
    out = asyncio.run(eng._execute_tool(Channel(), "update_environment",
                                        {"thread_id": "1", "time_str": "dusk", "weather": "rain"}, True, False, {}))
    assert "Error" not in out and db.world.find_one()["environment"] == {"time": "dusk", "weather": "rain"}


def test_scene_card_and_language_barrier_reach_the_narrator(db):
    db.world.insert_one({"thread_id": 1})
    tools_mod.update_world_entity("1", "npc", "Mia", status="active", name_known=False, descriptor="the baker's girl",
                                  languages=["Common"], fear=8)
    tools_mod.update_world_entity("1", "npc", "Urk", status="active", name_known=True, languages=["Orcish"])
    tools_mod.update_scene("1", people=[{"name": "Mia", "position": "by the oven", "condition": "ankle chained"}, "junk"],
                           left="two orcs ran north", time="night")
    text = npcs.scene_block(db.world.find_one(), "Azura")
    assert "the baker's girl: by the oven; ankle chained" in text and "two orcs ran north" in text
    assert "the baker's girl and Urk share no language" in text and "Mia" not in text
    tools_mod.update_world_entity("1", "npc", "Urk", languages=["Orcish", "Common"])
    assert "share no language" not in npcs.scene_block(db.world.find_one(), "Azura")
    # Fear moves slowly unless an event explains it.
    tools_mod.update_world_entity("1", "npc", "Mia", fear=1)
    assert db.world.find_one()["npcs"]["Mia"]["attributes"]["fear"] == 6
    tools_mod.update_world_entity("1", "npc", "Mia", fear=1, fear_reason="her mother walked in")
    assert db.world.find_one()["npcs"]["Mia"]["attributes"]["fear"] == 1


def test_merging_keeps_the_old_bond_and_drops_a_bond_with_oneself():
    keep = {"name": "Ayaka", "attributes": {"relationship": 5, "bonds": {"the girl": {"tie": "stranger"}}}}
    dup = {"name": "the girl", "attributes": {"relationship": 80, "relationship_base": 80, "bonds": {"Yuki": {"tie": "friend"}}}}
    attrs = npcs.merge_docs(keep, dup)["attributes"]
    assert attrs["relationship"] == 85 and list(attrs["bonds"]) == ["Yuki"]
    assert npcs.relationship_value("Neutral") == 0 and npcs.relationship_label("Friendly") == "Friendly"


@pytest.mark.parametrize("wrote,shown", [
    ('"i dont want to go to highschool today"', '"I don\'t want to go to high school today,"'),
    ('"おはよう"', '"おはよう,"'), ('"Доброе утро"', '"Доброе утро,"')])
def test_the_players_own_words_are_never_cut(wrote, shown):
    story = "The kettle hissed on the stove while Yuki kicked her heels. " * 8 + f"\n\n{shown} Azura said.\n\nShe turned."
    assert style_check.strip_player_lines(story, "azura: " + wrote, NAMES) == story
    assert style_check._player_lines(story, 'azura: "good night"', NAMES)


def test_an_early_question_does_not_eat_the_reply():
    fight = '"What the hell are you?" the guard barked at me.\n\n' + "\n\n".join(["He swung and the blade bit deep into the post."] * 12)
    assert style_check.cut_after_question(fight, "azura: I dodge", NAMES) == fight


REPLY = ('"Release her," I said.\n\nThe guard laughed until the others joined in, then kicked the bucket over. ' + "Water ran under the door. " * 10
         + '\n\n"Fine," he said. "Take her and go."\n\nHe stepped back. He watched me, waiting.')


def test_repeated_openings_and_waiting_endings_are_removed():
    out = style_check.trim_waiting_ending(style_check.strip_echo_opening(REPLY, 'azura: "Release her."', NAMES))
    assert out.startswith("The guard laughed") and out.endswith("He stepped back.")
    assert "waiting" in style_check.ending_kinds(REPLY)
    short = '"Go," she said.\n\nShe waited.'
    assert style_check.trim_waiting_ending(short) == short
    kinds = [t["kind"] for t in style_check.find_tells('"Release her?" The guard laughed.\n\nHe waited.', 'azura: "Release her."')]
    assert {"echoed player", "waiting ending"} <= set(kinds)
    tasted = [t["kind"] for t in style_check.find_tells('"By force." He rolled the word around. "Go on, then."', 'azura: "I take it by force."')]
    assert "echoed player" in tasted
    asked = [t["kind"] for t in style_check.find_tells('"Fifty? For that?" she said.', 'azura: "Fifty for that."')]
    assert "echoed player" not in asked


def test_the_model_reads_cleaned_history_but_the_story_is_untouched():
    t = {"user_name": "azura", "input": 'azura: "Release her."', "output": REPLY}
    assert "waiting" not in turn_text(t, NAMES) and t["output"] == REPLY
    for text in ("You are the DM. **SCENARIO:** x", prompts.ADVENTURE_START.format(scenario_name="x", lore="y", mechanics="")):
        assert turn_text({"user_name": "System", "input": text, "output": "I woke up."}) == "[DM]: I woke up."


def test_silence_and_steps_ignore_the_discord_name():
    for text in ("wait", "...", "I say nothing."):
        assert player_input.is_silent("azura4678: " + text)
    for text in ('"Release her."', "ok", "I wait for him to leave and take the keys"):
        assert not player_input.is_silent("azura4678: " + text)
    assert not player_input.is_silent("")  # only an OOC note
    chain = 'azura: "Good." I take the keys, free the girl and take her with me'
    assert player_input.count_steps(chain) == 3 and "carry out all of them" in RPGEngine._pacing(chain)


def test_world_card_is_written_once_and_a_failure_does_not_stop_the_turn(db, monkeypatch):
    seed(db, 1, 1)
    _, eng, _, _, _ = rig()
    calls = []

    async def answer(fn):
        calls.append(1)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Money: copper bits."))])

    monkeypatch.setattr(engine_mod, "throttled_create", answer)
    for _ in range(2):
        asyncio.run(eng._ensure_world_card(1, db.sessions.find_one()))
    assert len(calls) == 1 and db.sessions.find_one()["world_card"] == "Money: copper bits."

    async def fail(fn):
        raise RuntimeError("down")

    monkeypatch.setattr(engine_mod, "throttled_create", fail)
    session = {}
    asyncio.run(eng._ensure_world_card(1, session))
    assert session == {}


def test_a_new_turn_waits_for_the_last_scenes_notes(db):
    _, eng, _, _, _ = rig()
    order = []

    class Quiet(Channel):
        async def send(self, *a, **k):
            return SimpleNamespace(edit=_none, delete=_none)

    async def go():
        async def notes():
            await asyncio.sleep(0.02)
            order.append("notes")
        eng.scribe_tasks[1] = {asyncio.ensure_future(notes()): 1}
        await eng._process_turn_locked(Quiet(), "azura: hi", None, False, None)  # no story here, so it stops after waiting
        order.append("turn")

    asyncio.run(go())
    assert order == ["notes", "turn"]


def test_people_known_only_by_a_description_keep_it_and_empty_hands_are_left_out(db):
    def shown(name):
        return npcs.display_name({"name": name, "attributes": {"name_known": False}})

    assert shown("the chained girl") == "the chained girl" and shown("The principal") == "The principal"
    assert shown("Tola") == "an unnamed stranger"
    seed(db, 1, 1)
    tools_mod.update_scene("1", people=[{"name": "Tola", "position": "on the ground", "holding": "Nothing"}])
    assert db.world.find_one({"thread_id": 1})["scene"]["people"] == [{"name": "Tola", "position": "on the ground"}]


def test_the_scribe_is_asked_again_for_people_it_left_out(db, monkeypatch):
    seed(db, 1, 1)
    cog, eng, *_ = rig()

    def call(tool, **args):
        return SimpleNamespace(function=SimpleNamespace(name=tool, arguments=json.dumps(args)))

    def person(name):
        return call("update_world_entity", category="npc", name=name, status="active", age="13")

    scene = call("update_scene", people=[{"name": n, "position": "here"} for n in ("Azura", "Tola", "the girl")])
    people, asked = [[person("Tola")], [person("the girl")]], []

    async def create(model, messages, tools, tool_choice):
        asked.append(messages[0]["content"])
        calls = [scene] if tools[0]["function"]["name"] == "update_scene" else people.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls))])

    async def direct(fn):
        return await fn()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(engine_mod, "get_client", lambda: client)
    monkeypatch.setattr(engine_mod, "throttled_create", direct)
    assert asyncio.run(eng._run_scribe(1, "a scene", "Azura Nakamoto"))
    world = db.world.find_one({"thread_id": 1})
    assert {"Tola", "the girl"} <= set(world["npcs"]) and len(world["scene"]["people"]) == 3
    assert len(asked) == 3 and "Tola, the girl" in asked[1] and "so far for this scene: Tola." in asked[2]
