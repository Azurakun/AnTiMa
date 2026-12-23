# cogs/rpg_system/cog.py
import discord
from discord import app_commands
from discord.ext import commands, tasks
from utils.ai_client import get_client  # Ensures GEMINI_API_KEY is validated at startup
import asyncio
import uuid
from datetime import datetime

from utils.db import (
    ai_config_collection, rpg_sessions_collection, rpg_inventory_collection,
    rpg_world_state_collection, web_actions_collection, rpg_web_tokens_collection, db
)
from .config import RPG_CLASSES
from .ui import AdventureSetupView, StoryView
from .memory import RPGContextManager
from .engine import RPGEngine
from .quickstart import QuickstartManager, QuickstartModal, SETUP_STATUS
from .utils import RPGLogger
from utils.interactions import tracker
from . import prompts, tools
import os

WEB_DASHBOARD_URL = os.environ.get("WEB_DASHBOARD_URL", "https://antima.vantproject.my.id").strip().rstrip("/")

class RPGAdventureCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.model = None
        self.scribe_model = None
        self.engine = None
        self.memory_manager = None
        self.quickstart = None
        self._own_deletes: set[int] = set()  # messages the bot deletes itself (not a player's rewind)

        try:
            get_client()  # Validates GEMINI_API_KEY is present
            self.memory_manager = RPGContextManager()
            self.engine = RPGEngine(bot, memory_manager=self.memory_manager)
            self.quickstart = QuickstartManager(self.engine)
            print("✅ RPG System Online (Gemini Architecture).")
        except Exception as e:
            print(f"❌ Failed to load RPG System: {e}")

        self.cleanup_tasks.start()
        self.web_poller.start()

    async def cog_load(self):
        # Every button a story reply can have, so clicks on messages from before a restart are answered.
        self.bot.add_view(StoryView(["-"] * 5, shown=1, total=3))

    def cog_unload(self):
        self.cleanup_tasks.cancel()
        self.web_poller.cancel()

    # --- TASKS ---

    @tasks.loop(seconds=10)
    async def cleanup_tasks(self):
        try:
            pending = await asyncio.to_thread(lambda: list(rpg_sessions_collection.find({"delete_requested": True}, {"thread_id": 1})))
            for session in pending:
                tid = session['thread_id']
                try: 
                    ch = self.bot.get_channel(tid) or await self.bot.fetch_channel(tid)
                    if ch: await ch.delete()
                except: pass
                
                def _purge(tid=tid):
                    rpg_sessions_collection.delete_one({"thread_id": tid})
                    rpg_world_state_collection.delete_one({"thread_id": tid})
                    db.rpg_debug_terminal.delete_many({"thread_id": str(tid)})
                await asyncio.to_thread(_purge)
                
                if tid in self.engine.active_sessions: 
                    del self.engine.active_sessions[tid]
        except Exception as e: print(f"Cleanup Error: {e}")

    @tasks.loop(seconds=3)
    async def web_poller(self):
        try:
            while True:
                # Claim atomically so an action is never processed twice.
                action = await asyncio.to_thread(
                    web_actions_collection.find_one_and_update,
                    {"type": "create_rpg_web", "status": "pending"},
                    {"$set": {"status": "processing"}}
                )
                if not action:
                    break
                try:
                    guild = self.bot.get_guild(action["guild_id"])
                    user = guild.get_member(action["user_id"]) if guild else None
                    
                    if user and guild:
                        data = action["data"]
                        c = data["character"]
                        profile = {
                            "name": c.get("name"), "class": c.get("class"), "hp": 100, "max_hp": 100, "mp": 50, "max_mp": 50,
                            "stats": c.get("stats"), "skills": ["Custom Action"], "alignment": c.get("alignment"),
                            "backstory": c.get("backstory"), "age": c.get("age"), "pronouns": c.get("pronouns", "They/Them"),
                            "appearance": c.get("appearance", "Unknown"), "personality": c.get("personality", "Unknown"),
                            "hobbies": c.get("hobbies", "None")
                        }
                        await self.engine.create_adventure_thread(
                            interaction=None, lore=data["lore"], profile=profile,
                            scenario_name=data["scenario"], story_mode=data["story_mode"],
                            custom_title=data["title"], manual_guild_id=guild.id, manual_user=user
                        )
                        await asyncio.to_thread(web_actions_collection.update_one, {"_id": action["_id"]}, {"$set": {"status": "completed"}})
                    else:
                        await asyncio.to_thread(web_actions_collection.update_one, {"_id": action["_id"]}, {"$set": {"status": "failed", "reason": "User/Guild not found"}})
                except Exception as e:
                    await asyncio.to_thread(web_actions_collection.update_one, {"_id": action["_id"]}, {"$set": {"status": "error", "error": str(e)}})
        except Exception as e: print(f"Poller Error: {e}")

    # --- CALLBACKS ---

    async def _delete_messages(self, channel, ids):
        """Deletes the bot's story messages without the delete listener treating it as a player's rewind."""
        for mid in ids:
            try:
                self._own_deletes.add(int(mid))
                await (await channel.fetch_message(int(mid))).delete()
            except Exception:
                self._own_deletes.discard(int(mid))

    @staticmethod
    def _bot_ids(turn):
        ids = turn.get("bot_message_id")
        return [i for i in (ids if isinstance(ids, list) else [ids]) if i]

    async def _newest_turn(self, interaction):
        """The session and its newest turn, when the player clicked a button under that turn's reply. Otherwise tells
        them why not and returns (None, None). Call it with the turn lock held: a second click then finds that
        the story has moved on."""
        channel_id = interaction.channel.id
        await self.engine.restore_interrupted_reroll(channel_id)
        session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel_id})
        if not session or interaction.user.id != session["owner_id"]:
            await interaction.followup.send("⚠️ Only the adventure's player can use these buttons.", ephemeral=True)
            return None, None
        last = (session.get("turn_history") or [None])[-1]
        if not last or interaction.message.id not in [int(i) for i in self._bot_ids(last)]:
            await interaction.followup.send("⚠️ These buttons only work under the newest reply.", ephemeral=True)
            return None, None
        return session, last

    async def choose_action(self, interaction, custom_id):
        """Plays a suggested action."""
        channel = interaction.channel
        async with self.engine.turn_locks.setdefault(channel.id, asyncio.Lock()):
            session, last = await self._newest_turn(interaction)
            if not session:
                return
            actions, i = last.get("actions") or [], int(custom_id.rsplit("_", 1)[1])
            # Turns rebuilt by /rpg sync have no saved actions: the button's own text is close enough.
            action = actions[i] if i < len(actions) else next(
                c.label for row in interaction.message.components for c in row.children if c.custom_id == custom_id)
            await channel.send(f"**{interaction.user.display_name}** chose to: *{action}*")
            await self.engine._process_turn_locked(channel, f"{interaction.user.name}: {action}", interaction.user, False, None)

    async def reroll_turn(self, interaction, hint=""):
        """Writes the newest reply again. The old one is kept as a version, and stays if the AI fails.
        hint: what the player wants changed."""
        channel = interaction.channel
        async with self.engine.turn_locks.setdefault(channel.id, asyncio.Lock()):
            session, last = await self._newest_turn(interaction)
            if not session:
                return
            await self.engine.cancel_scribes(channel.id, from_turn=last.get("turn_id"))
            items, shown = await asyncio.to_thread(self.memory_manager.begin_reroll, channel.id)
            prompt = last.get("input", "Continue")
            # The opening has no player behind it.
            user = None if prompt.startswith(prompts.OPENING_MARKS) else interaction.user
            # The thread's turn state is kept, so the reroll reuses the original dice result.
            await self.engine._process_turn_locked(channel, prompt, user, True, last.get("user_message_id"),
                                                   hint=hint, rejected=last.get("output", ""))

            session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
            if (session.get("reply_versions") or {}).get("rerolling"):  # no new turn was saved
                await self.engine.use_version(channel.id, items, shown)
                return await channel.send("-# The reroll failed, so your last reply was kept.")
            RPGLogger.log(channel.id, "info", "Turn Rerolled by User")
            items, shown = await asyncio.to_thread(self.memory_manager.finish_reroll, channel.id, items)
            await self._delete_messages(channel, self._bot_ids(last))
            await channel.get_partial_message(int(self._bot_ids(items[shown])[-1])).edit(
                view=StoryView(items[shown].get("actions") or [], shown, len(items)))

    async def switch_version(self, interaction, step):
        """Shows the version before or after this one and makes it the real one: text, buttons and world."""
        channel = interaction.channel
        async with self.engine.turn_locks.setdefault(channel.id, asyncio.Lock()):
            session, last = await self._newest_turn(interaction)
            if not session:
                return
            items, shown = self.memory_manager.reply_versions(session)
            target = shown + step
            if not 0 <= target < len(items):
                return await interaction.followup.send("⚠️ There is no other version of this reply.", ephemeral=True)
            await self.engine.cancel_scribes(channel.id, from_turn=last.get("turn_id"))
            ids, new = self._bot_ids(last), items[target]
            footer = interaction.message.embeds[-1].footer.text if interaction.message.embeds else None
            try:
                used = await self.engine.show_reply(channel, ids, new["output"], footer,
                                                    StoryView(new.get("actions") or [], target, len(items)))
            except discord.HTTPException as e:
                RPGLogger.log(channel.id, "error", f"Could not show the other version: {e}")
                await self.engine.use_version(channel.id, items, shown)  # restarts the notes cancelled above
                return await interaction.followup.send("⚠️ Discord did not accept the change. Try again.", ephemeral=True)
            # The player may have edited their message since that version was written.
            items[target] = {**new, "input": last["input"], "user_message_id": last.get("user_message_id"), "bot_message_id": used}
            await self.engine.use_version(channel.id, items, target)
            await self._delete_messages(channel, ids[len(used):])

    # --- STORY EDITS MADE IN DISCORD ---

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        await self._story_messages_deleted(payload.channel_id, {payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        await self._story_messages_deleted(payload.channel_id, set(payload.message_ids))

    async def _story_messages_deleted(self, channel_id, ids):
        """A player deleting a turn's message in Discord removes that turn from the story too, so the
        transcript, the world and the dashboard match the thread. Deleting part of the newest turn rewinds
        the world to the turn before; the rest of that turn's bot messages are removed with it."""
        mine = ids & self._own_deletes
        self._own_deletes -= mine
        ids = ids - mine
        if not ids or not self.engine or not isinstance(self.bot.get_channel(channel_id), discord.Thread):
            return
        channel = self.bot.get_channel(channel_id)
        async with self.engine.turn_locks.setdefault(channel_id, asyncio.Lock()):
            session = await asyncio.to_thread(
                rpg_sessions_collection.find_one, {"thread_id": channel_id}, {"turn_history.world_snapshot": 0})
            history = (session or {}).get("turn_history") or []
            hit = [t for t in history
                   if {int(i) for i in [t.get("user_message_id"), *self._bot_ids(t)] if i} & ids]
            if not hit:
                return
            hit_ids = {t.get("turn_id") for t in hit}
            if history[-1].get("turn_id") in hit_ids:
                await self.engine.cancel_scribes(channel_id, from_turn=min(hit_ids))
            removed, cutoff, restored_from = await asyncio.to_thread(
                self.memory_manager.remove_turns, channel_id, hit_ids)
            if cutoff is not None:
                kept_last = max((t.get("turn_id") or 0 for t in history if t.get("turn_id") not in hit_ids),
                                default=min(hit_ids) - 1)  # nothing left here: older turns may be archived
                await self.memory_manager.purge_memories(channel_id, cutoff, from_turn_id=kept_last)
            self.engine.active_sessions.pop(channel_id, None)
            for turn in removed:
                await self._delete_messages(channel, [m for m in self._bot_ids(turn) if int(m) not in ids])
        world = ("world rolled back" if restored_from is not None else "world kept") if cutoff is not None else "world kept"
        RPGLogger.log(channel_id, "info", f"Turn(s) {sorted(hit_ids)} removed: message deleted in Discord ({world})")

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """A player editing their message updates that turn's input, so the dashboard shows the new
        wording and a reroll uses it."""
        data = payload.data or {}
        content = data.get("content")
        if content is None or (data.get("author") or {}).get("bot") or not isinstance(self.bot.get_channel(payload.channel_id), discord.Thread):
            return
        session = await asyncio.to_thread(
            rpg_sessions_collection.find_one, {"thread_id": payload.channel_id,
                                               "turn_history.user_message_id": payload.message_id},
            {"turn_history.user_message_id": 1, "turn_history.input": 1})
        match = [t for t in (session or {}).get("turn_history", []) if t.get("user_message_id") == payload.message_id]
        if not match:
            return
        old = match[0].get("input", "")
        prefix = old.split(": ", 1)[0] + ": " if ": " in old else ""
        await asyncio.to_thread(
            rpg_sessions_collection.update_one,
            {"thread_id": payload.channel_id, "turn_history.user_message_id": payload.message_id},
            {"$set": {"turn_history.$.input": prefix + content}})

    # --- COMMANDS ---

    rpg_group = app_commands.Group(name="rpg", description="⚔️ Play immersive role-playing adventures.")

    @rpg_group.command(name="start", description="Start a new adventure.")
    async def rpg_start(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)
        config = ai_config_collection.find_one({"_id": str(interaction.guild_id)})
        if not config or "rpg_channel_id" not in config: 
            return await interaction.followup.send("⚠️ Admin must set channel first using `/config rpg`.", ephemeral=True)
        view = AdventureSetupView(self.bot, interaction.user)
        view.message = await interaction.followup.send(content=interaction.user.mention, embed=view.embed(), view=view)

    @rpg_group.command(name="quick", description="Start an adventure from your own prompt. The AI sets up the rest.")
    async def rpg_quick(self, interaction: discord.Interaction):
        if not self.quickstart:
            return await interaction.response.send_message("⚠️ The RPG system is not available right now.", ephemeral=True)
        await interaction.response.send_modal(QuickstartModal(self.quickstart))

    @rpg_group.command(name="world", description="Inspect World State & Quests.")
    async def rpg_world(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.Thread): 
            return await interaction.response.send_message("Use this inside an active Adventure Thread.", ephemeral=True)
        
        world_data = rpg_world_state_collection.find_one({"thread_id": interaction.channel.id})
        if not world_data: return await interaction.response.send_message("No world data found.", ephemeral=True)
        
        await interaction.response.defer(ephemeral=True)

        embeds = []
        env = world_data.get("environment", {})
        quests = world_data.get("quests", {})
        
        emb_env = discord.Embed(title=f"🕰️ World Clock", color=discord.Color.light_grey())
        emb_env.add_field(name="Time", value=env.get("time", "Unknown"), inline=True)
        emb_env.add_field(name="Weather", value=env.get("weather", "Unknown"), inline=True)
        embeds.append(emb_env)

        active_qs = [q for q in quests.values() if q.get("status") == "active"]
        if active_qs:
            emb = discord.Embed(title="🛡️ Active Objectives", color=discord.Color.gold())
            for q in active_qs: emb.add_field(name=q['name'], value=q['details'], inline=False)
            embeds.append(emb)

        view = discord.ui.View()
        url = f"{WEB_DASHBOARD_URL}/rpg/inspect/{interaction.channel.id}"
        view.add_item(discord.ui.Button(label="🧠 Open Memory Inspector", url=url, style=discord.ButtonStyle.link, emoji="🔗"))
        
        await interaction.followup.send(content="🌍 **World State Summary**", embeds=embeds, view=view)

    @rpg_group.command(name="rewind", description="Rewind story to a specific turn ID.")
    async def rpg_rewind(self, interaction: discord.Interaction, turn_id: int):
        if not isinstance(interaction.channel, discord.Thread): return

        session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": interaction.channel.id}, {"owner_id": 1, "turn_history.turn_id": 1})
        if not session:
            return await interaction.response.send_message("No adventure found in this thread.", ephemeral=True)
        if interaction.user.id != session.get("owner_id"):
            return await interaction.response.send_message("Only the session owner (the one who started the game) can rewind the story.", ephemeral=True)
        turn_ids = [t.get("turn_id") for t in session.get("turn_history") or []]
        if turn_id not in turn_ids[:-1]:
            return await interaction.response.send_message(
                f"⚠️ Nothing was changed. Turns you can rewind to: {turn_ids[0]} to {turn_ids[-2]}." if len(turn_ids) > 1
                else "⚠️ Nothing was changed: there is no earlier turn to rewind to.", ephemeral=True)

        await interaction.response.send_message(f"⏳ **Rewinding to Turn {turn_id}...**", ephemeral=True)
        async with self.engine.turn_locks.setdefault(interaction.channel.id, asyncio.Lock()):
            await self.engine.cancel_scribes(interaction.channel.id, from_turn=turn_id + 1)
            deleted_turns, rewind_ts = await asyncio.to_thread(self.memory_manager.trim_history, interaction.channel.id, turn_id)

            if rewind_ts:
                await self.memory_manager.purge_memories(interaction.channel.id, rewind_ts, from_turn_id=turn_id)

            for turn in deleted_turns or []:
                ids = ([turn["user_message_id"]] if turn.get("user_message_id") else []) + self._bot_ids(turn)
                await self._delete_messages(interaction.channel, ids)

            self.engine.active_sessions.pop(interaction.channel.id, None)

        await interaction.followup.send(f"✅ Rewind Complete.", ephemeral=True)

    @rpg_group.command(name="sync", description="Re-read history and sync memory.")
    async def rpg_sync(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.Thread): 
            return await interaction.response.send_message("Threads only.", ephemeral=True)
        
        await interaction.response.send_message("🔄 **Syncing...** [1/4] 📥 Initializing Engine...", ephemeral=False)
        
        try:
            inter_msg = await interaction.original_response()
            status_msg = await interaction.channel.fetch_message(inter_msg.id)
            
            # CALL ENGINE
            async with self.engine.turn_locks.setdefault(interaction.channel.id, asyncio.Lock()):
                total, chunks = await self.engine.sync_session(interaction.channel, status_msg)
            
            view = discord.ui.View()
            url = f"{WEB_DASHBOARD_URL}/rpg/inspect/{interaction.channel.id}"
            view.add_item(discord.ui.Button(label="🧠 Check Inspector", url=url, style=discord.ButtonStyle.link))
            
            await status_msg.edit(content=f"✅ **Sync Complete:**\n- 📜 Rebuilt **{total}** Turns.\n- 🗂️ Indexed **{chunks}** Memories.\n- 🌍 **World State rebuilt from this thread.**", view=view)
        
        except Exception as e:
            await interaction.followup.send(f"❌ Sync Failed: {e}", ephemeral=True)

    @rpg_group.command(name="history", description="View turn history.")
    async def rpg_history(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.Thread): return
        session = rpg_sessions_collection.find_one({"thread_id": interaction.channel.id})
        history = session.get("turn_history", []) if session else []
        desc = ""
        for i in range(max(0, len(history) - 10), len(history)):
            t = history[i]
            desc += f"**Turn {t.get('turn_id', i+1)}**: {t['input'][:50]}...\n"
        await interaction.response.send_message(embed=discord.Embed(title="📜 History", description=desc or "Empty.", color=discord.Color.blue()), ephemeral=True)

    @rpg_group.command(name="mode", description="Switch Game Mode.")
    @app_commands.choices(mode=[app_commands.Choice(name="Standard", value="standard"), app_commands.Choice(name="Story", value="story")])
    async def rpg_mode(self, interaction: discord.Interaction, mode: str):
        session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": interaction.channel.id}, {"owner_id": 1})
        if not session:
            return await interaction.response.send_message("No adventure found in this thread.", ephemeral=True)
        if interaction.user.id != session.get("owner_id"):
            return await interaction.response.send_message("Only the session owner can change the game mode.", ephemeral=True)
        await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": interaction.channel.id}, {"$set": {"story_mode": (mode=="story")}})
        await interaction.response.send_message(f"Mode set to: **{mode.upper()}**")

    @rpg_group.command(name="uimode", description="Switch between button-based or text-based UI.")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Buttons (Default)", value="buttons"),
        app_commands.Choice(name="Text-Only (Classic)", value="text")
    ])
    async def rpg_uimode(self, interaction: discord.Interaction, mode: str):
        if not isinstance(interaction.channel, discord.Thread):
            return await interaction.response.send_message("This command can only be used within an adventure thread.", ephemeral=True)
        
        session = rpg_sessions_collection.find_one({"thread_id": interaction.channel.id})
        if not session:
            return await interaction.response.send_message("Could not find an active session for this thread.", ephemeral=True)

        # Check if the user is the owner of the session
        if interaction.user.id != session.get("owner_id"):
            return await interaction.response.send_message("Only the session owner (the one who started the game) can change the UI mode.", ephemeral=True)

        rpg_sessions_collection.update_one(
            {"thread_id": interaction.channel.id},
            {"$set": {"ui_mode": mode}}
        )
        await interaction.response.send_message(f"✅ UI mode has been set to: **{mode.capitalize()}**.", ephemeral=True)

    @rpg_group.command(name="web_new", description="Create an adventure via the Web Dashboard.")
    async def rpg_web_new(self, interaction: discord.Interaction):
        token = str(uuid.uuid4())
        rpg_web_tokens_collection.insert_one({"token": token, "user_id": interaction.user.id, "guild_id": interaction.guild_id, "status": "pending", "created_at": datetime.utcnow()})
        url = f"{WEB_DASHBOARD_URL}/rpg/setup?token={token}"
        embed = discord.Embed(title="🌐 Web Setup", description=f"[**Click Here**]({url})", color=discord.Color.blue())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @rpg_group.command(name="personas", description="Manage your saved characters.")
    async def rpg_personas(self, interaction: discord.Interaction):
        token = str(uuid.uuid4())
        rpg_web_tokens_collection.insert_one({"token": token, "user_id": interaction.user.id, "guild_id": interaction.guild_id, "status": "pending", "type": "persona_management", "created_at": datetime.utcnow()})
        url = f"{WEB_DASHBOARD_URL}/rpg/personas?token={token}"
        embed = discord.Embed(title="🎭 Persona Manager", description=f"[**Click Here**]({url})", color=discord.Color.purple())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @rpg_group.command(name="end", description="End the adventure session.")
    async def rpg_end(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.Thread): return
        session = rpg_sessions_collection.find_one({"thread_id": interaction.channel.id})
        if not session: return
        
        if interaction.user.id == session.get("owner_id"): 
            rpg_sessions_collection.update_one({"thread_id": interaction.channel.id}, {"$set": {"active": False}})
            await interaction.channel.send("📕 **Adventure Archived.**")
            await interaction.channel.edit(locked=True, archived=True)
            await interaction.response.send_message("Session closed.", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ Only the adventure's player can end it.", ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not isinstance(message.channel, discord.Thread): return
        
        session = rpg_sessions_collection.find_one({"thread_id": message.channel.id})
        # Single-player: only the adventure's owner plays in its thread.
        if session and message.author.id == session.get("owner_id"):
            if not session.get("active", True): return
            if session.get("status") == SETUP_STATUS:
                # Still setting up from a freeform prompt: replies answer the setup questions.
                if self.quickstart:
                    await self.quickstart.handle_message(message, session)
                return

            tracker.begin(message.channel, [(message.author, 1)], "rpg", "turn")
            prompt = f"{message.author.name}: {message.content}"
            await self.engine.process_turn(
                channel=message.channel, 
                prompt=prompt, 
                user=message.author, 
                message_id=message.id
            )