# utils/interactions.py
"""
Counts real conversations between AnTiMa and members, for the dashboard.

Only messages that are part of an exchange with AnTiMa are counted: a member's
message that AnTiMa answers (a mention, a reply, a chat it joins, an RPG turn),
a command or button a member uses, and the messages AnTiMa sends back. Members
talking to each other are never counted.

How it works:
- A feature that is about to answer a member calls `tracker.begin(...)`. That
  records an "exchange" (one row in interaction_events) and marks the channel
  as having a live conversation with that member.
- Every message AnTiMa posts goes through `tracker.on_bot_message`. It is
  credited to the member it replies to (reply reference or interaction), or else
  to the live conversation in that channel. Messages with no conversation
  (welcome messages, logs, scam reports) count as "other" bot messages.
- If AnTiMa deletes a message soon after sending it (status messages such as
  "Reading campaign history..."), the credit is taken back.

Database writes run in order on one background worker so a reply never waits
on MongoDB.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from bson import ObjectId

from utils.db import (
    bot_message_daily_collection,
    interaction_events_collection,
    interaction_users_collection,
)

logger = logging.getLogger(__name__)

CONVERSATION_IDLE_SECONDS = 300   # A conversation ends after this long without a bot message
RECENT_BOT_MESSAGES = 2000        # Bot messages remembered so a quick delete can be undone

# Feature keys shown on the dashboard.
FEATURES = {
    "chat": "AI chat",
    "chat_group": "Group chat",
    "proactive": "AnTiMa started a chat",
    "rpg": "RPG turn",
    "rpg_setup": "RPG setup",
    "command": "Slash command",
    "button": "Button",
    "web_chat": "Web chat",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def day_key(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d")


def _place(channel):
    """(source, guild, channel) for a Discord channel."""
    guild = getattr(channel, "guild", None)
    return ("server" if guild else "dm"), guild, channel


def user_fields(user, guild=None) -> dict:
    """Profile fields kept for a member."""
    avatar = getattr(user, "display_avatar", None)
    fields = {
        "name": getattr(user, "name", None) or str(user),
        "display_name": getattr(user, "display_name", None) or getattr(user, "name", None),
        "avatar_url": str(avatar.url) if avatar else None,
        "account_created": getattr(user, "created_at", None),
    }
    if fields["account_created"] is not None:
        fields["account_created"] = fields["account_created"].replace(tzinfo=None)
    return fields


def event_doc(*, ts, source, guild_id, guild_name, channel_id, channel_name, user_id, user,
              feature, trigger, user_msgs, actions, command=None) -> dict:
    return {
        "ts": ts, "day": day_key(ts), "hour": ts.hour, "source": source,
        "guild_id": guild_id, "guild_name": guild_name,
        "channel_id": channel_id, "channel_name": channel_name,
        "user_id": user_id, "user_name": user.get("name"), "display_name": user.get("display_name"),
        "feature": feature, "trigger": trigger, "command": command,
        "user_msgs": user_msgs, "actions": actions, "bot_msgs": 0, "first_reply_ms": None,
    }


def user_update(*, ts, source, guild_id, guild_name, channel_name, feature, user, user_msgs, actions,
                joined_at=None, locale=None) -> dict:
    """The upsert for a member's summary row when an exchange starts."""
    first_source = {"source": source, "guild_id": guild_id, "guild_name": guild_name,
                    "channel_name": channel_name, "feature": feature}
    update = {
        "$setOnInsert": {"first_seen": ts, "first_source": first_source},
        "$set": {
            **{k: v for k, v in user.items() if v is not None},
            "last_seen": ts, "last_source": first_source,
        },
        "$inc": {"user_msgs": user_msgs, "actions": actions, "exchanges": 1, f"features.{feature}": 1},
    }
    if guild_id:
        update["$set"][f"guilds.{guild_id}.name"] = guild_name
        update["$set"][f"guilds.{guild_id}.last_seen"] = ts
        update["$inc"][f"guilds.{guild_id}.exchanges"] = 1
        if joined_at is not None:
            update["$set"][f"guilds.{guild_id}.joined_at"] = joined_at.replace(tzinfo=None)
    if locale:
        update["$set"]["locale"] = locale
    return update


