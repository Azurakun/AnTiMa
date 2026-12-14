# utils/dashboard_stats.py
"""
Queries behind the dashboard's Command Center. All counts come from
interaction_events (real AnTiMa <-> member exchanges, see utils/interactions.py),
never from members talking to each other.

Every function takes `db` (the antima_db database) so tests can pass a fake.
Dates are grouped in the viewer's time zone (`tz`, e.g. "+07:00").
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from utils.interactions import FEATURES

ONLINE_AFTER_SECONDS = 180  # The bot writes a heartbeat every minute
TZ_RE = re.compile(r"^[+-](0\d|1[0-4]):[0-5]\d$")


def clean_tz(tz: str | None) -> str:
    return tz if tz and TZ_RE.match(tz) else "+00:00"


def utcnow() -> datetime:
    return datetime.utcnow()


def _iso(dt):
    return dt.isoformat() + "Z" if isinstance(dt, datetime) else dt


def _pct_change(now: float, before: float):
    if not before:
        return None
    return round((now - before) / before * 100, 1)


def _median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) // 2


def _days(since: datetime, until: datetime, tz: str) -> list[str]:
    offset = _offset(tz)
    start, end = (since + offset).date(), (until + offset).date()
    out = []
    while start <= end:
        out.append(start.isoformat())
        start += timedelta(days=1)
    return out


def _offset(tz: str) -> timedelta:
    sign = 1 if tz[0] == "+" else -1
    return timedelta(hours=int(tz[1:3]), minutes=int(tz[4:6])) * sign


def _local_rows(events, match: dict, tz: str, limit: int = 200_000):
    """(local datetime, row) for each exchange. Grouping by the viewer's day and hour is
    done here rather than in MongoDB so it works the same everywhere."""
    off = _offset(tz)
    fields = {"ts": 1, "user_id": 1, "user_msgs": 1, "bot_msgs": 1, "actions": 1}
    for e in events.find(match, fields).limit(limit):
        yield e["ts"] + off, e


def _totals(db, match: dict) -> dict:
    rows = list(db["interaction_events"].aggregate([
        {"$match": match},
        {"$group": {
            "_id": None,
            "exchanges": {"$sum": 1},
            "user_msgs": {"$sum": "$user_msgs"},
            "bot_msgs": {"$sum": "$bot_msgs"},
            "actions": {"$sum": "$actions"},
            "members": {"$addToSet": "$user_id"},
            "unanswered": {"$sum": {"$cond": [{"$eq": ["$bot_msgs", 0]}, 1, 0]}},
        }},
    ]))
    if not rows:
        return {"exchanges": 0, "user_msgs": 0, "bot_msgs": 0, "actions": 0, "members": 0, "unanswered": 0}
    r = rows[0]
    r["members"] = len(r["members"])
    r.pop("_id", None)
    return r


def overview(db, days: int = 30, tz: str = "+00:00", guild_id: str | None = None) -> dict:
    tz = clean_tz(tz)
    days = max(1, min(int(days), 365))
    now = utcnow()
    since = now - timedelta(days=days)
    before = since - timedelta(days=days)
    base = {"guild_id": guild_id} if guild_id else {}
    match = {**base, "ts": {"$gte": since}}
    events = db["interaction_events"]

    current = _totals(db, match)
    previous = _totals(db, {**base, "ts": {"$gte": before, "$lt": since}})
    reply_times = [e.get("first_reply_ms") for e in
                   events.find({**match, "first_reply_ms": {"$ne": None}}, {"first_reply_ms": 1}).limit(5000)]

    user_filter = {"first_seen": {"$gte": since}}
    if guild_id:
        user_filter[f"guilds.{guild_id}"] = {"$exists": True}
    new_members = db["interaction_users"].count_documents(user_filter)

    headline = {
        **current,
        "new_members": new_members,
        "median_reply_ms": _median(reply_times),
        "answer_rate": round(100 - current["unanswered"] / current["exchanges"] * 100, 1) if current["exchanges"] else None,
        "change": {k: _pct_change(current[k], previous[k]) for k in ("exchanges", "user_msgs", "bot_msgs", "members")},
    }

    by_day, heat, member_days = {}, [[0] * 24 for _ in range(7)], {}
    for local, e in _local_rows(events, match, tz):
        d = local.strftime("%Y-%m-%d")
        r = by_day.setdefault(d, {"exchanges": 0, "user_msgs": 0, "bot_msgs": 0, "members": set()})
        r["exchanges"] += 1
        r["user_msgs"] += e.get("user_msgs", 0)
        r["bot_msgs"] += e.get("bot_msgs", 0)
        r["members"].add(e.get("user_id"))
        heat[local.weekday()][local.hour] += e.get("user_msgs", 0) + e.get("bot_msgs", 0) + e.get("actions", 0)
        member_days.setdefault(e.get("user_id"), set()).add(d)
    daily = []
    for d in _days(since, now, tz):
        r = by_day.get(d, {})
        daily.append({"day": d, "exchanges": r.get("exchanges", 0), "user_msgs": r.get("user_msgs", 0),
                      "bot_msgs": r.get("bot_msgs", 0), "members": len(r.get("members", ()))})
    retention = {"members": len(member_days), "returning": sum(1 for v in member_days.values() if len(v) > 1)}

    def group_count(field, extra=None, limit=None, sort_by="exchanges"):
        pipeline = [{"$match": match},
                    {"$group": {"_id": field, "exchanges": {"$sum": 1}, "user_msgs": {"$sum": "$user_msgs"},
                                "bot_msgs": {"$sum": "$bot_msgs"}, "members": {"$addToSet": "$user_id"},
                                **(extra or {})}},
                    {"$sort": {sort_by: -1}}]
        if limit:
            pipeline.append({"$limit": limit})
        rows = list(events.aggregate(pipeline))
        for r in rows:
            r["members"] = len(r["members"])
        return rows

    features = [{"feature": r["_id"], "label": FEATURES.get(r["_id"], r["_id"]), **{k: r[k] for k in ("exchanges", "user_msgs", "bot_msgs", "members")}}
                for r in group_count("$feature")]
    sources = [{"source": r["_id"], "exchanges": r["exchanges"], "members": r["members"]} for r in group_count("$source")]
    servers = [{"guild_id": r["_id"], "name": r.get("name"), **{k: r[k] for k in ("exchanges", "user_msgs", "bot_msgs", "members")}}
               for r in group_count("$guild_id", {"name": {"$last": "$guild_name"}}, 10) if r["_id"]]
    channels = [{"channel_id": r["_id"], "name": r.get("name"), "guild": r.get("guild"),
                 **{k: r[k] for k in ("exchanges", "user_msgs", "bot_msgs", "members")}}
                for r in group_count("$channel_id", {"name": {"$last": "$channel_name"}, "guild": {"$last": "$guild_name"}}, 11)
                if r["_id"]][:10]
    commands = [{"command": r["_id"], "uses": r["exchanges"], "members": r["members"]}
                for r in group_count("$command", limit=15) if r["_id"]]

    top_members = list(events.aggregate([
        {"$match": match},
        {"$group": {"_id": "$user_id", "name": {"$last": "$display_name"}, "exchanges": {"$sum": 1},
                    "user_msgs": {"$sum": "$user_msgs"}, "bot_msgs": {"$sum": "$bot_msgs"},
                    "last": {"$max": "$ts"}}},
        {"$sort": {"exchanges": -1}}, {"$limit": 10},
    ]))
    for m in top_members:
        m["user_id"] = m.pop("_id")
        m["last"] = _iso(m["last"])

    return {
        "range": {"days": days, "since": _iso(since), "until": _iso(now), "tz": tz},
        "headline": headline,
        "daily": daily,
        "features": features,
        "sources": sources,
        "servers": servers,
        "channels": channels,
        "commands": commands,
        "top_members": top_members,
        "heatmap": heat,
        "retention": retention,
        "languages": languages(db, guild_id),
        "bot_messages": bot_message_totals(db, since, guild_id),
    }


def languages(db, guild_id=None) -> list[dict]:
    match = {"locale": {"$ne": None}}
    if guild_id:
        match[f"guilds.{guild_id}"] = {"$exists": True}
    rows = db["interaction_users"].aggregate([
        {"$match": match}, {"$group": {"_id": "$locale", "members": {"$sum": 1}}}, {"$sort": {"members": -1}},
    ])
    return [{"locale": r["_id"], "members": r["members"]} for r in rows]


def bot_message_totals(db, since: datetime, guild_id=None) -> dict:
    match = {"day": {"$gte": since.strftime("%Y-%m-%d")}}
    if guild_id:
        match["guild_id"] = guild_id
    rows = list(db["bot_message_daily"].aggregate([
        {"$match": match},
        {"$group": {"_id": None, "sent": {"$sum": "$sent"}, "to_members": {"$sum": "$to_members"}}},
    ]))
    r = rows[0] if rows else {"sent": 0, "to_members": 0}
    return {"sent": r["sent"], "to_members": r["to_members"], "other": r["sent"] - r["to_members"]}


def health(db) -> dict:
    status = db["bot_stats"].find_one({"_id": "bot_status"}) or {}
    now = utcnow()
    updated = status.get("updated_at")
    online = bool(updated and (now - updated).total_seconds() < ONLINE_AFTER_SECONDS)

    since = now - timedelta(hours=24)
    levels = {r["_id"]: r["n"] for r in db["improved_logs"].aggregate([
        {"$match": {"created_at": {"$gte": since}}},
        {"$unwind": "$logs"},
        {"$match": {"logs.level": {"$in": ["ERROR", "WARNING", "CRITICAL"]}}},
        {"$group": {"_id": "$logs.level", "n": {"$sum": 1}}},
    ])}

    sessions = db["rpg_sessions"]
    rpg = {
        "active": sessions.count_documents({"active": {"$ne": False}, "status": {"$ne": "setup"}}),
        "in_setup": sessions.count_documents({"status": "setup", "active": {"$ne": False}}),
        "total": sessions.count_documents({}),
    }
    turns = list(sessions.aggregate([{"$group": {"_id": None, "turns": {"$sum": {"$ifNull": ["$total_turns", 0]}}}}]))
    rpg["turns"] = turns[0]["turns"] if turns else 0

    return {
        "online": online,
        "updated_at": _iso(updated),
        "online_since": _iso(status.get("online_since")) if online else None,
        "latency_ms": status.get("latency_ms"),
        "guilds": status.get("guilds"),
        "bot_name": status.get("bot_name"),
        "bot_avatar": status.get("bot_avatar"),
        "ai": {k: status.get(k) for k in ("ai_provider", "main_model", "fast_model")},
        "versions": {"python": status.get("python"), "discord_py": status.get("discord_py")},
        "cogs": status.get("loaded_cogs", []),
        "errors_24h": levels.get("ERROR", 0) + levels.get("CRITICAL", 0),
        "warnings_24h": levels.get("WARNING", 0),
        "rpg": rpg,
    }


def ai_usage(db, days: int = 30) -> dict:
    days = max(1, min(int(days), 365))
    since = (utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = list(db["ai_usage_daily"].find({"day": {"$gte": since}}).sort("day", 1))
    daily, sites = [], {}
    total = {"calls": 0, "prompt": 0, "completion": 0, "cache_hit": 0, "cache_miss": 0}
    for r in rows:
        t = r.get("total", {})
        daily.append({"day": r["day"], **{k: t.get(k, 0) for k in total}})
        for k in total:
            total[k] += t.get(k, 0)
        for site, v in r.get("sites", {}).items():
            s = sites.setdefault(site.replace(":", "."), {k: 0 for k in total})
            for k in total:
                s[k] += v.get(k, 0)
    site_rows = sorted(({"site": k, **v} for k, v in sites.items()), key=lambda x: -(x["prompt"] + x["completion"]))
    cached = total["cache_hit"]
    return {
        "daily": daily,
        "total": total,
        "cache_rate": round(cached / total["prompt"] * 100, 1) if total["prompt"] and cached else None,
        "sites": site_rows[:15],
    }


MEMBER_SORTS = {"last_seen": "last_seen", "first_seen": "first_seen", "exchanges": "exchanges",
                "messages": "user_msgs", "replies": "bot_msgs"}


def members(db, search: str = "", sort: str = "last_seen", page: int = 1, per_page: int = 25,
            guild_id: str | None = None, source: str | None = None) -> dict:
    query = {}
    if search:
        rx = {"$regex": re.escape(search[:64]), "$options": "i"}
        query["$or"] = [{"name": rx}, {"display_name": rx}, {"_id": rx}]
    if guild_id:
        query[f"guilds.{guild_id}"] = {"$exists": True}
    if source in ("server", "dm", "web"):
        query["first_source.source"] = source
    per_page = max(5, min(int(per_page), 100))
    page = max(1, int(page))
    coll = db["interaction_users"]
    total = coll.count_documents(query)
    cursor = coll.find(query).sort(MEMBER_SORTS.get(sort, "last_seen"), -1).skip((page - 1) * per_page).limit(per_page)
    return {"total": total, "page": page, "per_page": per_page, "members": [_member_row(u) for u in cursor]}


def _member_row(u: dict) -> dict:
    features = u.get("features", {})
    top = max(features, key=features.get) if features else None
    guilds = u.get("guilds", {})
    return {
        "user_id": u["_id"],
        "name": u.get("name"),
        "display_name": u.get("display_name"),
        "avatar_url": u.get("avatar_url"),
        "is_web": u.get("is_web", False),
        "locale": u.get("locale"),
        "account_created": _iso(u.get("account_created")),
        "first_seen": _iso(u.get("first_seen")),
        "first_source": u.get("first_source"),
        "last_seen": _iso(u.get("last_seen")),
        "last_source": u.get("last_source"),
        "exchanges": u.get("exchanges", 0),
        "user_msgs": u.get("user_msgs", 0),
        "bot_msgs": u.get("bot_msgs", 0),
        "actions": u.get("actions", 0),
        "top_feature": FEATURES.get(top, top),
        "features": {FEATURES.get(k, k): v for k, v in sorted(features.items(), key=lambda kv: -kv[1])},
        "servers": [{"guild_id": gid, "name": g.get("name"), "exchanges": g.get("exchanges", 0),
                     "joined_at": _iso(g.get("joined_at")), "last_seen": _iso(g.get("last_seen"))}
                    for gid, g in sorted(guilds.items(), key=lambda kv: -kv[1].get("exchanges", 0))],
    }


def member_detail(db, user_id: str, tz: str = "+00:00") -> dict | None:
    tz = clean_tz(tz)
    u = db["interaction_users"].find_one({"_id": user_id})
    if not u:
        return None
    events = db["interaction_events"]
    recent = [{
        "ts": _iso(e["ts"]), "feature": FEATURES.get(e.get("feature"), e.get("feature")),
        "trigger": e.get("trigger"), "command": e.get("command"),
        "guild": e.get("guild_name"), "channel": e.get("channel_name"), "source": e.get("source"),
        "user_msgs": e.get("user_msgs", 0), "bot_msgs": e.get("bot_msgs", 0), "actions": e.get("actions", 0),
        "reply_ms": e.get("first_reply_ms"),
    } for e in events.find({"user_id": user_id}).sort("ts", -1).limit(50)]
    since = utcnow() - timedelta(days=30)
    by_day = {}
    for local, e in _local_rows(events, {"user_id": user_id, "ts": {"$gte": since}}, tz):
        d = local.strftime("%Y-%m-%d")
        by_day[d] = by_day.get(d, 0) + e.get("user_msgs", 0) + e.get("bot_msgs", 0) + e.get("actions", 0)
    channels = list(events.aggregate([
        {"$match": {"user_id": user_id}},
        {"$group": {"_id": "$channel_id", "name": {"$last": "$channel_name"}, "guild": {"$last": "$guild_name"},
                    "exchanges": {"$sum": 1}}},
        {"$sort": {"exchanges": -1}}, {"$limit": 8},
    ]))
    return {
        **_member_row(u),
        "daily": [{"day": d, "n": by_day.get(d, 0)} for d in _days(since, utcnow(), tz)],
        "channels": [{"name": c.get("name"), "guild": c.get("guild"), "exchanges": c["exchanges"]} for c in channels],
        "recent": recent,
    }


def servers(db, days: int = 30) -> list[dict]:
    days = max(1, min(int(days), 365))
    since = utcnow() - timedelta(days=days)
    activity = {r["_id"]: r for r in db["interaction_events"].aggregate([
        {"$match": {"ts": {"$gte": since}, "guild_id": {"$ne": None}}},
        {"$group": {"_id": "$guild_id", "exchanges": {"$sum": 1}, "user_msgs": {"$sum": "$user_msgs"},
                    "bot_msgs": {"$sum": "$bot_msgs"}, "members": {"$addToSet": "$user_id"},
                    "last": {"$max": "$ts"}}},
    ])}
    growth = {r["_id"]: r for r in db["guild_daily"].aggregate([
        {"$match": {"day": {"$gte": since.strftime("%Y-%m-%d")}}},
        {"$group": {"_id": "$guild_id", "joins": {"$sum": {"$ifNull": ["$joins", 0]}},
                    "leaves": {"$sum": {"$ifNull": ["$leaves", 0]}}}},
    ])}
    out = []
    for s in db["guild_snapshots"].find():
        gid = s["_id"]
        a, g = activity.get(gid, {}), growth.get(gid, {})
        talked = len(a.get("members", []))
        humans = s.get("humans") or s.get("member_count") or 0
        out.append({
            **{k: (_iso(v) if isinstance(v, datetime) else v) for k, v in s.items() if k != "_id"},
            "guild_id": gid,
            "exchanges": a.get("exchanges", 0), "user_msgs": a.get("user_msgs", 0), "bot_msgs": a.get("bot_msgs", 0),
            "members_talked": talked,
            "reach": round(talked / humans * 100, 1) if humans else None,
            "last_exchange": _iso(a.get("last")),
            "joins": g.get("joins", 0), "leaves": g.get("leaves", 0),
        })
    out.sort(key=lambda r: (bool(r.get("left")), -r["exchanges"]))
    return out


def server_detail(db, guild_id: str, days: int = 30, tz: str = "+00:00") -> dict | None:
    snap = db["guild_snapshots"].find_one({"_id": guild_id})
    if not snap:
        return None
    days = max(1, min(int(days), 365))
    since = utcnow() - timedelta(days=days)
    growth = list(db["guild_daily"].find({"guild_id": guild_id, "day": {"$gte": since.strftime("%Y-%m-%d")}}).sort("day", 1))
    row = next((s for s in servers(db, days) if s["guild_id"] == guild_id), {})
    return {
        "server": row,
        "growth": [{"day": g["day"], "members": g.get("members"), "joins": g.get("joins", 0), "leaves": g.get("leaves", 0)}
                   for g in growth],
        "activity": overview(db, days, tz, guild_id=guild_id),
    }


def live_feed(db, limit: int = 10) -> list[dict]:
    return [{
        "ts": _iso(e["ts"]), "user_id": e.get("user_id"), "user": e.get("display_name") or e.get("user_name"),
        "feature": FEATURES.get(e.get("feature"), e.get("feature")), "command": e.get("command"),
        "guild": e.get("guild_name") or ("Web" if e.get("source") == "web" else "DM"),
        "channel": e.get("channel_name"), "user_msgs": e.get("user_msgs", 0), "bot_msgs": e.get("bot_msgs", 0),
    } for e in db["interaction_events"].find().sort("ts", -1).limit(limit)]
