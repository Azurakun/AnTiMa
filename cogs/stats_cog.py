# cogs/stats_cog.py
"""
Collects the numbers the dashboard shows.

- Conversations with AnTiMa: features call utils.interactions.tracker.begin();
  this cog credits every message AnTiMa sends, records commands and buttons,
  and never counts members talking to each other.
- Server facts (members, channels, boosts...) every 5 minutes, plus member
  joins and leaves per day.
- Bot health (latency, uptime) every minute, and AI token usage per day.
"""
import asyncio
import logging
import platform
import time

import discord
from discord.ext import commands, tasks

from utils.ai_client import AI_PROVIDER, usage_summary
from utils import ai_client
from utils.db import (
    ai_config_collection,
    ai_usage_daily_collection,
    guild_daily_collection,
    guild_snapshots_collection,
    rpg_sessions_collection,
    stats_collection,
)
from utils.interactions import day_key, tracker, utcnow

logger = logging.getLogger(__name__)

USAGE_FIELDS = ("calls", "prompt", "completion", "cache_hit", "cache_miss")


def guild_snapshot(guild: discord.Guild, config: dict | None = None) -> dict:
    """Facts about a server, as stored for the dashboard."""
    members = list(guild.members)
    bots = sum(1 for m in members if m.bot)
    config = config or {}

    def naive(dt):
        return dt.replace(tzinfo=None) if dt else None

    return {
        "_id": str(guild.id),
        "name": guild.name,
        "icon_url": str(guild.icon.url) if guild.icon else None,
        "member_count": guild.member_count or len(members),
        "humans": len(members) - bots if members else None,
        "bots": bots if members else None,
        "text_channels": len(guild.text_channels),
        "voice_channels": len(guild.voice_channels),
        "categories": len(guild.categories),
        "forums": len(getattr(guild, "forums", [])),
        "active_threads": len(guild.threads),
        "roles": len(guild.roles),
        "emojis": len(guild.emojis),
        "boosts": guild.premium_subscription_count or 0,
        "boost_tier": int(guild.premium_tier),
        "created_at": naive(guild.created_at),
        "bot_joined_at": naive(guild.me.joined_at) if guild.me else None,
        "owner_id": str(guild.owner_id) if guild.owner_id else None,
        "owner_name": guild.owner.name if guild.owner else None,
        "locale": str(guild.preferred_locale) if guild.preferred_locale else None,
        "verification_level": str(guild.verification_level),
        "features": sorted(guild.features),
        "ai_chat_channel": str(config["channel"]) if config.get("channel") else None,
        "rpg_channel": str(config["rpg_channel_id"]) if config.get("rpg_channel_id") else None,
        "bot_disabled": bool(config.get("bot_disabled", False)),
        "updated_at": utcnow(),
    }


def usage_delta(current: dict, previous: dict) -> dict:
    """Per-call-site token counts added since `previous` (both from usage_summary)."""
    delta = {}
    for label, totals in current.items():
        before = previous.get(label, {})
        d = {k: totals.get(k, 0) - before.get(k, 0) for k in USAGE_FIELDS}
        if any(v > 0 for v in d.values()):
            delta[label] = d
    return delta


class StatsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.started_at = utcnow()
        self._usage_flushed: dict = {}
        self._rpg_threads: dict[int, tuple[bool, float]] = {}
        self.heartbeat_loop.start()
        self.snapshot_loop.start()

    def cog_unload(self):
        self.heartbeat_loop.cancel()
        self.snapshot_loop.cancel()

    async def run_db(self, func, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)

    # --- periodic jobs ---

    @tasks.loop(seconds=60)
    async def heartbeat_loop(self):
        try:
            tracker.bot_user_id = self.bot.user.id if self.bot.user else None
            status = {
                "updated_at": utcnow(),
                "online_since": self.started_at,
                "latency_ms": round(self.bot.latency * 1000) if self.bot.latency == self.bot.latency else None,
                "guilds": len(self.bot.guilds),
                "bot_name": str(self.bot.user) if self.bot.user else None,
                "bot_avatar": str(self.bot.user.display_avatar.url) if self.bot.user else None,
                "ai_provider": ai_client.AI_PROVIDER or AI_PROVIDER,
                "main_model": ai_client.MAIN_MODEL,
                "fast_model": ai_client.FAST_MODEL,
                "python": platform.python_version(),
                "discord_py": discord.__version__,
                "loaded_cogs": sorted(self.bot.cogs.keys()),
            }
            await self.run_db(stats_collection.update_one, {"_id": "bot_status"}, {"$set": status}, upsert=True)
            await self._flush_usage()
        except Exception as e:
            logger.warning(f"Stats heartbeat failed: {e}")

    async def _flush_usage(self):
        current = usage_summary()
        delta = usage_delta(current, self._usage_flushed)
        if not delta:
            return
        inc = {}
        for label, d in delta.items():
            key = label.replace(".", ":").replace("$", "")
            for k, v in d.items():
                if v:
                    inc[f"sites.{key}.{k}"] = v
                    inc[f"total.{k}"] = inc.get(f"total.{k}", 0) + v
        day = day_key(utcnow())
        await self.run_db(ai_usage_daily_collection.update_one, {"_id": day},
                          {"$inc": inc, "$set": {"day": day}}, upsert=True)
        self._usage_flushed = current

    @tasks.loop(minutes=5)
    async def snapshot_loop(self):
        try:
            day = day_key(utcnow())
            for guild in list(self.bot.guilds):
                config = await self.run_db(ai_config_collection.find_one, {"_id": str(guild.id)})
                snap = guild_snapshot(guild, config)
                await self.run_db(guild_snapshots_collection.replace_one, {"_id": snap["_id"]}, snap, upsert=True)
                await self.run_db(
                    guild_daily_collection.update_one, {"_id": f"{guild.id}:{day}"},
                    {"$set": {"guild_id": str(guild.id), "day": day, "members": snap["member_count"]}},
                    upsert=True,
                )
            # Servers the bot has left stay in history but are marked as gone.
            current = [str(g.id) for g in self.bot.guilds]
            await self.run_db(guild_snapshots_collection.update_many,
                              {"_id": {"$nin": current}, "left": {"$ne": True}}, {"$set": {"left": True}})
        except Exception as e:
            logger.warning(f"Server snapshot failed: {e}")

    @heartbeat_loop.before_loop
    @snapshot_loop.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    # --- members joining and leaving ---

    async def _member_change(self, guild, field):
        day = day_key(utcnow())
        await self.run_db(guild_daily_collection.update_one, {"_id": f"{guild.id}:{day}"},
                          {"$inc": {field: 1},
                           "$set": {"guild_id": str(guild.id), "day": day, "members": guild.member_count}},
                          upsert=True)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        await self._member_change(member.guild, "joins")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        await self._member_change(member.guild, "leaves")

    # --- AnTiMa's own messages ---

    @commands.Cog.listener()
    async def on_message(self, message):
        # Members' messages are counted by the feature that answers them, not here.
        if self.bot.user and message.author.id == self.bot.user.id:
            tracker.on_bot_message(message)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        tracker.on_bot_message_deleted(payload.message_id)

    # --- commands and buttons ---

    async def _is_rpg_thread(self, channel_id: int) -> bool:
        cached = self._rpg_threads.get(channel_id)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        found = bool(await self.run_db(rpg_sessions_collection.find_one, {"thread_id": channel_id}, {"_id": 1}))
        self._rpg_threads[channel_id] = (found, time.monotonic() + 600)
        return found

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.user.bot or interaction.channel is None:
            return
        try:
            if interaction.type == discord.InteractionType.application_command:
                name = interaction.command.qualified_name if interaction.command else (interaction.data or {}).get("name")
                tracker.begin(interaction.channel, [(interaction.user, 0)], "command", "command",
                              actions=1, command=name, locale=interaction.locale)
            elif interaction.type == discord.InteractionType.component:
                feature = "rpg" if await self._is_rpg_thread(interaction.channel.id) else "button"
                tracker.begin(interaction.channel, [(interaction.user, 0)], feature, "button",
                              actions=1, locale=interaction.locale)
            elif interaction.type == discord.InteractionType.modal_submit:
                tracker.note_locale(interaction.user, interaction.locale)
        except Exception as e:
            logger.warning(f"Interaction stats failed: {e}")

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction, command):
        tracker.command_finished(interaction.channel, interaction.user)


async def setup(bot):
    await bot.add_cog(StatsCog(bot))
