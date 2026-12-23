# cogs/rpg_system/engine.py
import discord
import os
import asyncio
import random
import traceback
import json
import re
from datetime import datetime, timezone

from utils.db import (
    rpg_sessions_collection, rpg_world_state_collection,
    ai_config_collection, rpg_vector_memory_collection
)
from utils.ai_client import get_client, MAIN_MODEL, FAST_MODEL, throttled_create

from .config import RPG_CLASSES
from . import prompts, tools, npcs, style_check, player_input
from .utils import RPGLogger, StatusManager, sanitize_age, parse_narrative_response, is_story_reply
from .ui import StoryView
from utils.interactions import tracker

# ---------------------------------------------------------------------------
# RPG Tool Schemas (OpenAI JSON format)
# ---------------------------------------------------------------------------

RPG_MAIN_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "grant_item_to_player",
            "description": "Adds an item to the player's permanent inventory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "The player's Discord user ID."},
                    "item_name": {"type": "string", "description": "The name of the item to grant."},
                    "description": {"type": "string", "description": "A brief description of the item."}
                },
                "required": ["user_id", "item_name", "description"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "modify_player_stats",
            "description": "Modifies player HP/MP stats (e.g., applying damage, healing, or deducting mana).",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "user_id": {"type": "string"},
                    "hp_change": {"type": "integer", "description": "Change in HP (negative for damage, positive for healing). Default 0."},
                    "mp_change": {"type": "integer", "description": "Change in MP (negative for spell cost, positive for restore). Default 0."}
                },
                "required": ["thread_id", "user_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "Searches the AI's deep memory banks to recall historical facts, nostalgic memories, or background information about a specific query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "query": {"type": "string", "description": "The specific subject, person, or event to remember."}
                },
                "required": ["thread_id", "query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "roll_d20",
            "description": "Simulates rolling a 20-sided die for skill checks and combat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "check_type": {"type": "string", "description": "The type of check (e.g. 'Stealth', 'Perception')."},
                    "difficulty": {"type": "integer", "description": "The difficulty class (DC) to beat."},
                    "modifier": {"type": "integer", "description": "Modifier to add to the roll."},
                    "stat_label": {"type": "string", "description": "The stat being checked."}
                },
                "required": ["check_type", "difficulty"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_journal",
            "description": "Adds a new entry to the adventure journal.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "log_entry": {"type": "string", "description": "The journal entry text."}
                },
                "required": ["thread_id", "log_entry"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_world_entity",
            "description": (
                "Updates or creates an NPC, location, quest, or event in the world state. For an NPC you may pass "
                "their real name, an alias or the description they are known by: an existing person is updated, not duplicated."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "category": {"type": "string", "enum": ["npc", "location", "quest", "event"], "description": "The category of the entity."},
                    "name": {"type": "string", "description": "The entity's name. For an NPC, their real name if the story has revealed it (even only to the narrator), otherwise a short description."},
                    "details": {"type": "string", "description": "A description of the entity."},
                    "status": {"type": "string", "description": (
                        "NPC: 'active' (in the current scene), 'companion' (travels with the player), "
                        "'background' (not in the scene) or 'dead'. Quest: 'active', 'completed' or 'failed'. "
                        "Location: 'active' only for where the scene now is, else 'background'.")},
                    "attributes": {"type": "object", "description": "Additional key-value attributes (e.g. race, gender, role, location, appearance, personality)."},
                    "memory_add": {"type": "string", "description": "NPC only: a one-sentence first-person memory of what just happened."},
                    "age": {"type": "string", "description": "The entity's age (for NPCs)."},
                    "previous_name": {"type": "string", "description": "NPC only: the name or description this person was recorded under before, when you now learn their real name. Renames them and keeps their history."},
                    "aliases": {"type": "array", "items": {"type": "string"}, "description": "NPC only: other names or descriptions this same person has been called."},
                    "name_known": {"type": "boolean", "description": "NPC only: true once the player character has learned this name in the story (it was said aloud, written, or the NPC introduced themself)."},
                    "descriptor": {"type": "string", "description": "NPC only: how the player character would describe them while the name is unknown, e.g. 'the thin girl in the torn dress'."},
                    "relationship_change": {"type": "integer", "description": "NPC only: how this scene changed their feelings toward the player character, -25 to 25 (e.g. saved their life +20, threatened them -15). Omit if unchanged."},
                    "relationship_reason": {"type": "string", "description": "NPC only: why the relationship changed, one short sentence."},
                    "starting_relationship": {"type": "integer", "description": "NPC only, set once: how close they already were to the player character BEFORE the story began, from the lore and their backstory, -100 to 100 (stranger 0, neighbour 15, old friend 50, childhood friend or family who raised them 70-85, sworn enemy -70). Applied once; later changes add to it."},
                    "bonds": {"type": "array", "description": "NPC only: how this person relates to OTHER NPCs (not the player character). One item per person; send only new or changed bonds.", "items": {"type": "object", "properties": {
                        "with": {"type": "string", "description": "The other NPC's name as recorded."},
                        "tie": {"type": "string", "description": "What they are to each other: 'her mother', 'older brother', 'his boss', 'rival from the same village', 'stranger'."},
                        "closeness": {"type": "integer", "description": "-100 (hate) to 100 (would die for them), from their shared past and what has happened."},
                        "how": {"type": "string", "description": "How it shows, one short phrase: 'bickers fondly, trusts her completely', 'fears him, obeys at once'."}},
                        "required": ["with", "tie"]}},
                    "goal": {"type": "string", "description": "NPC only: what they want right now."},
                    "faction": {"type": "string", "description": "NPC only: the group they belong to, if any."},
                    "personality": {"type": "string", "description": "NPC only: 2-4 lasting traits that shape how they act, e.g. 'timid, stubborn, protective of her brother'."},
                    "voice": {"type": "string", "description": "NPC only: how they talk, e.g. 'short sentences, local slang, swears when angry' or 'stammers, barely speaks to strangers'."},
                    "mood": {"type": "string", "description": "NPC only: how they feel at the end of this scene, how strongly, why, and how it shows, e.g. 'in shock, shaking, cannot speak: just watched four goblins die'."},
                    "backstory": {"type": "string", "description": "NPC only: 1-3 sentences of their past that explain who they are and how they behave. Invent it if the story has not said."},
                    "languages": {"type": "array", "items": {"type": "string"}, "description": "NPC only: every language they speak, e.g. ['Goblin'] or ['Common', 'Elvish']."},
                    "does_not_know": {"type": "string", "description": "NPC only: what matters now that they have not learned, at most 30 words: names nobody told them, where the player character comes from, what an object is, what was said out of their hearing or in a language they do not speak."},
                    "fear": {"type": "integer", "description": "NPC only: how afraid they are at the end of the scene, 0 (at ease) to 10 (terror)."},
                    "fear_reason": {"type": "string", "description": "NPC only: the event in this scene that made fear jump by more than 2. Leave out for ordinary change."}
                },
                "required": ["thread_id", "category", "name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_environment",
            "description": "Updates the world's time and weather.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "time_str": {"type": "string", "description": "Current time (e.g. '14:30')."},
                    "weather": {"type": "string", "description": "Current weather description."},
                    "minutes_passed": {"type": "integer", "description": "Minutes elapsed since last update."}
                },
                "required": ["thread_id", "time_str", "weather"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "merge_npcs",
            "description": "Records that two NPC entries are the same person (e.g. 'The Captive Girl' and 'Lira'). Keeps one entry with both histories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "keep_name": {"type": "string", "description": "The entry to keep: the person's real name if known."},
                    "duplicate_name": {"type": "string", "description": "The other entry, which is removed."}
                },
                "required": ["thread_id", "keep_name", "duplicate_name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_story_log",
            "description": "Manages the ongoing story events or pending NPC actions/orders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "action": {"type": "string", "description": "Brief title of the pending event/action. To change or settle an entry on record, give its title exactly as recorded."},
                    "note": {"type": "string", "description": "Detailed note about the event."},
                    "status": {"type": "string", "description": "Status: 'pending' or 'resolved'."}
                },
                "required": ["thread_id", "action", "note"]
            }
        }
    },
]

