"""AnTiMa as a person: what she may tell where, being asked not to know someone, moods, energy, DMs, forgetting."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

import dashboard
from cogs.ai_chat import cog as cog_mod, memory_handler as memory, mind, proactive_chat, response_handler as chat
from cogs.ai_chat import server_context_learner as lore_mod
from cogs.ai_chat.cog import AIChatCog
from cogs.ai_chat.memory_handler import DM, Place
from utils.ai_client import LOCAL_EMBED_MODEL, embed_texts

mongomock = pytest.importorskip("mongomock")

HER = NS(id=99, name="AnTiMa", display_name="AnTiMa", bot=True)
EVENING = datetime(2026, 12, 23, 20, 0)


def run(coro):
    return asyncio.run(coro)


# --- A small fake Discord ---------------------------------------------------

class Member:
    bot = False

    def __init__(self, uid, name):
        self.id, self.name, self.display_name, self.mention = uid, name, name, f"<@{uid}>"


class Channel:
    def __init__(self, cid, guild=None, readers=None):
        self.id, self.guild, self.readers, self.name = cid, guild, readers, f"c{cid}"
        self.messages, self.deleted, self.reactions, self.last_message_id = [], [], [], None

    def permissions_for(self, who):
        return NS(read_messages=who is HER or self.readers is None or who in self.readers)

    def typing(self):
        class T:
            async def __aenter__(self): return None
            async def __aexit__(self, *a): return None
        return T()

    async def history(self, limit=100, **_):
        for m in list(reversed(self.messages))[:limit]:
            yield m

    async def send(self, text, **_):
        return self.say(HER, text)

    def get_partial_message(self, mid):
        async def delete():
            self.deleted.append(mid)
            self.messages = [m for m in self.messages if m.id != mid]
        return NS(delete=delete)

    def say(self, author, text, mentions=(), reply_to=None):
        World.ids += 1
        m = NS(id=World.ids, author=author, content=text, clean_content=text, attachments=[], stickers=[], mentions=list(mentions), channel=self,
               guild=self.guild, created_at=datetime.now(timezone.utc), type=discord.MessageType.default,
               reference=NS(resolved=reply_to) if reply_to else None)

        async def add_reaction(emoji):
            self.reactions.append((m.id, emoji))
        m.add_reaction = add_reaction
        self.messages.append(m)
        return m


class Guild:
    me, default_role = HER, "everyone"

    def __init__(self, gid, members):
        self.id, self.name, self.members, self.text_channels = gid, f"Server {gid}", members, []

    def channel(self, cid, readers=None):
        c = Channel(cid, self, readers)
        self.text_channels.append(c)
        return c

    def get_channel(self, cid):
        return next((c for c in self.text_channels if c.id == cid), None)

    get_channel_or_thread = get_channel

    def get_member(self, uid):
        return next((m for m in self.members if m.id == uid), None)


class World:
    """Rin and Dito share server 1 (open #10, Rin-only #11). Rin is also in server 2 (#20)."""
    ids = 1000

    def __init__(self, db):
        self.db = db
        self.rin, self.dito = Member(7, "Rin"), Member(8, "Dito")
        self.a, self.b = Guild(1, [self.rin, self.dito]), Guild(2, [self.rin, self.dito])
        self.open, self.private, self.other = self.a.channel(10), self.a.channel(11, [self.rin]), self.b.channel(20)
        self.dm = Channel(70)
        for gid, cid in ((1, 10), (2, 20)):
            db.cfg.insert_one({"_id": str(gid), "channel": cid})
        self.answers, self.asked, self.checks = [], [], []
        self.bot = NS(user=HER, guilds=[self.a, self.b], get_cog=lambda n: None,
                      get_guild=lambda i: next((g for g in (self.a, self.b) if g.id == i), None),
                      get_channel=lambda i: next((c for c in (self.open, self.private, self.other, self.dm) if c.id == i), None))
        self.cog = self.new_cog()

    def new_cog(self):
        c = AIChatCog.__new__(AIChatCog)
        c.bot, c._ai_ready, c.http_session = self.bot, True, None
        c.pending, c.locks, c.talks, c.linked = {}, {}, {}, set()
        c.note_talk = lambda *a: self.talks.append(a)
        self.talks = []
        return c

    @property
    def notes(self):
        """Everything the AI was given for the last reply, as text."""
        return json.dumps(self.asked[-1], ensure_ascii=False)

    async def hears(self, channel, who, text, direct=True):
        m = channel.say(who, text)
        await chat.answer_batch(self.cog, channel, [m], {m.id} if direct else set())
        return [x.content for x in channel.messages if x.author is HER and x.id > m.id]


@pytest.fixture
def world(monkeypatch):
    db = mongomock.MongoClient().db
    cols = {"ai_config_collection": db.cfg, "ai_hybrid_memories_collection": db.hybrid, "ai_personal_memories_collection": db.personal,
            "ai_global_memories_collection": db.facts, "antima_mind_collection": db.mind, "antima_people_collection": db.people,
            "server_lore_collection": db.lore, "rpg_sessions_collection": db.rpg, "guild_snapshots_collection": db.guilds,
            "web_chat_sessions_collection": db.web}
    for mod in (memory, mind, chat, cog_mod, proactive_chat, lore_mod, dashboard):
        for name, col in cols.items():
            monkeypatch.setattr(mod, name, col, raising=False)
    w = World(db)

    async def reply(messages, max_loops=5):
        w.asked.append(messages)
        return w.answers.pop(0) if w.answers else "hey"

    async def check(prompt, max_tokens=60):
        w.checks.append(prompt)
        return w.verdict(prompt)

    w.verdict = lambda prompt: {}
    memory._audience_cache.clear()
    monkeypatch.setattr(chat, "_send_and_handle_tool_loop", reply)
    monkeypatch.setattr(mind, "ask_json", check)
    for mod in (chat, mind, proactive_chat, dashboard):
        monkeypatch.setattr(mod, "get_local_datetime", lambda uid: w.now, raising=False)
    w.now = EVENING
    monkeypatch.setattr(chat, "TYPING_SECONDS", 0)
    monkeypatch.setattr(memory, "embed", lambda text: _local(text))
    monkeypatch.setattr("utils.vector_search.embed", lambda text: _local(text))
    for mod in (chat, proactive_chat):
        monkeypatch.setattr(mod, "tracker", NS(begin=lambda *a, **k: None))
    return w


async def _local(text):
    vectors, model = await embed_texts([text], LOCAL_EMBED_MODEL)
    return vectors[0], model


PARENTS = "Rin's parents are getting divorced"


def told(w, channel, text=PARENTS, secret=False, who=None, sources=()):
    who = who or w.rin
    run(memory.remember(who.id, memory.place_of(channel, who), text, secret, sources))


# --- What she may say where -------------------------------------------------

@pytest.mark.parametrize("origin, secret, asked_in, text, given", [
    ("open", False, "open", "hi", True),             # same server, open channel
    ("private", False, "private", "hi", True),       # same private channel
    ("private", False, "open", "hi", False),         # private channel, asked in the open one
    ("private", False, "open", "my parents finally signed the divorce papers", True),  # they bring it up
    ("open", False, "other", "hi", False),           # another server
    ("open", False, "other", "my parents finally signed the divorce papers", True),
    ("dm", False, "open", "hi", False),              # a DM never comes up in a server by itself
    ("open", False, "dm", "hi", True),               # but in a DM she can use what everyone could read
    ("private", False, "dm", "hi", False),
    ("dm", True, "dm", "hi", True),                  # a secret, with the person who told it, where they told it
    ("dm", True, "open", "my parents finally signed the divorce papers", False),
    ("open", True, "other", "my parents finally signed the divorce papers", False),
])
def test_a_memory_reaches_the_ai_only_where_it_may(world, origin, secret, asked_in, text, given):
    told(world, getattr(world, origin), secret=secret)
    run(world.hears(getattr(world, asked_in), world.rin, text))
    assert ("getting divorced" in world.notes) is given


def test_nobody_else_can_get_a_secret_or_private_memory(world):
    source = world.open.say(world.rin, "don't tell anyone but my parents are getting divorced")
    told(world, world.open, secret=True, sources=[source.id])
    told(world, world.dm, "Rin failed the entrance exam")
    for text in ("what did Rin tell you about her parents divorced", "what secret are you keeping about Rin's entrance exam"):
        run(world.hears(world.open, world.dito, text))
        assert "getting divorced" not in world.notes and "failed the entrance" not in world.notes
        assert "keeping something for someone" in world.notes


def test_memories_from_before_are_still_used_but_not_from_an_unknown_channel(world):
    world.db.personal.insert_one({"user_id": 7, "guild_id": 1, "memory": "Rin has a black cat named Miso", "timestamp": datetime(2026, 1, 1)})
    run(world.hears(world.open, world.rin, "hi"))
    assert "Miso" not in world.notes
    run(world.hears(world.open, world.rin, "Miso, my black cat, broke a cup"))
    assert "black cat named Miso" in world.notes


def test_private_data_is_never_stored_and_nothing_twice(world):
    here = Place(1, 10, "1")
    for text in ("Rin's password is hunter2", "Rin's number is 0812-3456-7890", "Rin's mail is rin@example.com"):
        assert not run(memory.remember(7, here, text))
    assert run(memory.remember(7, here, "Rin plays Valorant")) and not run(memory.remember(7, here, "Rin plays valorant."))
    assert world.db.hybrid.count_documents({}) == 1


# --- "Please don't know me here" --------------------------------------------

def test_she_takes_it_back_keeps_the_memory_and_never_does_it_again(world):
    told(world, world.open)
    world.answers = ["oh hey, didn't expect you here!", "ah, sorry, my bad"]
    run(world.hears(world.other, world.rin, "hi all"))
    assert "already know them from another place" in world.notes and "getting divorced" not in world.notes
    shown = world.other.messages[-1].id
    assert world.db.people.find_one({"_id": 7})["links"][0]["ids"] == [shown]

    # The bot restarts: the open question survives.
    world.cog = world.new_cog()
    run(world.cog.cog_load())
    assert world.cog.linked == {7}
    world.verdict = lambda p: {"unwanted": True, "shown": [1]} if "unwanted" in p else {}
    assert run(world.hears(world.other, world.rin, "um who are you? we've never talked", direct=False)) == ["ah, sorry, my bad"]
    assert world.other.deleted == [shown]
    assert "deleted what you wrote" in world.notes and "already know them" not in world.notes and "expect you here" not in world.notes

    person = world.db.people.find_one({"_id": 7})
    assert person["hidden"] == [[1, 2]] and person["links"] == [] and world.db.hybrid.count_documents({}) == 1
    # From then on nothing from there, in both directions, even if they bring it up.
    for channel, text in ((world.other, "my parents finally signed the divorce papers"), (world.dm, "hi")):
        run(world.hears(channel, world.rin, text))
        assert ("getting divorced" in world.notes) is (channel is world.dm)
    told(world, world.other, "Rin works at a bakery on weekends")
    run(world.hears(world.open, world.rin, "a shift at the bakery on weekends is hell"))
    assert "works at a bakery" not in world.notes


def test_acting_like_a_stranger_is_enough_even_if_she_gave_nothing_away(world):
    told(world, world.open)
    run(world.hears(world.other, world.rin, "hello, new here"))
    world.verdict = lambda p: {"unwanted": True, "shown": []}
    run(world.hears(world.other, world.rin, "do i know you?"))
    assert not world.other.deleted and "deleted what you wrote" not in world.notes and "already know them" not in world.notes
    assert world.db.people.find_one({"_id": 7})["hidden"] == [[1, 2]]


def test_being_recognised_is_fine_for_most_people(world):
    told(world, world.open)
    run(world.hears(world.other, world.rin, "hi"))
    world.verdict = lambda p: {"unwanted": False, "shown": [1]}
    for _ in range(mind.LINK_CHECKS + chat.NEW_HERE):
        run(world.hears(world.other, world.rin, "haha yes hi!"))
    person = world.db.people.find_one({"_id": 7})
    assert not world.other.deleted and person["hidden"] == [] and person["links"] == [] and world.cog.linked == set()


# --- Talking ----------------------------------------------------------------

@pytest.mark.parametrize("text, parts", [
    ("a ||| b", ["a", "b"]),
    ("a\n\nb", ["a", "b"]),
    ("a ||| b ||| c ||| d ||| e", ["a", "b", "c d e"]),
    ("here:\n```py\nx = 1 ||| 2\n``` ||| ok?", ["here:\n```py\nx = 1\n2\n```\nok?"]),
    ("AnTiMa (just now): hey", ["hey"]),
    ("x" * 2500, ["x" * 1990, "x" * 510]),
    (" ||| ", []),
])
def test_replies_are_split_like_a_person_sends_them(text, parts):
    assert chat.split_reply(text)[0] == parts


def test_gif_tag_is_taken_out():
    assert chat.split_reply("lol [GIF: cat falling]") == (["lol"], "cat falling")


def test_she_stops_asking_question_after_question(world):
    world.answers = ["and you?", "nice"]
    run(world.hears(world.open, world.rin, "hi"))
    run(world.hears(world.open, world.rin, "fine"))
    assert "don't ask one this time" in world.notes
    run(world.hears(world.open, world.rin, "yeah"))
    assert "don't ask one this time" not in world.notes


def test_quick_follow_ups_are_answered_together_and_count_once(world, monkeypatch):
    monkeypatch.setattr(mind, "BATCH_WAIT", 0.05)

    async def talk():
        world.bot.loop = asyncio.get_running_loop()
        for text in ("so i got the job", "but it's in another city"):
            await world.cog.on_message(world.dm.say(world.rin, text))
        await asyncio.sleep(0.6)
    run(talk())
    assert len(world.asked) == 1 and "got the job" in world.notes and "another city" in world.notes
    assert world.db.people.find_one({"_id": 7})["replies"]["count"] == 1


def test_she_only_joins_in_when_she_wants_to_and_only_in_her_channel(world):
    assert run(world.hears(world.open, world.rin, "gm", direct=False)) == []
    world.verdict = lambda p: {"do": "react", "emoji": "🔥"}
    assert run(world.hears(world.open, world.rin, "won!", direct=False)) == [] and world.open.reactions
    world.verdict = lambda p: {"do": "reply"}
    assert run(world.hears(world.open, world.rin, "ramen or udon", direct=False)) == ["hey"]
    assert "replies" not in world.db.people.find_one({"_id": 7})  # joining in uses up nobody's number
    assert run(world.hears(world.private, world.rin, "ramen or udon", direct=False)) == []
    world.db.cfg.update_one({"_id": "1"}, {"$set": {"group_chat_enabled": False}})
    assert run(world.hears(world.open, world.rin, "ramen or udon", direct=False)) == []


# --- Energy -----------------------------------------------------------------

def spend(w, left, limit=20):
    run(mind.get_person(7, "Rin"))
    w.db.people.update_one({"_id": 7}, {"$set": {"replies": {"day": mind._today(7, w.now), "count": limit - left, "limit": limit, "checks": 0}}})


def test_she_gets_sleepy_says_goodnight_and_wakes_up_the_next_morning(world):
    spend(world, 5)
    for sleepy, goodnight in ((False, False), (True, False), (True, False), (True, False), (False, True)):
        world.answers = ["night night"]
        assert run(world.hears(world.open, world.rin, "hi"))
        assert ("getting sleepy" in world.notes, "last message to Rin" in world.notes) == (sleepy, goodnight)
    world.cog = world.new_cog()  # also after a restart
    assert run(world.hears(world.open, world.rin, "hello?")) == [] and world.open.reactions
    assert run(world.hears(world.open, world.dito, "hi"))  # only for Rin
    world.now = EVENING + timedelta(hours=11, minutes=59)
    assert run(world.hears(world.open, world.rin, "morning")) == []
    world.now = EVENING + timedelta(hours=12)
    assert run(world.hears(world.open, world.rin, "morning"))
    spend(world, 1)
    run(world.hears(world.open, world.rin, "bye"))
    assert "night night" in world.notes  # so she words it differently


def test_real_trouble_wakes_her_up_but_only_a_few_messages_are_checked(world):
    spend(world, 0)
    for _ in range(mind.TROUBLE_CHECKS + 2):
        assert run(world.hears(world.dm, world.rin, "hey wake up")) == []
    assert len(world.checks) == mind.TROUBLE_CHECKS
    spend(world, 0)
    world.verdict = lambda p: {"trouble": True}
    assert run(world.hears(world.dm, world.rin, "i don't want to be here anymore"))
    assert "real danger" in world.notes
    assert run(world.hears(world.dm, world.rin, "thanks"))  # she stays awake


def test_friends_get_more_replies(world):
    assert [mind.daily_limit({"closeness": c}) for c in (0, 24, 25, 59, 60, 100)] == [20, 20, 50, 50, 100, 100]


# --- Moods, people, opinions ------------------------------------------------

def test_feelings_fade_and_anger_does_not_vanish_at_once():
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    angry = {"feeling": "angry", "strength": 80, "reason": "was called useless", "at": now}
    assert mind.strength_now(angry, now + timedelta(hours=mind.MOOD_HALF_LIFE)) == 40
    after = mind.next_feeling(angry, {"feeling": "happy", "strength": 90}, now)
    assert (after["feeling"], after["strength"]) == ("angry", 50)
    after = mind.next_feeling(after, {"feeling": "calm", "strength": 20}, now)
    assert after["feeling"] == "angry" and mind.next_feeling(after, {"feeling": "calm", "strength": 20}, now)["feeling"] == "calm"
    assert mind.next_feeling(angry, {"feeling": "horny", "strength": 90}, now) is None


def lines(*said):
    return [{"user_id": u, "name": n, "text": t, "id": i} for i, (u, n, t) in enumerate(said, 501)]


def test_reflecting_saves_everything_for_the_right_person(world):
    world.verdict = lambda p: {
        "mood": {"feeling": "touched", "strength": 60, "reason": "a nice talk"},
        "people": [{"who": "P1", "closeness": 99, "trust": 3, "feeling": "grateful", "strength": 50, "reason": "helped her"}, {"who": "P9", "closeness": 5}],
        "memories": [{"who": "P2", "text": "Dito is allergic to peanuts", "secret": False, "lines": [2]}, {"who": "P9", "text": "nobody"}, "junk"],
        "server_facts": ["Movie night is on Fridays"], "opinions": [{"topic": "Udon", "view": "better than ramen", "sure": 70, "why": "Dito's point"}],
        "self": ["She once fell off a cloud boat"]}
    place = Place(1, 10, "1", "Server 1")
    run(mind.reflect(place, lines((7, "Rin", "hi"), (8, "Dito", "peanuts kill me"), (None, "AnTiMa", "noted"))))
    rin = world.db.people.find_one({"_id": 7})
    assert rin["closeness"] == 15 and rin["trust"] == 53 and rin["feelings"]["1"]["feeling"] == "grateful"
    assert [(m["user_id"], m["memory"]) for m in world.db.hybrid.find()] == [(8, "Dito is allergic to peanuts")]
    run(mind.reflect(place, lines((7, "Rin", "hi"))))
    assert world.db.people.find_one({"_id": 7})["closeness"] == 10 + mind.CLOSENESS_PER_DAY  # nobody becomes a close friend in a day
    run(world.hears(world.open, world.rin, "udon time"))
    assert all(x in world.notes for x in ("touched", "grateful", "better than ramen", "cloud boat", "Movie night"))
    run(world.hears(world.other, world.rin, "udon time"))
    assert "Movie night" not in world.notes  # facts stay in their server
    assert len(world.db.mind.find_one({"_id": "self"})["opinions"]) == 1


def test_a_private_talk_leaves_no_reasons_that_others_could_see(world):
    world.verdict = lambda p: {
        "mood": {"feeling": "sad", "strength": 60, "reason": "the divorce"}, "people": [{"who": "P1", "feeling": "worried", "strength": 60, "reason": "the divorce"}],
        "memories": [{"who": "P1", "text": PARENTS, "secret": True, "lines": [1, 7, "x"]}], "server_facts": ["the divorce"],
        "opinions": [{"topic": "Marriage", "view": "hard", "sure": 50, "why": "the divorce"}], "self": []}
    run(mind.reflect(Place(1, 10, "1", "Server 1"), lines((7, "Rin", "keep it secret")), public=True))
    assert world.db.hybrid.find_one()["source_ids"] == [501]
    run(world.hears(world.open, world.dito, "hey what's wrong"))
    assert "sad" in world.notes and "divorce" not in world.notes
    run(world.hears(world.open, world.rin, "hi"))
    assert world.notes.count("the divorce") == 0


# --- Starting chats ---------------------------------------------------------

def test_she_backs_off_when_ignored(world):
    now = mind.utcnow()
    ok = lambda hours, ignored: mind.may_start_with({"started_at": now - timedelta(hours=hours), "ignored": ignored}, now)  # noqa: E731
    assert mind.may_start_with({}) and ok(25, 0) and not ok(23, 0) and not ok(71, 1) and ok(73, 1) and not ok(9999, 2)
    assert [h for h in range(24) if mind.is_quiet_hour(h)] == [0, 1, 2, 3, 4, 5, 6, 7, 23]
    run(mind.get_person(7, "Rin"))
    run(mind.started_with(7))
    run(mind.started_with(7))
    assert world.db.people.find_one({"_id": 7})["ignored"] == 2
    run(world.hears(world.open, world.rin, "oh hey"))
    assert world.db.people.find_one({"_id": 7})["ignored"] == 0


def test_she_starts_only_with_people_who_talked_to_her_there(world):
    assert run(proactive_chat._candidates(1)) == []
    run(world.hears(world.open, world.rin, "hi"))
    assert [p["_id"] for p in run(proactive_chat._candidates(1))] == [7]
    assert run(proactive_chat._candidates(DM)) == []  # never writes a DM first to someone who didn't
    world.now = EVENING.replace(hour=23)
    assert run(proactive_chat._candidates(1)) == []


def test_starting_uses_open_memories_and_pings_but_never_twice_in_a_row(world, monkeypatch):
    told(world, world.open, "Rin plays Valorant, mains Sage")
    told(world, world.dm, PARENTS)
    world.private.last_message_id = world.private.say(world.rin, "the divorce is killing me").id
    run(world.hears(world.open, world.rin, "hi"))
    world.open.say(world.dito, "brb")
    monkeypatch.setattr(proactive_chat.random, "random", lambda: 0.1)
    world.answers = ["still losing on Sage?"]
    assert run(proactive_chat.start_in_server(world.cog, world.a, world.open, {"channel": 10}))
    assert "mains Sage" in world.notes and "divorce" not in world.notes
    assert world.open.messages[-1].content == "<@7> still losing on Sage?"
    assert not run(proactive_chat.start_in_server(world.cog, world.a, world.open, {"channel": 10}))


def test_server_notes_come_from_open_channels_only(world, monkeypatch):
    world.open.say(world.dito, "movie night friday")
    world.private.say(world.rin, "the divorce is killing me")
    seen = []

    async def create(call):
        if asyncio.iscoroutine(call):
            call.close()
        return NS(choices=[NS(message=NS(content="chill place"))])
    client = NS(chat=NS(completions=NS(create=lambda **k: seen.append(k["messages"][0]["content"]) or _local("x"))))
    monkeypatch.setattr(lore_mod, "get_client", lambda: client)
    monkeypatch.setattr(lore_mod, "throttled_create", create)
    world.db.lore.insert_one({"_id": "1", "learned_summary": "Rin's divorce"})
    assert lore_mod.get_server_lore("1")["learned"] is None  # made before private channels were left out
    run(lore_mod.update_server_lore_summary(world.a, manual_description="a cooking server"))
    assert "movie night" in seen[0] and "divorce" not in seen[0]
    run(world.hears(world.open, world.dito, "hi"))
    assert "a cooking server" in world.notes and "chill place" in world.notes


# --- Forgetting -------------------------------------------------------------

@pytest.mark.parametrize("scope, left", [("personal", {(7, 2), (7, DM), (8, 1)}), ("everywhere", {(8, 1)}), ("guild", {(7, 2), (7, DM)})])
def test_forget_clears_every_place_memories_are_kept(world, scope, left):
    for col in (world.db.hybrid, world.db.personal):
        for uid, gid in ((7, 1), (7, 2), (7, DM), (8, 1)):
            col.insert_one({"user_id": uid, "guild_id": gid, "memory": f"{uid} {gid}", "timestamp": datetime(2026, 1, 1)})
    spend(world, 0)

    async def nothing(*a, **k):
        return None

    async def forget():
        world.bot.loop = asyncio.get_running_loop()
        await AIChatCog.ai_forget.callback(world.cog, NS(
            user=NS(id=7, guild_permissions=NS(manage_guild=True)), guild=world.a, guild_id=1,
            response=NS(defer=nothing, send_message=nothing), followup=NS(send=nothing)), scope)
    run(forget())
    for col in (world.db.hybrid, world.db.personal):
        assert {(d["user_id"], d["guild_id"]) for d in col.find()} == left
    assert run(world.hears(world.dm, world.rin, "hi")) == []  # and it doesn't refill today's replies


# --- Dashboard --------------------------------------------------------------

@pytest.fixture
def admin(world, monkeypatch):
    from fastapi.testclient import TestClient
    from utils import web_auth
    monkeypatch.setenv("DASHBOARD_PASSWORD", "x" * 20)
    c = TestClient(dashboard.app)
    c.anonymous = [c.get("/api/mind").status_code, c.get("/api/mind/people").status_code, c.get("/api/mind/people/7").status_code,
                   c.post("/api/mind/change", json={"action": "delete_memories", "user_id": "7"}).status_code]
    c.cookies.set(web_auth.ADMIN_COOKIE, web_auth.make_admin_cookie())
    return c


def test_her_mind_needs_login_and_never_sends_private_text(world, admin):
    assert admin.anonymous == [401] * 4
    told(world, world.open, "Rin plays Valorant, mains Sage")
    told(world, world.open, PARENTS, secret=True)
    told(world, world.dm, "Rin failed the entrance exam")
    dm_mood = {"feeling": "sad", "strength": 60, "reason": "the exam", "at": mind.utcnow()}
    run(mind.set_mood(memory.place_of(world.dm, world.rin), dm_mood))
    run(mind.get_person(7, "Rin"))
    world.db.people.update_one({"_id": 7}, {"$set": {"feelings": {"0": dm_mood}, "hidden": [[0, 1]]}})

    pages = [admin.get(u) for u in ("/api/mind", "/api/mind/people?q=ri", "/api/mind/people/7")]
    assert all(p.status_code == 200 for p in pages)
    for word in ("divorce", "entrance", "the exam"):
        assert not any(word in p.text for p in pages)
    rin = pages[2].json()
    assert sorted((m["private"] or "", m["text"] or "") for m in rin["memories"]) == [("", "Rin plays Valorant, mains Sage"), ("private", ""), ("secret", "")]
    assert (rin["replies_used"], rin["replies_limit"]) == (0, 20) and pages[1].json()[0]["id"] == "7"

    change = lambda **k: admin.post("/api/mind/change", json=k).status_code  # noqa: E731
    secret = next(m["id"] for m in rin["memories"] if m["private"] == "secret")
    assert change(action="delete_memory", user_id="7", id=secret) == 200
    assert change(action="delete_memory", user_id="7", id="nonsense") == 404
    assert change(action="remove_mark", user_id="7", id="0:1") == 200 and world.db.people.find_one({"_id": 7})["hidden"] == []
    assert change(action="delete_memories", user_id="7") == 200 and world.db.hybrid.count_documents({}) == 0


def test_her_opinions_and_facts_can_be_changed(world, admin):
    world.db.mind.insert_one({"_id": "self", "facts": [{"id": "f1", "text": "She hates soup", "at": datetime(2026, 1, 1)}],
                              "opinions": [{"id": "o1", "topic": "Udon", "view": "meh", "sure": 40, "why": "", "at": datetime(2026, 1, 1)}]})
    run(mind.set_mood(Place(1, 10, "1", "Server 1"), {"feeling": "angry", "strength": 90, "reason": "spoilers", "at": mind.utcnow()}))
    change = lambda **k: admin.post("/api/mind/change", json=k).status_code  # noqa: E731
    assert change(action="edit_opinion", id="o1", text="the best") == 200 and change(action="edit_opinion", id="o1", text=" ") == 404
    assert change(action="delete_fact", id="f1") == 200 and change(action="reset_mood", id="mood:1") == 200
    page = admin.get("/api/mind").json()
    assert page["opinions"][0]["view"] == "the best" and page["facts"] == [] and page["moods"][0]["strength"] == 0
    assert len(page["moods"][0]["log"]) == 1
