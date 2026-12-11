# cogs/scam_guard_cog.py
"""
Catches hacked accounts that post scams (fake MrBeast/crypto giveaways, Nitro phishing...).

Two detectors, neither of which calls an AI model:
- Content: utils/scam_rules.assess_message judges the text and links of each message.
- Spread: the same link or image posted in several channels within a minute. This catches the
  common version that is only screenshots, with no text to read.

Strong evidence: give the member the server's review role, delete their recent messages everywhere,
and report to the log channel with a transcript of what was removed. Weak evidence, or anything
from staff: report only, so a wrong guess never punishes anyone.

Off until an admin runs /scam setup.
"""
import asyncio
import io
import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.db import ai_config_collection
from utils.scam_rules import SCAM, SUSPICIOUS, Verdict, assess_message, clean_text, has_untrusted_link

logger = logging.getLogger(__name__)

SPREAD_CHANNELS = 3          # Same content in this many channels...
SPREAD_SECONDS = 60          # ...within this time means the account is being used to spam.
ALERT_COOLDOWN = 600         # Seconds between "suspicious" alerts about the same member
MAX_TRACKED_MEMBERS = 5000
SWEEP_LIMIT = 1000           # Newest messages to look through per channel


@dataclass
class Post:
    time: float
    channel_id: int
    fingerprint: tuple


class SpreadTracker:
    """Remembers each member's latest links and images, to notice the same one across channels."""

    def __init__(self):
        self._posts: OrderedDict[tuple[int, int], deque[Post]] = OrderedDict()

    def add(self, key: tuple[int, int], now: float, channel_id: int, fingerprint: tuple) -> int:
        """Records a post. Returns how many different channels got this same content in the last minute."""
        posts = self._posts.setdefault(key, deque(maxlen=50))
        self._posts.move_to_end(key)
        while len(self._posts) > MAX_TRACKED_MEMBERS:
            self._posts.popitem(last=False)
        posts.append(Post(now, channel_id, fingerprint))
        # Compare times both ways: an edited old message arrives late with its original time.
        return len({p.channel_id for p in posts
                    if p.fingerprint == fingerprint and abs(now - p.time) <= SPREAD_SECONDS})

    def forget(self, key: tuple[int, int]):
        self._posts.pop(key, None)


def message_parts(message) -> tuple[str, list]:
    """A message's text and attachments, including those inside a forwarded message."""
    sources = [message, *(getattr(message, "message_snapshots", None) or [])]
    text = "\n".join(s.content for s in sources if s.content)
    return text, [a for s in sources for a in s.attachments]


def spread_fingerprint(text: str, attachments: list) -> tuple | None:
    """Identifies content worth tracking across channels. None for plain chat and well-known links."""
    if not attachments and not has_untrusted_link(text):
        return None
    # File names are often randomised, so images are matched by size and dimensions.
    files = tuple(sorted((a.size, a.width or 0, a.height or 0) for a in attachments))
    return " ".join(clean_text(text).lower().split()), files


def is_staff(member: discord.Member) -> bool:
    return member.guild_permissions.manage_messages or member.guild_permissions.administrator


def role_problem(guild: discord.Guild, role: discord.Role) -> str | None:
    """Why the bot cannot assign this role, or None if it can."""
    if role.is_default() or role.managed:
        return f"{role.mention} is managed by Discord or another app and can't be assigned."
    if not guild.me.guild_permissions.manage_roles:
        return "I need the **Manage Roles** permission."
    if role >= guild.me.top_role:
        return f"My own role must be above {role.mention} in Server Settings → Roles."
    return None