import copy

ENTITY_ARGS = {"category", "name", "details", "status", "attributes", "memory_add", "age", "previous_name",
               "aliases", "name_known", "descriptor", "relationship_change", "relationship_reason", "goal", "faction",
               "personality", "voice", "mood", "backstory", "starting_relationship", "bonds",
               "languages", "does_not_know", "fear", "fear_reason"}

RPG_SCENE_TOOL = {
    "type": "function",
    "function": {
        "name": "update_scene",
        "description": "Records exactly how things stand at the END of the scene. Replaces the last record, so give everyone who is still here.",
        "parameters": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "description": "The exact spot, and the light if it matters."},
                "people": {"type": "array", "description": "Everyone still in the scene, the player character included.", "items": {"type": "object", "properties": {
                    "name": {"type": "string", "description": "As recorded."},
                    "position": {"type": "string", "description": "Where they are and how: standing, lying, behind what, next to whom."},
                    "condition": {"type": "string", "description": "Injuries, and whether they are tied, chained or free. Leave out if nothing is wrong."},
                    "holding": {"type": "string", "description": "What they hold or have just taken. Leave out if nothing."}},
                    "required": ["name", "position"]}},
                "left": {"type": "string", "description": "Who has gone, how many and which way. Keep earlier ones who may still matter."},
                "time": {"type": "string", "description": "The time of day in the story, e.g. 'late afternoon' or '08:15', only if the story shows it."},
                "weather": {"type": "string", "description": "Only if the story shows it."}
            },
            "required": ["people"]
        }
    }
}
RPG_SCRIBE_TOOLS = []
for t in RPG_MAIN_TOOLS:
    if t["function"]["name"] in ("update_world_entity", "manage_story_log", "merge_npcs"):
        t_copy = copy.deepcopy(t)
        params = t_copy["function"]["parameters"]
        if "thread_id" in params.get("properties", {}):
            del params["properties"]["thread_id"]
        if "thread_id" in params.get("required", []):
            params["required"].remove("thread_id")
        RPG_SCRIBE_TOOLS.append(t_copy)


def scribe_checklist(scene_calls, people_calls, player_name) -> tuple[list[str], list[str]]:
    """(who is in the scene besides the player character, whom the Scribe wrote an NPC record for)."""
    def args(calls, name):
        for tc in calls:
            if tc.function.name == name:
                try:
                    yield json.loads(tc.function.arguments)
                except ValueError:
                    pass

    player = set(npcs.norm(player_name).split())
    present = [str(p["name"]) for a in args(scene_calls, "update_scene") for p in a.get("people") or []
               if isinstance(p, dict) and p.get("name") and not player & set(npcs.norm(str(p["name"])).split())]
    recorded = {str(a["name"]) for a in args(people_calls, "update_world_entity")
                if a.get("category") == "npc" and a.get("name")}
    return present, sorted(recorded)


def player_error_message(e: Exception) -> str:
    """What the player sees when a turn fails: short and actionable. The full error goes to the logs
    (provider errors can be thousands of characters, past Discord's message limit)."""
    status = getattr(e, "status_code", None)
    text = str(e)
    if status == 402 or "more credits" in text or "Payment Required" in text:
        return ("⚠️ **The AI account is out of credits**, so this turn could not be written. Add credits on "
                "OpenRouter (<https://openrouter.ai/settings/credits>), then send your action again.")
    if status == 429:
        return "⚠️ **The AI is busy right now (rate limit).** Wait a minute, then send your action again."
    if status in (500, 502, 503, 504) or "timed out" in text.lower():
        return "⚠️ **The AI service did not answer.** Send your action again in a moment."
    short = text if len(text) <= 300 else text[:300] + "…"
    return f"⚠️ **Game Error:** {short}"


SCRIBE_WAIT = 20  # seconds a new turn waits for the notes on the last one
# What the bot posts in a story thread that is not part of the story.
STATUS_MARKS = ("-# ", "⚠️", "🔄", "✅", "❌", "⏳", "🧠", "📕", "🌍", "Mode set to:")