@dataclass
class _Exchange:
    event_id: ObjectId
    user_id: str
    started: float
    replied: bool = False
    bot_msgs: int = 0


@dataclass
class _Conversation:
    exchanges: dict[str, _Exchange] = field(default_factory=dict)  # user_id -> exchange
    expires: float = 0.0


class InteractionTracker:
    def __init__(self):
        self._active: dict[int, _Conversation] = {}
        self._recent: OrderedDict[int, tuple[list[tuple[ObjectId, str]], str, str | None]] = OrderedDict()
        self._queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self.bot_user_id: int | None = None

    # --- write queue ---

    def _submit(self, fn) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._queue is None or self._worker is None or self._worker.done():
            self._queue = asyncio.Queue()
            self._worker = loop.create_task(self._run())
        self._queue.put_nowait(fn)

    async def _run(self):
        while True:
            fn = await self._queue.get()
            try:
                await asyncio.to_thread(fn)
            except Exception as e:
                logger.warning(f"Interaction tracking write failed: {e}")

    async def flush(self):
        """Waits until queued writes are done (used by tests)."""
        if self._queue is not None:
            while not self._queue.empty():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

    # --- recording ---

    def _prune(self, now: float):
        for cid in [c for c, conv in self._active.items() if conv.expires < now]:
            del self._active[cid]

    def begin(self, channel, members, feature: str, trigger: str = "", *,
              actions: int = 0, command: str | None = None, locale: str | None = None) -> None:
        """
        Starts an exchange between AnTiMa and each member in `members`, in `channel`.
        `members` is a list of (member, number_of_their_messages) pairs; use 0 messages
        when AnTiMa starts the conversation or the member clicked/used a command.
        """
        try:
            now = time.monotonic()
            self._prune(now)
            ts = utcnow()
            source, guild, chan = _place(channel)
            guild_id = str(guild.id) if guild else None
            guild_name = guild.name if guild else None
            channel_id = str(chan.id)
            channel_name = getattr(chan, "name", None) or "Direct message"
            conv = self._active.setdefault(chan.id, _Conversation())
            conv.expires = now + CONVERSATION_IDLE_SECONDS

            for member, n in members:
                uid = str(member.id)
                profile = user_fields(member, guild)
                ev = event_doc(ts=ts, source=source, guild_id=guild_id, guild_name=guild_name,
                               channel_id=channel_id, channel_name=channel_name, user_id=uid, user=profile,
                               feature=feature, trigger=trigger, user_msgs=n, actions=actions, command=command)
                ev["_id"] = ObjectId()
                conv.exchanges[uid] = _Exchange(ev["_id"], uid, now)
                upd = user_update(ts=ts, source=source, guild_id=guild_id, guild_name=guild_name,
                                  channel_name=channel_name, feature=feature, user=profile, user_msgs=n,
                                  actions=actions, joined_at=getattr(member, "joined_at", None), locale=locale)

                def write(ev=ev, uid=uid, upd=upd):
                    interaction_events_collection.insert_one(ev)
                    interaction_users_collection.update_one({"_id": uid}, upd, upsert=True)
                self._submit(write)
        except Exception as e:
            logger.warning(f"Interaction tracking failed: {e}")

    def note_locale(self, user, locale) -> None:
        """Saves a member's Discord language (Discord only shares it on interactions)."""
        if not locale:
            return
        uid, loc = str(user.id), str(locale)
        self._submit(lambda: interaction_users_collection.update_one({"_id": uid}, {"$set": {"locale": loc}}))

    def _targets(self, message, conv: _Conversation | None) -> list[_Exchange]:
        if conv is None:
            return []
        meta = getattr(message, "interaction_metadata", None)
        target = getattr(getattr(meta, "user", None), "id", None)
        if target is None:
            ref = getattr(message, "reference", None)
            resolved = getattr(ref, "resolved", None) if ref else None
            target = getattr(getattr(resolved, "author", None), "id", None)
        if target is not None and str(target) in conv.exchanges:
            return [conv.exchanges[str(target)]]
        if meta is not None:
            return []  # a reply to someone's command who has no live exchange here
        return list(conv.exchanges.values())

    def on_bot_message(self, message) -> None:
        """Credits a message AnTiMa just sent."""
        try:
            now = time.monotonic()
            self._prune(now)
            ts = utcnow()
            guild = getattr(message, "guild", None)
            guild_id = str(guild.id) if guild else None
            conv = self._active.get(message.channel.id)
            targets = self._targets(message, conv)
            if conv is not None and targets:
                conv.expires = now + CONVERSATION_IDLE_SECONDS

            credits = []
            first_reply = {}
            for ex in targets:
                ex.bot_msgs += 1
                credits.append((ex.event_id, ex.user_id))
                if not ex.replied:
                    ex.replied = True
                    first_reply[ex.event_id] = int((now - ex.started) * 1000)

            day = day_key(ts)
            self._recent[message.id] = (credits, day, guild_id)
            while len(self._recent) > RECENT_BOT_MESSAGES:
                self._recent.popitem(last=False)

            self._submit(lambda: self._write_bot_message(credits, first_reply, day, guild_id,
                                                         guild.name if guild else None, +1))
        except Exception as e:
            logger.warning(f"Bot message tracking failed: {e}")

    def on_bot_message_deleted(self, message_id: int) -> None:
        """Takes back the credit for a bot message AnTiMa deleted soon after sending."""
        entry = self._recent.pop(message_id, None)
        if not entry:
            return
        credits, day, guild_id = entry
        for conv in self._active.values():
            for ex in conv.exchanges.values():
                if any(ex.event_id == eid for eid, _ in credits):
                    ex.bot_msgs = max(0, ex.bot_msgs - 1)
        self._submit(lambda: self._write_bot_message(credits, {}, day, guild_id, None, -1))

    def command_finished(self, channel, user) -> None:
        """A command's reply may be private (ephemeral), which Discord never shows as a message.
        Count one reply for it if no visible reply was seen."""
        conv = self._active.get(getattr(channel, "id", None))
        ex = conv.exchanges.get(str(user.id)) if conv else None
        if ex is None or ex.bot_msgs:
            return
        ex.bot_msgs = 1
        eid, uid = ex.event_id, ex.user_id

        def write():
            interaction_events_collection.update_one({"_id": eid}, {"$inc": {"bot_msgs": 1}})
            interaction_users_collection.update_one({"_id": uid}, {"$inc": {"bot_msgs": 1}})
        self._submit(write)

    @staticmethod
    def _write_bot_message(credits, first_reply, day, guild_id, guild_name, sign):
        key = f"{day}:{guild_id or 'dm'}"
        inc = {"sent": sign}
        if credits:
            inc["to_members"] = sign
        update = {"$inc": inc, "$setOnInsert": {"day": day, "guild_id": guild_id}}
        if guild_name:
            update["$set"] = {"guild_name": guild_name}
        bot_message_daily_collection.update_one({"_id": key}, update, upsert=True)
        for eid, uid in credits:
            ev_update = {"$inc": {"bot_msgs": sign}}
            if eid in first_reply:
                ev_update["$set"] = {"first_reply_ms": first_reply[eid]}
            interaction_events_collection.update_one({"_id": eid}, ev_update)
            interaction_users_collection.update_one({"_id": uid}, {"$inc": {"bot_msgs": sign}})


tracker = InteractionTracker()


def record_web_exchange(user_id: int, user_name: str, user_msgs: int, bot_msgs: int,
                        reply_ms: int | None = None, locale: str | None = None) -> None:
    """Records one web-chat exchange (dashboard process, synchronous)."""
    ts = utcnow()
    uid = f"web:{user_id}"
    profile = {"name": user_name, "display_name": user_name, "avatar_url": None, "account_created": None}
    ev = event_doc(ts=ts, source="web", guild_id=None, guild_name=None, channel_id=None,
                   channel_name="Web chat", user_id=uid, user=profile, feature="web_chat",
                   trigger="web", user_msgs=user_msgs, actions=0)
    ev["bot_msgs"] = bot_msgs
    ev["first_reply_ms"] = reply_ms
    interaction_events_collection.insert_one(ev)
    upd = user_update(ts=ts, source="web", guild_id=None, guild_name=None, channel_name="Web chat",
                      feature="web_chat", user=profile, user_msgs=user_msgs, actions=0, locale=locale)
    upd["$inc"]["bot_msgs"] = bot_msgs
    upd["$set"]["is_web"] = True
    interaction_users_collection.update_one({"_id": uid}, upd, upsert=True)
