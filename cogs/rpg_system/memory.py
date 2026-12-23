# cogs/rpg_system/memory.py
import asyncio
import re
from datetime import datetime, timezone

from utils.db import (
    rpg_sessions_collection,
    rpg_vector_memory_collection,
    rpg_world_state_collection,
    rpg_inventory_collection
)
from utils.timezone_manager import get_local_time
from utils.ai_client import embed
from utils.vector_search import cosine_similarity, rank_documents
from . import prompts
from . import npcs as npcs_mod
from . import style_check


def turn_text(turn, names=()) -> str:
    """A turn as the game master reads it back. Models copy past text more reliably than they follow rules, so
    openings that only repeat the player and endings where people wait are left out of this copy (the saved
    story keeps them), and so are the opening's instructions."""
    said = str(turn["input"])
    if said.startswith(prompts.OPENING_MARKS):
        return f"[DM]: {turn['output']}"
    output = style_check.trim_waiting_ending(style_check.strip_echo_opening(turn["output"], said, names))
    return f"[{turn['user_name']}]: {said}\n[DM]: {output}"


MAX_VERSIONS = 5  # of the newest reply, kept while the player rerolls


def _turn_cost(turn) -> float:
    return len(turn_text(turn)) * 0.3  # rough tokens


def pick_transcript(history, start_turn_id, budget, keep_ratio=0.5):
    """
    Chooses which recent turns go into the prompt. Returns (turns, first_turn_id).

    The transcript starts at a fixed turn and grows as turns are added, so the text
    sent last turn is still the start of the text sent this turn and the provider's
    prompt cache keeps hitting. Only when it outgrows the budget are old turns
    dropped, in one batch, down to keep_ratio of the budget. That breaks the cache
    once per batch instead of on every turn. The caller saves first_turn_id as the
    session's transcript_start_turn so the next turn starts from the same place.
    """
    if not history:
        return [], None
    kept = history
    if start_turn_id is not None:
        kept = [t for t in history if (t.get("turn_id") or 0) >= start_turn_id]
        if not kept:  # the start turn was rewound away
            kept = history
    total = sum(_turn_cost(t) for t in kept)
    if total > budget:
        while len(kept) > 1 and total > budget * keep_ratio:
            total -= _turn_cost(kept[0])
            kept = kept[1:]
    return kept, kept[0].get("turn_id")


