# cogs/rpg_system/quickstart.py
"""
Start an RPG from a freeform prompt ("Let's play a roleplaying game. You are...").

Flow:
1. The player pastes a request (by @mentioning the bot, posting in the RPG channel, or /rpg quick).
2. The bot opens a private thread and reads the request with the main model, producing a setup
   draft: world, character, starting gear, story preferences, the assumptions it made, and any
   questions it cannot safely assume.
3. The player answers or corrects in the thread, or lets the bot decide; every redraft is shown
   again. The game starts only once the player approves a draft with no open questions.
4. On approval the character, gear and story preferences are saved to the session, and the
   Game Master writes the opening scene. The preferences stay in the system prompt every turn.
"""
from __future__ import annotations

import asyncio
import json
import re

import discord

from utils.ai_client import MAIN_MODEL, get_client, throttled_create
from utils.db import ai_config_collection, rpg_sessions_collection
from utils.interactions import tracker
from .config import RPG_CLASSES
from .utils import RPGLogger
from . import prompts

SETUP_STATUS = "setup"
MAX_QUESTIONS = 3
DECIDE_FOR_ME = "You decide the open questions. List each choice you made as an assumption."

_RPG_REQUEST = re.compile(
    r"\b(role[\s-]?play(?:ing)?|rpg|let'?s play|we(?:'ll| will) play|"
    r"you(?:'re| are) the (?:gm|dm|game master|dungeon master|narrator)|"
    r"game master|dungeon master|isekai|text adventure)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Pure helpers (no Discord, no network), unit-tested
# ---------------------------------------------------------------------------

def looks_like_rpg_setup(text: str) -> bool:
    """Cheap check for a freeform game request, so ordinary chat costs no extra model call."""
    return len((text or "").strip()) >= 120 and bool(_RPG_REQUEST.search(text))


def parse_setup_json(text: str) -> dict | None:
    """The JSON object in a model reply, tolerating code fences and stray text around it."""
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _str(value, limit: int = 2000) -> str:
    return str(value).strip()[:limit] if value is not None else ""


def _str_list(value, limit: int, item_limit: int = 300) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [_str(v, item_limit) for v in value if _str(v)][:limit]


def _int(value, default: int, low: int = 1, high: int = 999) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def normalize_setup(raw: dict) -> dict:
    """Fills defaults and fixes types, so the rest of the code can trust the shape."""
    raw = raw or {}
    char = raw.get("character") if isinstance(raw.get("character"), dict) else {}
    gear = []
    for g in raw.get("starting_gear") or []:
        if isinstance(g, dict) and _str(g.get("name")):
            gear.append({"name": _str(g["name"], 100), "description": _str(g.get("description"), 300)})
        elif isinstance(g, str) and g.strip():
            gear.append({"name": _str(g, 100), "description": ""})
    return {
        "title": _str(raw.get("title"), 60) or "New Adventure",
        "scenario": _str(raw.get("scenario"), 300) or "Custom adventure",
        "lore": _str(raw.get("lore"), 3000),
        "opening": _str(raw.get("opening"), 1000),
        "story_mode": bool(raw.get("story_mode", False)),
        "character": {
            "name": _str(char.get("name"), 80) or "The Protagonist",
            "pronouns": _str(char.get("pronouns"), 40) or "They/Them",
            "age": _str(char.get("age"), 20),
            "class": _str(char.get("class"), 60) or "Freelancer",
            "appearance": _str(char.get("appearance"), 800),
            "personality": _str(char.get("personality"), 800),
            "backstory": _str(char.get("backstory"), 2000),
            "skills": _str_list(char.get("skills"), 8, 60),
            "hp": _int(char.get("hp"), 100),
            "mp": _int(char.get("mp"), 50, low=0),
        },
        "starting_gear": gear[:20],
        "style_rules": _str_list(raw.get("style_rules"), 12),
        "assumptions": _str_list(raw.get("assumptions"), 15),
        "questions": _str_list(raw.get("questions"), MAX_QUESTIONS),
        "user_confirmed": bool(raw.get("user_confirmed", False)),
    }


def should_start(previous: dict | None, latest: dict) -> bool:
    """
    Start only when the player approved a draft they have already seen, and that draft had no
    open questions. Approval in the same message as new information shows a new draft instead.
    """
    return bool(latest.get("user_confirmed") and previous and not previous.get("questions"))


def build_profile(setup: dict) -> dict:
    """The player_stats entry for the character in a setup."""
    c = setup["character"]
    base = RPG_CLASSES.get(c["class"]) or RPG_CLASSES["Freelancer"]
    return {
        "name": c["name"], "class": c["class"], "pronouns": c["pronouns"], "age": c["age"],
        "hp": c["hp"], "max_hp": c["hp"], "mp": c["mp"], "max_mp": c["mp"],
        "stats": dict(base["stats"]), "skills": c["skills"] or list(base["skills"]),
        "alignment": "Unknown", "appearance": c["appearance"] or "Unknown",
        "personality": c["personality"] or "Unknown", "backstory": c["backstory"] or "No history known.",
        "hobbies": "None", "starting_gear": setup["starting_gear"],
    }


def build_opening_prompt(setup: dict) -> str:
    mechanics = "2. **Story Mode Active:** NO DICE." if setup["story_mode"] else "2. **Standard Mode:** Use `roll_d20` for risks."
    opening = prompts.ADVENTURE_START.format(
        scenario_name=setup["scenario"], lore=setup["lore"], mechanics=mechanics
    )
    c = setup["character"]
    return (
        f"{opening}\n\n**PROTAGONIST:** {c['name']} ({c['pronouns']})."
        + (f"\n**OPENING SITUATION:** {setup['opening']}" if setup["opening"] else "")
    )


def setup_for_history(setup: dict) -> str:
    """A draft as the assistant turn of the setup conversation (the model reads its own drafts)."""
    return json.dumps({k: v for k, v in setup.items() if k != "user_confirmed"}, ensure_ascii=False)


def _clip(text: str, limit: int) -> str:
    text = text or "—"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _bullets(items: list[str], limit: int = 1024) -> str:
    return _clip("\n".join(f"• {i}" for i in items), limit) if items else "—"


def summary_embed(setup: dict) -> discord.Embed:
    c = setup["character"]
    asking = bool(setup["questions"])
    embed = discord.Embed(
        title=_clip(f"📝 {setup['title']}", 256),
        description=_clip(f"**{setup['scenario']}**\n\n{setup['lore']}\n\n**Opening:** {setup['opening'] or '—'}", 4000),
        color=discord.Color.orange() if asking else discord.Color.green(),
    )
    who = f"**{c['name']}** ({c['pronouns']}{', ' + c['age'] if c['age'] else ''}) · {c['class']}"
    details = "\n".join(x for x in [
        who,
        f"HP {c['hp']} · MP {c['mp']}",
        f"Skills: {', '.join(c['skills'])}" if c["skills"] else "",
        f"Looks: {c['appearance']}" if c["appearance"] else "",
        f"Personality: {c['personality']}" if c["personality"] else "",
    ] if x)
    embed.add_field(name="🎭 Character", value=_clip(details, 1024), inline=False)
    if c["backstory"]:
        embed.add_field(name="📖 Backstory", value=_clip(c["backstory"], 1024), inline=False)
    embed.add_field(name="🎒 Starting gear", value=_bullets([g["name"] for g in setup["starting_gear"]]), inline=False)
    embed.add_field(name="✍️ How I'll write it", value=_bullets(setup["style_rules"]), inline=False)
    embed.add_field(name="🎲 Mode", value="Story (no dice)" if setup["story_mode"] else "Standard (dice for risky actions)", inline=False)
    embed.add_field(name="⚠️ What I assumed", value=_bullets(setup["assumptions"]), inline=False)
    if asking:
        embed.add_field(name="❓ What I need from you", value=_bullets(setup["questions"]), inline=False)
        embed.set_footer(text="Reply here to answer or change anything, or press \"You decide\".")
    else:
        embed.set_footer(text="Press Start, or reply \"start\". Reply with anything you want changed.")
    return embed


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

async def analyze(conversation: list[dict]) -> dict | None:
    """One setup draft from the conversation so far, or None if the model gave no usable JSON."""
    client = get_client()
    messages = [{"role": "system", "content": prompts.SETUP_ANALYSIS}] + conversation
    for attempt in range(2):
        resp = await throttled_create(lambda: client.chat.completions.create(
            model=MAIN_MODEL, messages=messages, max_tokens=2000, temperature=0.4,
        ))
        data = parse_setup_json(resp.choices[0].message.content or "")
        if data is not None:
            return normalize_setup(data)
        messages = messages + [{"role": "user", "content": "Return ONLY the JSON object described above."}]
    return None


# ---------------------------------------------------------------------------
# Discord flow
# ---------------------------------------------------------------------------

class QuickstartManager:
    def __init__(self, engine):
        self.engine = engine
        self.bot = engine.bot
        self.locks: dict[int, asyncio.Lock] = {}

    def _lock(self, thread_id: int) -> asyncio.Lock:
        return self.locks.setdefault(thread_id, asyncio.Lock())

    async def offer(self, message: discord.Message, text: str, chat_fallback):
        """Asks whether a message that reads like a game request should start one."""
        tracker.begin(message.channel, [(message.author, 1)], "rpg_setup", "offer")
        view = QuickstartOfferView(self, message.author, text, chat_fallback)
        view.message = await message.reply(
            "🎲 This reads like a roleplay setup. Want me to run it as an adventure? "
            "I'll open a private thread, ask about anything unclear, and confirm everything with you before we begin.",
            view=view, mention_author=False,
        )

    async def begin(self, guild: discord.Guild, owner: discord.Member, request: str) -> tuple[discord.Thread | None, str]:
        """Opens the setup thread and posts the first draft. Returns (thread, error message)."""
        config = await asyncio.to_thread(ai_config_collection.find_one, {"_id": str(guild.id)}) or {}
        channel = self.bot.get_channel(config.get("rpg_channel_id") or 0)
        if channel is None:
            return None, "⚠️ No RPG channel is set. An admin can set one with `/config rpg`."

        thread = await channel.create_thread(
            name="🎲 Setting up an adventure", type=discord.ChannelType.private_thread, auto_archive_duration=10080
        )
        await thread.add_user(owner)
        tracker.begin(thread, [(owner, 0)], "rpg_setup", "thread")
        conversation = [{"role": "user", "content": request}]
        doc = self.engine.new_session_doc(
            thread.id, guild.id, owner, "Setting up an adventure", {}, "Setup", "",
            status=SETUP_STATUS, setup=None, setup_conversation=conversation,
        )
        await asyncio.to_thread(rpg_sessions_collection.insert_one, doc)
        RPGLogger.log(thread.id, "system", "FREEFORM SETUP STARTED")

        await thread.send(f"{owner.mention} let's set up your adventure. Here's your request:\n>>> {_clip(request, 1800)}")
        async with self._lock(thread.id):
            await self._redraft(thread, doc)
        return thread, ""

    async def handle_message(self, message: discord.Message, session: dict):
        """A reply from the player in a setup thread: an answer, a change, or an approval."""
        if message.author.id != session.get("owner_id"):
            return
        tracker.begin(message.channel, [(message.author, 1)], "rpg_setup", "reply")
        async with self._lock(message.channel.id):
            session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": message.channel.id})
            if not session or session.get("status") != SETUP_STATUS:
                return
            session["setup_conversation"] = session.get("setup_conversation", []) + [
                {"role": "user", "content": message.content}
            ]
            await self._redraft(message.channel, session)

    async def decide_for_me(self, thread: discord.Thread):
        async with self._lock(thread.id):
            session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": thread.id})
            if not session or session.get("status") != SETUP_STATUS:
                return
            session["setup_conversation"] = session.get("setup_conversation", []) + [
                {"role": "user", "content": DECIDE_FOR_ME}
            ]
            await self._redraft(thread, session)

    async def confirm(self, thread: discord.Thread) -> str:
        """The Start button. Returns an error message, or '' once the game has started."""
        async with self._lock(thread.id):
            session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": thread.id})
            if not session or session.get("status") != SETUP_STATUS:
                return "This adventure has already started."
            setup = session.get("setup")
            if not setup:
                return "There is no draft to start yet."
            if setup.get("questions"):
                return "There are still open questions. Answer them, or press \"You decide\"."
            await self._start(thread, session, setup)
            return ""

    async def _redraft(self, thread: discord.Thread, session: dict):
        conversation = session["setup_conversation"]
        try:
            async with thread.typing():
                setup = await analyze(conversation)
        except Exception as e:
            RPGLogger.log(thread.id, "error", f"Setup analysis failed: {e}")
            setup = None
        if setup is None:
            await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": thread.id},
                                    {"$set": {"setup_conversation": conversation}})
            await thread.send("⚠️ I couldn't work that out. Could you say it again, maybe a little differently?")
            return

        previous = session.get("setup")
        if should_start(previous, setup):
            await self._start(thread, session, previous)
            return

        conversation = conversation + [{"role": "assistant", "content": setup_for_history(setup)}]
        await self._retire_old_buttons(thread, session.get("setup_message_id"))
        view = SetupView(self, thread, session["owner_id"], has_questions=bool(setup["questions"]))
        msg = await thread.send(embed=summary_embed(setup), view=view)
        await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": thread.id}, {"$set": {
            "setup": setup, "setup_conversation": conversation, "setup_message_id": msg.id,
        }})

    async def _retire_old_buttons(self, thread: discord.Thread, message_id):
        if not message_id:
            return
        try:
            old = await thread.fetch_message(message_id)
            await old.edit(view=None)
        except Exception:
            pass

    async def _start(self, thread: discord.Thread, session: dict, setup: dict):
        await self._retire_old_buttons(thread, session.get("setup_message_id"))
        owner_id = session["owner_id"]
        await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": thread.id}, {"$set": {
            "status": "active", "title": setup["title"], "scenario_type": setup["scenario"],
            "lore": setup["lore"], "story_mode": setup["story_mode"], "style_rules": setup["style_rules"],
            "player_stats": {str(owner_id): build_profile(setup)}, "setup": setup,
        }})
        try:
            await thread.edit(name=setup["title"][:100])
        except Exception:
            pass
        RPGLogger.log(thread.id, "system", f"ADVENTURE CREATED: {setup['title']}", details={"scenario": setup["scenario"]})
        await thread.send(f"✅ **{setup['title']}** begins. Write what you do next whenever you're ready.")
        # process_turn takes the thread's turn lock, which is separate from the setup lock held here.
        await self.engine.process_turn(thread, build_opening_prompt(setup))


