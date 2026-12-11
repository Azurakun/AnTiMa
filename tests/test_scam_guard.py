"""Scam guard: what counts as a scam, and what happens to the account that posted it."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

from cogs import scam_guard_cog as sg
from utils.scam_rules import SCAM, SUSPICIOUS, assess_message


@pytest.mark.parametrize("text", [
    "I am pleased to announce my cryptocurrency casino! I am giving away $2,500 to everyone who registers, "
    "withdraw the bonus immediately. Go to: daoxwin.com",
    "MrBeast is giving away $5000, use the promo code BEAST to claim: https://beast-win.top",
    "Free nitro! Claim it here https://discord-nitro.ru/claim",
    "Steam Giveaway! Claim CSGO skins for free: http://steamcommmunnity.com/roll",
    "50$ gift [steamcommunity.com/gift/9182](https://evil-site.ru/x)",
    "Fr\u200bee ni\u200btro, claim now https://dlscord.gift/abc",
    "I'll help the first 10 people earn $30k within 72 hours. Message me on Telegram",
])
def test_scams_are_caught(text):
    assert assess_message(text).level == SCAM


@pytest.mark.parametrize("text", [
    "I love MrBeast videos, he gave away a free car",
    "anyone want to play steam games tonight?",
    "look at this https://www.youtube.com/watch?v=abc free nitro giveaway scam explained, claim nothing",
    "found this record on https://www.discogs.com/release/1",
    "my steam controller broke, parts: https://ifixit.com/steam",
    "[my channel](https://youtube.com/@me)",
    "is this game free? https://store.steampowered.com/app/1 the gift option is gone, claim it on epic",
    "the first 3 people to the raid get loot",
])
def test_normal_messages_are_left_alone(text):
    assert assess_message(text).level is None


def test_lookalike_link_alone_is_only_suspicious():
    assert assess_message("docs are at https://discordjs.guide").level == SUSPICIOUS


# --- Acting on an account -------------------------------------------------------------

NOW = datetime.now(timezone.utc)
ALL = SimpleNamespace(view_channel=True)
SETTINGS = {"enabled": True, "role_id": 7, "log_channel_id": 99, "delete_minutes": 30}


class Channel:
    def __init__(self, cid, can_clean=True):
        self.id, self.name, self.mention = cid, f"ch{cid}", f"<#{cid}>"
        self.messages, self.can_clean, self.history_calls, self.sent = [], can_clean, 0, []

    @property
    def last_message_id(self):
        return max((m.id for m in self.messages), default=None)

    def permissions_for(self, _):
        return ALL

    async def history(self, after, limit, oldest_first):
        self.history_calls += 1
        if not self.can_clean:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="no"), "no")
        for m in list(self.messages):
            if m.created_at > after:
                yield m

    async def delete_messages(self, messages, reason=None):
        for m in messages:
            self.messages.remove(m)

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class World:
    """A fake server with three chat channels and a log channel."""

    def __init__(self, staff=False, role_fails=False):
        self.channels = [Channel(1), Channel(2), Channel(3)]
        self.log = Channel(99)
        self.role = SimpleNamespace(id=7, mention="<@&7>")
        self.roles_given = []

        async def add_roles(role, reason=None):
            if role_fails:
                raise discord.Forbidden(SimpleNamespace(status=403, reason="no"), "no")
            self.roles_given.append(role)

        self.member = SimpleNamespace(
            id=42, mention="<@42>", add_roles=add_roles,
            guild_permissions=SimpleNamespace(manage_messages=staff, administrator=False))
        self.guild = SimpleNamespace(
            id=5, me=None, text_channels=self.channels, voice_channels=[], stage_channels=[], threads=[],
            get_role=lambda rid: self.role, get_channel=lambda cid: self.log)
        self.cog = sg.ScamGuardCog(SimpleNamespace())

    def post(self, channel, text="", author=None, ago=0, images=0):
        created = NOW - timedelta(minutes=ago)
        m = SimpleNamespace(
            id=discord.utils.time_snowflake(created) + len(channel.messages) + channel.id,
            content=text, guild=self.guild, channel=channel, author=author or self.member, created_at=created,
            jump_url="https://discord.com/x", message_snapshots=[],
            attachments=[SimpleNamespace(size=1000 + i, width=800, height=600) for i in range(images)])

        async def delete():
            channel.messages.remove(m)
        m.delete = delete
        channel.messages.append(m)
        return m

    def inspect(self, message, **extra):
        asyncio.run(self.cog.inspect(message, {**SETTINGS, **extra}))


SCAM_TEXT = "Free nitro! Claim it here https://discord-nitro.ru/claim"


@pytest.fixture(autouse=True)
def no_role_lookup(monkeypatch):
    monkeypatch.setattr(sg, "role_problem", lambda guild, role: "role too high")


def test_scam_gives_role_and_deletes_last_30_minutes_everywhere():
    w = World()
    a, b, c = w.channels
    friend = SimpleNamespace(id=1)
    w.post(b, "hi", ago=10)
    old = w.post(a, "from an hour ago", ago=60)
    other = w.post(b, "someone else", author=friend, ago=5)
    w.post(c, "quiet channel", author=friend, ago=90)

    w.inspect(w.post(a, SCAM_TEXT))

    assert w.roles_given == [w.role]
    assert a.messages == [old] and b.messages == [other]
    assert c.history_calls == 0  # nothing recent there, so no request
    report = w.log.sent[0]
    assert "Deleted 2 message(s)" in report["embed"].description
    assert b"#ch2: hi" in report["file"].fp.read()


def test_screenshot_only_scam_is_caught_on_the_third_channel():
    w = World()
    posts = [w.post(ch, images=4) for ch in w.channels]
    w.inspect(posts[0])
    w.inspect(posts[1])
    assert not w.roles_given
    w.inspect(posts[2])
    assert w.roles_given and all(not ch.messages for ch in w.channels)


def test_same_image_in_one_channel_or_spread_over_time_is_fine():
    w = World()
    for _ in range(4):
        w.inspect(w.post(w.channels[0], images=1))
    for i, ch in enumerate(w.channels):
        w.inspect(w.post(ch, "meme", images=1, ago=20 - i * 5))
    assert not w.roles_given and not w.log.sent


@pytest.mark.parametrize("staff,extra", [(True, {}), (False, {"alert_only": True})])
def test_staff_and_alert_only_mode_are_reported_not_punished(staff, extra):
    w = World(staff=staff)
    m = w.post(w.channels[0], SCAM_TEXT)
    w.inspect(m, **extra)
    w.inspect(m, **extra)
    assert not w.roles_given and w.channels[0].messages == [m]
    assert len(w.log.sent) == 1  # one alert, not one per message


def test_still_deletes_and_explains_when_something_is_not_permitted():
    w = World(role_fails=True)
    w.channels[1].can_clean = False
    w.post(w.channels[1], "stuck", ago=1)
    w.inspect(w.post(w.channels[0], SCAM_TEXT))
    assert not w.channels[0].messages
    text = w.log.sent[0]["embed"].description
    assert "role too high" in text and "<#2>" in text and "Gave them" not in text


def test_posts_made_during_cleanup_are_deleted_too():
    w = World()
    w.cog.handling.add((5, 42))
    w.inspect(w.post(w.channels[0], "another one"))
    assert not w.channels[0].messages and not w.log.sent


def test_commands_register_without_errors():
    async def load():
        bot = discord.ext.commands.Bot("!", intents=discord.Intents.none())
        cog = sg.ScamGuardCog(bot)
        await bot.add_cog(cog)
        return {c.name for c in bot.tree.walk_commands()}, cog.report_menu.to_dict(bot.tree)

    import unittest.mock as mock
    with mock.patch.object(sg, "ai_config_collection", SimpleNamespace(find=lambda q: [])):
        names, menu = asyncio.run(load())
    assert {"scam", "setup", "off", "clear"} <= names
    assert menu["name"] == "Mark as scam"
