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
from . import prompts, tools, npcs
from .utils import RPGLogger, StatusManager, sanitize_age, parse_narrative_response
from .ui import RPGGameView, DynamicActionView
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
                    "goal": {"type": "string", "description": "NPC only: what they want right now."},
                    "faction": {"type": "string", "description": "NPC only: the group they belong to, if any."},
                    "personality": {"type": "string", "description": "NPC only: 2-4 lasting traits that shape how they act, e.g. 'timid, stubborn, protective of her brother'."},
                    "voice": {"type": "string", "description": "NPC only: how they talk, e.g. 'short sentences, local slang, swears when angry' or 'stammers, barely speaks to strangers'."},
                    "mood": {"type": "string", "description": "NPC only: how they feel at the end of this scene, how strongly, why, and how it shows, e.g. 'in shock, shaking, cannot speak: just watched four goblins die'."},
                    "backstory": {"type": "string", "description": "NPC only: 1-3 sentences of their past that explain who they are and how they behave. Invent it if the story has not said."}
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
                    "action": {"type": "string", "description": "Brief title of the pending event/action."},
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
               "personality", "voice", "mood", "backstory"}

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
        self.scribe_locks = {}
        # One turn at a time per thread, so simultaneous posts queue instead of racing.
        self.turn_locks: dict[int, asyncio.Lock] = {}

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
            await self._process_turn_locked(channel, prompt, user, is_reroll, message_id)

    async def _process_turn_locked(self, channel, prompt, user, is_reroll, message_id):
        client = get_client()
        # Read inside the lock so a queued turn sees the previous turn's results and turn number.
        session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
        if not session_db:
            return

        processing_msg = await channel.send("🧠 **Reading Campaign History...**")
        status = StatusManager(processing_msg)

        try:
            await RPGLogger.broadcast(channel.id, "START_TURN", "Processing User Input", {"input": prompt})

            if await self.memory_manager.archive_old_turns(channel.id, session_db):
                session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
            messages, active_npcs = await self._build_turn_messages(
                channel.id, session_db, prompt, mature=self._mature_allowed(channel))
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
            active_loc = next((l['name'] for l in locs.values() if l.get('status') == 'active'), "Unknown")
            quests = world_data.get("quests", {})
            active_q = next((q['name'] for q in quests.values() if q.get('status') == 'active'), "None")
            env = world_data.get("environment", {})
            time_str = env.get("time", "Day")

            hud_update = (
                f"[SYSTEM STATE UPDATE: Turn {current_turn_id} | Time: {time_str}]\n"
                f"[LOCATION: {active_loc} | QUEST: {active_q}]\n"
                f"{self._format_player_status(session_db)}\n"
                "(Remind the player of these stats ONLY if relevant to the action.)"
            )

            # --- Pacing Analysis ---
            story_mode = session_db.get("story_mode", False)
            mechanics_instr = "**MODE: STORY**" if story_mode else "**MODE: STANDARD**"
            reroll_instr = "Reroll requested." if is_reroll else ""

            passive_keywords = ["...", "wait", "nothing", "silence", "stares", "blinks", "hmm", "listen"]
            prompt_lower = prompt.lower()
            is_short = len(prompt) < 15
            is_keyword = any(k == prompt_lower.strip() for k in passive_keywords)
            contains_action = bool(self._ACTION_WORDS.search(prompt_lower))
            is_passive = (is_short or is_keyword) and not contains_action

            await status.set("Analyzing Scene Pacing...")

            # This only sets the rhythm of the prose. How fast the story moves is the PACING PROTOCOL's job.
            if contains_action:
                pacing = ("ACTION. While the action lasts: short, punchy sentences, movement, impact and sensation; "
                          "people shout, warn and curse in short lines. This is the rhythm of the prose, not a reason "
                          "to rush the story: once the action is over, slow down for the reactions and feelings.")
            elif is_short:
                pacing = "NEUTRAL. React naturally to the short input. Do not fill the gap with new events."
            else:
                pacing = "SLOW / ATMOSPHERIC. Let the moment breathe: feelings, subtext, small reactions, a few well-chosen details."

            social_pressure = ""
            if is_passive and not is_reroll:
                social_pressure = (
                    "\n🚨 **SOCIAL PRESSURE TRIGGER:**\n"
                    "The User is silent/passive. NPCs MUST react to this silence.\n"
                    "- Friendly NPCs: Check in (\"Everything okay?\").\n"
                    "- Hostile/Busy NPCs: Get annoyed or aggressive.\n"
                    "- DO NOT describe the silence. MAKE THE WORLD ACT."
                )

            if not is_reroll:
                session_data['last_prompt'] = prompt
                session_data['last_roll_result'] = None

            full_prompt = f"{hud_update}\n\n" + prompts.GAME_TURN.format(
                user_action=prompt,
                mechanics_instruction=mechanics_instr,
                pacing=pacing,
                reroll_instruction=reroll_instr + social_pressure
            )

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

                if not text_content:
                    text_content = "**[System]** Narrative generation failed (Empty Response)."

                # Extract narrative and suggested actions from structured XML response
                text_content, choices_parsed = parse_narrative_response(text_content)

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
                    channel, text_content, messages, current_turn_id,
                    proposed_actions=proposed_actions, user=user
                )

                await asyncio.to_thread(
                    self.memory_manager.save_turn,
                    channel.id, user.name if user else "System", prompt, text_content,
                    user_message_id=message_id, bot_message_id=bot_msg_ids, current_turn_id=current_turn_id
                )

                active_list = session_data.get('active_npcs', [])
                p_name = self._character_name(session_db, user.name if user else "Player")
                scene = f"[PLAYER ({p_name})]: {prompt}\n\n[NARRATOR]:\n{text_content}"
                self.bot.loop.create_task(self._run_scribe(channel.id, scene, p_name, active_list))

                await self.memory_manager.snapshot_world_state(channel.id, current_turn_id)

                await RPGLogger.broadcast(channel.id, "TURN_COMPLETE", "Turn Finished", {"turn_id": current_turn_id})

        except Exception as e:
            await status.delete()
            RPGLogger.log(channel.id, "error", f"CRITICAL ERROR: {e}", details={"trace": traceback.format_exc()})
            await channel.send(f"⚠️ **Game Error:** {e}")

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
                        content = msg.content or (msg.embeds[0].description if msg.embeds else "")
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
            await status_msg.edit(content=f"🔄 **Syncing...** [2/4] 🧩 Reconstructed {total_count} turns. Archiving...")
            rpg_sessions_collection.update_one(
                {"thread_id": channel.id},
                {"$set": {"turn_history": reconstructed_turns, "total_turns": total_count}}
            )

            cleaned_history = []
            for t in reconstructed_turns:
                cleaned_history.append({"author": t['user_name'], "content": t['input'], "timestamp": t['timestamp'], "turn_id": t['turn_id']})
                cleaned_history.append({"author": "DM", "content": t['output'], "timestamp": t['timestamp'], "turn_id": t['turn_id']})

            await self.memory_manager.clear_thread_vectors(channel.id)
            await self.memory_manager.batch_ingest_history(channel.id, cleaned_history)

            await status_msg.edit(content=f"🔄 **Syncing...** [3/4] 🌍 Rebuilding World State & Memories...")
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
                await self._run_scribe(channel.id, text_chunk, player_name)
                await asyncio.sleep(2)  # Pace API calls

            await status_msg.edit(content=f"🔄 **Syncing...** [4/4] ✅ Sync Complete!")
            return total_count, total_chunks

        except Exception as e:
            RPGLogger.log(channel.id, "error", f"SYNC ERROR: {e}")
            raise e

    async def _execute_tool(self, channel, fn_name: str, args: dict, story_mode: bool, is_reroll: bool, session_data: dict) -> str:
        try:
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
                args.pop('thread_id', None)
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
                args.pop('thread_id', None)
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
                args.pop('thread_id', None)
                allowed_keys = {"action", "note", "status"}
                clean_args = {k: v for k, v in args.items() if k in allowed_keys}
                return await asyncio.to_thread(tools.manage_story_log, str(channel.id), **clean_args)
            return f"Error: Unknown tool {fn_name}"
        except Exception as e:
            return f"Tool Error: {e}"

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

    async def _send_narrative(self, channel, text, messages, turn_id, proposed_actions=None, user=None):
        clean_text = re.sub(r'\n{3,}', '\n\n', text)
        footer = await self.memory_manager.get_token_count_and_footer(messages, turn_id)
        chunks = self._split_for_embeds(clean_text)
        msg_ids = []

        for i, chunk in enumerate(chunks):
            is_last = (i == len(chunks) - 1)
            embed = discord.Embed(description=chunk, color=discord.Color.from_rgb(47, 49, 54))
            if i == 0:
                embed.set_author(name="The Dungeon Master", icon_url=self.bot.user.avatar.url)

            view_to_send = None
            if is_last:
                session_db = await asyncio.to_thread(rpg_sessions_collection.find_one, {"thread_id": channel.id})
                ui_mode = session_db.get("ui_mode", "buttons") if session_db else "buttons"

                if ui_mode == "buttons" and proposed_actions and user:
                    action_view = DynamicActionView(self, channel, user, proposed_actions)
                    view_to_send = action_view
                else:
                    view_to_send = RPGGameView(self.bot.get_cog("RPGAdventureCog"), channel.id)

            if is_last:
                embed.set_footer(text=footer)

            msg = await channel.send(embed=embed, view=view_to_send)

            if isinstance(view_to_send, DynamicActionView):
                view_to_send.message = msg

            msg_ids.append(msg.id)
        return msg_ids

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
            bits.append(f"relationship {a.get('relationship', 0)} ({npcs.relationship_label(a.get('relationship'))})")
            for f in ("age", "backstory", "personality", "voice", "mood"):
                bits.append(f"{f}: {a[f]}" if a.get(f) else f"{f}: MISSING")
            lines.append(f"- {npc.get('name')}: " + ", ".join(bits) + (f". {npc.get('details', '')[:160]}" if npc.get("details") else ""))
        locs = [l.get("name") for l in (world_data.get("locations") or {}).values() if isinstance(l, dict)]
        quests = [f"{q.get('name')} ({q.get('status', 'active')})" for q in (world_data.get("quests") or {}).values() if isinstance(q, dict)]
        return ("NPCs:\n" + ("\n".join(lines) or "None yet.") +
                "\nLocations: " + (", ".join(locs) or "None yet.") +
                "\nQuests: " + (", ".join(quests) or "None yet."))

    async def _run_scribe(self, thread_id, text, player_name, active_npcs=None):
        try:
            client = get_client()
            world_data = (await asyncio.to_thread(rpg_world_state_collection.find_one, {"thread_id": int(thread_id)})) or {}
            known_str = self._scribe_roster(world_data)
            active_str = ", ".join(active_npcs) if active_npcs else "Unknown (Infer from text)"

            scribe_prompt = prompts.SCRIBE_ANALYSIS.format(
                player_name=player_name,
                narrative_text=text[:10000],
                known_entities=known_str,
                active_participants=active_str
            )

            response = await throttled_create(client.chat.completions.create(
                model=FAST_MODEL,
                messages=[{"role": "user", "content": scribe_prompt}],
                tools=RPG_SCRIBE_TOOLS,
                tool_choice="auto",
            ))

            resp_msg = response.choices[0].message

            if resp_msg.tool_calls:
                for tc in resp_msg.tool_calls:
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

                        elif fn_name == "merge_npcs" and args.get("keep_name") and args.get("duplicate_name"):
                            await asyncio.to_thread(tools.merge_npcs, str(thread_id), args["keep_name"], args["duplicate_name"])

                        elif fn_name == "manage_story_log":
                            args.pop('thread_id', None)
                            allowed_keys = {"action", "note", "status"}
                            clean_args = {k: v for k, v in args.items() if k in allowed_keys}
                            await asyncio.to_thread(tools.manage_story_log, str(thread_id), **clean_args)
                    except Exception as e:
                        RPGLogger.log(thread_id, "error", f"Scribe Tool Error: {e}")

        except Exception as e:
            error_trace = traceback.format_exc()
            print(f"CRITICAL Scribe Exception Details:\n{error_trace}")
            RPGLogger.log(thread_id, "error", f"Scribe Error: {e}")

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
                resp = await throttled_create(client.chat.completions.create(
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