class RPGContextManager:
    def __init__(self, model_unused=None):
        # model parameter kept for API compatibility — no longer used
        self.model = None
        self.max_tokens = 1_000_000
        # Transcript size, in rough tokens. See pick_transcript for how it is trimmed.
        self.HISTORY_TOKEN_BUDGET = 6000

    def _cosine_similarity(self, v1, v2):
        return cosine_similarity(v1, v2)

    async def store_memory(self, thread_id, text, metadata=None):
        vector, model = await embed(text)
        doc = {
            "thread_id": int(thread_id),
            "text": text,
            "vector": vector,
            "embed_model": model,
            "timestamp": datetime.utcnow(),
            "metadata": metadata or {}
        }
        await asyncio.to_thread(rpg_vector_memory_collection.insert_one, doc)

    async def clear_thread_vectors(self, thread_id):
        await asyncio.to_thread(rpg_vector_memory_collection.delete_many, {"thread_id": int(thread_id)})

    async def purge_memories(self, thread_id, cutoff_timestamp, from_turn_id=None):
        query = {"thread_id": int(thread_id)}
        conditions = []

        if cutoff_timestamp:
            if cutoff_timestamp.tzinfo is not None:
                cutoff_timestamp = cutoff_timestamp.astimezone(timezone.utc).replace(tzinfo=None)
            newer = {"timestamp": {"$gt": cutoff_timestamp}}
            if from_turn_id is not None:
                # A summary of old turns is written much later than those turns: go by its turn number.
                newer["metadata.max_turn_id"] = {"$exists": False}
            conditions.append(newer)

        if from_turn_id is not None:
            conditions.append({"metadata.max_turn_id": {"$gt": int(from_turn_id)}})

        if conditions:
            query["$or"] = conditions
            await asyncio.to_thread(rpg_vector_memory_collection.delete_many, query)

    async def purge_memories_since(self, thread_id, cutoff_timestamp):
        await self.purge_memories(thread_id, cutoff_timestamp)

    async def batch_ingest_history(self, thread_id, messages):
        chunk_size = 5
        chunks = [messages[i:i + chunk_size] for i in range(0, len(messages), chunk_size)]
        count = 0
        for chunk in chunks:
            chunk_text = ""
            max_turn = 0
            for msg in chunk:
                chunk_text += f"[{msg['author']}]: {msg['content']}\n"
                if msg.get('turn_id', 0) > max_turn:
                    max_turn = msg.get('turn_id')

            await self.store_memory(
                thread_id,
                chunk_text,
                metadata={"type": "historical_sync", "date": str(chunk[0].get('timestamp')), "max_turn_id": max_turn}
            )
            count += 1
        return count

    async def retrieve_relevant_memories(self, thread_id, query_text, limit=5, threshold=0.60):
        candidates = await asyncio.to_thread(
            lambda: list(rpg_vector_memory_collection.find({"thread_id": int(thread_id)}))
        )
        ranked = await rank_documents(query_text, candidates, text_key="text",
                                      collection=rpg_vector_memory_collection,
                                      threshold=threshold, limit=limit)
        return [doc["text"] for _, doc in ranked]

    def save_turn(self, thread_id, user_name, user_input, ai_output,
                  user_message_id=None, bot_message_id=None, current_turn_id=None, actions=None):
        entry = {
            "timestamp": datetime.utcnow(),
            "user_name": user_name,
            "input": user_input,
            "output": ai_output,
            "user_message_id": user_message_id,
            "bot_message_id": bot_message_id,
            "turn_id": current_turn_id,
            "actions": actions or [],
        }

        # The story went on, so other versions of the reply before this one are no longer needed.
        update_op = {"$push": {"turn_history": entry}, "$set": {"reply_versions": None}}
        if current_turn_id is not None:
            update_op["$set"]["total_turns"] = current_turn_id

        rpg_sessions_collection.update_one(
            {"thread_id": int(thread_id)},
            update_op
        )

    async def snapshot_world_state(self, thread_id, turn_id):
        world_data = rpg_world_state_collection.find_one({"thread_id": int(thread_id)})
        snapshot = {k: v for k, v in world_data.items() if k != "_id"} if world_data else {}

        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        inventory_snapshot = {}
        if session:
            for player_id in session.get("players", []):
                inv = rpg_inventory_collection.find_one({"user_id": player_id})
                if inv:
                    inventory_snapshot[str(player_id)] = inv.get("items", [])

        snapshot["_inventory_backup"] = inventory_snapshot

        rpg_sessions_collection.update_one(
            {"thread_id": int(thread_id), "turn_history.turn_id": turn_id},
            {"$set": {"turn_history.$.world_snapshot": snapshot}}
        )

    def restore_world_state(self, thread_id, snapshot):
        if not snapshot:
            return

        inventory_data = snapshot.pop("_inventory_backup", None)
        if inventory_data:
            for user_id_str, items in inventory_data.items():
                rpg_inventory_collection.update_one(
                    {"user_id": int(user_id_str)},
                    {"$set": {"items": items}},
                    upsert=True
                )

        snapshot["thread_id"] = int(thread_id)
        rpg_world_state_collection.replace_one(
            {"thread_id": int(thread_id)},
            snapshot,
            upsert=True
        )

    async def archive_old_turns(self, thread_id, session_data):
        """Moves the oldest turns into searchable memory. Returns True if it changed turn_history."""
        history = session_data.get("turn_history", [])
        if len(history) > 40:
            to_archive = history[:5]
            remaining = history[5:]

            max_turn = to_archive[-1].get('turn_id', 0)
            archive_text = ""
            for turn in to_archive:
                archive_text += f"[{turn['user_name']}]: {turn['input']}\n[DM]: {turn['output']}\n"

            # Dynamic Chronological Summarization to prevent character-trigram saturation
            summary = archive_text
            try:
                from utils.ai_client import get_client, FAST_MODEL, throttled_create
                client = get_client()
                summary_prompt = (
                    "Summarize the following chronological RPG turn history into a single, cohesive, highly descriptive paragraph.\n"
                    "Focus on the main player character's actions, locations visited, quests advanced, and key NPCs encountered.\n"
                    "Write it as a seamless narrative chronicle. Return ONLY the summary, no comments or chat filler.\n\n"
                    f"{archive_text}"
                )
                resp = await throttled_create(lambda: client.chat.completions.create(
                    model=FAST_MODEL,
                    messages=[{"role": "user", "content": summary_prompt}],
                    max_tokens=250,
                ))
                summary_res = (resp.choices[0].message.content or "").strip()
                if summary_res:
                    summary = f"[Chronicle Summary (Turns {to_archive[0].get('turn_id', 1)}-{max_turn})]: {summary_res}"
            except Exception as e:
                print(f"[Archive Memory Summarization Error] {e}. Falling back to raw text.")

            await self.store_memory(
                thread_id,
                summary,
                metadata={"type": "archived_history", "max_turn_id": max_turn}
            )
            await asyncio.to_thread(
                rpg_sessions_collection.update_one,
                {"thread_id": int(thread_id)},
                {"$set": {"turn_history": remaining}}
            )
            return True
        return False

    async def generate_suggested_options(self, narrative_text: str) -> list[str]:
        try:
            from utils.ai_client import get_client, FAST_MODEL, throttled_create
            import json
            prompt = (
                "Based on the following RPG story scene, suggest 3 or 4 short, contextual, action-oriented choices the player can make next.\n"
                "Keep choices concise and starting with a verb (e.g., 'Examine the chest', 'Talk to the merchant', 'Draw your sword').\n"
                "Format your output as a raw JSON list of strings, e.g. [\"Action 1\", \"Action 2\", \"Action 3\"]. Return ONLY the JSON array, no markdown formatting, backticks, or comments."
            )
            client = get_client()
            sugg_msgs = [
                {"role": "system", "content": prompt},
                {"role": "user", "content": narrative_text}
            ]
            resp = await throttled_create(lambda: client.chat.completions.create(
                model=FAST_MODEL,
                messages=sugg_msgs,
                max_tokens=150,
            ))
            content = (resp.choices[0].message.content or "").strip()
            
            if content.startswith("```"):
                content = content.split("```")[1]
                if content.startswith("json"):
                    content = content[4:]
            
            return json.loads(content.strip())
        except Exception as e:
            print(f"[RPG suggested actions error] {e}")
            return ["Explore the surroundings", "Inspect your inventory", "Look for danger"]

    def _format_player_profiles(self, session_data):
        profiles = session_data.get("player_stats", {})
        output = []
        for user_id, stats in profiles.items():
            name = stats.get("name", "Unknown Hero")
            p_class = stats.get("class", "Freelancer")
            pronouns = stats.get("pronouns", "They/They")
            backstory = stats.get("backstory", "No history known.")
            appearance = stats.get("appearance", "Standard adventurer gear.")
            personality = stats.get("personality", "Determined.")

            inv_data = rpg_inventory_collection.find_one({"user_id": int(user_id)})
            items = [i['name'] for i in inv_data.get('items', [])] if inv_data else ["Empty"]
            item_str = ", ".join(items[:12])
            if len(items) > 12:
                item_str += f" (+{len(items)-12} more)"

            # Gear this campaign's character started with (freeform setup). Kept on the profile,
            # not in the cross-campaign inventory, so it does not follow the player into other games.
            gear = stats.get("starting_gear") or []
            gear_line = ""
            if gear:
                gear_line = "   - **Gear:** " + "; ".join(
                    f"{g.get('name')} ({g.get('description')})" if g.get("description") else str(g.get("name"))
                    for g in gear if isinstance(g, dict) and g.get("name")
                ) + "\n"
            extra = ""
            if stats.get("age"):
                extra += f"   - **Age:** {stats['age']}\n"
            if stats.get("skills"):
                extra += f"   - **Skills:** {', '.join(map(str, stats['skills']))}\n"
            timeline = npcs_mod.timeline_note(
                name, stats.get("age"),
                [stats.get("backstory"), stats.get("description"), stats.get("appearance"), stats.get("class"),
                 session_data.get("lore"), session_data.get("scenario_type")])
            if timeline:
                extra += f"   - **Timeline (worked out for you; use these numbers, never guess):** {timeline}\n"

            profile_txt = (
                f"👤 **{name}** ({p_class}) [{pronouns}]\n"
                f"   - **HP:** {stats.get('hp', 100)}/{stats.get('max_hp', 100)} | **MP:** {stats.get('mp', 50)}/{stats.get('max_mp', 50)}\n"
                f"{extra}{gear_line}"
                f"   - **Inventory:** {item_str}\n"
                f"   - **App:** {appearance}\n"
                f"   - **Personality:** {personality}\n"
                f"   - **Backstory:** {backstory}"
            )
            output.append(profile_txt)
        return "\n".join(output)

    @staticmethod
    def _format_npcs(npc_map, active_loc_names, current_input, max_active=6, max_recalled=3):
        """NPC lines for the game master: who is here, what the player knows them as, how they feel."""
        text_in = npcs_mod.norm(current_input)
        scored = []
        for npc in (npc_map or {}).values():
            if not isinstance(npc, dict) or npc.get("status") == "dead":
                continue
            a = npc.get("attributes") or {}
            role = str(a.get("role", "")).lower()
            companion = npc.get("status") == "companion" or "companion" in role or "party" in role
            present = npc.get("status") == "active" or (
                str(a.get("location", "")).lower().strip() in active_loc_names and a.get("location"))
            mentioned = any(n and npcs_mod.norm(n) and npcs_mod.norm(n) in text_in for n in npcs_mod.names_of(npc))
            score = 40 * companion + 30 * mentioned + 20 * bool(present)
            if score:
                scored.append((score, npc))
        scored.sort(key=lambda x: (x[0], str(x[1].get("last_updated", ""))), reverse=True)
        here = [n for sc, n in scored if sc >= 20][:max_active]
        recalled = [n for sc, n in scored if sc < 20][:max_recalled]

        lines = []
        for npc in here:
            a = npc.get("attributes") or {}
            known = a.get("name_known", True)
            rel = npcs_mod.relationship_value(a.get("relationship"))
            last = (a.get("relationship_log") or [{}])[-1].get("reason")
            tag = "COMPANION" if npc.get("status") == "companion" else "IN SCENE"
            who = (f"**{npc['name']}**" if known else
                   f"**{npc['name']}** (NAME UNKNOWN to the player character: call them \"{npcs_mod.display_name(npc)}\")")
            line = (f"> 👤 {who} [{tag}] [{a.get('race', '?')} | {a.get('gender', '?')}"
                    + (f" | {a['role']}" if a.get("role") else "") + "]\n"
                    f">    ├─ **FEELS ABOUT PLAYER:** {npcs_mod.relationship_label(rel)} ({rel:+d})"
                    + (f", last change: {last}" if last else "") + "\n")
            guide = npcs_mod.age_guide(a.get("age"))
            if guide:
                line += f">    ├─ **AGE {a.get('age')} ({guide[0]}), ACT THIS AGE:** {guide[1]}\n"
            if a.get("backstory"): line += f">    ├─ **BACKSTORY:** {a['backstory']}\n"
            if a.get("personality"): line += f">    ├─ **PERSONALITY:** {a['personality']}\n"
            if a.get("voice"): line += f">    ├─ **HOW THEY TALK:** {a['voice']}\n"
            if a.get("mood"):
                earlier = npcs_mod.recent_moods(a)
                line += f">    ├─ **MOOD NOW (start from here):** {a['mood']}" + (
                    f" (earlier: {' → '.join(earlier)})" if earlier else "") + "\n"
            fear = npcs_mod.fear_line(a.get("fear"))
            if fear: line += f">    ├─ **FEAR NOW:** {fear}\n"
            if a.get("does_not_know"): line += f">    ├─ **DOES NOT KNOW:** {a['does_not_know']}\n"
            if a.get("goal"): line += f">    ├─ **WANTS:** {a['goal']}\n"
            if a.get("faction"): line += f">    ├─ **FACTION:** {a['faction']}\n"
            bonds = npcs_mod.bond_lines(npc, npc_map)
            if bonds: line += f">    ├─ **BONDS WITH OTHERS:** {' | '.join(bonds)}\n"
            if a.get("aliases"): line += f">    ├─ **ALSO CALLED:** {', '.join(map(str, a['aliases']))}\n"
            line += f">    ├─ **INFO:** {npc.get('details', '')}"
            hist = a.get("history") or []
            if hist:
                line += "\n>    └─ **REMEMBERS:** " + " | ".join(m.get("text", "") for m in hist[-3:])
            lines.append(line)
        for npc in recalled:
            a = npc.get("attributes") or {}
            rel = npcs_mod.relationship_value(a.get("relationship"))
            known = "" if a.get("name_known", True) else f" (name unknown to player: \"{npcs_mod.display_name(npc)}\")"
            lines.append(f"> 👥 **{npc['name']}**{known} (not here): {npcs_mod.relationship_label(rel)} ({rel:+d}). {npc.get('details', '')}")
        return lines, {"active": [n["name"] for n in here], "recalled": [n["name"] for n in recalled]}

    def _format_world_sheet(self, thread_id, current_input=""):
        data = rpg_world_state_collection.find_one({"thread_id": int(thread_id)})
        if not data:
            return "**System:** No world data established.", {}

        debug_snapshot = {"active_quests": [], "active_locs": [], "active_npcs": [], "recalled_npcs": []}

        env = data.get("environment", {})
        env_text = " | ".join(f"**{label}:** {env[k]}" for k, label in (("time", "🕰️ TIME"), ("weather", "Weather"))
                              if env.get(k))
        env_text += "\n" if env_text else ""

        logs = data.get("story_log", [])
        active_logs = [l for l in logs if l.get("status") == "pending"][-5:]
        log_text = ""
        if active_logs:
            log_text = "**📝 PENDING ACTIONS / ORDERS:**\n" + "".join([f"> 📌 {l['note']}\n" for l in active_logs]) + "\n"

        locations = data.get("locations", {})
        active_loc_objs = [v for v in locations.values() if v.get("status") == "active"]
        active_loc_names = [l['name'].lower().strip() for l in active_loc_objs]

        loc_text = "**📍 CURRENT LOCATION:**\n"
        if active_loc_objs:
            loc_text += "".join([f"> 🏰 **{l['name']}**: {l['details']}\n" for l in active_loc_objs])
        else:
            loc_text += "Unknown / In Transit.\n"

        debug_snapshot["active_locs"] = [l['name'] for l in active_loc_objs]

        quests = data.get("quests", {})
        active_quests = [v for v in quests.values() if v.get("status") == "active"]
        quest_text = (
            "**🛡️ ACTIVE QUESTS:**\n" + "".join([f"> 🔸 **{q['name']}**: {q['details']}\n" for q in active_quests])
            if active_quests else ""
        )
        debug_snapshot["active_quests"] = [q['name'] for q in active_quests]

        npc_list, picked = self._format_npcs(data.get("npcs", {}), active_loc_names, current_input)
        debug_snapshot["active_npcs"] = picked["active"]
        debug_snapshot["recalled_npcs"] = picked["recalled"]
        npc_text = ("**👥 PEOPLE (in the scene first):**\n" + "\n".join(npc_list)) if npc_list else "**👥 PEOPLE:** No one relevant nearby."

        events = data.get("events", {})
        event_list = list(events.values())[-5:]
        event_text = (
            "**📅 KEY EVENTS (MEMORY):**\n" + "".join([f"> 🔹 {e['name']}: {e['details']}\n" for e in event_list])
            if event_list else ""
        )

        return f"{env_text}{log_text}{quest_text}\n{loc_text}\n{npc_text}\n{event_text}", debug_snapshot

    async def build_context_block(self, session_data, current_user_input, logger=None):
        thread_id = session_data['thread_id']
        owner_id = session_data.get('owner_id')
        local_time_str = get_local_time(owner_id, fmt="%Y-%m-%d %H:%M %Z") if owner_id else "Unknown Date"

        if logger: logger(thread_id, "system", "Building Memory Context...")

        lore = session_data.get("lore", "Standard Fantasy Setting")
        player_context = await asyncio.to_thread(self._format_player_profiles, session_data)
        world_sheet, world_debug = await asyncio.to_thread(self._format_world_sheet, thread_id, current_user_input)

        transcript, transcript_start = pick_transcript(
            session_data.get("turn_history", []), session_data.get("transcript_start_turn"),
            self.HISTORY_TOKEN_BUDGET,
        )
        names = [n for p in (session_data.get("player_stats") or {}).values() for n in str(p.get("name") or "").split()]
        recent_history = "\n\n".join(turn_text(t, names) for t in transcript)

        if logger: logger(thread_id, "system", "Retrieving Vector Memories...")
        active_loc_list = world_debug.get("active_locs", [])
        loc_str = active_loc_list[0] if active_loc_list else ""
        active_npc_list = world_debug.get("active_npcs", [])
        npc_str = " ".join(active_npc_list)
        rag_query = f"{loc_str} {npc_str} {current_user_input}"
        rag_memories = await self.retrieve_relevant_memories(thread_id, rag_query)
        memory_text = "\n".join([f"- {m}" for m in rag_memories]) if rag_memories else "No deep archives found."

        if logger and rag_memories:
            logger(thread_id, "system", f"Found {len(rag_memories)} relevant memories.")

        def escape(s):
            return str(s).replace("{", "{{").replace("}", "}}")

        context = prompts.CONTEXT_BLOCK.format(
            time=escape(local_time_str),
            scenario=escape(session_data.get('scenario_type', 'Unknown')),
            lore=escape(lore) + (f"\n**WORLD DETAILS (background; at most one new one in a reply, through something "
                                 f"in the scene, never explained):**\n{escape(session_data['world_card'])}"
                                 if session_data.get("world_card") else ""),
            player_context=escape(player_context),
            world_sheet=escape(world_sheet),
            recent_history=escape(recent_history),
            memory_text=escape(memory_text)
        )

        debug_data = {
            "world_entities": world_debug,
            "rag_hits_count": len(rag_memories),
            "rag_previews": [m[:50] + "..." for m in rag_memories],
            "transcript_start": transcript_start,
        }

        return context, debug_data

    async def get_token_count_and_footer(self, messages: list, turn_id=None) -> str:
        """
        Estimates token usage from the messages list.
        Replaces genai's count_tokens_async with a character-count heuristic.
        ~4 chars per token is a reasonable approximation.
        """
        try:
            total_chars = sum(
                len(str(m.get("content", ""))) for m in messages if isinstance(m, dict)
            )
            estimated_tokens = total_chars // 4
            percent = (estimated_tokens / self.max_tokens) * 100
            turn_str = f" | 📜 Turn {turn_id}" if turn_id else ""
            return f"🧠 Mem: ~{estimated_tokens:,} ({percent:.1f}%){turn_str}"
        except Exception:
            return "🧠 Mem: Calc Error"

    def roll_world_back(self, thread_id, kept_history, from_start=True):
        """Puts the world (people, quests, places, story log, inventories) back the way it was after the
        last kept turn, so Discord and the dashboard agree after a rewind. Returns the turn id it restored
        from, 0 when the story went back to its start (fresh world), or None when no snapshot exists (world
        left as is). from_start=False means older turns were archived, so an empty history is not a start."""
        if not kept_history and not from_start:
            return None
        if not kept_history:
            rpg_world_state_collection.update_one(
                {"thread_id": int(thread_id)},
                {"$set": {"quests": {}, "npcs": {}, "locations": {}, "events": {}, "environment": {},
                          "story_log": [], "scene": {}}}
            )
            return 0
        for turn in reversed(kept_history):
            if turn.get("world_snapshot"):
                self.restore_world_state(thread_id, dict(turn["world_snapshot"]))
                return turn.get("turn_id")
        return None

    def remove_turns(self, thread_id, remove_ids):
        """Removes the given turns from the record and rolls everything after the remaining story back:
        the world state if the newest turn went, the journal entries written since, and the turn count.
        Returns (removed turns, timestamp of the newest kept turn or None, turn id the world came from)."""
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        if not session or not session.get("turn_history"):
            return [], None, None
        history = session["turn_history"]
        remove_ids = set(remove_ids)
        kept = [t for t in history if t.get("turn_id") not in remove_ids]
        removed = [t for t in history if t.get("turn_id") in remove_ids]
        if not removed:
            return [], None, None

        newest_removed = history[-1] in removed
        first_removed = min(t.get("turn_id") or 1 for t in removed)
        # Nothing kept: back to the start, or, when older turns were archived, to just before these ones.
        cutoff = kept[-1]["timestamp"] if kept else datetime.min if first_removed <= 1 else removed[0]["timestamp"]
        update = {"turn_history": kept, "reply_versions": None}
        # Standing OOC requests made in the removed turns go with them.
        if session.get("ooc_rules"):
            update["ooc_rules"] = [r for r in session["ooc_rules"] if r.get("turn_id") not in remove_ids]
        if newest_removed:
            update["total_turns"] = kept[-1].get("turn_id", len(kept)) if kept else first_removed - 1
            # Journal entries written after the story's new end belong to the removed turns.
            cut_iso = cutoff.isoformat() if hasattr(cutoff, "isoformat") else str(cutoff)
            update["campaign_log"] = [e for e in session.get("campaign_log", [])
                                      if str(e.get("timestamp", "")) <= cut_iso]
        rpg_sessions_collection.update_one({"thread_id": int(thread_id)}, {"$set": update})

        restored_from = (self.roll_world_back(thread_id, kept, from_start=first_removed <= 1)
                         if newest_removed else None)
        return removed, (cutoff if newest_removed else None), restored_from

    def delete_last_turn(self, thread_id):
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        history = (session or {}).get("turn_history") or []
        if not history:
            return None
        removed, _, _ = self.remove_turns(thread_id, {history[-1].get("turn_id")})
        return removed[0] if removed else None

    # --- Versions of the newest reply (Reroll keeps the old ones) ---
    # session["reply_versions"] = {turn_id, shown, items, rerolling}. An item is a whole turn, with its world
    # snapshot and the session's journal and OOC rules, so showing it again needs no AI call.

    def begin_reroll(self, thread_id):
        """Takes the newest turn out of the story so it can be written again. Returns (versions, shown). They are
        saved marked as rerolling, so a restart in the middle loses nothing."""
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        items, shown = self.reply_versions(session)
        self.delete_last_turn(thread_id)
        rpg_sessions_collection.update_one({"thread_id": int(thread_id)}, {"$set": {"reply_versions": {
            "turn_id": items[shown]["turn_id"], "shown": shown, "items": items, "rerolling": True}}})
        return items, shown

    @staticmethod
    def reply_versions(session):
        """All versions of the newest reply, oldest first, and the position of the one in the story."""
        last = session["turn_history"][-1]
        saved = session.get("reply_versions") or {}
        items, shown = [last], 0
        if saved.get("turn_id") == last.get("turn_id"):
            items, shown = list(saved["items"]), saved["shown"]
        items[shown] = {**last, "campaign_log": session.get("campaign_log", []), "ooc_rules": session.get("ooc_rules", [])}
        return items, shown

    def finish_reroll(self, thread_id, items):
        """Adds the new reply to the earlier versions. Returns (versions, shown)."""
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        items = (items + self.reply_versions(session)[0])[-MAX_VERSIONS:]
        rpg_sessions_collection.update_one({"thread_id": int(thread_id)}, {"$set": {"reply_versions": {
            "turn_id": items[-1]["turn_id"], "shown": len(items) - 1, "items": items}}})
        return items, len(items) - 1

    def use_version(self, thread_id, items, shown):
        """Makes one version the story's newest turn, with the world as it was after it. Returns False when that
        version has no world notes yet (it was rerolled before the Scribe was done)."""
        turn = dict(items[shown])
        journal, rules = turn.pop("campaign_log", []), turn.pop("ooc_rules", [])
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        kept = [t for t in session.get("turn_history", []) if t.get("turn_id") != turn["turn_id"]]
        rpg_sessions_collection.update_one({"thread_id": int(thread_id)}, {"$set": {
            "turn_history": kept + [turn], "total_turns": turn["turn_id"], "campaign_log": journal, "ooc_rules": rules,
            "reply_versions": {"turn_id": turn["turn_id"], "shown": shown, "items": items}}})
        if turn.get("world_snapshot"):
            self.restore_world_state(thread_id, dict(turn["world_snapshot"]))
            return True
        self.roll_world_back(thread_id, kept, from_start=turn["turn_id"] <= 1)
        return False

    def trim_history(self, thread_id, target_turn_id):
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        history = (session or {}).get("turn_history") or []
        ids = [t.get("turn_id") for t in history]
        if target_turn_id not in ids:
            return [], None
        later = set(ids[ids.index(target_turn_id) + 1:])
        if not later:
            return [], None
        removed, rewind_timestamp, _ = self.remove_turns(thread_id, later)
        return removed, rewind_timestamp