class ScamGuardCog(commands.Cog):
    scam_group = app_commands.Group(
        name="scam", description="🛡️ Catch hacked accounts that post scams.",
        guild_only=True, default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.settings: dict[int, dict] = {}   # guild_id -> settings, so no database read per message
        self.tracker = SpreadTracker()
        self.handling: set[tuple[int, int]] = set()   # Members being dealt with right now
        self.last_alert: dict[tuple[int, int], float] = {}
        self.report_menu = app_commands.ContextMenu(name="Mark as scam", callback=self.mark_as_scam)
        self.report_menu.default_permissions = discord.Permissions(manage_messages=True)
        self.report_menu.guild_only = True
        self.report_menu.error(self.cog_app_command_error)

    async def cog_load(self):
        docs = await asyncio.to_thread(lambda: list(ai_config_collection.find({"scam_guard.enabled": True})))
        self.settings = {int(d["_id"]): d["scam_guard"] for d in docs}
        self.bot.tree.add_command(self.report_menu)

    async def cog_unload(self):
        self.bot.tree.remove_command(self.report_menu.name, type=self.report_menu.type)

    async def _save(self, guild_id: int, settings: dict):
        await asyncio.to_thread(
            ai_config_collection.update_one, {"_id": str(guild_id)}, {"$set": {"scam_guard": settings}}, upsert=True
        )
        if settings.get("enabled"):
            self.settings[guild_id] = settings
        else:
            self.settings.pop(guild_id, None)

    # --- DETECTION ---

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot or not isinstance(message.author, discord.Member):
            return
        settings = self.settings.get(message.guild.id)
        if settings:
            await self.inspect(message, settings)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Link previews also fire this event, so only look again when the text changed.
        if before.content != after.content:
            await self.on_message(after)

    async def inspect(self, message: discord.Message, settings: dict):
        key = (message.guild.id, message.author.id)
        if key in self.handling:
            # Still posting while the cleanup runs: the sweep may already have passed this channel.
            await self._try_delete(message)
            return

        verdict = self.judge(message, key)
        if verdict.level is None:
            return
        if verdict.level == SCAM and not settings.get("alert_only") and not is_staff(message.author):
            await self.respond(message, settings, verdict.reasons)
            return

        now = time.monotonic()
        if now - self.last_alert.get(key, float("-inf")) < ALERT_COOLDOWN:
            return
        self.last_alert[key] = now
        if verdict.level == SUSPICIOUS:
            note = "Nothing was done. Right-click the message → Apps → **Mark as scam** if it is one."
        elif is_staff(message.author):
            note = "Nothing was done because this member is staff. **Their account may be hacked.**"
        else:
            note = "Nothing was done because the guard is in alert-only mode."
        await self._report(message, settings, "⚠️ Possible scam", verdict.reasons, note, discord.Color.orange())

    def judge(self, message: discord.Message, key: tuple[int, int]) -> Verdict:
        text, attachments = message_parts(message)
        verdict = assess_message(text)
        if verdict.level != SCAM:
            fingerprint = spread_fingerprint(text, attachments)
            if fingerprint:
                channels = self.tracker.add(key, message.created_at.timestamp(), message.channel.id, fingerprint)
                if channels >= SPREAD_CHANNELS:
                    what = "images or files" if attachments else "link"
                    return Verdict(SCAM, [f"Same {what} posted in {channels} channels within {SPREAD_SECONDS} seconds"])
        return verdict

    # --- RESPONSE ---

    async def respond(self, message: discord.Message, settings: dict, reasons: list[str]):
        """Review role first (to stop more posts), then delete recent messages, then tell staff."""
        guild, member = message.guild, message.author
        key = (guild.id, member.id)
        if key in self.handling:
            return
        self.handling.add(key)
        try:
            problems, role_given = [], False
            role = guild.get_role(settings["role_id"])
            if role is None:
                problems.append("The review role no longer exists. Run `/scam setup` again.")
            else:
                try:
                    await member.add_roles(role, reason=f"Scam guard: {reasons[0]}"[:500])
                    role_given = True
                except discord.HTTPException as e:
                    problems.append(f"Couldn't give {role.mention}: {role_problem(guild, role) or e}")

            minutes = settings.get("delete_minutes", 30)
            removed, failed = await self.sweep(guild, member.id, minutes)
            # The sweep skips messages older than the window, such as an old one a moderator marked.
            if message.id not in {m.id for m in removed} and await self._try_delete(message):
                removed.append(message)
            if failed:
                problems.append("Couldn't clean up: " + ", ".join(c.mention for c in failed[:10])
                                + ". I need **Manage Messages** and **Read Message History** there.")

            given = f"Gave them {role.mention}. " if role_given else ""
            note = (f"{given}Deleted {len(removed)} message(s) from the last {minutes} minutes.\n"
                    f"Once they have their account back, run `/scam clear`.")
            if problems:
                note += "\n\n**Needs attention**\n" + "\n".join(f"• {p}" for p in problems)
            await self._report(message, settings, "🛡️ Scam removed", reasons, note, discord.Color.red(), removed)
            logger.info(f"Scam guard acted in guild {guild.id} on member {member.id}: {reasons[0]}")
        finally:
            self.handling.discard(key)
            self.tracker.forget(key)

    async def sweep(self, guild: discord.Guild, member_id: int, minutes: int) -> tuple[list, list]:
        """Deletes the member's messages from the last `minutes` in every channel. Returns (messages, failed channels)."""
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        oldest_id = discord.utils.time_snowflake(cutoff)
        # Channels with nothing new since the cutoff need no request at all.
        channels = [
            c for c in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads]
            if c.last_message_id and c.last_message_id >= oldest_id and c.permissions_for(guild.me).view_channel
        ]
        removed, failed = [], []
        limit = asyncio.Semaphore(5)

        async def clean(channel):
            async with limit:
                try:
                    found = [m async for m in channel.history(after=cutoff, limit=SWEEP_LIMIT, oldest_first=False)
                             if m.author.id == member_id]
                    for i in range(0, len(found), 100):
                        await channel.delete_messages(found[i:i + 100], reason="Scam guard")
                        removed.extend(found[i:i + 100])
                except discord.NotFound:
                    pass  # Already deleted by someone else
                except discord.HTTPException as e:
                    logger.warning(f"Scam guard could not clean channel {channel.id}: {e}")
                    failed.append(channel)

        await asyncio.gather(*(clean(c) for c in channels))
        return removed, failed

    async def _try_delete(self, message: discord.Message) -> bool:
        try:
            await message.delete()
            return True
        except discord.HTTPException:
            return False

    async def _report(self, message, settings, title, reasons, note, color, removed=None):
        channel = message.guild.get_channel(settings["log_channel_id"])
        if channel is None:
            logger.warning(f"Scam guard log channel is missing in guild {message.guild.id}")
            return
        text, attachments = message_parts(message)
        embed = discord.Embed(title=title, description=note, color=color, timestamp=message.created_at)
        embed.add_field(name="Member", value=f"{message.author.mention} (`{message.author.id}`)")
        where = message.channel.mention if removed else f"[{message.channel.name}]({message.jump_url})"
        embed.add_field(name="Channel", value=where)
        embed.add_field(name="Why", value="\n".join(f"• {r}" for r in reasons)[:1024], inline=False)
        if text:
            # A code block keeps scam links from being clickable.
            embed.add_field(name="Message", value=f"```{text[:900].replace('`', chr(39))}```", inline=False)
        if attachments:
            embed.add_field(name="Attachments", value=str(len(attachments)))
        options = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
        if removed:
            options["file"] = discord.File(io.BytesIO(transcript(removed).encode("utf-8")), "deleted_messages.txt")
        try:
            await channel.send(**options)
        except discord.HTTPException as e:
            logger.warning(f"Scam guard could not post to its log channel in guild {message.guild.id}: {e}")

    # --- COMMANDS ---

    @scam_group.command(name="setup", description="Turn the scam guard on.")
    @app_commands.describe(
        role="Role to give a hacked account, e.g. your 'under review' role",
        log_channel="Staff channel for reports",
        delete_minutes="How far back to delete their messages (default 30)",
        alert_only="Only report, never act. Useful for a trial run.",
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_guard(self, interaction: discord.Interaction, role: discord.Role, log_channel: discord.TextChannel,
                          delete_minutes: app_commands.Range[int, 1, 1440] = 30, alert_only: bool = False):
        guild = interaction.guild
        problem = role_problem(guild, role)
        if problem:
            return await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
        here = log_channel.permissions_for(guild.me)
        if not (here.view_channel and here.send_messages and here.embed_links and here.attach_files):
            return await interaction.response.send_message(
                f"❌ In {log_channel.mention} I need View Channel, Send Messages, Embed Links and Attach Files.",
                ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        await self._save(guild.id, {
            "enabled": True, "role_id": role.id, "log_channel_id": log_channel.id,
            "delete_minutes": delete_minutes, "alert_only": alert_only,
        })
        if alert_only:
            text = f"✅ Scam guard is on in **alert-only** mode. Reports go to {log_channel.mention}."
        else:
            text = (f"✅ Scam guard is on. Hacked accounts get {role.mention}, their messages from the last "
                    f"{delete_minutes} minutes are deleted, and a report goes to {log_channel.mention}.\n"
                    f"The role only stops them if its permissions block sending messages in your channels.")
        perms = guild.me.guild_permissions
        if not (perms.manage_messages and perms.read_message_history):
            text += "\n⚠️ I also need **Manage Messages** and **Read Message History** to delete their messages."
        await interaction.followup.send(text, ephemeral=True)

    @scam_group.command(name="off", description="Turn the scam guard off.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def turn_off(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._save(interaction.guild_id, {**self.settings.get(interaction.guild_id, {}), "enabled": False})
        await interaction.followup.send("✅ Scam guard is off.", ephemeral=True)

    @scam_group.command(name="clear", description="Remove the review role once a member has their account back.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def clear(self, interaction: discord.Interaction, member: discord.Member):
        settings = self.settings.get(interaction.guild_id)
        role = interaction.guild.get_role(settings["role_id"]) if settings else None
        if role is None or role not in member.roles:
            return await interaction.response.send_message(f"{member.mention} is not under review.", ephemeral=True)
        try:
            await member.remove_roles(role, reason=f"Cleared by {interaction.user}")
        except discord.HTTPException:
            problem = role_problem(interaction.guild, role) or "Discord refused the change."
            return await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
        await interaction.response.send_message(f"✅ {member.mention} is no longer under review.", ephemeral=True)

    @app_commands.checks.has_permissions(manage_messages=True)
    async def mark_as_scam(self, interaction: discord.Interaction, message: discord.Message):
        """Right-click a message → Apps → Mark as scam. For anything the detectors miss."""
        settings = self.settings.get(interaction.guild_id)
        if not settings:
            return await interaction.response.send_message("Run `/scam setup` first.", ephemeral=True)
        member = interaction.guild.get_member(message.author.id)
        if member is None or member.bot or is_staff(member):
            return await interaction.response.send_message(
                "I can only do this for regular members who are still in the server.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        message.author = member
        await self.respond(message, settings, [f"Marked as a scam by {interaction.user.mention}"])
        await interaction.followup.send("Done. The report is in the log channel.", ephemeral=True)

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.MissingPermissions):
            text = "❌ You don't have permission to do that."
        else:
            logger.error(f"Scam guard command failed: {error}", exc_info=error)
            text = "❌ Something went wrong. The details are in the bot's log."
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(text, ephemeral=True)


def transcript(messages: list) -> str:
    """Plain-text record of deleted messages, oldest first."""
    lines = []
    for m in sorted(messages, key=lambda m: m.created_at):
        text, attachments = message_parts(m)
        files = f" [{len(attachments)} attachment(s)]" if attachments else ""
        lines.append(f"[{m.created_at:%Y-%m-%d %H:%M:%S} UTC] #{m.channel.name}: {text}{files}")
    return "\n".join(lines)


async def setup(bot: commands.Bot):
    await bot.add_cog(ScamGuardCog(bot))
