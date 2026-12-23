# cogs/ai_chat/memory_handler.py
"""What AnTiMa remembers about people, and where she may use it.

Every memory keeps the place it came from. `recall` decides in code which memories reach the AI, so
nobody can talk her into telling something: what she must not say is never in her prompt.
- told in a channel everyone reading along can also read: she may use it
- told in a DM, a more private channel or another server: only when that member brings it up
- a secret: only with that member, in the place they told it
- the two places are marked "not known here" for that member: not at all
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher

import discord
from pymongo.errors import BulkWriteError

from utils.ai_client import LOCAL_EMBED_MODEL, embed
from utils.db import (
    ai_global_memories_collection, ai_hybrid_memories_collection, ai_personal_memories_collection
)
from utils.vector_search import rank_documents

logger = logging.getLogger(__name__)

DM = 0            # guild_id of memories from private messages
WEB = 999999      # guild_id of memories from the dashboard's web chat
MAX_CANDIDATES = 300
# How alike a message and a memory must be before the member counts as having brought it up.
# Measured per embedding model: unrelated messages stay below, real mentions above.
BROUGHT_UP = {"gemini-embedding-001": 0.62, "text-embedding-3-small": 0.45, LOCAL_EMBED_MODEL: 0.35}

# Never stored, whatever the AI says: passwords, email addresses, long numbers (phone, ID, card).
_PRIVATE_RE = re.compile(r"\b(password|passcode|pass ?phrase|pin code|kata sandi|sandi|otp|api key|token)\b|\S+@\S+\.\w+|(?:\d[\s.-]?){8,}",
                         re.IGNORECASE)


# --- Places ----------------------------------------------------------------

@dataclass(frozen=True)
class Place:
    id: int            # server id, DM or WEB
    channel_id: int
    mood_key: str
    name: str = ""

    @property
    def one_to_one(self) -> bool:
        return self.id in (DM, WEB)


def place_of(channel, user) -> Place:
    guild = getattr(channel, "guild", None)
    if guild is None:
        return Place(DM, channel.id, f"dm-{user.id}", "private messages")
    return Place(guild.id, channel.id, str(guild.id), guild.name)


_audience_cache: dict[tuple[int, int], tuple[float, bool]] = {}


def everyone_can_read(origin, here) -> bool:
    """Can everyone who reads `here` also read `origin`? Then nothing said in origin is news to them.
    shortcut: checks every member (cached 10 minutes), compare roles instead for servers above ~10,000 members."""
    if origin.id == here.id:
        return True
    if isinstance(origin, discord.Thread):
        if origin.is_private():
            return False
        origin = origin.parent
    if isinstance(here, discord.Thread):
        here = here.parent
    if origin is None or here is None:
        return False
    if origin.id == here.id:
        return True
    key, now = (origin.id, here.id), time.monotonic()
    cached = _audience_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    ok = all(origin.permissions_for(m).read_messages for m in here.guild.members
             if not m.bot and here.permissions_for(m).read_messages)
    if len(_audience_cache) > 5000:
        _audience_cache.clear()
    _audience_cache[key] = (now + 600, ok)
    return ok


def is_open(channel, chat_channel=None) -> bool:
    """A channel the whole server can read: @everyone, or everyone who can read the bot's chat channel
    (servers that hide everything behind a role have no channel for @everyone)."""
    if channel is None or (isinstance(channel, discord.Thread) and channel.is_private()):
        return False
    if channel.permissions_for(channel.guild.default_role).read_messages:
        return True
    return chat_channel is not None and everyone_can_read(channel, chat_channel)


# --- Reading ---------------------------------------------------------------

def _all_memories(user_id: int) -> list[dict]:
    """Newest first. Memories that are only in the older list are copied over the first time, so they get
    searched (and keep their search vector) like the others."""
    docs = list(ai_hybrid_memories_collection.find({"user_id": user_id}).sort("timestamp", -1).limit(MAX_CANDIDATES))
    seen = {(d.get("guild_id"), d.get("memory")) for d in docs}
    old = []
    for d in ai_personal_memories_collection.find({"user_id": user_id}).sort("timestamp", -1).limit(MAX_CANDIDATES):
        key = (d.get("guild_id"), d.get("memory"))
        if d.get("memory") and key not in seen:
            seen.add(key)
            old.append(d)
    if old:
        try:
            ai_hybrid_memories_collection.insert_many(old, ordered=False)
        except BulkWriteError:  # another message did it at the same moment
            pass
    return docs + old


def _free_to_use(doc: dict, place: Place, channel, bot, chat_channel_of) -> bool:
    if place.one_to_one and doc.get("guild_id") == place.id:
        return True
    if place.id == WEB or doc.get("guild_id") in (DM, WEB):
        return False
    guild = bot.get_guild(doc.get("guild_id")) if bot else None
    origin = guild.get_channel_or_thread(doc["channel_id"]) if guild and doc.get("channel_id") else None
    if origin is None:  # unknown or deleted channel: wait until they bring it up
        return False
    if place.id == DM:
        return is_open(origin, chat_channel_of(guild))
    return doc["guild_id"] == place.id and everyone_can_read(origin, channel)


async def recall(user_id: int, place: Place, channel, text: str, *, bot=None, hidden_places=(),
                 chat_channel_of=lambda guild: None, limit: int = 6) -> dict:
    """{"known": [...], "brought_up": [...], "from_elsewhere": bool} for one member. text: their own new
    messages, so only they can bring something up. hidden_places: places not to be connected with this one."""
    out = {"known": [], "brought_up": [], "from_elsewhere": False, "keeps": False}
    try:
        docs = [d for d in await asyncio.to_thread(_all_memories, user_id) if d.get("guild_id") not in hidden_places]
        free, held = [], []
        for d in docs:
            if d.get("secret") and not (place.one_to_one and d.get("guild_id") == place.id):
                out["keeps"] = True
                if d.get("guild_id") == place.id and d.get("channel_id") == place.channel_id:
                    held.append(d)
            elif _free_to_use(d, place, channel, bot, chat_channel_of):
                free.append(d)
            else:
                held.append(d)
        top, raised = await asyncio.gather(
            rank_documents(text, free, "memory", collection=ai_hybrid_memories_collection, limit=limit) if len(free) > limit else _none(),
            rank_documents(text, held, "memory", collection=ai_hybrid_memories_collection, threshold=BROUGHT_UP, limit=2))
        picked = [d for _, d in top or []] + free[:3] if top else free[:limit]
        out["known"] = list(dict.fromkeys(_dated(d) for d in picked))[:limit + 2]
        out["brought_up"] = [_dated(d) for _, d in raised]
        out["from_elsewhere"] = any(d.get("guild_id") != place.id for _, d in raised)
    except Exception as e:
        logger.error(f"Error loading memories: {e}")
    return out


def _dated(doc: dict) -> str:
    """The memory with how long ago it was, so she doesn't ask how tomorrow went."""
    ts = doc.get("timestamp")
    if not ts:
        return doc["memory"]
    days = (datetime.now(timezone.utc) - (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc))).days
    return f"{doc['memory']} (told you {'today' if days < 1 else f'{days} days ago'})"


