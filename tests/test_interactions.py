"""The dashboard counts only AnTiMa <-> member messages. Uses fake collections, no MongoDB."""
import asyncio
from types import SimpleNamespace

import pytest

from utils import interactions as mod


class FakeColl:
    def __init__(self):
        self.docs = {}

    def insert_one(self, doc):
        self.docs[doc["_id"]] = dict(doc)

    def update_one(self, query, update, upsert=False):
        _id = query["_id"]
        if _id not in self.docs:
            if not upsert:
                return
            self.docs[_id] = {"_id": _id, **update.get("$setOnInsert", {})}
        doc = self.docs[_id]
        for k, v in update.get("$set", {}).items():
            doc[k] = v
        for k, v in update.get("$inc", {}).items():
            doc[k] = doc.get(k, 0) + v


@pytest.fixture
def colls(monkeypatch):
    c = SimpleNamespace(events=FakeColl(), users=FakeColl(), daily=FakeColl())
    monkeypatch.setattr(mod, "interaction_events_collection", c.events)
    monkeypatch.setattr(mod, "interaction_users_collection", c.users)
    monkeypatch.setattr(mod, "bot_message_daily_collection", c.daily)
    return c


GUILD = SimpleNamespace(id=1, name="Cafe")
CHANNEL = SimpleNamespace(id=10, name="general", guild=GUILD)


def member(uid, name):
    return SimpleNamespace(id=uid, name=name, display_name=name.title(), display_avatar=None,
                           created_at=None, joined_at=None)


def bot_msg(mid, channel=CHANNEL, reply_to=None, interaction_user=None):
    ref = SimpleNamespace(resolved=SimpleNamespace(author=reply_to)) if reply_to else None
    meta = SimpleNamespace(user=interaction_user) if interaction_user else None
    return SimpleNamespace(id=mid, channel=channel, guild=channel.guild, reference=ref, interaction_metadata=meta)


def run(coro_fn):
    async def go():
        tracker = mod.InteractionTracker()
        await coro_fn(tracker)
        await tracker.flush()
    asyncio.run(go())


def test_only_answered_member_messages_and_bot_replies_are_counted(colls):
    alice = member(100, "alice")

    async def scenario(t):
        # Members chatting to each other produce no begin() call, so nothing is recorded.
        t.begin(CHANNEL, [(alice, 1)], "chat", "direct")
        t.on_bot_message(bot_msg(1))
        t.on_bot_message(bot_msg(2))

    run(scenario)
    (ev,) = colls.events.docs.values()
    assert (ev["user_msgs"], ev["bot_msgs"], ev["feature"]) == (1, 2, "chat")
    assert ev["first_reply_ms"] is not None
    user = colls.users.docs["100"]
    assert (user["user_msgs"], user["bot_msgs"], user["exchanges"]) == (1, 2, 1)
    assert user["first_source"]["guild_name"] == "Cafe" and user["first_source"]["channel_name"] == "general"
    assert colls.daily.docs[next(iter(colls.daily.docs))]["to_members"] == 2


def test_bot_messages_outside_a_conversation_are_other(colls):
    async def scenario(t):
        t.on_bot_message(bot_msg(1))  # e.g. a welcome message

    run(scenario)
    assert not colls.events.docs and not colls.users.docs
    (day,) = colls.daily.docs.values()
    assert day["sent"] == 1 and day.get("to_members", 0) == 0


def test_reply_goes_to_the_member_it_answers(colls):
    alice, bob = member(100, "alice"), member(200, "bob")

    async def scenario(t):
        t.begin(CHANNEL, [(alice, 1)], "chat", "direct")
        t.begin(CHANNEL, [(bob, 1)], "chat", "direct")
        t.on_bot_message(bot_msg(1, reply_to=alice))
        t.on_bot_message(bot_msg(2, interaction_user=bob))

    run(scenario)
    assert colls.users.docs["100"]["bot_msgs"] == 1
    assert colls.users.docs["200"]["bot_msgs"] == 1


def test_deleted_status_message_is_taken_back(colls):
    alice = member(100, "alice")

    async def scenario(t):
        t.begin(CHANNEL, [(alice, 1)], "rpg", "turn")
        t.on_bot_message(bot_msg(1))  # "Reading campaign history..."
        t.on_bot_message(bot_msg(2))  # the narrative
        t.on_bot_message_deleted(1)

    run(scenario)
    (ev,) = colls.events.docs.values()
    assert ev["bot_msgs"] == 1
    assert colls.users.docs["100"]["bot_msgs"] == 1


def test_private_command_reply_counts_once(colls):
    alice = member(100, "alice")

    async def scenario(t):
        t.begin(CHANNEL, [(alice, 0)], "command", "command", actions=1, command="rpg quick", locale="id")
        t.command_finished(CHANNEL, alice)   # ephemeral reply: Discord sends no message event
        t.command_finished(CHANNEL, alice)   # never counted twice

    run(scenario)
    (ev,) = colls.events.docs.values()
    assert (ev["actions"], ev["bot_msgs"], ev["command"]) == (1, 1, "rpg quick")
    assert colls.users.docs["100"]["locale"] == "id"


def test_group_reply_credits_everyone_in_the_batch(colls):
    alice, bob = member(100, "alice"), member(200, "bob")

    async def scenario(t):
        t.begin(CHANNEL, [(alice, 2), (bob, 1)], "chat_group", "group")
        t.on_bot_message(bot_msg(1))

    run(scenario)
    assert colls.users.docs["100"]["user_msgs"] == 2 and colls.users.docs["100"]["bot_msgs"] == 1
    assert colls.users.docs["200"]["user_msgs"] == 1 and colls.users.docs["200"]["bot_msgs"] == 1