class QuickstartOfferView(discord.ui.View):
    def __init__(self, manager: QuickstartManager, author: discord.abc.User, request: str, chat_fallback):
        super().__init__(timeout=600)
        self.manager = manager
        self.author = author
        self.request = request
        self.chat_fallback = chat_fallback
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("Only the person who wrote the request can choose.", ephemeral=True)
            return False
        return True

    async def _close(self, interaction: discord.Interaction):
        self.stop()
        try:
            await interaction.message.edit(view=None)
        except Exception:
            pass

    @discord.ui.button(label="Start adventure", style=discord.ButtonStyle.green, emoji="⚔️")
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self._close(interaction)
        thread, error = await self.manager.begin(interaction.guild, interaction.user, self.request)
        await interaction.followup.send(error or f"Opened {thread.mention}. Let's set it up there.")

    @discord.ui.button(label="Just chat", style=discord.ButtonStyle.secondary)
    async def chat_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self._close(interaction)
        await self.chat_fallback()

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except Exception:
                pass


class SetupView(discord.ui.View):
    """Buttons under a setup draft. Typing in the thread does the same, also after a bot restart."""

    def __init__(self, manager: QuickstartManager, thread: discord.Thread, owner_id: int, has_questions: bool):
        super().__init__(timeout=None)
        self.manager = manager
        self.thread = thread
        self.owner_id = owner_id
        if has_questions:
            self.remove_item(self.start_btn)
        else:
            self.remove_item(self.decide_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the player setting up this adventure can do that.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Start", style=discord.ButtonStyle.green, emoji="✅")
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        error = await self.manager.confirm(self.thread)
        if error:
            await interaction.followup.send(error, ephemeral=True)

    @discord.ui.button(label="You decide", style=discord.ButtonStyle.blurple, emoji="🎲")
    async def decide_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.manager.decide_for_me(self.thread)


class QuickstartModal(discord.ui.Modal, title="Start an adventure from a prompt"):
    request = discord.ui.TextInput(
        label="Describe the game you want",
        style=discord.TextStyle.paragraph,
        placeholder="Let's play a roleplaying game. I'm a student teleported to a world of magic...",
        min_length=20, max_length=4000,
    )

    def __init__(self, manager: QuickstartManager):
        super().__init__()
        self.manager = manager

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        thread, error = await self.manager.begin(interaction.guild, interaction.user, str(self.request.value))
        await interaction.followup.send(error or f"Opened {thread.mention}. Let's set it up there.", ephemeral=True)