class RPGEngine:
    # Whole words only ("go" must not match "goblins"); the \w* lets "shoots" and "attacking" count.
    _ACTION_WORDS = re.compile(
        r"\b(attack|cast|shoot|shot|fire|fight|run|charge|grab|dodge|climb|break|stab|slash|swing|punch|kick|"
        r"throw|jump|duck|tackle|flee|aim)\w*")

    def __init__(self, bot, model_unused=None, memory_manager=None, scribe_model_unused=None):
        self.bot = bot
        self.memory_manager = memory_manager
        # Per-thread scratch state between turns: {channel_id: {"owner_id", "last_prompt", "last_roll_result", "active_npcs"}}.
        # The prompt itself is rebuilt from the database every turn (see _build_turn_messages).
        self.active_sessions = {}
        # One turn at a time per thread, so simultaneous posts queue instead of racing.
        self.turn_locks: dict[int, asyncio.Lock] = {}
        self.scribe_tasks: dict[int, dict] = {}  # thread -> {background Scribe task: turn id or None}

    def _turn_state(self, channel_id, session_db):
        """Returns the scratch state kept between turns for this thread (dice lock, last prompt)."""
        if channel_id not in self.active_sessions:
            self.active_sessions[channel_id] = {
                'owner_id': session_db['owner_id'],
                'last_prompt': None,
                'last_roll_result': None,
                'active_npcs': [],
            }
        return self.active_sessions[channel_id]

    @staticmethod
    def _mature_allowed(channel):
        """Mature content only in channels Discord marks age-restricted (threads follow their parent).
        RPG_MATURE_CONTENT=off turns it off everywhere."""
        if os.environ.get("RPG_MATURE_CONTENT", "nsfw_channels").strip().lower() in ("off", "false", "0", "no"):
            return False
        is_nsfw = getattr(channel, "is_nsfw", None)
        try:
            return bool(is_nsfw()) if callable(is_nsfw) else False
        except Exception:
            return False

    async def _build_turn_messages(self, channel_id, session_db, user_input, mature=False):
        """
        Builds a fresh prompt for this turn from the database: rules, world sheet, player
        profiles, recent turns and relevant memories. Rebuilding every turn means world
        changes (from tools or the Scribe) reach the model immediately, and no tool
        messages from earlier turns are carried over.
        """
        memory_block, debug_data = await self.memory_manager.build_context_block(
            session_db, user_input, logger=RPGLogger.log
        )
        active_npcs = debug_data.get("world_entities", {}).get("active_npcs", [])
        start = debug_data.get("transcript_start")
        if start is not None and start != session_db.get("transcript_start_turn"):
            await asyncio.to_thread(
                rpg_sessions_collection.update_one,
                {"thread_id": channel_id}, {"$set": {"transcript_start_turn": start}},
            )
        RPGLogger.log(channel_id, "system", "Context Built", details={
            "components": list(debug_data.keys()),
            "rag_hits": debug_data.get("rag_hits_count", 0),
            "active_npcs": active_npcs
        })
        system_prime = prompts.build_system_prompt(session_db, memory_block, mature=mature)
        return [{"role": "system", "content": system_prime}], active_npcs

    @staticmethod
    def _format_player_status(session_db):
        """The player's status line. Games are single-player: the owner is the player."""
        players = session_db.get("player_stats", {})
        uid = str(session_db.get("owner_id"))
        p = players.get(uid) or next(iter(players.values()), None)
        if not p:
            return "[STATUS: No player registered]"
        return (f"[PLAYER: {p.get('name', 'Player')} - "
                f"HP {p.get('hp', 0)}/{p.get('max_hp', 100)} | MP {p.get('mp', 0)}/{p.get('max_mp', 50)}]")

    async def process_turn(self, channel, prompt, user=None, is_reroll=False, message_id=None):
        lock = self.turn_locks.setdefault(channel.id, asyncio.Lock())
        async with lock:
            await self.restore_interrupted_reroll(channel.id)
            await self._process_turn_locked(channel, prompt, user, is_reroll, message_id)

    async def restore_interrupted_reroll(self, channel_id):
        """Puts the old reply back when the bot was stopped in the middle of a reroll."""
        session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel_id})
        saved = (session or {}).get("reply_versions") or {}
        if saved.get("rerolling"):
            await self.use_version(channel_id, saved["items"], saved["shown"])

    async def use_version(self, channel_id, items, shown):
        """Makes one version of the newest reply the real one, and has the Scribe read it if it never did."""
        if await asyncio.to_thread(self.memory_manager.use_version, channel_id, items, shown):
            return
        turn = items[shown]
        session = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel_id})
        self._note_scene(channel_id, session, turn["user_name"], player_input.split_ooc(turn["input"])[0],
                         turn["output"], turn["turn_id"])

    def _note_scene(self, channel_id, session_db, user_name, story_input, text, turn_id, active_npcs=None):
        p_name = self._character_name(session_db, user_name)
        scene = f"[PLAYER ({p_name})]: {story_input}\n\n[NARRATOR]:\n{text}"
        self.start_scribe(channel_id, scene, p_name, active_npcs, snapshot_turn=turn_id)

    async def _process_turn_locked(self, channel, prompt, user, is_reroll, message_id, hint="", rejected=""):
        """hint: what the player wants changed in a reroll. rejected: the reply they are rerolling."""
        client = get_client()
        processing_msg = None
        pending = [t for t in self.scribe_tasks.get(channel.id, {}) if not t.done()]
        if pending:  # the notes on the last scene are still being written: do not start from old ones
            processing_msg = await channel.send("🧠 **Catching up on the last scene...**")
            await asyncio.wait(pending, timeout=SCRIBE_WAIT)
        # Read inside the lock so a queued turn sees the previous turn's results and turn number.
        session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
        if not session_db:
            return

        processing_msg = processing_msg or await channel.send("🧠 **Reading Campaign History...**")
        status = StatusManager(processing_msg)

        try:
            await RPGLogger.broadcast(channel.id, "START_TURN", "Processing User Input", {"input": prompt})

            if await self.memory_manager.archive_old_turns(channel.id, session_db):
                session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
            # What the player character does, apart from what the player says to the game master (OOC).
            action, ooc_note = player_input.split_ooc(prompt)
            p_full_name = self._character_name(session_db, "")
            is_opening = not session_db.get("turn_history") and user is None
            await self._ensure_world_card(channel.id, session_db)
            new_rule = ""
            if ooc_note:  # on a reroll too: removing the old turn removed its rule
                new_rule = await self._remember_ooc(channel.id, session_db, ooc_note, p_full_name)
            story_input = action or "(No in-character action this turn: the player only left an out-of-character note.)"
            messages, active_npcs = await self._build_turn_messages(
                channel.id, session_db, story_input, mature=self._mature_allowed(channel))
            session_data = self._turn_state(channel.id, session_db)
            session_data['active_npcs'] = active_npcs
            session_data['owner_id'] = session_db.get('owner_id')

            if active_npcs:
                await status.set(f"Recalling {', '.join(active_npcs[:2])}...")
            else:
                await status.set("Scanning World State...")

            current_turn_id = session_db.get("total_turns", 0) + 1

            # --- HUD (State Injection) ---
            world_data = (await asyncio.to_thread(rpg_world_state_collection.find_one, {"thread_id": channel.id})) or {}
            locs = world_data.get("locations", {})
            active_loc = next((l['name'] for l in locs.values() if l.get('status') == 'active'), None)
            quests = world_data.get("quests", {})
            active_q = next((q['name'] for q in quests.values() if q.get('status') == 'active'), None)
            env = world_data.get("environment", {})
            facts = [f"{label}: {value}" for label, value in
                     (("Time", env.get("time")), ("Location", active_loc), ("Quest", active_q)) if value]
            hud_update = (
                f"[{' | '.join([f'Turn {current_turn_id} '] + facts)}]\n"
                f"{self._format_player_status(session_db)} (Mention these only when they matter to the action.)\n"
                f"{npcs.scene_block(world_data, p_full_name)}"
            )

            # --- Pacing Analysis ---
            story_mode = session_db.get("story_mode", False)
            mechanics_instr = "**MODE: STORY**" if story_mode else "**MODE: STANDARD**"
            reroll_instr = prompts.reroll_line(hint, rejected) if is_reroll else ""

            await status.set("Analyzing Scene Pacing...")

            pacing = "OPENING. 200-400 words." if is_opening else self._pacing(action)
            if hint:
                pacing = (f"As long as the player's change below asks for: \"shorter\" means about "
                          f"{max(40, len(rejected.split()) // 2)} words. If it says nothing about length, about as "
                          "long as the rejected version.")

            social_pressure = ""
            if player_input.is_silent(action):
                social_pressure = (
                    "\n**THE PLAYER CHARACTER DELIBERATELY DOES NOTHING.** Somebody else acts: friendly people go on "
                    "with their own business or check in, hostile ones take it as an answer and make their move. "
                    "Do not describe the silence.")

            if not is_reroll:
                session_data['last_prompt'] = prompt
                session_data['last_roll_result'] = None

            # Gags and details the last replies kept circling back to (KEEP IT ALIVE).
            previous_replies = [str(t.get("output") or "") for t in session_db.get("turn_history", [])]
            worn = style_check.worn_threads(previous_replies, action)
            if worn:
                social_pressure += (
                    "\n🔄 **WORN-OUT THREADS:** The last replies kept coming back to: " + ", ".join(worn) + ". "
                    "Leave these alone this reply (the player did not bring them up). Move the people on to "
                    "something new from their own lives, wants and bonds.")
            # How the last replies opened and ended, so this one does not follow the same template (NO TEMPLATE).
            shape = style_check.shape_hint(previous_replies)
            if shape:
                social_pressure += "\n🔚 **SHAPE:** " + shape

            p_names = p_full_name.split()
            perspective = await self._perspective(channel.id, session_db, p_names) or ("first" if is_opening else None)
            full_prompt = f"{hud_update}\n\n" + prompts.GAME_TURN.format(
                user_action=story_input,
                ooc_note=player_input.ooc_block(ooc_note, p_full_name),
                mechanics_instruction=mechanics_instr,
                pacing=pacing,
                point_of_view=prompts.point_of_view_line(perspective, p_full_name),
                reroll_instruction=reroll_instr + social_pressure
            )
            if hint:  # last, because the numbered rules above would otherwise win over it
                full_prompt += f"\n\n**ABOVE ALL, the change the player asked for:** {hint}"

            await status.set("Drafting Narrative...")
            await RPGLogger.broadcast(channel.id, "PROMPTING", "Sending Prompt to Model", {"length": len(full_prompt)})

            async with channel.typing():
                # Earlier turns are already in the system context (LIVE TRANSCRIPT), so this
                # list only ever holds this turn: no history trimming, no orphaned tool messages.
                messages.append({"role": "user", "content": full_prompt})

                # --- Tool Execution Loop ---
                turns = 0
                text_content = ""
                proposed_actions = []

                while turns < 10:
                    response = await throttled_create(lambda: client.chat.completions.create(
                        model=MAIN_MODEL,
                        messages=messages,
                        tools=RPG_MAIN_TOOLS,
                        tool_choice="auto",
                    ))
                    resp_msg = response.choices[0].message

                    # Append assistant message to history
                    messages.append(resp_msg.model_dump(exclude_none=True))

                    if not resp_msg.tool_calls:
                        text_content = resp_msg.content or ""
                        break

                    turns += 1

                    # Process tool calls
                    tool_results = []
                    for tc in resp_msg.tool_calls:
                        fn_name = tc.function.name
                        try:
                            args = json.loads(tc.function.arguments)
                        except Exception:
                            args = {}

                        if fn_name == "roll_d20": await status.set("🎲 Rolling Dice...")
                        elif fn_name == "update_world_entity": await status.set("📝 Updating World...")
                        elif fn_name == "grant_item_to_player": await status.set("🎒 Managing Inventory...")
                        elif fn_name == "recall_memory": await status.set("🧠 Searching Memory...")
                        else: await status.set(f"🔧 Executing {fn_name}...")

                        await RPGLogger.broadcast(channel.id, "TOOL_CALL", f"Executing {fn_name}", {"args": args})

                        res_txt = await self._execute_tool(channel, fn_name, args, story_mode, is_reroll, session_data)

                        await RPGLogger.broadcast(channel.id, "TOOL_RESULT", f"Result for {fn_name}", {"output": res_txt})

                        tool_results.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": str(res_txt),
                        })

                    messages.extend(tool_results)

                # Fallback if no text generated
                if not text_content and turns >= 10:
                    await status.set("⚠️ Model Error. Retrying...")
                    fallback_msgs = messages + [{"role": "user", "content": "SYSTEM: Tool execution finished. You MUST now provide the narrative description. Do not call any more tools."}]
                    fallback_resp = await throttled_create(lambda: client.chat.completions.create(
                        model=MAIN_MODEL,
                        messages=fallback_msgs,
                    ))
                    text_content = fallback_resp.choices[0].message.content or "**[System]** Narrative generation failed."

                if turns < 10 and not is_story_reply(text_content):  # raw tool code or notes: ask again, tools off
                    RPGLogger.log(channel.id, "warning", "The reply was not a story, asking again")
                    again = messages[:-1] + [{"role": "user", "content": prompts.STORY_ONLY}]
                    response = await throttled_create(lambda: client.chat.completions.create(
                        model=MAIN_MODEL, messages=again, tools=RPG_MAIN_TOOLS, tool_choice="none"))
                    text_content = response.choices[0].message.content or ""
                    if not is_story_reply(text_content):
                        text_content = ""

                if not text_content:
                    if is_reroll:  # the old reply is better than nothing
                        raise RuntimeError("the AI sent an empty reply")
                    text_content = "**[System]** Narrative generation failed (Empty Response)."

                # Extract narrative and suggested actions from structured XML response
                text_content, choices_parsed = parse_narrative_response(text_content)
                # In the opening the player has written nothing, so no line of the protagonist's is theirs.
                said = "" if is_opening else action
                # Openings that only print the player's line again, and endings where people just wait.
                text_content = style_check.trim_waiting_ending(
                    style_check.strip_echo_opening(text_content, said, p_names))
                text_content = await self._polish_prose(channel.id, text_content, status, player_text=said,
                                                        previous=previous_replies, perspective=perspective,
                                                        player_names=p_names)
                # Words the player never gave their character, still there after the edit: end the reply before them.
                stripped = style_check.strip_player_lines(text_content, said, p_names, min_words=120 if is_opening else 60)
                if stripped != text_content:
                    await RPGLogger.broadcast(channel.id, "STYLE_CHECK", "Reply spoke for the player character; cut",
                                              {"removed_words": len(text_content.split()) - len(stripped.split())})
                    text_content, choices_parsed = stripped, []
                # A question to the player character ends the reply: cut back anything the story ran on with.
                cut = style_check.cut_after_question(text_content, said, p_names)
                if cut != text_content:
                    await RPGLogger.broadcast(channel.id, "STYLE_CHECK", "Reply ran past a question to the player; cut",
                                              {"removed_words": len(text_content.split()) - len(cut.split())})
                    text_content, choices_parsed = cut, []  # the suggestions were written for the longer reply

                text_content = style_check.trim_waiting_ending(text_content)
                await status.set("✍️ Finalizing...")
                await RPGLogger.broadcast(channel.id, "NARRATIVE_GEN", "Generating Final Response", {"length": len(text_content)})

                # Populate proposed actions for buttons mode
                ui_mode = session_db.get("ui_mode", "buttons") if session_db else "buttons"
                if ui_mode == "buttons" and user:
                    if choices_parsed:
                        proposed_actions = choices_parsed
                    else:
                        await status.set("🧠 Generating choices...")
                        proposed_actions = await self._generate_suggested_options(text_content)

                await status.delete()

                bot_msg_ids = await self._send_narrative(
                    channel, text_content, messages, current_turn_id, proposed_actions)

                await asyncio.to_thread(
                    self.memory_manager.save_turn,
                    channel.id, user.name if user else "System", prompt, text_content,
                    user_message_id=message_id, bot_message_id=bot_msg_ids, current_turn_id=current_turn_id,
                    actions=proposed_actions
                )

                if new_rule and not is_reroll:
                    try:
                        await channel.send(f"-# 📝 Noted for the rest of the story: {new_rule[:300]}")
                    except Exception:
                        pass

                self._note_scene(channel.id, session_db, user.name if user else "Player", story_input, text_content,
                                 current_turn_id, session_data.get('active_npcs', []))

                await RPGLogger.broadcast(channel.id, "TURN_COMPLETE", "Turn Finished", {"turn_id": current_turn_id})

        except Exception as e:
            await status.delete()
            RPGLogger.log(channel.id, "error", f"CRITICAL ERROR: {e}", details={"trace": traceback.format_exc()})
            try:
                await channel.send(player_error_message(e))
            except Exception:
                pass

    # --- Sync Logic ---
    async def sync_session(self, channel, status_msg):
        try:
            RPGLogger.log(channel.id, "info", "SYNC: Fetching Message History...")
            raw_messages = []

            async for msg in channel.history(limit=None, oldest_first=True):
                raw_messages.append(msg)
                if len(raw_messages) % 100 == 0:
                    try:
                        await status_msg.edit(content=f"🔄 **Syncing...** [1/4] 📥 Fetched {len(raw_messages)} messages...")
                    except Exception:
                        pass

            reconstructed_turns = []
            current_turn = None
            for msg in raw_messages:
                naive_ts = msg.created_at.astimezone(timezone.utc).replace(tzinfo=None)
                if msg.author.bot and msg.author.id == self.bot.user.id:
                    if current_turn:
                        content = msg.content or (msg.embeds[0].description if msg.embeds else "") or ""
                        dice = bool(msg.embeds) and str(msg.embeds[0].title or "").startswith("🎲")
                        if dice or content.startswith(STATUS_MARKS):
                            continue  # dice, errors and progress notes are not part of the story
                        if content:
                            current_turn['bot_parts'].append(content)
                            current_turn['bot_msg_ids'].append(msg.id)
                elif not msg.author.bot:
                    if current_turn and current_turn['bot_parts']:
                        full_output = "\n".join(current_turn['bot_parts'])
                        reconstructed_turns.append({
                            "timestamp": current_turn['timestamp'],
                            "user_name": current_turn['user_name'],
                            "input": current_turn['input'],
                            "output": full_output,
                            "user_message_id": current_turn['user_id'],
                            "bot_message_id": current_turn['bot_msg_ids'],
                            "turn_id": len(reconstructed_turns) + 1
                        })
                    current_turn = {
                        'user_name': msg.author.name, 'input': msg.content,
                        'user_id': msg.id, 'timestamp': naive_ts,
                        'bot_parts': [], 'bot_msg_ids': []
                    }

            if current_turn and current_turn['bot_parts']:
                full_output = "\n".join(current_turn['bot_parts'])
                reconstructed_turns.append({
                    "timestamp": current_turn['timestamp'], "user_name": current_turn['user_name'],
                    "input": current_turn['input'], "output": full_output,
                    "user_message_id": current_turn['user_id'], "bot_message_id": current_turn['bot_msg_ids'],
                    "turn_id": len(reconstructed_turns) + 1
                })

            total_count = len(reconstructed_turns)
            await status_msg.edit(content=f"🔄 **Syncing...** [2/4] 🧩 Reconstructed {total_count} turns...")
            cleaned_history = []
            for t in reconstructed_turns:
                cleaned_history.append({"author": t['user_name'], "content": t['input'], "timestamp": t['timestamp'], "turn_id": t['turn_id']})
                cleaned_history.append({"author": "DM", "content": t['output'], "timestamp": t['timestamp'], "turn_id": t['turn_id']})

            # The world is rebuilt from what is actually in the thread, so people, quests and threats from
            # deleted or rewound turns do not linger (the dashboard shows the same story as Discord).
            await self.cancel_scribes(channel.id)
            old_world = await asyncio.to_thread(rpg_world_state_collection.find_one, {"thread_id": channel.id})
            await asyncio.to_thread(
                rpg_world_state_collection.update_one, {"thread_id": channel.id},
                {"$set": {"quests": {}, "npcs": {}, "locations": {}, "events": {}, "story_log": [], "scene": {}}}, upsert=True)
            scan_tasks = []
            chunk_size = 8000
            current_chunk = ""
            for item in cleaned_history:
                line = f"[{item['author']}]: {item['content']}\n"
                if len(current_chunk) + len(line) > chunk_size:
                    scan_tasks.append(current_chunk)
                    current_chunk = ""
                current_chunk += line
            if current_chunk:
                scan_tasks.append(current_chunk)

            player_name = "Player"
            session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
            if session_db and session_db.get("player_stats"):
                player_name = list(session_db["player_stats"].values())[0].get("name", "Player")

            total_chunks = len(scan_tasks)
            for i, text_chunk in enumerate(scan_tasks):
                await status_msg.edit(content=f"🔄 **Syncing...** [3/4] 🌍 Analyzing Segment {i+1}/{total_chunks}...")
                if not await self._run_scribe(channel.id, text_chunk, player_name):
                    if old_world:
                        await asyncio.to_thread(rpg_world_state_collection.replace_one, {"thread_id": channel.id}, old_world)
                    raise RuntimeError("the AI did not answer, so your story and world were left as they were. Try again later.")
                await asyncio.sleep(2)  # Pace API calls

            await status_msg.edit(content="🔄 **Syncing...** [4/4] 🗂️ Saving...")
            await asyncio.to_thread(
                rpg_sessions_collection.update_one, {"thread_id": channel.id},
                {"$set": {"turn_history": reconstructed_turns, "total_turns": total_count, "reply_versions": None}})
            await self.memory_manager.clear_thread_vectors(channel.id)
            await self.memory_manager.batch_ingest_history(channel.id, cleaned_history)
            if total_count:
                await self.memory_manager.snapshot_world_state(channel.id, total_count)
            await status_msg.edit(content=f"🔄 **Syncing...** [4/4] ✅ Sync Complete!")
            return total_count, total_chunks

        except Exception as e:
            RPGLogger.log(channel.id, "error", f"SYNC ERROR: {e}")
            raise e

    async def _execute_tool(self, channel, fn_name: str, args: dict, story_mode: bool, is_reroll: bool, session_data: dict) -> str:
        try:
            args.pop("thread_id", None)  # always this channel; passing the model's copy too made some tools fail
            if fn_name == "roll_d20":
                if story_mode:
                    return "Dice disabled."
                if is_reroll and session_data.get('last_roll_result'):
                    return f"LOCKED: {session_data['last_roll_result']}"
                diff = int(args.get("difficulty", 10))
                mod = int(args.get("modifier", 0))
                roll = random.randint(1, 20)
                total = roll + mod
                success = total >= diff
                desc = f"🎲 **{roll}** (d20) {f'+ {mod}' if mod >= 0 else f'- {abs(mod)}'} = **{total}** vs DC {diff}"
                color = discord.Color.green() if success else discord.Color.red()
                if roll == 20:
                    color = discord.Color.gold()
                    desc += " **(CRIT!)**"
                await channel.send(embed=discord.Embed(
                    title=f"🎲 {args.get('check_type', 'Check')}",
                    description=desc, color=color
                ))
                res = f"Roll: {roll}, Total: {total}, DC: {diff}, Success: {success}"
                if not is_reroll:
                    session_data['last_roll_result'] = res
                return res

            if fn_name == "update_world_entity":
                if 'category' not in args: return "Error: Missing 'category' argument."
                if 'name' not in args: return "Error: Missing 'name' argument."
                if "age" in args: args["age"] = sanitize_age(args["age"])
                clean_args = {k: v for k, v in args.items() if k in ENTITY_ARGS}
                result = await asyncio.to_thread(tools.update_world_entity, str(channel.id), **clean_args)
                if "Updated" in result and "(Key:" in result:
                    result += " (NOTE: Use this canonical name in the narrative)."
                return result

            if fn_name in ("grant_item_to_player", "modify_player_stats") and session_data.get("owner_id"):
                # Single-player: these always apply to the player, whatever id the model sent.
                args["user_id"] = str(session_data["owner_id"])
            if fn_name == "grant_item_to_player": return await asyncio.to_thread(tools.grant_item_to_player, **args)
            if fn_name == "modify_player_stats":
                return "Story Mode" if story_mode else tools.modify_player_stats(str(channel.id), **args)
            if fn_name == "recall_memory":
                q = args.get("query", "")
                res = await self.memory_manager.retrieve_relevant_memories(str(channel.id), q, limit=3)
                if not res:
                    return f"Memory Recall Failed: No records found regarding '{q}'."
                return f"Memory Recall Results for '{q}':\n" + "\n".join([f"- {m}" for m in res])
            if fn_name == "merge_npcs":
                if not args.get("keep_name") or not args.get("duplicate_name"):
                    return "Error: merge_npcs needs keep_name and duplicate_name."
                return await asyncio.to_thread(tools.merge_npcs, str(channel.id), args["keep_name"], args["duplicate_name"])
            if fn_name == "update_journal": return await asyncio.to_thread(tools.update_journal, str(channel.id), **args)
            if fn_name == "update_environment": return await asyncio.to_thread(tools.update_environment, str(channel.id), **args)
            if fn_name == "manage_story_log":
                allowed_keys = {"action", "note", "status"}
                clean_args = {k: v for k, v in args.items() if k in allowed_keys}
                return await asyncio.to_thread(tools.manage_story_log, str(channel.id), **clean_args)
            return f"Error: Unknown tool {fn_name}"
        except Exception as e:
            return f"Tool Error: {e}"

    @classmethod
    def _pacing(cls, action):
        """How long and how fast this reply is, from what the player wrote."""
        steps = player_input.count_steps(action)
        fight = bool(cls._ACTION_WORDS.search(player_input.without_name(action).lower()))
        if fight:
            line = ("ACTION, 200-450 words. Short, punchy sentences while it lasts; once it is over, slow down for "
                    "what it did to people.")
        elif steps >= 3:
            line = "MOVING, 200-400 words."
        elif steps <= 1 and len(player_input.without_name(action).split()) <= 15:
            line = "SHORT EXCHANGE, 60-150 words: a reaction and an answer, not a whole scene."
        else:
            line = "ORDINARY SCENE, 150-300 words."
        if steps >= 3:
            line += (" The player wrote several steps: carry out all of them in this reply, a clause each for the "
                     "routine ones, and stop after the last.")
        return line

    async def _ensure_world_card(self, channel_id, session_db):
        """Writes the campaign's world card (prices, food, oaths, spare names) once, from its lore and story so
        far. Without it the turn goes on as usual and the next turn tries again."""
        if session_db.get("world_card"):
            return
        try:
            world = (await asyncio.to_thread(rpg_world_state_collection.find_one, {"thread_id": channel_id})) or {}
            response = await throttled_create(lambda: get_client().chat.completions.create(
                model=FAST_MODEL, temperature=0.9, max_tokens=500,
                messages=[{"role": "user", "content": prompts.WORLD_CARD.format(
                    scenario=session_db.get("scenario_type") or "Unknown", lore=str(session_db.get("lore") or "")[:4000],
                    known=self._scribe_roster(world)[:3000])}]))
            card = (response.choices[0].message.content or "").strip()[:2500]
            if card:
                session_db["world_card"] = card
                await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": channel_id},
                                        {"$set": {"world_card": card}})
        except Exception as e:
            RPGLogger.log(channel_id, "error", f"World card failed: {e}")

    async def _remember_ooc(self, channel_id, session_db, note, name):
        """Turns an out-of-character note that should hold for the rest of the story into a standing rule
        (kept in the system prompt every turn). Returns the rule, or "" for a one-off note or a failed call."""
        try:
            response = await throttled_create(lambda: get_client().chat.completions.create(
                model=FAST_MODEL, temperature=0, max_tokens=120,
                messages=[{"role": "user", "content": player_input.RULE_PROMPT.format(note=note, name=name or "the player character")}]))
            rule = player_input.parse_rule(response.choices[0].message.content)
        except Exception as e:
            RPGLogger.log(channel_id, "error", f"OOC rule failed: {e}")
            return ""
        if not rule:
            return ""
        rules = player_input.add_rule(session_db.get("ooc_rules"), rule, session_db.get("total_turns", 0) + 1)
        if rules == (session_db.get("ooc_rules") or []):
            return ""
        session_db["ooc_rules"] = rules
        await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": channel_id},
                                {"$set": {"ooc_rules": rules}})
        await RPGLogger.broadcast(channel_id, "OOC", "Standing request from the player", {"rule": rule})
        return rule

    async def _perspective(self, channel_id, session_db, names):
        """The story's point of view ('first' / 'third'): what the player asked for, else what the story
        started in (worked out once from the earliest reply and saved). None while it is unclear."""
        asked = style_check.perspective_from_rules(
            list(session_db.get("style_rules") or []) + [r.get("rule") for r in session_db.get("ooc_rules") or []])
        if asked:
            return asked
        if session_db.get("perspective"):
            return session_db["perspective"]
        for turn in session_db.get("turn_history", []):
            found = style_check.narration_person(turn.get("output"), names)
            if found:
                await asyncio.to_thread(rpg_sessions_collection.update_one, {"thread_id": channel_id},
                                        {"$set": {"perspective": found}})
                session_db["perspective"] = found
                return found
        return None

    async def _polish_prose(self, channel_id, text, status=None, player_text="", previous=None,
                            perspective=None, player_names=()):
        """Sends a reply back once for a line edit when it has lines that read as machine-written
        (see style_check). Returns the original text if nothing is flagged or the edit goes wrong.
        player_text is the player's input this turn, so thoughts and lines they wrote themselves are not flagged.
        previous: the earlier replies, so an opening or ending copied from them is caught. perspective and
        player_names: the story's point of view and the player character's names."""
        tells = style_check.find_tells(text, player_text, previous, perspective, player_names)
        if not tells or text.startswith("**[System]**"):
            return text
        await RPGLogger.broadcast(channel_id, "STYLE_CHECK", f"{len(tells)} machine-sounding lines, editing",
                                  {"lines": [t["text"] for t in tells]})
        if status:
            await status.set("✒️ Polishing prose...")
        try:
            response = await throttled_create(lambda: get_client().chat.completions.create(
                model=FAST_MODEL, temperature=0.4,
                messages=[{"role": "user", "content": style_check.revision_prompt(text, tells)}]))
            out = response.choices[0].message.content or ""
        except Exception as e:
            await RPGLogger.broadcast(channel_id, "STYLE_CHECK", f"Edit failed, keeping the original: {e}", {})
            return text
        m = re.search(r"<narrative>(.*?)</narrative>", out, re.S)
        edited = (m.group(1) if m else "").strip()
        # Keep the edit only if it is still the same passage: not cut short, not padded out.
        if not edited or not 0.75 <= len(edited) / max(len(text), 1) <= 1.25:
            return text
        if len(style_check.find_tells(edited, player_text, previous, perspective, player_names)) > len(tells):
            return text
        return edited

    @staticmethod
    def _split_for_embeds(text, limit=4000):
        """Split a long reply into embed-sized pieces at paragraph breaks, so no piece ends mid-sentence."""
        chunks, current = [], ""
        for para in text.strip().split("\n\n"):
            while len(para) > limit:  # one huge paragraph: cut at the last sentence end that fits
                cut = max(para.rfind(". ", 0, limit), para.rfind("\" ", 0, limit), para.rfind(" ", 0, limit))
                cut = cut + 1 if cut > 0 else limit
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(para[:cut].rstrip())
                para = para[cut:].lstrip()
            candidate = f"{current}\n\n{para}" if current else para
            if len(candidate) > limit:
                chunks.append(current)
                current = para
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks or ["..."]

    def _story_embeds(self, text, footer):
        embeds = [discord.Embed(description=chunk, color=discord.Color.from_rgb(47, 49, 54))
                  for chunk in self._split_for_embeds(re.sub(r'\n{3,}', '\n\n', text))]
        embeds[0].set_author(name="The Dungeon Master", icon_url=self.bot.user.avatar.url)
        embeds[-1].set_footer(text=footer)
        return embeds

    async def _send_narrative(self, channel, text, messages, turn_id, actions=()):
        footer = await self.memory_manager.get_token_count_and_footer(messages, turn_id)
        return await self.show_reply(channel, [], text, footer, StoryView(actions))

    async def show_reply(self, channel, ids, text, footer, view):
        """Puts a reply into the messages in ids, adding more when it needs them. The buttons go under the last
        one. Returns the ids it used."""
        embeds, used = self._story_embeds(text, footer), []
        for i, embed in enumerate(embeds):
            buttons = view if i == len(embeds) - 1 else None
            if i < len(ids):
                await channel.get_partial_message(int(ids[i])).edit(embed=embed, view=buttons)
                used.append(ids[i])
            else:
                used.append((await channel.send(embed=embed, view=buttons)).id)
        return used

    @staticmethod
    def _character_name(session_db, fallback):
        """The player character's name (not the Discord username), so the Scribe never files them as an NPC."""
        players = (session_db or {}).get("player_stats") or {}
        p = players.get(str((session_db or {}).get("owner_id"))) or next(iter(players.values()), None) or {}
        return p.get("name") or fallback

    @staticmethod
    def _scribe_roster(world_data):
        """What the Scribe needs to recognise people it has already recorded."""
        lines = []
        for npc in (world_data.get("npcs") or {}).values():
            if not isinstance(npc, dict):
                continue
            a = npc.get("attributes") or {}
            bits = [f"status {npc.get('status', 'background')}",
                    "name known to player" if a.get("name_known", True) else "name NOT yet known to player"]
            if a.get("aliases"): bits.append("also called " + "; ".join(map(str, a["aliases"])))
            if a.get("descriptor"): bits.append(f"described as '{a['descriptor']}'")
            bits.append(f"relationship {npcs.relationship_value(a.get('relationship'))} ({npcs.relationship_label(a.get('relationship'))})")
            for f in ("age", "backstory", "personality", "voice", "mood", "languages", "fear"):
                bits.append(f"{f}: {a[f]}" if a.get(f) not in (None, "", []) else f"{f}: MISSING")
            bits.append(f"starting_relationship: {a['relationship_base']:+d}" if isinstance(a.get("relationship_base"), int)
                        else "starting_relationship: MISSING")
            bonds = a.get("bonds") or {}
            bits.append("bonds: " + ("; ".join(f"{k} ({b.get('tie', '?')}, {b.get('closeness', '?')})"
                                               for k, b in bonds.items() if isinstance(b, dict)) or "none recorded"))
            lines.append(f"- {npc.get('name')}: " + ", ".join(bits) + (f". {npc.get('details', '')[:160]}" if npc.get("details") else ""))
        locs = [l.get("name") for l in (world_data.get("locations") or {}).values() if isinstance(l, dict)]
        quests = [f"{q.get('name')} ({q.get('status', 'active')})" for q in (world_data.get("quests") or {}).values() if isinstance(q, dict)]
        return ("NPCs:\n" + ("\n".join(lines) or "None yet.") +
                "\nOpen promises, threats and orders: " + (
                    "".join(f"\n- {e.get('action')}: {e.get('note')}" for e in world_data.get("story_log") or []
                            if e.get("status") == "pending") or "None.") +
                "\nLast scene record: " + (json.dumps(world_data.get("scene"), ensure_ascii=False) if world_data.get("scene") else "None yet.") +
                "\nLocations: " + (", ".join(locs) or "None yet.") +
                "\nQuests: " + (", ".join(quests) or "None yet."))

    def start_scribe(self, thread_id, text, player_name, active_npcs=None, snapshot_turn=None):
        """Runs the Scribe in the background, then saves the world snapshot for the turn, so a rewind or
        reroll restores the world as it was after that turn's changes (not before them)."""
        async def run():
            await self._run_scribe(thread_id, text, player_name, active_npcs)
            if snapshot_turn is not None:
                await self.memory_manager.snapshot_world_state(thread_id, snapshot_turn)

        task = self.bot.loop.create_task(run())
        tasks = self.scribe_tasks.setdefault(int(thread_id), {})
        tasks[task] = snapshot_turn
        task.add_done_callback(lambda t: tasks.pop(t, None))
        return task

    async def cancel_scribes(self, thread_id, from_turn=None):
        """Stops background Scribe work for the turns being removed (turn id >= from_turn, or all of it
        when from_turn is None) before a rewind, so their changes cannot land in the rolled-back world."""
        tasks = [t for t, turn in self.scribe_tasks.get(int(thread_id), {}).items()
                 if not t.done() and (from_turn is None or turn is None or turn >= from_turn)]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_scribe(self, thread_id, text, player_name, active_npcs=None):
        """Updates the world record from a scene. Returns False when the AI could not be reached."""
        try:
            client = get_client()
            world_data = (await asyncio.to_thread(rpg_world_state_collection.find_one, {"thread_id": int(thread_id)})) or {}
            known_str = self._scribe_roster(world_data)
            active_str = ", ".join(active_npcs) if active_npcs else "Unknown (Infer from text)"

            session = (await asyncio.to_thread(
                rpg_sessions_collection.find_one, {"thread_id": int(thread_id)}, {"lore": 1, "ooc_rules": 1})) or {}
            rules = [str(r.get("rule")) for r in session.get("ooc_rules") or [] if isinstance(r, dict) and r.get("rule")]
            scribe_prompt = prompts.SCRIBE_ANALYSIS.format(
                player_name=player_name,
                lore=(str(session.get("lore") or "Not given.")[:1500]),
                rules="; ".join(rules) or "None.",
                narrative_text=text[:10000],
                known_entities=known_str,
                active_participants=active_str
            )

            scene_prompt = prompts.SCRIBE_SCENE.format(
                player_name=player_name,
                known_names=", ".join(str(n.get("name")) for n in (world_data.get("npcs") or {}).values()
                                      if isinstance(n, dict)) or "none yet",
                last_scene=json.dumps(world_data.get("scene"), ensure_ascii=False) if world_data.get("scene") else "none yet",
                narrative_text=text[:10000])

            async def ask(prompt, scribe_tools):
                response = await throttled_create(lambda: client.chat.completions.create(
                    model=FAST_MODEL, messages=[{"role": "user", "content": prompt}], tools=scribe_tools, tool_choice="auto"))
                return list(response.choices[0].message.tool_calls or [])

            # The scene comes first: it names who is there, so both records use the same names, and it is the
            # checklist for the people, because the model often stops after one or two.
            try:
                scene = await ask(scene_prompt, [RPG_SCENE_TOOL])
            except Exception as e:  # the people are still worth keeping
                RPGLogger.log(thread_id, "error", f"Scene record failed: {e}")
                scene = []
            present, _ = scribe_checklist(scene, [], player_name)
            if present:
                scribe_prompt += prompts.SCRIBE_PRESENT.format(present=", ".join(present))
            people = await ask(scribe_prompt, RPG_SCRIBE_TOOLS)
            for _ in range(2):
                _, recorded = scribe_checklist([], people, player_name)
                if len(recorded) >= len(present):
                    break
                try:
                    more = await ask(scribe_prompt + prompts.SCRIBE_MISSING.format(
                        recorded=", ".join(recorded) or "nobody"), RPG_SCRIBE_TOOLS)
                except Exception as e:
                    RPGLogger.log(thread_id, "error", f"Scribe follow-up failed: {e}")
                    break
                if not more:
                    break
                people += more
            tool_calls = people + scene
            scene_recorded = False

            if tool_calls:
                for tc in tool_calls:
                    fn_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments)
                    except Exception:
                        args = {}

                    try:
                        if fn_name == "update_world_entity":
                            args.pop('thread_id', None)
                            if 'category' not in args or 'name' not in args:
                                continue
                            if "age" in args:
                                args["age"] = sanitize_age(args["age"])
                            clean_args = {k: v for k, v in args.items() if k in ENTITY_ARGS}
                            await asyncio.to_thread(tools.update_world_entity, str(thread_id), **clean_args)

                        elif fn_name == "update_scene":
                            args.pop('thread_id', None)
                            await asyncio.to_thread(tools.update_scene, str(thread_id), **args)
                            scene_recorded = True

                        elif fn_name == "merge_npcs" and args.get("keep_name") and args.get("duplicate_name"):
                            await asyncio.to_thread(tools.merge_npcs, str(thread_id), args["keep_name"], args["duplicate_name"])

                        elif fn_name == "manage_story_log":
                            args.pop('thread_id', None)
                            allowed_keys = {"action", "note", "status"}
                            clean_args = {k: v for k, v in args.items() if k in allowed_keys}
                            await asyncio.to_thread(tools.manage_story_log, str(thread_id), **clean_args)
                    except Exception as e:
                        RPGLogger.log(thread_id, "error", f"Scribe Tool Error: {e}")

            if not scene_recorded:  # an old record would be told to the narrator as fact
                await asyncio.to_thread(rpg_world_state_collection.update_one, {"thread_id": int(thread_id)},
                                        {"$unset": {"scene": ""}})

        except Exception as e:
            error_trace = traceback.format_exc()
            print(f"CRITICAL Scribe Exception Details:\n{error_trace}")
            RPGLogger.log(thread_id, "error", f"Scribe Error: {e}")
            return False
        return True

    async def _generate_suggested_options(self, narrative_text: str) -> list[str]:
        return await self.memory_manager.generate_suggested_options(narrative_text)

    @staticmethod
    def new_session_doc(thread_id, guild_id, owner, title, player_stats, scenario_name, lore,
                        story_mode=False, **extra):
        """The session document every Discord campaign starts from."""
        now = datetime.utcnow()
        doc = {
            "thread_id": thread_id, "guild_id": guild_id, "owner_id": owner.id, "owner_name": owner.name,
            "title": title, "players": [owner.id], "player_stats": player_stats,
            "scenario_type": scenario_name, "lore": lore,
            "campaign_log": [], "turn_history": [], "npc_registry": [], "quest_log": [],
            "created_at": now, "last_active": now, "active": True,
            "delete_requested": False, "story_mode": story_mode, "total_turns": 0
        }
        doc.update(extra)
        return doc

    async def create_adventure_thread(self, interaction, lore, profile, scenario_name,
                                       story_mode=False, custom_title=None, manual_guild_id=None, manual_user=None):
        client = get_client()

        if interaction:
            guild_id = interaction.guild_id
            owner = interaction.user
            respond = interaction.followup.send
        else:
            guild_id = manual_guild_id
            owner = manual_user
            respond = None

        config = await asyncio.to_thread(ai_config_collection.find_one, {"_id": str(guild_id)})
        if not config:
            if respond: await respond("Configuration not found for this guild.")
            return

        channel = self.bot.get_channel(config.get("rpg_channel_id"))
        if not channel:
            if respond: await respond("RPG Channel not set!")
            return

        if custom_title:
            title = custom_title
        else:
            try:
                prompt = prompts.TITLE_GENERATION.format(scenario=scenario_name, lore=lore[:100])
                resp = await throttled_create(lambda: client.chat.completions.create(
                    model=FAST_MODEL,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=20,
                ))
                title = (resp.choices[0].message.content or "").strip().replace('"', '')[:50]
            except Exception:
                title = f"Quest: {owner.name}"

        thread = await channel.create_thread(
            name=title, type=discord.ChannelType.private_thread, auto_archive_duration=10080
        )
        await thread.add_user(owner)
        tracker.begin(thread, [(owner, 0)], "rpg", "start")

        player_stats_db = {str(owner.id): profile or RPG_CLASSES["Freelancer"]}

        session_data = self.new_session_doc(
            thread.id, guild_id, owner, title, player_stats_db, scenario_name, lore, story_mode
        )
        await asyncio.to_thread(rpg_sessions_collection.insert_one, session_data)

        if respond:
            await respond(f"✅ Adventure **{title}** created! Check {thread.mention}")
        else:
            await channel.send(f"⚔️ **New Web-Created Adventure:** {owner.mention} begins **{title}**! -> {thread.mention}")

        RPGLogger.log(thread.id, "system", f"ADVENTURE CREATED: {title}", details={"scenario": scenario_name})

        mechanics = "2. **Story Mode Active:** NO DICE." if story_mode else "2. **Standard Mode:** Use `roll_d20` for risks."
        sys_prompt = prompts.ADVENTURE_START.format(scenario_name=scenario_name, lore=lore, mechanics=mechanics)

        await self.process_turn(thread, sys_prompt)