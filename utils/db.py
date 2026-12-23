# utils/db.py
import os
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()

# MONGO_URL is accepted for older .env files.
MONGO_URI = os.getenv("MONGO_URI") or os.getenv("MONGO_URL")
DB_NAME = "antima_db"

if not MONGO_URI:
    client = MongoClient("mongodb://localhost:27017/")
else:
    client = MongoClient(MONGO_URI)

db = client[DB_NAME]

# --- COLLECTIONS ---
ai_config_collection = db["ai_config"]
ai_personal_memories_collection = db["ai_personal_memories"]
ai_global_memories_collection = db["ai_global_memories"]
ai_hybrid_memories_collection = db["ai_hybrid_memories"]   # Stores Graph-Vector hybrid memories
server_lore_collection = db["server_lore"]
antima_mind_collection = db["antima_mind"]       # Her moods per place, opinions and facts about herself (cogs/ai_chat/mind.py)
antima_people_collection = db["antima_people"]   # One document per person she talks to: closeness, feelings, daily replies
search_debug_collection = db["search_debug"] 

# RPG Core
rpg_sessions_collection = db["rpg_sessions"]
rpg_inventory_collection = db["rpg_inventory"]
rpg_web_tokens_collection = db["rpg_web_tokens"]
user_personas_collection = db["user_personas"]

# RPG Extended Memory & State
rpg_vector_memory_collection = db["rpg_vector_memory"] # Stores embeddings
rpg_world_state_collection = db["rpg_world_state"]   # Stores detailed NPC/Location sheets

# Anime Gacha System
anime_gacha_users_collection = db["anime_gacha_users"]       # Currency, stats, cooldowns
anime_gacha_inventory_collection = db["anime_gacha_inventory"] # Owned cards

stats_collection = db["bot_stats"] 
live_activity_collection = db["live_activity"]
web_actions_collection = db["web_actions"]

user_timezones_collection = db["user_timezones"]
reminders_collection = db["reminders"]
logs_collection = db["improved_logs"]

# Dashboard statistics (see utils/interactions.py and cogs/stats_cog.py)
interaction_events_collection = db["interaction_events"]   # One row per AnTiMa <-> member exchange
interaction_users_collection = db["interaction_users"]     # Per-member summary of those exchanges
bot_message_daily_collection = db["bot_message_daily"]     # Messages AnTiMa sent, per day and server
guild_snapshots_collection = db["guild_snapshots"]         # Latest server facts, refreshed by the bot
guild_daily_collection = db["guild_daily"]                 # Member count, joins and leaves per day
ai_usage_daily_collection = db["ai_usage_daily"]           # AI calls and tokens per day and call site

def init_db():
    try:
        client.admin.command('ping')
        print(f"[OK] MongoDB Connected to: {DB_NAME}")
        
        # --- PERFORMANCE INDEXING ---
        print("[DB] Verifying Database Indexes...")
        
        # 1. RPG Sessions: Queries often look for 'thread_id'
        rpg_sessions_collection.create_index("thread_id", unique=True)
        
        # 2. World State: Always 1:1 with thread_id
        rpg_world_state_collection.create_index("thread_id", unique=True)
        
        # 3. Web Actions: Poller queries by status+type every 3 seconds
        web_actions_collection.create_index([("status", 1), ("type", 1)])
        
        # 4. Vector Memory: Frequent lookups by thread_id
        rpg_vector_memory_collection.create_index("thread_id")

        # 5. Hybrid Memories: Scoped lookups by user_id + guild_id + channel_id
        ai_hybrid_memories_collection.create_index([("user_id", 1), ("guild_id", 1), ("channel_id", 1)])
        ai_hybrid_memories_collection.create_index([("user_id", 1), ("guild_id", 1)])
        ai_hybrid_memories_collection.create_index("guild_id")
        ai_personal_memories_collection.create_index([("user_id", 1), ("guild_id", 1)])
        antima_people_collection.create_index("last_chat")

        # 6. Gacha System
        anime_gacha_users_collection.create_index("user_id", unique=True)
        anime_gacha_inventory_collection.create_index([("user_id", 1), ("image_id", 1)], unique=True)

        # 7. Web setup/persona tokens: auto-delete a day after issue (the dashboard rejects them after 2h)
        rpg_web_tokens_collection.create_index("created_at", expireAfterSeconds=24 * 60 * 60)
        
        # 8. Dashboard statistics: exchanges are kept for a year
        interaction_events_collection.create_index("ts", expireAfterSeconds=365 * 24 * 60 * 60)
        interaction_events_collection.create_index([("guild_id", 1), ("ts", -1)])
        interaction_events_collection.create_index([("user_id", 1), ("ts", -1)])
        interaction_users_collection.create_index("last_seen")
        bot_message_daily_collection.create_index("day")
        guild_daily_collection.create_index([("guild_id", 1), ("day", 1)])

        print("[OK] Database Indexes Verified.")
        
    except Exception as e:
        print(f"[ERROR] MongoDB Connection/Indexing Failed: {e}")