async def _none():
    return None


async def keeps_secrets(place: Place, speakers) -> bool:
    """Is she keeping something for someone who isn't talking right now? (yes or no is all the AI gets)"""
    query = {"secret": True, "user_id": {"$nin": list(speakers)}, "guild_id": {"$in": [place.id, DM]}}
    return not place.one_to_one and await asyncio.to_thread(ai_hybrid_memories_collection.find_one, query, {"_id": 1}) is not None


async def secret_message_ids(place: Place, speakers) -> set[int]:
    """Messages in this channel that hold someone else's secret, so they can be left out of the chat log."""
    if place.one_to_one:
        return set()
    speakers = set(speakers)
    docs = await asyncio.to_thread(lambda: list(ai_hybrid_memories_collection.find(
        {"secret": True, "channel_id": place.channel_id}, {"source_ids": 1, "user_id": 1})))
    return {i for d in docs if speakers != {d["user_id"]} for i in d.get("source_ids") or []}


async def server_facts(guild_id: int, limit: int = 5) -> list[str]:
    """Things everyone in this server knows. Facts saved before they were kept per server are not used."""
    docs = await asyncio.to_thread(lambda: list(
        ai_global_memories_collection.find({"guild_id": int(guild_id)}).sort("timestamp", -1).limit(limit)))
    return [d["memory"] for d in docs if d.get("memory")]


# --- Writing ---------------------------------------------------------------

def is_private_data(text: str) -> bool:
    return bool(_PRIVATE_RE.search(text or ""))


def _same(a: str, b: str) -> bool:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.85


async def remember(user_id: int, place: Place, text: str, secret: bool = False, source_ids=()) -> bool:
    """Saves one memory, unless it is private data or already known from this place."""
    text = str(text or "").strip()[:300]
    if not text or is_private_data(text):
        return False
    known = await asyncio.to_thread(_all_memories, user_id)
    if any(d.get("guild_id") == place.id and _same(text, d["memory"]) for d in known if d.get("memory")):
        return False
    vector, model = await embed(text)
    await asyncio.to_thread(ai_hybrid_memories_collection.insert_one, {
        "user_id": user_id, "guild_id": place.id, "channel_id": place.channel_id, "memory": text,
        "secret": bool(secret), "source_ids": list(source_ids) if secret else [],
        "vector": vector, "embed_model": model, "timestamp": datetime.now(timezone.utc)})
    return True


async def remember_about_server(guild_id: int, text: str) -> None:
    text = str(text or "").strip()[:300]
    if not text or is_private_data(text) or any(_same(text, f) for f in await server_facts(guild_id, 50)):
        return
    await asyncio.to_thread(ai_global_memories_collection.insert_one, {
        "guild_id": int(guild_id), "memory": text, "timestamp": datetime.now(timezone.utc)})


def forget(**query) -> int:
    """Deletes memories from every place they are kept, e.g. forget(user_id=1, guild_id=2)."""
    return sum(c.delete_many(query).deleted_count
               for c in (ai_hybrid_memories_collection, ai_personal_memories_collection))
