# cogs/ai_chat/proactive_chat.py
"""When AnTiMa starts talking by herself: to a whole channel, to one person there, or in someone's DMs."""
import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

import discord

from utils.db import antima_mind_collection, antima_people_collection
from utils.interactions import tracker
from utils.timezone_manager import get_local_datetime

from . import memory_handler as memory, mind, prompts

logger = logging.getLogger(__name__)

ACTIVE_DAYS = 14             # only people she talked with this recently
DM_EVERY_HOURS = (4, 9)      # how often she may think of writing to someone in private


async def _recent_words(channel, user, limit_channels=8) -> str:
    """What this member said lately in other channels that everyone in this channel can read too."""
    found = []
    channels = [c for c in channel.guild.text_channels
                if c.id != channel.id and c.last_message_id and c.permissions_for(channel.guild.me).read_messages
                and memory.everyone_can_read(c, channel)]
    for c in random.sample(channels, min(limit_channels, len(channels))):
        try:
            async for m in c.history(limit=15, after=datetime.now(timezone.utc) - timedelta(minutes=45), oldest_first=False):
                if m.author.id == user.id and m.clean_content:
                    found.append(f'in #{c.name}: "{m.clean_content[:100]}"')
                    break
        except discord.HTTPException:
            continue
    return "; ".join(found)


async def start_chat(cog, channel, user=None, config=None) -> bool:
    """She writes first. user=None talks to everyone in the channel."""
    from .response_handler import speak, speaker, _talk_lines
    try:
        place = memory.place_of(channel, user)
        speakers = [await speaker(user)] if user else []
        in_server = place.id != memory.DM
        if user:
            task = prompts.START_ONE.format(name=user.display_name, activities=prompts.ACTIVITIES if in_server else prompts.DM_ACTIVITIES,
                                            ping=f"Start with [MENTION: {user.display_name}]. " if in_server else "")
            words = await _recent_words(channel, user) if in_server else ""
            if words:
                task += f"\nWhat they said here lately: {words}"
            tracker.begin(channel, [(user, 0)], "proactive", "proactive")
        else:
            task = prompts.START_ALL.format(activities=prompts.ACTIVITIES)
        sent, _ = await speak(cog, channel, place, config or {}, speakers, [], task=task, must_ping=user if in_server else None)
        if sent and user:
            await mind.started_with(user.id)
        if sent:
            cog.note_talk(channel, place, _talk_lines([], cog.bot.user, sent), False)
        return bool(sent)
    except discord.Forbidden:  # closed DMs or no permission: don't try this person again
        if user:
            await mind.started_with(user.id, given_up=True)
        return False
    except Exception:
        logger.exception("Could not start a chat")
        return False


async def _candidates(place_id: int) -> list[dict]:
    """People she talked with in this place lately and may write to now."""
    since = mind.utcnow() - timedelta(days=ACTIVE_DAYS)
    docs = await asyncio.to_thread(lambda: list(antima_people_collection.find({f"places.{place_id}.at": {"$gte": since}})))
    out = []
    for d in docs:
        if mind.may_start_with(d) and mind.replies_left(d, now := await asyncio.to_thread(get_local_datetime, d["_id"])) > 0 \
                and not mind.is_quiet_hour(now.hour):
            out.append(d)
    return out


async def start_in_server(cog, guild, channel, config) -> bool:
    """Talks to everyone or to one person. Says nothing if her own last message there is still unanswered."""
    testing = config.get("chat_frequency") == "testing"
    if not testing:
        last = [m async for m in channel.history(limit=1)]
        if last and last[0].author == cog.bot.user:
            return False
    members = [m for m in (guild.get_member(d["_id"]) for d in await _candidates(guild.id))
               if m and not m.bot and channel.permissions_for(m).read_messages]
    user = random.choice(members) if members and random.random() < 0.5 else None
    return await start_chat(cog, channel, user, config)


async def maybe_start_dm(cog) -> None:
    """Every few hours, at most one message, only to someone who wrote to her in private before."""
    now = mind.utcnow()
    doc = await asyncio.to_thread(antima_mind_collection.find_one, {"_id": "dm_schedule"})
    if doc and mind._aware(doc["next"]) > now:
        return
    following = now + timedelta(hours=random.uniform(*DM_EVERY_HOURS))
    await asyncio.to_thread(antima_mind_collection.update_one, {"_id": "dm_schedule"}, {"$set": {"next": following}}, upsert=True)
    people = await _candidates(memory.DM) if doc else []  # the very first time it only makes the schedule
    user = cog.bot.get_user(random.choice(people)["_id"]) if people else None
    if user:  # None: they no longer share a server with her
        await start_chat(cog, user.dm_channel or await user.create_dm(), user)
