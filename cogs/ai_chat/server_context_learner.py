# cogs/ai_chat/server_context_learner.py
import logging
from datetime import datetime, timezone
from utils.db import ai_config_collection, server_lore_collection
from utils.ai_client import get_client, MAIN_MODEL, throttled_create

from .memory_handler import is_open

logger = logging.getLogger(__name__)

def get_server_lore(guild_id: str) -> dict:
    """
    Retrieves the current server lore (manual + learned) from the DB.
    """
    try:
        data = server_lore_collection.find_one({"_id": str(guild_id)})
        if not data:
            return {"manual": None, "learned": None}
        return {
            "manual": data.get("manual_description"),
            # Older summaries may contain things from private channels.
            "learned": data.get("learned_summary") if data.get("open_only") else None
        }
    except Exception as e:
        logger.error(f"Error fetching server lore: {e}")
        return {"manual": None, "learned": None}

async def update_server_lore_summary(guild, manual_description=None):
    """
    Analyzes recent chat history to update the 'Learned Summary' of the server.
    It combines the admin's Manual Description with actual user activity.
    """
    try:
        guild_id = str(guild.id)
        
        # 1. Fetch current data
        current_data = server_lore_collection.find_one({"_id": guild_id}) or {}
        existing_learned = current_data.get("learned_summary", "") if current_data.get("open_only") else ""
        # If manual description isn't passed, use existing, otherwise update it
        if manual_description is None:
            manual_description = current_data.get("manual_description", "")
        else:  # saved first, so it counts even when there is nothing to read
            server_lore_collection.update_one({"_id": guild_id}, {"$set": {"manual_description": manual_description}}, upsert=True)

        # 2. Read recent messages, only from channels the whole server can read
        config = ai_config_collection.find_one({"_id": guild_id}) or {}
        chat_channel = guild.get_channel(int(config.get("channel") or 0))
        chat_samples = []
        parsed_count = 0
        
        for channel in guild.text_channels:
            if not channel.permissions_for(guild.me).read_messages or not is_open(channel, chat_channel):
                continue
                
            try:
                # Get last 20 messages from active channels to get a good read
                async for msg in channel.history(limit=20):
                    if not msg.author.bot and msg.content:
                        chat_samples.append(f"{msg.author.display_name}: {msg.clean_content}")
                        parsed_count += 1
            except Exception:
                continue
                
            if parsed_count >= 150: # Increased limit for better detail
                break
        
        if not chat_samples:
            logger.info(f"Not enough chat history to update lore for {guild.name}.")
            return

        chat_log = "\n".join(chat_samples)

        # 3. Ask AI to summarize from its OWN perspective
        prompt = (
            "You are AnTiMa, a regular in this Discord server. You are writing a 'Memory Update' for yourself about this place.\n\n"
            f"--- ADMIN'S OFFICIAL DESCRIPTION ---\n{manual_description}\n------------------------------------\n\n"
            f"--- YOUR PREVIOUS NOTES ---\n{existing_learned}\n---------------------------\n\n"
            f"--- RECENT CHAT LOGS YOU OVERHEARD ---\n{chat_log}\n--------------------------------------\n\n"
            "**INSTRUCTIONS:**\n"
            "1. Analyze the vibe. Is it chaotic? Chill? Intellectual?\n"
            "2. Identify the main topics. (e.g., 'They are obsessed with Honkai lore', 'Mostly coding help', 'Just random memes').\n"
            "3. **WRITE FROM YOUR PERSPECTIVE:** Do not write a formal report. Write it like an internal monologue or a diary entry. Use emotion.\n"
            "   - Example: *'Okay, so this server is basically a shrine to Firefly from HSR. Everyone is screaming about the new update.'*\n"
            "   - No names, and nothing about anyone's private life.\n"
            "4. Be detailed but concise (approx 100-150 words). This is for your future self to understand the context of where you are.\n\n"
            "**OUTPUT:** (Just the monologue text)"
        )

        client = get_client()
        response = await throttled_create(client.chat.completions.create(
            model=MAIN_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400,
        ))
        new_learned_summary = (response.choices[0].message.content or "").strip()

        # 4. Save to DB
        server_lore_collection.update_one(
            {"_id": guild_id},
            {
                "$set": {
                    "manual_description": manual_description,
                    "learned_summary": new_learned_summary,
                    "open_only": True,
                    "last_updated": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )
        
        logger.info(f"Updated Server Lore for {guild.name}: {new_learned_summary[:50]}...")
        return new_learned_summary

    except Exception as e:
        logger.error(f"Failed to update server lore for {guild.name}: {e}")
        return None