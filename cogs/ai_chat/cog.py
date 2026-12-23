# cogs/ai_chat/cog.py
import asyncio
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.db import (
    ai_config_collection, ai_global_memories_collection, antima_mind_collection, antima_people_collection,
    server_lore_collection, rpg_sessions_collection, web_actions_collection
)
from utils.ai_client import get_client  # Ensures client is ready at import time
from utils.timezone_manager import get_local_datetime

from . import memory_handler as memory, mind
from .proactive_chat import maybe_start_dm, start_chat, start_in_server
from .response_handler import answer_batch
from .server_context_learner import update_server_lore_summary
from cogs.rpg_system.quickstart import looks_like_rpg_setup

logger = logging.getLogger(__name__)


class AIChatCog(commands.Cog, name="AIChat"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.http_session = aiohttp.ClientSession()
        self.pending = {}  # channel id -> messages waiting until people finish typing
        self.locks = {}    # channel id -> lock, so she writes one reply at a time per channel
        self.talks = {}    # channel id -> the conversation so far, written up when it goes quiet
        self.linked = set()  # members who may not want to be recognised where she just recognised them

        # Verify the API client can be created (raises EnvironmentError if GEMINI_API_KEY is missing)
        try:
            get_client()
            logger.info("Gemini client initialized successfully.")
            self._ai_ready = True
        except Exception as e:
            logger.error(f"Failed to initialize Gemini client: {e}")
            self._ai_ready = False

        self.proactive_chat_loop.start()
        self.check_reload_requests.start()

    async def cog_load(self):
        self.linked = set(await self.run_db(antima_people_collection.distinct, "_id", {"links.0": {"$exists": True}}))

    def cog_unload(self):
        self.proactive_chat_loop.cancel()
        self.check_reload_requests.cancel()
        for waiting in [*self.pending.values(), *self.talks.values()]:
            if waiting["timer"]:
                waiting["timer"].cancel()
        self.bot.loop.create_task(self.http_session.close())

    async def run_db(self, func, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)

    def _calculate_next_chat_time(self, frequency: str = "normal") -> datetime | None:
        if frequency == "disabled":
            return None
        now = datetime.now(timezone.utc)
        if frequency == "active":
            minutes = random.randint(30, 90)
        elif frequency == "quiet":
            minutes = random.randint(360, 720)
        elif frequency == "testing":
            minutes = random.randint(1, 2)
        else:
            minutes = random.randint(120, 300)
        return now + timedelta(minutes=minutes)

    @tasks.loop(seconds=3)
    async def check_reload_requests(self):
        """Watches for restart signals from the dashboard for instant apply."""
        try:
            req = await self.run_db(
                web_actions_collection.find_one_and_update,
                {"type": "reload_chat", "status": "pending"},
                {"$set": {"status": "completed"}}
            )
            if req:
                logger.info("♻️ Reload signal received. Restarting Proactive Chat Loop...")
                self.proactive_chat_loop.restart()
        except Exception:
            pass

    @check_reload_requests.before_loop
    async def before_check_reload_requests(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def proactive_chat_loop(self):
        try:
            guild_configs = await self.run_db(
                lambda: list(ai_config_collection.find({"channel": {"$exists": True, "$ne": None}}))
            )
            now = datetime.now(timezone.utc)
            for config in guild_configs:
                try:
                    guild_id = config["_id"]

                    if config.get("bot_disabled", False):
                        continue

                    freq = config.get("chat_frequency", "normal")
                    if freq == "disabled":
                        continue

                    next_time = config.get("next_chat_time")
                    if next_time and next_time.tzinfo is None:
                        next_time = next_time.replace(tzinfo=timezone.utc)

                    if not next_time:
                        new_next_time = self._calculate_next_chat_time(freq)
                        if new_next_time:
                            await self.run_db(
                                ai_config_collection.update_one,
                                {"_id": guild_id},
                                {"$set": {"next_chat_time": new_next_time}}
                            )
                        continue

                    if now < next_time:
                        continue
                    if freq != "testing" and mind.is_quiet_hour((await asyncio.to_thread(get_local_datetime, 0)).hour):
                        await self.run_db(ai_config_collection.update_one, {"_id": guild_id},
                                          {"$set": {"next_chat_time": self._calculate_next_chat_time(freq)}})
                        continue

                    guild = self.bot.get_guild(int(guild_id))
                    channel = self.bot.get_channel(int(config.get('channel')))
                    if not guild or not channel:
                        continue

                    if channel.last_message_id:
                        try:
                            last_msg = await channel.fetch_message(channel.last_message_id)
                            if (now - last_msg.created_at) < timedelta(minutes=2):
                                retry_time = now + timedelta(minutes=15)
                                await self.run_db(
                                    ai_config_collection.update_one,
                                    {"_id": guild_id},
                                    {"$set": {"next_chat_time": retry_time}}
                                )
                                continue
                        except Exception:
                            pass

                    await start_in_server(self, guild, channel, config)

                    new_next_time = self._calculate_next_chat_time(freq)
                    if new_next_time:
                        await self.run_db(
                            ai_config_collection.update_one,
                            {"_id": guild_id},
                            {"$set": {"next_chat_time": new_next_time}}
                        )
                except Exception:
                    logger.exception(f"Could not start a chat in {config.get('_id')}")
            await maybe_start_dm(self)
        except Exception:
            logger.exception("Proactive chat loop failed")

    @proactive_chat_loop.before_loop
    async def before_proactive_chat_loop(self):
        await self.bot.wait_until_ready()

    # --- AI COMMAND GROUP ---
    ai_group = app_commands.Group(name="ai", description="🧠 AI Interaction Tools")

    @ai_group.command(name="forget", description="Clear AI memory.")
    @app_commands.choices(scope=[
        app_commands.Choice(name="About me, from here", value="personal"),
        app_commands.Choice(name="Everything about me, everywhere", value="everywhere"),
        app_commands.Choice(name="Server Memories (Admin)", value="guild")
    ])
    async def ai_forget(self, interaction: discord.Interaction, scope: str):
        if scope == 'guild' and not (interaction.guild and interaction.user.guild_permissions.manage_guild):
            return await interaction.response.send_message("❌ Admin permission required.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        here, uid = interaction.guild_id or memory.DM, interaction.user.id
        # Conversations that aren't written up yet would bring the memories back.
        for cid, talk in list(self.talks.items()):
            if (talk["place"].id == here or scope == "everywhere") and (scope == "guild" or any(x["user_id"] == uid for x in talk["lines"])):
                talk["timer"].cancel()
                del self.talks[cid]
        if scope == 'guild':
            await self.run_db(memory.forget, guild_id=here)
            await self.run_db(ai_global_memories_collection.delete_many, {"guild_id": here})
            await self.run_db(antima_mind_collection.delete_one, {"_id": f"mood:{here}"})
            done = "everything I remembered about this server and the people in it"
        elif scope == 'everywhere':
            await self.run_db(memory.forget, user_id=uid)
            await self.run_db(mind.forget_person, uid)
            done = "everything I remembered about you, in every server and in private messages"
        else:
            await self.run_db(memory.forget, user_id=uid, guild_id=here)
            await self.run_db(antima_people_collection.update_one, {"_id": uid}, {"$unset": {f"feelings.{here}": ""}})
            done = "what I remembered about you from here"
        await interaction.followup.send(f"✅ Forgotten: {done}.")

    @ai_group.command(name="lore", description="View the AI's understanding of this server.")
    async def ai_lore(self, interaction: discord.Interaction):
        data = await self.run_db(server_lore_collection.find_one, {"_id": str(interaction.guild_id)})
        if not interaction.guild:
            return await interaction.response.send_message("🧠 This only works in a server.", ephemeral=True)
        if not data:
            return await interaction.response.send_message("🧠 No lore data yet.", ephemeral=True)
        embed = discord.Embed(title=f"🧠 Context: {interaction.guild.name}", color=discord.Color.purple())
        embed.add_field(name="Manual", value=(data.get("manual_description") or "None")[:1024], inline=False)
        embed.add_field(name="Learned", value=(data.get("learned_summary") if data.get("open_only") else None) or "None yet. An admin can use /ai refresh.", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ai_group.command(name="teach", description="[Admin] Manually explain the server context.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ai_teach(self, interaction: discord.Interaction, description: str):
        await interaction.response.defer(ephemeral=True)
        await update_server_lore_summary(interaction.guild, manual_description=description)
        await interaction.followup.send(f"✅ **Lore Updated:** \"{description}\"")

    @ai_group.command(name="refresh", description="[Admin] Force AI to re-read recent chats.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ai_refresh(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        summary = await update_server_lore_summary(interaction.guild)
        await interaction.followup.send("✅ I re-read the public channels." if summary else "⚠️ There wasn't enough in the public channels to learn from.")

    @ai_group.command(name="chat", description="[Admin] Trigger a proactive message to a user.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ai_chat(self, interaction: discord.Interaction, user: discord.Member):
        if user.bot:
            return await interaction.response.send_message("❌ Bots only talk to humans.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        config = await self.run_db(ai_config_collection.find_one, {"_id": str(interaction.guild_id)}) or {}
        ok = await start_chat(self, interaction.channel, user, config)
        await interaction.followup.send(f"✅ Triggered chat with {user.mention}." if ok else "⚠️ I couldn't write a message just now.")

    def _is_for_her(self, message, config: dict) -> bool:
        """Pinged, answered, in private, in her forum, or called by name in her chat channel."""
        channel, me = message.channel, self.bot.user
        ref = getattr(message.reference, "resolved", None) if message.reference else None
        return (not message.guild or me in message.mentions or getattr(ref, "author", None) == me
                or (isinstance(channel, discord.Thread) and channel.parent_id == config.get("forum"))
                or (channel.id == config.get("channel") and bool(re.search(r"\b(antima|ilune)\b", message.content, re.IGNORECASE))))

    def queue(self, message, direct: bool) -> None:
        """Waits until people finish their thought, then answers everything at once."""
        cid, now = message.channel.id, time.monotonic()
        batch = self.pending.setdefault(cid, {"channel": message.channel, "messages": [], "direct": set(), "since": now, "timer": None})
        batch["messages"].append(message)
        if direct:
            batch["direct"].add(message.id)
        if batch["timer"]:
            batch["timer"].cancel()
        wait = max(0, min(mind.BATCH_WAIT, batch["since"] + mind.BATCH_MAX - now))
        batch["timer"] = self.bot.loop.call_later(wait, lambda: self.bot.loop.create_task(self._answer(cid)))

    async def _answer(self, cid: int) -> None:
        batch = self.pending.pop(cid, None)
        if batch:
            async with self.locks.setdefault(cid, asyncio.Lock()):
                await answer_batch(self, batch["channel"], batch["messages"], batch["direct"])

    def note_talk(self, channel, place, lines: list[dict], public: bool) -> None:
        """Keeps the conversation until it goes quiet, then her mood and memories are updated from it.
        shortcut: lost if the bot stops within that half minute, save it if restarts become frequent."""
        talk = self.talks.setdefault(channel.id, {"place": place, "lines": [], "public": public, "timer": None})
        talk["lines"], talk["public"] = (talk["lines"] + lines)[-2 * mind.REFLECT_LINES:], public
        if talk["timer"]:
            talk["timer"].cancel()
        wait = 0 if len(talk["lines"]) >= mind.REFLECT_LINES else mind.REFLECT_AFTER
        talk["timer"] = self.bot.loop.call_later(wait, lambda: self.bot.loop.create_task(self._write_up(channel.id)))

    async def _write_up(self, cid: int) -> None:
        talk = self.talks.get(cid)
        if not talk or all(x["user_id"] is None for x in talk["lines"]):  # only she spoke: wait for an answer
            return
        del self.talks[cid]
        try:
            await mind.reflect(talk["place"], talk["lines"], talk["public"])
        except Exception:
            logger.exception("Could not write up a conversation")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not self._ai_ready:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):  # joins, pins, boosts
            return

        config = {}
        if message.guild:
            if isinstance(message.channel, discord.Thread) and await self.run_db(
                    rpg_sessions_collection.find_one, {"thread_id": message.channel.id}, {"_id": 1}):
                return
            config = await self.run_db(ai_config_collection.find_one, {"_id": str(message.guild.id)}) or {}
            if config.get("bot_disabled", False):
                if self.bot.user in message.mentions:
                    await message.reply("💤 Disabled.")
                return

        direct = self._is_for_her(message, config)

        # A freeform game request ("Let's play a roleplaying game...") sent to the bot or posted in
        # the RPG channel: offer to run it as an adventure instead of chatting about it.
        rpg_cog = self.bot.get_cog("RPGAdventureCog")
        if message.guild and rpg_cog and getattr(rpg_cog, "quickstart", None) and (
            direct or message.channel.id == config.get("rpg_channel_id")
        ):
            request = message.clean_content.replace(f'@{self.bot.user.name}', '').strip()
            if looks_like_rpg_setup(request):
                async def just_chat():
                    self.queue(message, True)
                await rpg_cog.quickstart.offer(message, request, chat_fallback=just_chat)
                return

        if direct or message.channel.id == config.get("channel") or message.author.id in self.linked:
            self.queue(message, direct)


async def setup(bot: commands.Bot):
    await bot.add_cog(AIChatCog(bot))
