# cogs/rpg_system/tools.py
import random
import uuid
from datetime import datetime
from utils.db import rpg_sessions_collection, rpg_inventory_collection, rpg_world_state_collection
from . import npcs

def grant_item_to_player(user_id: str, item_name: str, description: str):
    """Adds an item to the player's permanent inventory."""
    try:
        rpg_inventory_collection.update_one(
            {"user_id": int(user_id)},
            {"$push": {"items": {"name": item_name, "description": description}}},
            upsert=True
        )
        return f"System: Granted '{item_name}' to player."
    except Exception as e:
        return f"System Error: {e}"

def update_player_stats(thread_id: str, user_id: str, hp_change: int, mp_change: int):
    """Updates the HP and MP of a player."""
    try:
        session = rpg_sessions_collection.find_one({"thread_id": int(thread_id)})
        if not session: 
            return "Session not found."
        
        stats = session.get("player_stats", {}).get(str(user_id))
        if not stats: 
            return "Player not found in session."
        
        new_hp = max(0, min(stats.get("max_hp", 100), stats.get("hp", 100) + hp_change))
        new_mp = max(0, min(stats.get("max_mp", 50), stats.get("mp", 50) + mp_change))
        
        rpg_sessions_collection.update_one(
            {"thread_id": int(thread_id)},
            {"$set": {
                f"player_stats.{user_id}.hp": new_hp,
                f"player_stats.{user_id}.mp": new_mp
            }}
        )
        return f"System: Player stats updated. HP: {new_hp}, MP: {new_mp}."
    except Exception as e:
        return f"System Error: {e}"

def modify_player_stats(thread_id: str, user_id: str, hp_change: int = 0, mp_change: int = 0):
    """Modifies player HP/MP stats."""
    return update_player_stats(thread_id, user_id, hp_change=int(hp_change), mp_change=int(mp_change))

def roll_d20(check_type: str, difficulty: int, modifier: int = 0, stat_label: str = None):
    """Simulates rolling a 20-sided die for skill checks."""
    roll = random.randint(1, 20)
    total = roll + modifier
    success = total >= difficulty
    return f"Roll: {roll}, Total: {total}, DC: {difficulty}, Success: {success}"

def update_environment(thread_id: str, time_str: str, weather: str, minutes_passed: int = 0):
    """Updates the world's time and weather."""
    try:
        rpg_world_state_collection.update_one(
            {"thread_id": int(thread_id)},
            {"$set": {
                "environment.time": time_str,
                "environment.weather": weather
            }},
            upsert=True
        )
        return f"System: Environment updated to Time: {time_str}, Weather: {weather}."
    except Exception as e:
        return f"System Error: {e}"

def manage_story_log(thread_id: str, action: str, note: str, status: str = "pending"):
    """Manages the ongoing story events or pending actions."""
    try:
        log_entry = {
            "id": str(uuid.uuid4())[:8],
            "action": action,
            "note": note,
            "status": status,
            "timestamp": datetime.utcnow().isoformat()
        }
        rpg_world_state_collection.update_one(
            {"thread_id": int(thread_id)},
            {"$push": {"story_log": log_entry}},
            upsert=True
        )
        return f"System: Story log updated with action '{action}'."
    except Exception as e:
        return f"System Error: {e}"

def _save_npcs(thread_id, before: dict, after: dict):
    """Writes only the NPC entries an update touched, so concurrent updates to others are kept."""
    sets = {f"npcs.{k}": v for k, v in after.items() if before.get(k) is not v}
    unsets = {f"npcs.{k}": "" for k in before if k not in after}
    op = {}
    if sets: op["$set"] = sets
    if unsets: op["$unset"] = unsets
    if op:
        rpg_world_state_collection.update_one({"thread_id": int(thread_id)}, op, upsert=True)


