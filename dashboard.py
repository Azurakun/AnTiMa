# dashboard.py
from fastapi import FastAPI, WebSocket, Request, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from bson import ObjectId
from bson.errors import InvalidId
import uvicorn
import asyncio
import time
import json
import sys
import os
import functools
import uuid
import random
import re
import traceback
import html
from urllib.parse import parse_qs
from datetime import datetime, timedelta
from types import SimpleNamespace

from utils.db import (
    live_activity_collection, 
    rpg_sessions_collection, 
    rpg_inventory_collection,
    logs_collection,
    ai_config_collection,
    user_personas_collection,
    rpg_web_tokens_collection,
    web_actions_collection,
    rpg_world_state_collection,
    rpg_vector_memory_collection,
    ai_hybrid_memories_collection,
    ai_personal_memories_collection,
    antima_mind_collection,
    antima_people_collection,
    guild_snapshots_collection,
    db 
)
from cogs.rpg_system.config import SCENARIOS, PREMADE_CHARACTERS
from cogs.ai_chat.prompts import SYSTEM_PROMPT
from cogs.ai_chat import memory_handler as chat_memory, mind
from cogs.rpg_system import tools as rpg_tools, npcs as rpg_npcs
from utils import web_auth
from utils.timezone_manager import get_local_datetime
from utils.interactions import record_web_exchange
from utils import dashboard_stats

web_chat_sessions_collection = db["web_chat_sessions"]
background_tasks = set()  # keeps running tasks from being garbage collected
web_identities_collection = db["web_identities"]  # Claimed web user IDs (one per browser identity)

# --- WEB DATA MODELS ---

# NOTE: user_id fields below are accepted for backwards compatibility but ignored;
# the identity always comes from the signed atm_uid cookie.

class WebChatMessageRequest(BaseModel):
    user_id: str | None = None
    user_name: str
    message: str
    image_base64: str | None = None
    mime_type: str | None = None

app = FastAPI()
templates = Jinja2Templates(directory="templates")

# Setup/persona links issued by the bot stay valid for this long.
WEB_TOKEN_TTL = timedelta(hours=2)

# --- AUTH ---

def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

@app.middleware("http")
async def require_admin(request: Request, call_next):
    if web_auth.is_admin_path(request.url.path) and not web_auth.is_admin_cookie(request.cookies.get(web_auth.ADMIN_COOKIE)):
        if request.method == "GET" and not request.url.path.startswith("/api/"):
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"error": "Admin login required"}, status_code=401)
    return await call_next(request)

LOGIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AnTiMa Admin Login</title>
<style>body{{font-family:system-ui,sans-serif;background:#0f1117;color:#e6e6e6;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
form{{background:#1a1d27;padding:2rem;border-radius:12px;width:min(320px,90vw)}}input,button{{width:100%;box-sizing:border-box;padding:.7rem;margin-top:.8rem;border-radius:8px;border:1px solid #333;background:#0f1117;color:inherit}}
button{{background:#5865f2;border:none;cursor:pointer}}.err{{color:#ff6b6b;margin-top:.8rem}}</style></head>
<body><form method="post" action="/login"><h2>AnTiMa Dashboard</h2>{body}</form></body></html>"""

@app.get("/login", response_class=HTMLResponse)
async def login_page(error: str | None = None):
    if not web_auth.admin_password():
        body = "<p>The admin dashboard is disabled. Set <code>DASHBOARD_PASSWORD</code> in your environment and restart.</p>"
        return HTMLResponse(LOGIN_PAGE.format(body=body), status_code=503)
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    body = f'<input type="password" name="password" placeholder="Password" autofocus required><button type="submit">Log in</button>{err}'
    return HTMLResponse(LOGIN_PAGE.format(body=body))

@app.post("/login")
async def login_submit(request: Request):
    form = parse_qs((await request.body()).decode(errors="ignore"))
    password = (form.get("password") or [""])[0]
    if not web_auth.check_admin_password(password):
        await asyncio.sleep(1)  # Slow down brute force attempts
        return RedirectResponse("/login?error=Wrong+password", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(web_auth.ADMIN_COOKIE, web_auth.make_admin_cookie(), max_age=web_auth.ADMIN_SESSION_SECONDS,
                    httponly=True, samesite="lax", secure=_is_https(request))
    return resp

@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(web_auth.ADMIN_COOKIE)
    return resp

@app.get("/healthz")
async def healthz():
    return JSONResponse({"status": "ok"})

def get_web_uid(request: Request) -> int:
    """Returns the caller's server-issued web user ID, or raises 401."""
    uid = web_auth.user_id_from_cookie(request.cookies.get(web_auth.USER_COOKIE))
    if uid is None:
        raise HTTPException(status_code=401, detail="No web identity. Reload the page.")
    return uid

def _claim_web_id(uid: int) -> bool:
    """Atomically claims a web user ID. Returns False if someone already holds it."""
    from pymongo.errors import DuplicateKeyError
    try:
        web_identities_collection.insert_one({"_id": uid, "created_at": datetime.utcnow()})
        return True
    except DuplicateKeyError:
        return False

class IdentityRequest(BaseModel):
    legacy_id: str | None = None

@app.post("/api/web/identity")
async def web_identity(req: IdentityRequest, request: Request, response: Response):
    """
    Issues (or confirms) the caller's web identity cookie.
    A browser that still has a pre-cookie localStorage ID can claim it once, so
    existing chat history and campaigns carry over; afterwards nobody else can.
    """
    uid = web_auth.user_id_from_cookie(request.cookies.get(web_auth.USER_COOKIE))
    if uid is None:
        if web_auth.is_legacy_web_user_id(req.legacy_id) and await run_sync_db(_claim_web_id, int(req.legacy_id)):
            uid = int(req.legacy_id)
        else:
            while True:
                candidate = web_auth.new_web_user_id()
                if await run_sync_db(_claim_web_id, candidate):
                    uid = candidate
                    break
        response.set_cookie(web_auth.USER_COOKIE, web_auth.make_user_cookie(uid), max_age=web_auth.USER_SESSION_SECONDS,
                            httponly=True, samesite="lax", secure=_is_https(request))
    return {"user_id": str(uid)}

def _valid_web_token(token: str, **extra) -> dict | None:
    """Finds an unexpired setup/persona token issued by the bot."""
    query = {"token": token, "created_at": {"$gte": datetime.utcnow() - WEB_TOKEN_TTL}, **extra}
    return rpg_web_tokens_collection.find_one(query)

# --- ASYNC DATABASE HELPER ---
async def run_sync_db(func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, functools.partial(func, *args, **kwargs))

# --- DATA MODELS ---

class RPGSetupData(BaseModel):
    token: str
    title: str
    scenario: str
    lore: str
    story_mode: bool
    character: dict  

class PersonaModel(BaseModel):
    token: str
    id: str | None = None 
    name: str
    class_name: str
    age: int
    pronouns: str
    appearance: str
    personality: str
    hobbies: str
    backstory: str
    alignment: str
    stats: dict

class ConfigRequest(BaseModel):
    guild_id: str
    channel_id: str | None = None
    frequency: str | None = None
    bot_status: str | None = None 
    group_chat: str | None = None 
    rpg_channel_id: str | None = None

class ManageEntityRequest(BaseModel):
    thread_id: str
    category: str # 'npc', 'quest', 'location', 'event'
    action: str  # 'add', 'edit', 'delete'
    original_name: str | None = None 
    data: dict | None = None 

class ManageLoreRequest(BaseModel):
    thread_id: str
    lore: str

class ManageLogRequest(BaseModel):
    thread_id: str
    action: str # 'add', 'edit', 'delete', 'resolve'
    log_id: str | None = None
    note: str | None = None
    status: str | None = "pending"

# --- HELPER FUNCTIONS ---

def serialize_persona(persona):
    if "created_at" in persona and isinstance(persona["created_at"], datetime):
        persona["created_at"] = persona["created_at"].isoformat()
    if "updated_at" in persona and isinstance(persona["updated_at"], datetime):
        persona["updated_at"] = persona["updated_at"].isoformat()
    return persona

def serialize_world_entity(entity):
    if not entity: return entity
    if "last_updated" in entity and isinstance(entity["last_updated"], datetime):
        entity["last_updated"] = entity["last_updated"].isoformat()
    if "attributes" not in entity: entity["attributes"] = {}
    return entity

def fetch_rpg_debug_logs(thread_id: str):
    """Fetches specific debug logs for the command prompt UI."""
    logs = list(db.rpg_debug_terminal.find({"thread_id": str(thread_id)}).sort("timestamp", -1).limit(50))
    logs.reverse()
    return [{
        "time": l["timestamp"].strftime("%H:%M:%S"),
        "level": l.get("level", "info"),
        "message": l.get("message", ""),
        "details": l.get("details", {})
    } for l in logs]

def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v

def _plain(v):
    """Makes Mongo values JSON-safe (dates to ISO strings, ObjectIds dropped)."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items() if k != "_id"}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)

def fetch_rpg_full_memory(thread_id: str):
    """Everything the inspector shows about one campaign."""
    tid = int(thread_id)
    session = rpg_sessions_collection.find_one({"thread_id": tid})
    if not session: return None
    world = rpg_world_state_collection.find_one({"thread_id": tid}) or {}

    def category(key):
        items = [_plain(v) for v in (world.get(key) or {}).values() if isinstance(v, dict)]
        for it in items:
            it.setdefault("attributes", {})
        return sorted(items, key=lambda x: x.get("last_updated") or "", reverse=True)

    players = []
    for uid, p in (session.get("player_stats") or {}).items():
        p = _plain(p)
        p["user_id"] = uid
        try:
            inv = rpg_inventory_collection.find_one({"user_id": int(uid)}) or {}
        except (TypeError, ValueError):
            inv = {}
        p["inventory"] = _plain(inv.get("items", []))
        players.append(p)

    turns = _plain(session.get("turn_history", []))
    memories = [{
        "text": m.get("text", ""),
        "kind": (m.get("metadata") or {}).get("type", "memory"),
        "max_turn_id": (m.get("metadata") or {}).get("max_turn_id"),
        "timestamp": _iso(m.get("timestamp")),
    } for m in rpg_vector_memory_collection.find(
        {"thread_id": tid}, {"text": 1, "metadata": 1, "timestamp": 1}).sort("timestamp", -1).limit(100)]

    story_log = _plain(world.get("story_log", []))
    story_log.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)

    status = "setup" if session.get("status") == "setup" else ("active" if session.get("active") else "archived")
    return {
        "meta": {
            "title": session.get("title") or "Untitled adventure",
            "scenario": session.get("scenario_type"),
            "status": status,
            "story_mode": bool(session.get("story_mode")),
            "owner": session.get("owner_name", "Unknown"),
            "owner_id": str(session.get("owner_id", "")),
            "guild_id": str(session.get("guild_id", "")),
            "thread_id": str(tid),
            "created_at": _iso(session.get("created_at")),
            "last_active": _iso(session.get("last_active")),
            "total_turns": session.get("total_turns") or len(turns),
            "turns_in_transcript": len(turns),
            "transcript_start_turn": session.get("transcript_start_turn"),
            "lore": session.get("lore") or "",
        },
        "environment": _plain(world.get("environment", {})),
        "players": players,
        "quests": category("quests"),
        "npcs": category("npcs"),
        "locations": category("locations"),
        "events": category("events"),
        "journal": _plain(session.get("campaign_log", []))[-100:],
        "story_log": story_log,
        "turns": turns[-60:],
        "memories": memories,
    }

def generate_campaign_document(thread_id: str):
    tid = int(thread_id)
    session = rpg_sessions_collection.find_one({"thread_id": tid})
    if not session: return None

    world = rpg_world_state_collection.find_one({"thread_id": tid}) or {}

    doc = []
    separator = "=" * 60
    sub_separator = "-" * 40

    doc.append(separator)
    doc.append(f"CAMPAIGN CHRONICLE: {session.get('title', 'Untitled Adventure')}")
    doc.append(separator)
    doc.append(f"Host/Owner: {session.get('owner_name', 'Unknown')}")
    doc.append(f"Scenario: {session.get('scenario_type', 'Custom')}")
    doc.append(f"Export Date: {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')}")
    doc.append(f"Status: {'Active' if session.get('active') else 'Concluded'}")
    doc.append("")
    
    doc.append(separator)
    doc.append("SETTING & LORE")
    doc.append(separator)
    doc.append(session.get("lore", "No specific lore recorded."))
    doc.append("")

    doc.append(separator)
    doc.append("PARTY ROSTER")
    doc.append(separator)
    player_stats = session.get("player_stats", {})
    if not player_stats:
        doc.append("No players recorded.")
    else:
        for uid, p in player_stats.items():
            doc.append(f"Name: {p.get('name', 'Unknown')}")
            doc.append(f"Class: {p.get('class', 'Freelancer')}")
            doc.append(f"Race: {p.get('race', 'Unknown')}")
            doc.append(f"Description: {p.get('appearance', 'N/A')}")
            doc.append(f"Background: {p.get('backstory', 'N/A')}")
            doc.append(sub_separator)
    doc.append("")

    doc.append(separator)
    doc.append("QUEST LOG")
    doc.append(separator)
    quests = world.get("quests", {})
    if not quests:
        doc.append("No quests recorded.")
    else:
        for qid, q in quests.items():
            status = q.get("status", "unknown").upper()
            doc.append(f"[{status}] {q.get('name')}")
            doc.append(f"Details: {q.get('details')}")
            attrs = q.get("attributes", {})
            if attrs.get("rewards"): doc.append(f"Rewards: {attrs.get('rewards')}")
            if attrs.get("issuer"): doc.append(f"Issuer: {attrs.get('issuer')}")
            doc.append("")

    doc.append(separator)
    doc.append("NPC REGISTRY")
    doc.append(separator)
    npcs = world.get("npcs", {})
    if not npcs:
        doc.append("No NPCs recorded.")
    else:
        for nid, n in npcs.items():
            attrs = n.get("attributes", {})
            doc.append(f"Name: {n.get('name')}")
            if not attrs.get("name_known", True):
                doc.append(f"Known to the player as: {attrs.get('descriptor') or 'an unnamed stranger'} (name not yet revealed)")
            if attrs.get("aliases"):
                doc.append(f"Also called: {', '.join(map(str, attrs['aliases']))}")
            doc.append(f"Status: {n.get('status', 'background')} | Role: {attrs.get('role', 'Character')} | Faction: {attrs.get('faction', 'None')}")
            doc.append(f"Gender: {attrs.get('gender', '?')} | Age: {attrs.get('age', '?')} | Race: {attrs.get('race', '?')}")
            rel = rpg_npcs.relationship_value(attrs.get("relationship"))
            doc.append(f"Feels about the player: {rpg_npcs.relationship_label(rel)} ({rel:+d})")
            for e in (attrs.get("relationship_log") or [])[-5:]:
                doc.append(f"  {e.get('change', 0):+d}: {e.get('reason', '')}")
            if attrs.get("goal"):
                doc.append(f"Wants: {attrs['goal']}")
            doc.append(f"Appearance: {attrs.get('appearance', 'N/A')}")
            if attrs.get("backstory"):
                doc.append(f"Backstory: {attrs['backstory']}")
            doc.append(f"Personality: {attrs.get('personality', 'N/A')}")
            if attrs.get("voice"):
                doc.append(f"How they talk: {attrs['voice']}")
            if attrs.get("mood"):
                doc.append(f"Mood right now: {attrs['mood']}")
            doc.append(f"Summary: {n.get('details')}")
            doc.append(sub_separator)

    doc.append(separator)
    doc.append("LOCATIONS & EVENTS")
    doc.append(separator)
    locations = world.get("locations", {})
    if locations:
        doc.append("--- Locations ---")
        for l in locations.values():
            doc.append(f"• {l.get('name')} ({l.get('status')}): {l.get('details')}")
    
    events = world.get("events", {})
    if events:
        doc.append("\n--- Timeline ---")
        for e in events.values():
            doc.append(f"• {e.get('name')}: {e.get('details')}")
    doc.append("")

    doc.append(separator)
    doc.append("THE CHRONICLE (FULL NARRATIVE)")
    doc.append(separator)
    doc.append("Note: Reconstructed from active turns and archived memory banks.\n")

    archives = list(rpg_vector_memory_collection.find({
        "thread_id": tid, 
        "metadata.type": {"$in": ["archived_history", "historical_sync"]}
    }).sort("timestamp", 1))

    for arc in archives:
        text = arc.get("text", "")
        doc.append(text)
        doc.append("\n" + sub_separator + "\n")

    active_history = session.get("turn_history", [])
    for turn in active_history:
        timestamp = turn.get("timestamp")
        if isinstance(timestamp, datetime): timestamp = timestamp.strftime("%H:%M")
        
        doc.append(f"[{timestamp}] {turn.get('user_name', 'Player')}:")
        doc.append(f"{turn.get('input')}\n")
        
        doc.append(f"[DM]:")
        doc.append(f"{turn.get('output')}\n")
        doc.append(sub_separator + "\n")

    return "\n".join(doc)

# --- FETCH FUNCTIONS ---

def fetch_details(data_type: str):
    data = []
    if data_type == "rpgs":
        cursor = rpg_sessions_collection.find().sort([("active", -1), ("last_active", -1)])
        for doc in cursor:
            if doc.get("delete_requested"): continue
            data.append({
                "thread_id": str(doc.get("thread_id")),
                "title": doc.get("title"), 
                "host": doc.get("owner_name"), 
                "scenario": doc.get("scenario_type"),
                "is_active": doc.get("active", True),
                "in_setup": doc.get("status") == "setup",
                "turns": doc.get("total_turns", 0),
                "created": doc.get("created_at").strftime("%Y-%m-%d") if isinstance(doc.get("created_at"), datetime) else None,
                "last_active": doc.get("last_active", datetime.utcnow()).strftime("%Y-%m-%d %H:%M")
            })
    return data

def fetch_recent_logs():
    cursor = logs_collection.find().sort("created_at", -1).limit(2)
    logs = []
    for bucket in cursor: logs.extend(bucket.get("logs", []))
    logs.sort(key=lambda x: x["timestamp"]) 
    return [{
        "time": l["timestamp"].strftime("%H:%M:%S"), "level": l["level"], 
        "logger": l["logger"], "message": l["message"]
    } for l in logs[-50:]]

def fetch_log_history_dates():
    pipeline = [
        {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "count": {"$sum": {"$size": "$logs"}}}},
        {"$sort": {"_id": -1}}
    ]
    return [{"date": r["_id"], "count": r["count"]} for r in logs_collection.aggregate(pipeline)]

def fetch_logs_by_date(date_str: str):
    cursor = logs_collection.find({"_id": {"$regex": f"^{date_str}"}})
    logs = []
    for doc in cursor: logs.extend(doc.get("logs", []))
    logs.sort(key=lambda x: x["timestamp"])
    return [{"time": l["timestamp"].strftime("%H:%M:%S"), "level": l["level"], "logger": l["logger"], "message": l["message"]} for l in logs]

# --- API ROUTES ---

@app.get("/", response_class=HTMLResponse)
async def get_home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")

# --- COMMAND CENTER STATISTICS ---
# Counts are AnTiMa <-> member exchanges only (see utils/interactions.py).

@app.get("/api/stats/overview")
async def stats_overview(days: int = 30, tz: str = "+00:00", guild_id: str | None = None):
    return JSONResponse(await run_sync_db(dashboard_stats.overview, db, days, tz, guild_id))

@app.get("/api/stats/health")
async def stats_health():
    return JSONResponse(await run_sync_db(dashboard_stats.health, db))

@app.get("/api/stats/ai")
async def stats_ai(days: int = 30):
    return JSONResponse(await run_sync_db(dashboard_stats.ai_usage, db, days))

@app.get("/api/stats/members")
async def stats_members(search: str = "", sort: str = "last_seen", page: int = 1, per_page: int = 25,
                        guild_id: str | None = None, source: str | None = None):
    return JSONResponse(await run_sync_db(dashboard_stats.members, db, search, sort, page, per_page, guild_id, source))

@app.get("/api/stats/members/{user_id}")
async def stats_member(user_id: str, tz: str = "+00:00"):
    data = await run_sync_db(dashboard_stats.member_detail, db, user_id, tz)
    if data is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    return JSONResponse(data)

@app.get("/api/stats/servers")
async def stats_servers(days: int = 30):
    return JSONResponse(await run_sync_db(dashboard_stats.servers, db, days))

@app.get("/api/stats/servers/{guild_id}")
async def stats_server(guild_id: str, days: int = 30, tz: str = "+00:00"):
    data = await run_sync_db(dashboard_stats.server_detail, db, guild_id, days, tz)
    if data is None:
        raise HTTPException(status_code=404, detail="Server not found.")
    return JSONResponse(data)

@app.get("/api/details/{data_type}")
async def get_details_api(data_type: str):
    data = await run_sync_db(fetch_details, data_type)
    return JSONResponse(data)

@app.get("/api/history/dates")
async def get_history_dates():
    data = await run_sync_db(fetch_log_history_dates)
    return JSONResponse(data)

@app.get("/api/history/view/{date_str}")
async def get_history_logs(date_str: str):
    data = await run_sync_db(fetch_logs_by_date, date_str)
    return JSONResponse(data)

@app.post("/api/action/restart")
async def action_restart():
    async def restart_task():
        await asyncio.sleep(1)
        os.execv(sys.executable, [sys.executable] + sys.argv)
    asyncio.create_task(restart_task())
    return JSONResponse({"status": "Restarting system..."})

@app.post("/api/rpg/delete/{thread_id}")
async def delete_rpg_session(thread_id: str):
    try:
        await run_sync_db(lambda: rpg_sessions_collection.update_one({"thread_id": int(thread_id)}, {"$set": {"delete_requested": True}}))
        return JSONResponse({"status": "Marked for deletion"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/rpg/export/{thread_id}")
async def export_rpg_session(thread_id: str):
    try:
        content = await run_sync_db(generate_campaign_document, thread_id)
        if not content: return JSONResponse({"error": "Session not found"}, status_code=404)
        
        filename = f"Campaign_Export_{thread_id}.txt"
        return Response(content=content, media_type="text/plain", headers={"Content-Disposition": f"attachment; filename={filename}"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/rpg/memory/{thread_id}")
async def get_rpg_memory(thread_id: str):
    try:
        data = await run_sync_db(fetch_rpg_full_memory, thread_id)
        if not data: return JSONResponse({"error": "Session not found"}, status_code=404)
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/rpg/debug/{thread_id}")
async def get_rpg_debug(thread_id: str):
    try:
        data = await run_sync_db(fetch_rpg_debug_logs, thread_id)
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# [NEW] GENERIC ENTITY MANAGEMENT API
@app.post("/api/rpg/manage/entity")
async def manage_entity(req: ManageEntityRequest):
    try:
        tid = int(req.thread_id)
        category_map = {
            "npc": "npcs",
            "quest": "quests",
            "location": "locations",
            "event": "events"
        }
        
        if req.category not in category_map:
            return JSONResponse({"error": "Invalid category"}, status_code=400)
            
        collection_key = category_map[req.category]

        if req.action == "merge":
            # original_name is folded into data.name: they are the same person.
            keep = (req.data or {}).get("name")
            if req.category != "npc" or not keep or not req.original_name:
                return JSONResponse({"error": "Merging needs two characters"}, status_code=400)
            result = await run_sync_db(rpg_tools.merge_npcs, str(tid), keep, req.original_name)
            if result.startswith("System Error"):
                return JSONResponse({"error": result}, status_code=400)
            return JSONResponse({"status": "merged"})

        if req.action == "delete":
            if not req.original_name: return JSONResponse({"error": "Missing name"}, status_code=400)
            key_name = req.original_name.strip().replace('.', '_').replace('$', '')
            await run_sync_db(lambda: rpg_world_state_collection.update_one(
                {"thread_id": tid},
                {"$unset": {f"{collection_key}.{key_name}": ""}}
            ))
            return JSONResponse({"status": "deleted"})

        elif req.action in ["add", "edit"]:
            if not req.data or "name" not in req.data: return JSONResponse({"error": "Missing data"}, status_code=400)
            
            name = req.data["name"].strip()
            safe_name = name.replace('.', '_').replace('$', '')
            key = f"{collection_key}.{safe_name}"

            if req.action == "edit" and req.original_name and req.original_name != name:
                old_key = req.original_name.strip().replace('.', '_').replace('$', '')
                await run_sync_db(lambda: rpg_world_state_collection.update_one(
                    {"thread_id": tid}, {"$unset": {f"{collection_key}.{old_key}": ""}}
                ))

            # Default structure for any entity
            update_payload = {
                "name": name,
                "details": req.data.get("details", ""),
                "status": req.data.get("status", "active"),
                "last_updated": datetime.utcnow(),
                "attributes": req.data.get("attributes", {})
            }

            await run_sync_db(lambda: rpg_world_state_collection.update_one(
                {"thread_id": tid},
                {"$set": {key: update_payload}},
                upsert=True
            ))
            return JSONResponse({"status": "updated", "name": name})
            
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# [NEW] STORY LOG MANAGEMENT API
@app.post("/api/rpg/manage/log")
async def manage_log(req: ManageLogRequest):
    try:
        tid = int(req.thread_id)
        if req.action == "add":
            if not req.note: return JSONResponse({"error": "Missing note"}, status_code=400)
            entry = {
                "id": str(random.randint(10000, 99999)),
                "note": req.note,
                "status": req.status or "pending",
                "timestamp": datetime.utcnow()
            }
            await run_sync_db(lambda: rpg_world_state_collection.update_one(
                {"thread_id": tid}, {"$push": {"story_log": entry}}, upsert=True
            ))
            return JSONResponse({"status": "added"})

        elif req.action == "edit":
            if not req.log_id: return JSONResponse({"error": "Missing ID"}, status_code=400)
            await run_sync_db(lambda: rpg_world_state_collection.update_one(
                {"thread_id": tid, "story_log.id": req.log_id},
                {"$set": {"story_log.$.note": req.note, "story_log.$.status": req.status}}
            ))
            return JSONResponse({"status": "updated"})

        elif req.action == "delete":
            if not req.log_id: return JSONResponse({"error": "Missing ID"}, status_code=400)
            await run_sync_db(lambda: rpg_world_state_collection.update_one(
                {"thread_id": tid},
                {"$pull": {"story_log": {"id": req.log_id}}}
            ))
            return JSONResponse({"status": "deleted"})
            
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

MAX_LORE = 20_000  # characters; it is sent to the AI every turn


@app.post("/api/rpg/manage/lore")
async def manage_lore(req: ManageLoreRequest):
    """Corrects the campaign's premise. The game master and the Scribe read it fresh every turn."""
    lore = (req.lore or "").strip()
    if not lore:
        return JSONResponse({"error": "Lore cannot be empty"}, status_code=400)
    if len(lore) > MAX_LORE:
        return JSONResponse({"error": f"Lore is {len(lore):,} characters long; the limit is {MAX_LORE:,}"}, status_code=400)
    try:
        tid = int(req.thread_id)
        res = await run_sync_db(lambda: rpg_sessions_collection.update_one({"thread_id": tid}, {"$set": {"lore": lore}}))
        if not res.matched_count:
            return JSONResponse({"error": "Campaign not found"}, status_code=404)
        return JSONResponse({"status": "updated"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/rpg/inspect/{thread_id}", response_class=HTMLResponse)
async def inspect_rpg_page(request: Request, thread_id: str):
    return templates.TemplateResponse(request=request, name="memory_inspector.html", context={"thread_id": thread_id})

# --- SSE STREAMING ENDPOINT ---
# Added to fix the 404 error and provide live updates to the System Debug Terminal

async def log_stream_generator(thread_id: str):
    """Yields new logs as they appear in the database."""
    last_check = datetime.utcnow()
    # Initial buffer (send last 10 logs so terminal isn't empty)
    initial_logs = await run_sync_db(fetch_rpg_debug_logs, thread_id)
    # fetch_rpg_debug_logs returns formatted logs in chrono order (oldest -> newest)
    for log in initial_logs[-10:]:
        yield f"data: {json.dumps(log)}\n\n"
    
    while True:
        # Check for logs newer than last_check
        new_logs = await run_sync_db(lambda: list(db.rpg_debug_terminal.find({
            "thread_id": str(thread_id),
            "timestamp": {"$gt": last_check}
        }).sort("timestamp", 1)))
        
        if new_logs:
            last_check = new_logs[-1]["timestamp"]
            for log in new_logs:
                # Format for frontend
                formatted = {
                    "time": log["timestamp"].strftime("%H:%M:%S"),
                    "level": log.get("level", "info"),
                    "message": log.get("message", ""),
                    "details": log.get("details", {})
                }
                yield f"data: {json.dumps(formatted)}\n\n"
        
        await asyncio.sleep(1) # Polling interval to reduce DB load

@app.get("/rpg/inspect/{thread_id}/stream")
async def stream_rpg_logs(thread_id: str):
    return StreamingResponse(log_stream_generator(thread_id), media_type="text/event-stream")

# --- RPG SETUP & PERSONAS ---

@app.get("/rpg/setup", response_class=HTMLResponse)
async def rpg_setup_page(request: Request, token: str):
    token_doc = await run_sync_db(lambda: _valid_web_token(token, status="pending"))
    if not token_doc:
        return HTMLResponse("<h1>Invalid or Expired Link</h1>", status_code=404)
    user_id = token_doc["user_id"]
    personas = await run_sync_db(lambda: list(user_personas_collection.find({"user_id": user_id}, {"_id": 0})))
    personas = [serialize_persona(p) for p in personas]
    return templates.TemplateResponse(request=request, name="rpg_setup.html", context={
        "token": token, "scenarios": SCENARIOS, "premades": PREMADE_CHARACTERS, "personas": personas
    })

@app.get("/rpg/personas", response_class=HTMLResponse)
async def rpg_personas_page(request: Request, token: str):
    token_doc = await run_sync_db(lambda: _valid_web_token(token, status="pending"))
    if not token_doc:
        return HTMLResponse("<h1>Invalid Link</h1>", status_code=404)
    user_id = token_doc["user_id"]
    personas = await run_sync_db(lambda: list(user_personas_collection.find({"user_id": user_id}, {"_id": 0})))
    personas = [serialize_persona(p) for p in personas]
    return templates.TemplateResponse(request=request, name="personas.html", context={"token": token, "personas": personas})

@app.post("/api/rpg/persona/save")
async def save_persona(data: PersonaModel):
    token_doc = await run_sync_db(lambda: _valid_web_token(data.token, status="pending"))
    if not token_doc: raise HTTPException(403, "Invalid Token")
    user_id = token_doc["user_id"]
    if data.id:
        update_data = {
            "name": data.name, "class": data.class_name, "age": data.age, "pronouns": data.pronouns,
            "appearance": data.appearance, "personality": data.personality, "hobbies": data.hobbies,
            "backstory": data.backstory, "alignment": data.alignment, "stats": data.stats, "updated_at": datetime.utcnow()
        }
        await run_sync_db(lambda: user_personas_collection.update_one({"id": data.id, "user_id": user_id}, {"$set": update_data}))
        return JSONResponse({"status": "updated", "id": data.id})
    else:
        new_id = str(uuid.uuid4())
        persona_doc = {
            "id": new_id, "user_id": user_id, "name": data.name, "class": data.class_name,
            "age": data.age, "pronouns": data.pronouns, "appearance": data.appearance,
            "personality": data.personality, "hobbies": data.hobbies, "backstory": data.backstory,
            "alignment": data.alignment, "stats": data.stats, "created_at": datetime.utcnow()
        }
        await run_sync_db(lambda: user_personas_collection.insert_one(persona_doc))
        return JSONResponse({"status": "created", "id": new_id})

@app.delete("/api/rpg/persona/delete/{persona_id}")
async def delete_persona(persona_id: str, token: str):
    token_doc = await run_sync_db(lambda: _valid_web_token(token, status="pending"))
    if not token_doc: raise HTTPException(403, "Invalid Token")
    res = await run_sync_db(lambda: user_personas_collection.delete_one({"id": persona_id, "user_id": token_doc["user_id"]}))
    if res.deleted_count == 0: return JSONResponse({"error": "Persona not found"}, status_code=404)
    return JSONResponse({"status": "deleted"})

@app.post("/api/rpg/submit")
async def submit_rpg_setup(data: RPGSetupData):
    token_doc = await run_sync_db(lambda: rpg_web_tokens_collection.find_one_and_update(
        {"token": data.token, "status": "pending", "created_at": {"$gte": datetime.utcnow() - WEB_TOKEN_TTL}},
        {"$set": {"status": "submitted"}}
    ))
    if not token_doc: raise HTTPException(status_code=400, detail="Invalid token.")
    if data.character.get("save_as_persona"):
        persona_doc = {
            "id": str(uuid.uuid4()), "user_id": token_doc["user_id"], "name": data.character["name"],
            "class": data.character["class"], "age": data.character["age"], "pronouns": data.character.get("pronouns", "They/Them"),
            "appearance": data.character.get("appearance", ""), "personality": data.character.get("personality", ""),
            "hobbies": data.character.get("hobbies", ""), "backstory": data.character["backstory"],
            "alignment": data.character["alignment"], "stats": data.character["stats"], "created_at": datetime.utcnow()
        }
        await run_sync_db(lambda: user_personas_collection.insert_one(persona_doc))
    action_doc = {
        "type": "create_rpg_web",
        "status": "pending",
        "guild_id": token_doc["guild_id"],
        "user_id": token_doc["user_id"],
        "created_at": datetime.utcnow(),
        "data": {
            "title": data.title,
            "scenario": data.scenario,
            "lore": data.lore,
            "story_mode": data.story_mode,
            "character": data.character
        }
    }
    await run_sync_db(lambda: web_actions_collection.insert_one(action_doc))
    return JSONResponse({"status": "success", "message": "Adventure queued."})


# --- WEB CHATBOT ROUTES ---

@app.get("/chat", response_class=HTMLResponse)
async def get_chat_page(request: Request):
    return templates.TemplateResponse(request=request, name="chat.html")

@app.get("/api/chat/history")
async def get_chat_history(request: Request):
    uid = get_web_uid(request)
    try:
        session = await run_sync_db(lambda: web_chat_sessions_collection.find_one({"user_id": uid}))
        if not session:
            return JSONResponse([])
        messages = session.get("messages", [])
        clean_messages = [
            {"role": m["role"], "content": m["content"], "timestamp": m.get("timestamp"), "gif_url": m.get("gif_url")}
            for m in messages if m["role"] != "system"
        ]
        return JSONResponse(clean_messages)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/chat/clear")
async def clear_chat(request: Request):
    uid = get_web_uid(request)
    try:
        await run_sync_db(lambda: web_chat_sessions_collection.delete_one({"user_id": uid}))
        await run_sync_db(chat_memory.forget, user_id=uid)
        await run_sync_db(mind.forget_person, uid)
        return JSONResponse({"status": "cleared"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/chat/message")
async def send_chat_message(req: WebChatMessageRequest, request: Request):
    uid = get_web_uid(request)
    started = time.monotonic()
    try:
        session = await run_sync_db(lambda: web_chat_sessions_collection.find_one({"user_id": uid}))
        if not session:
            session = {
                "user_id": uid,
                "user_name": req.user_name,
                "messages": [],
                "created_at": datetime.utcnow()
            }
            await run_sync_db(lambda: web_chat_sessions_collection.insert_one(session))

        from cogs.ai_chat import response_handler as chat
        place = chat_memory.Place(chat_memory.WEB, uid, f"web-{uid}", "web chat")
        person, mood, me, mem = await asyncio.gather(
            mind.get_person(uid, req.user_name), mind.get_mood(place), mind.get_self(),
            chat_memory.recall(uid, place, None, req.message))
        speaker = SimpleNamespace(name=req.user_name, person=person, mem=mem, extra=[])
        history_msgs = session.get("messages", [])[-10:]
        hers = [m["content"] for m in history_msgs if m["role"] == "assistant"]
        notes = chat.build_notes(
            place, await run_sync_db(get_local_datetime, uid), mood, me, [speaker], text=req.message,
            direction=["your last message was a question, so don't ask one this time."] if hers and hers[-1].rstrip().endswith("?") else [])
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages += [{"role": m["role"], "content": m["content"]} for m in history_msgs]
        user_content = [{"type": "text", "text": f"{notes}\n\nNew messages:\n{req.user_name} (just now): {req.message}\n\n"
                                                 "Write what you send now, only the message itself."}]

        if req.image_base64 and req.mime_type:
            b64_str = req.image_base64
            if "," in b64_str:
                b64_str = b64_str.split(",")[1]
            user_content.append({
                "type": "image_url",
                "image_url": {"url": f"data:{req.mime_type};base64,{b64_str}"}
            })

        messages.append({"role": "user", "content": user_content})
        parts, gif_search = chat.split_reply(await chat._send_and_handle_tool_loop(messages))
        final_text = " ||| ".join(parts)

        processed_text = re.sub(
            r"\[MENTION: (.+?)\]",
            lambda m: m.group(1).strip(),
            final_text
        )

        gif_url = None
        if gif_search and random.random() < chat.GIF_CHANCE:
            import aiohttp
            async with aiohttp.ClientSession() as client_session:
                from cogs.ai_chat.utils import get_gif_url
                gif_url = await get_gif_url(client_session, gif_search)

        timestamp = datetime.utcnow().isoformat()
        await run_sync_db(lambda: web_chat_sessions_collection.update_one(
            {"user_id": uid},
            {"$push": {
                "messages": {
                    "$each": [
                        {"role": "user", "content": req.message, "timestamp": timestamp},
                        {"role": "assistant", "content": processed_text, "timestamp": timestamp, "gif_url": gif_url}
                    ]
                }
            }}
        ))

        reply_ms = int((time.monotonic() - started) * 1000)
        language = (request.headers.get("accept-language") or "").split(",")[0].strip() or None
        await run_sync_db(record_web_exchange, uid, req.user_name, 1, 1 + (1 if gif_url else 0), reply_ms, language)

        await mind.met(person, req.user_name, place)
        earlier = session.get("messages", [])
        if (len(earlier) // 2 + 1) % 3 == 0:  # every third exchange: what she'll remember and feel
            recent = [*earlier[-4:], {"role": "user", "content": req.message}, {"role": "assistant", "content": processed_text}]
            task = asyncio.create_task(mind.reflect(place, [
                {"user_id": uid if m["role"] == "user" else None, "name": req.user_name, "text": m["content"], "id": None} for m in recent], public=False))
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)

        return JSONResponse({
            "role": "assistant",
            "content": processed_text,
            "gif_url": gif_url,
            "timestamp": timestamp
        })
    except Exception as e:
        traceback.print_exc()
        return JSONResponse({"error": str(e)}, status_code=500)


# --- HER MIND (admin) ---

class MindChange(BaseModel):
    action: str  # 'edit_opinion', 'delete_opinion', 'edit_fact', 'delete_fact', 'reset_mood', 'delete_memory', 'delete_memories', 'remove_mark'
    id: str = ""
    user_id: str = ""
    text: str = ""


def _place_names() -> dict[int, str]:
    names = {int(g["_id"]): g.get("name") for g in guild_snapshots_collection.find({}, {"name": 1})}
    return {**names, chat_memory.DM: "Private messages", chat_memory.WEB: "Web chat"}


def _utc_iso(ts):
    return ts.replace(tzinfo=None).isoformat() + "Z" if ts else None


def _feeling(doc: dict | None, private: bool = False) -> dict | None:
    if not doc or not doc.get("feeling"):
        return None
    return {"feeling": doc["feeling"], "strength": mind.strength_now(doc), "at": _utc_iso(doc.get("at")),
            "reason": "" if private else doc.get("reason", "")}


def _mind_overview() -> dict:
    week_ago = datetime.utcnow() - timedelta(days=7)
    me = antima_mind_collection.find_one({"_id": "self"}) or {}
    # Moods from private messages stay private.
    moods = antima_mind_collection.find({"kind": "mood", "place_id": {"$nin": [chat_memory.DM, chat_memory.WEB]}}).sort("at", -1)
    return {
        "moods": [{"id": m["_id"], "name": m.get("name"), **_feeling(m),
                   "log": [{"at": _utc_iso(x["at"]), "feeling": x["feeling"], "strength": x["strength"]}
                           for x in m.get("log", []) if x["at"].replace(tzinfo=None) > week_ago]} for m in moods],
        "opinions": [{**o, "at": _utc_iso(o.get("at"))} for o in reversed(me.get("opinions") or [])],
        "facts": [{**f, "at": _utc_iso(f.get("at"))} for f in reversed(me.get("facts") or [])],
    }


def _mind_people(q: str) -> list[dict]:
    query = {"closeness": {"$exists": True}}
    if q:
        query["name"] = {"$regex": re.escape(q), "$options": "i"}
    out = []
    for p in antima_people_collection.find(query).sort("last_chat", -1).limit(100):
        place, latest = max((p.get("feelings") or {}).items(), key=lambda kv: kv[1]["at"], default=(None, None))
        out.append({"id": str(p["_id"]), "name": p.get("name"), "closeness": p.get("closeness"), "trust": p.get("trust"),
                    "feeling": _feeling(latest, place in ("0", str(chat_memory.WEB))), "marks": len(p.get("hidden") or []), "last_chat": _utc_iso(p.get("last_chat"))})
    return out


def _mind_person(user_id: int) -> dict | None:
    p = antima_people_collection.find_one({"_id": user_id})
    if not p:
        return None
    names = _place_names()
    name = lambda pid: names.get(int(pid)) or f"Server {pid}"  # noqa: E731
    memories = []
    for m in chat_memory._all_memories(user_id):
        private = "secret" if m.get("secret") else "private" if m.get("guild_id") in (chat_memory.DM, chat_memory.WEB) else None
        # The text of secrets and private messages never leaves the server.
        memories.append({"id": str(m["_id"]), "text": None if private else m.get("memory"), "private": private,
                         "from": name(m.get("guild_id") or 0), "at": _utc_iso(m.get("timestamp"))})
    left = mind.replies_left(p)
    replies = p.get("replies") or {}
    limit = replies["limit"] if replies.get("day") == mind._today(user_id) else mind.daily_limit(p)
    return {"id": str(user_id), "name": p.get("name"), "closeness": p.get("closeness", 10), "trust": p.get("trust", 50),
            "last_chat": _utc_iso(p.get("last_chat")), "replies_used": limit - left, "replies_limit": limit,
            "feelings": [{"place": name(k), **_feeling(v, int(k) in (chat_memory.DM, chat_memory.WEB))} for k, v in (p.get("feelings") or {}).items()],
            "marks": [{"id": f"{a}:{b}", "places": [name(a), name(b)]} for a, b in p.get("hidden") or []], "memories": memories}


def _mind_change(data: MindChange) -> bool:
    if data.action in ("edit_opinion", "delete_opinion", "edit_fact", "delete_fact"):
        verb, kind = data.action.split("_")
        field, key = ("opinions", "view") if kind == "opinion" else ("facts", "text")
        text = data.text.strip()[:160]
        if verb == "edit" and not text:
            return False
        change = {"$set": {f"{field}.$.{key}": text}} if verb == "edit" else {"$pull": {field: {"id": data.id}}}
        return antima_mind_collection.update_one({"_id": "self", f"{field}.id": data.id}, change).matched_count > 0
    if data.action == "reset_mood":
        return data.id.startswith("mood:") and antima_mind_collection.update_one({"_id": data.id}, {"$set": {"strength": 0, "reason": ""}}).matched_count > 0
    uid = int(data.user_id)
    if data.action == "delete_memories":
        return chat_memory.forget(user_id=uid) > 0
    if data.action == "delete_memory":
        query = {"_id": ObjectId(data.id), "user_id": uid}
        doc = ai_hybrid_memories_collection.find_one(query) or ai_personal_memories_collection.find_one(query)
        # By text: older memories were saved in two lists.
        return bool(doc) and chat_memory.forget(user_id=uid, guild_id=doc.get("guild_id"), memory=doc["memory"]) > 0
    if data.action == "remove_mark":
        pair = [int(x) for x in data.id.split(":")]
        return antima_people_collection.update_one({"_id": uid}, {"$pull": {"hidden": pair}}).modified_count > 0
    return False


@app.get("/api/mind")
async def mind_overview():
    return JSONResponse(await run_sync_db(_mind_overview))

@app.get("/api/mind/people")
async def mind_people(q: str = ""):
    return JSONResponse(await run_sync_db(_mind_people, q.strip()[:60]))

@app.get("/api/mind/people/{user_id}")
async def mind_person(user_id: int):
    person = await run_sync_db(_mind_person, user_id)
    return JSONResponse(person or {"error": "She doesn't know this person"}, status_code=200 if person else 404)

@app.post("/api/mind/change")
async def mind_change(data: MindChange):
    try:
        done = await run_sync_db(_mind_change, data)
    except (ValueError, InvalidId):
        done = False
    return JSONResponse({"status": "Saved"} if done else {"error": "Not found. Reload the page and try again."}, status_code=200 if done else 404)


# --- CONTROL ROUTES ---

@app.post("/api/control/config/update")
async def update_bot_config(data: ConfigRequest):
    try:
        update_fields = {}
        if data.channel_id: update_fields["channel"] = int(data.channel_id)
        if data.frequency: 
            update_fields["chat_frequency"] = data.frequency
            if data.frequency != "disabled":
                update_fields["next_chat_time"] = datetime.utcnow()
        if data.bot_status: update_fields["bot_disabled"] = (data.bot_status == "off")
        if data.group_chat: update_fields["group_chat_enabled"] = (data.group_chat == "allow")
        if data.rpg_channel_id: update_fields["rpg_channel_id"] = int(data.rpg_channel_id)
        if not update_fields: return JSONResponse({"error": "No valid fields"}, status_code=400)
        await run_sync_db(lambda: ai_config_collection.update_one({"_id": str(data.guild_id)}, {"$set": update_fields}, upsert=True))
        await run_sync_db(lambda: live_activity_collection.insert_one({
            "user": "Dashboard Admin", "guild": f"ID: {data.guild_id}", "action": "Updated Config", "timestamp": datetime.utcnow()
        }))
        return JSONResponse({"status": "Configuration updated"})
    except Exception as e: return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/control/reload_chat")
async def reload_chat_module():
    try:
        action_doc = {
            "type": "reload_chat", "guild_id": "global", "status": "pending", 
            "created_at": datetime.utcnow(), "source": "dashboard"
        }
        await run_sync_db(lambda: web_actions_collection.insert_one(action_doc))
        await run_sync_db(lambda: live_activity_collection.insert_one({
            "user": "Dashboard Admin", "guild": "Global", "action": "Triggered Reload", "timestamp": datetime.utcnow()
        }))
        return JSONResponse({"status": "Reload signal sent."})
    except Exception as e: return JSONResponse({"error": str(e)}, status_code=500)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # HTTP middleware does not cover websockets, so check the admin session here.
    if not web_auth.is_admin_cookie(websocket.cookies.get(web_auth.ADMIN_COOKIE)):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        while True:
            health, feed, logs = await asyncio.gather(
                run_sync_db(dashboard_stats.health, db), run_sync_db(dashboard_stats.live_feed, db),
                run_sync_db(fetch_recent_logs)
            )
            payload = {"health": health, "activities": feed, "logs": logs}
            await websocket.send_text(json.dumps(payload, default=str))
            await asyncio.sleep(5)
    except Exception: pass

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)