def _load_npcs(thread_id) -> dict:
    doc = rpg_world_state_collection.find_one({"thread_id": int(thread_id)}, {"npcs": 1}) or {}
    return {k: v for k, v in (doc.get("npcs") or {}).items() if isinstance(v, dict)}


def update_npc(thread_id: str, name: str, **fields):
    """Creates or updates one NPC (see npcs.upsert for what the fields mean)."""
    before = _load_npcs(thread_id)
    after, key, notes = npcs.upsert(before, name, **fields)
    _save_npcs(thread_id, before, after)
    npc = after[key]
    known = (npc.get("attributes") or {}).get("name_known", True)
    msg = f"System: Updated npc '{npc['name']}'."
    if not known:
        msg += f" The player does not know this name yet: call them '{npcs.display_name(npc)}' in the story."
    return " ".join([msg] + notes)


def merge_npcs(thread_id: str, keep_name: str, duplicate_name: str):
    """Records that two NPC entries are the same person."""
    before = _load_npcs(thread_id)
    after, err = npcs.merge(before, keep_name, duplicate_name)
    if err:
        return f"System Error: {err}"
    _save_npcs(thread_id, before, after)
    return f"System: '{duplicate_name}' is now recorded as the same person as '{keep_name}'."


NPC_FIELDS = ("details", "status", "attributes", "memory_add", "previous_name", "aliases", "name_known",
              "descriptor", "relationship_change", "relationship_reason")


def update_world_entity(thread_id: str, category: str, name: str, details: str = None, status: str = None, attributes: dict = None, memory_add: str = None, age: str = None, **kwargs):
    """
    Updates or creates an entity. NPCs go through update_npc (aliases, renames, relationships);
    other categories are stored as given.
    """
    try:
        attributes = dict(attributes) if hasattr(attributes, "items") else {}
        if age is not None:
            attributes["age"] = age
        category = str(category).lower()

        if category == "npc":
            for k in ("goal", "faction", "location", "role", "personality", "voice", "mood", "backstory"):
                if kwargs.get(k) not in (None, ""):
                    attributes[k] = kwargs.pop(k)
            extra = {k: kwargs[k] for k in NPC_FIELDS if k in kwargs and kwargs[k] is not None}
            return update_npc(thread_id, name, details=details, status=status, attributes=attributes,
                              memory_add=memory_add, **extra)

        for key, val in kwargs.items():
            if val is not None: attributes[key] = val
        attributes.pop("memory_add", None)

        safe_name = name.strip().replace('.', '_').replace('$', '')
        db_key = f"{category}s.{safe_name}"
        existing_data = (rpg_world_state_collection.find_one({"thread_id": int(thread_id)}, {db_key: 1}) or {}).get(category + "s", {}).get(safe_name, {})
        new_attributes = dict(existing_data.get("attributes", {}))
        new_attributes.update(attributes)
        update_payload = {
            "name": name.strip(),
            "details": details if details is not None else existing_data.get("details", ""),
            "status": status or existing_data.get("status") or "active",
            "last_updated": datetime.utcnow(), "attributes": new_attributes,
        }
        rpg_world_state_collection.update_one(
            {"thread_id": int(thread_id)}, {"$set": {db_key: update_payload}}, upsert=True
        )
        return f"System: Updated {category} '{name.strip()}'."
    except Exception as e:
        return f"System Error: {e}"

def update_journal(thread_id: str, log_entry: str):
    """Adds a new entry into the adventure journal."""
    try:
        entry = {
            "id": str(uuid.uuid4())[:8],
            "text": log_entry,
            "timestamp": datetime.utcnow().isoformat()
        }
        rpg_sessions_collection.update_one(
            {"thread_id": int(thread_id)},
            {"$push": {"campaign_log": entry}}
        )
        return "System: Journal updated successfully."
    except Exception as e:
        return f"System Error: {e}"

def propose_actions(actions: list[str]):
    """Propose a list of 2-4 distinct, relevant actions for the current player."""
    return f"System: Proposed actions received: {', '.join(actions)}"