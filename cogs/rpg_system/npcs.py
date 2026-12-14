# cogs/rpg_system/npcs.py
"""
NPC identity and relationships, kept as plain functions over the world-state dict so they can be tested
without a database.

An NPC is stored under world["npcs"][<key>] as {name, details, status, last_updated, attributes}.
Fields this module adds to attributes:
  aliases            other names and descriptions the same person has gone by ("the captive girl")
  name_known         has the player character learned this name in the story? (missing = yes, for old data)
  descriptor         how to refer to them while the name is unknown ("the thin girl in the torn dress")
  relationship       -100..100, how they feel about the player character (missing = 0)
  relationship_log   [{change, value, reason, timestamp}], newest last
  goal, faction      what they want right now, and the group they belong to
Status: "active" (in the scene), "companion" (travels with the player, always in the scene),
"background" (elsewhere) or "dead".
"""
import re
import uuid
from datetime import datetime

STATUSES = ("active", "companion", "background", "dead")
_STATUS_ALIASES = {
    "present": "active", "in scene": "active", "in_scene": "active", "here": "active", "alive": "active",
    "party": "companion", "follower": "companion", "ally": "companion", "with player": "companion",
    "absent": "background", "away": "background", "left": "background", "gone": "background", "inactive": "background",
    "deceased": "dead", "killed": "dead",
}
RELATIONSHIP_TIERS = [  # (upper bound, label): a value below the bound gets the label
    (-60, "Hostile"), (-20, "Unfriendly"), (20, "Neutral"), (60, "Friendly"), (90, "Trusted"), (101, "Devoted"),
]
MAX_STEP = 25        # largest change one event can make
LOG_KEEP = 20


def norm(text) -> str:
    """Comparable form of a name: lowercase, no leading article, no punctuation, single spaces."""
    t = re.sub(r"[^\w\s'-]", " ", str(text or "").lower())
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def safe_key(name: str) -> str:
    return str(name).strip().replace(".", "_").replace("$", "")


def relationship_label(value) -> str:
    v = int(value or 0)
    return next(label for bound, label in RELATIONSHIP_TIERS if v < bound)


def normalize_status(status, default="background") -> str:
    s = str(status or "").strip().lower()
    if s in STATUSES:
        return s
    return _STATUS_ALIASES.get(s, default)


def names_of(npc: dict) -> list[str]:
    a = npc.get("attributes") or {}
    return [npc.get("name", "")] + list(a.get("aliases") or []) + ([a["descriptor"]] if a.get("descriptor") else [])


def find_key(npcs: dict, name) -> str | None:
    """The key of the NPC called `name`, by name, alias or descriptor. Exact match only, so different
    people with similar words in their names are not merged."""
    want = norm(name)
    if not want:
        return None
    for key, npc in npcs.items():
        if isinstance(npc, dict) and (norm(key) == want or any(norm(n) == want for n in names_of(npc))):
            return key
    return None


def _add_aliases(attrs: dict, *names):
    have = list(attrs.get("aliases") or [])
    seen = {norm(n) for n in have}
    for n in names:
        if n and norm(n) and norm(n) not in seen:
            have.append(str(n).strip())
            seen.add(norm(n))
    attrs["aliases"] = have


def apply_relationship(attrs: dict, change, reason=None, now=None):
    try:
        change = int(change)
    except (TypeError, ValueError):
        return
    change = max(-MAX_STEP, min(MAX_STEP, change))
    if not change:
        return
    value = max(-100, min(100, int(attrs.get("relationship") or 0) + change))
    attrs["relationship"] = value
    log = list(attrs.get("relationship_log") or [])
    log.append({"change": change, "value": value, "reason": str(reason or "").strip()[:200],
                "timestamp": (now or datetime.utcnow()).isoformat()})
    attrs["relationship_log"] = log[-LOG_KEEP:]


def merge_docs(keep: dict, dup: dict) -> dict:
    """`keep` with everything `dup` knew folded in. `keep` wins wherever both have a value."""
    ka, da = dict(keep.get("attributes") or {}), dict(dup.get("attributes") or {})
    out_attrs = {**{k: v for k, v in da.items() if v not in (None, "", [])}, **{k: v for k, v in ka.items() if v not in (None, "", [])}}
    _add_aliases(out_attrs, *(da.get("aliases") or []), dup.get("name"), da.get("descriptor"))
    out_attrs["aliases"] = [a for a in out_attrs["aliases"] if norm(a) != norm(keep.get("name"))]
    hist, seen = [], set()
    for m in sorted((ka.get("history") or []) + (da.get("history") or []), key=lambda m: str(m.get("timestamp", ""))):
        if norm(m.get("text")) not in seen:
            seen.add(norm(m.get("text")))
            hist.append(m)
    if hist:
        out_attrs["history"] = hist
    rlog = sorted((ka.get("relationship_log") or []) + (da.get("relationship_log") or []), key=lambda e: str(e.get("timestamp", "")))
    if rlog:
        out_attrs["relationship_log"] = rlog[-LOG_KEEP:]
    if "relationship" not in ka and "relationship" in da:
        out_attrs["relationship"] = da["relationship"]
    known = [x.get("name_known") for x in (ka, da) if "name_known" in x]
    if known:
        out_attrs["name_known"] = any(known)
    statuses = {keep.get("status"), dup.get("status")}
    status = next((s for s in ("dead", "companion", "active") if s in statuses), keep.get("status") or "background")
    details = keep.get("details") or dup.get("details") or ""
    if keep.get("details") and dup.get("details") and norm(dup["details"]) not in norm(keep["details"]):
        details = f"{keep['details']} {dup['details']}"
    return {**keep, "details": details, "status": status, "attributes": out_attrs,
            "last_updated": max(str(keep.get("last_updated") or ""), str(dup.get("last_updated") or "")) or keep.get("last_updated")}


def upsert(npcs: dict, name: str, *, details=None, status=None, attributes=None, memory_add=None,
           previous_name=None, aliases=None, name_known=None, descriptor=None,
           relationship_change=None, relationship_reason=None, now=None) -> tuple[dict, str, list[str]]:
    """
    Applies one update to the NPC registry. Returns (new npcs dict, key written, notes for the model).

    - `name` may be the real name, an alias or the descriptor of someone already known: that person is updated.
    - `previous_name` renames someone (the old name is kept as an alias), e.g. when "the girl" gives her name.
    - If the update makes two entries the same person, they are merged.
    """
    now = now or datetime.utcnow()
    npcs = {k: v for k, v in npcs.items()}
    notes = []
    name = str(name or "").strip()
    attrs_in = dict(attributes or {})
    memory_add = memory_add or attrs_in.pop("memory_add", None)
    # Models sometimes put these inside `attributes`; the explicit argument wins.
    nested = {f: attrs_in.pop(f, None) for f in
              ("aliases", "name_known", "descriptor", "relationship_change", "relationship_reason", "previous_name")}
    aliases = aliases if aliases is not None else nested["aliases"]
    name_known = name_known if name_known is not None else nested["name_known"]
    descriptor = descriptor or nested["descriptor"]
    relationship_change = relationship_change if relationship_change is not None else nested["relationship_change"]
    relationship_reason = relationship_reason or nested["relationship_reason"]
    previous_name = previous_name or nested["previous_name"]
    attrs_in.pop("relationship", None)  # only changed through relationship_change, so it cannot jump

    key_by_name = find_key(npcs, name)
    key_by_prev = find_key(npcs, previous_name) if previous_name else None

    if key_by_prev and key_by_name and key_by_prev != key_by_name:
        # Both are on record as separate people: they are one person. Keep the one called `name`.
        npcs[key_by_name] = merge_docs(npcs[key_by_name], npcs.pop(key_by_prev))
        notes.append(f"Merged '{previous_name}' into '{npcs[key_by_name]['name']}'.")
        key = key_by_name
    elif key_by_prev and not key_by_name:
        key = key_by_prev
    else:
        key = key_by_name

    if key is None:
        doc = {"name": name, "details": "", "status": "active", "attributes": {"name_known": False, "relationship": 0}}
        new_key = safe_key(name)
    else:
        doc = dict(npcs.pop(key))
        doc["attributes"] = dict(doc.get("attributes") or {})
        new_key = key
        renaming = previous_name and key == key_by_prev and norm(name) != norm(doc.get("name"))
        if renaming:
            _add_aliases(doc["attributes"], doc.get("name"))
            doc["name"] = name
            new_key = safe_key(name)
            notes.append(f"Renamed '{key}' to '{name}'.")
        elif norm(name) != norm(doc.get("name")):
            _add_aliases(doc["attributes"], name)  # called by an alias: remember it, keep the real name
    attrs = doc["attributes"]

    if new_key in npcs:  # the new name already belongs to another entry: same person
        doc = merge_docs(npcs.pop(new_key), doc)
        attrs = doc["attributes"]
        notes.append(f"Merged into existing '{doc['name']}'.")

    if details is not None and str(details).strip():
        doc["details"] = str(details).strip()
    if status is not None:
        doc["status"] = normalize_status(status, doc.get("status") or "active")
    if doc.get("status") == "dead":
        attrs["state"] = "Dead"
    for k, v in attrs_in.items():
        if v not in (None, ""):
            attrs[k] = v
    if aliases:
        _add_aliases(attrs, *([aliases] if isinstance(aliases, str) else aliases))
    attrs["aliases"] = [a for a in attrs.get("aliases") or []
                        if norm(a) not in (norm(doc["name"]), norm(attrs.get("descriptor")))]
    if name_known is not None:
        known = name_known if isinstance(name_known, bool) else str(name_known).lower() in ("true", "1", "yes")
        # One-way: once the player has learned a name it cannot be forgotten (the inspector can still change it).
        attrs["name_known"] = known or attrs.get("name_known") is True
    if descriptor:
        attrs["descriptor"] = str(descriptor).strip()
    if relationship_change is not None:
        apply_relationship(attrs, relationship_change, relationship_reason, now)
    if memory_add:
        hist = list(attrs.get("history") or [])
        if not any(norm(m.get("text")) == norm(memory_add) for m in hist):
            hist.append({"id": uuid.uuid4().hex[:8], "text": str(memory_add).strip(), "timestamp": now.isoformat()})
        attrs["history"] = hist
    doc["last_updated"] = now
    npcs[new_key] = doc
    return npcs, new_key, notes


def merge(npcs: dict, keep_name: str, duplicate_name: str) -> tuple[dict, str | None]:
    """Folds `duplicate_name` into `keep_name`. Returns (new npcs dict, error or None)."""
    k, d = find_key(npcs, keep_name), find_key(npcs, duplicate_name)
    if not k or not d:
        return npcs, f"Unknown NPC: {keep_name if not k else duplicate_name}"
    if k == d:
        return npcs, None
    npcs = dict(npcs)
    npcs[k] = merge_docs(npcs[k], npcs.pop(d))
    return npcs, None


def display_name(npc: dict) -> str:
    """How narration may refer to this NPC: the name if the player knows it, else the description."""
    a = npc.get("attributes") or {}
    if a.get("name_known", True):
        return npc.get("name", "")
    return a.get("descriptor") or next(iter(a.get("aliases") or []), None) or "an unnamed stranger"


def in_scene(npc: dict) -> bool:
    return npc.get("status") in ("active", "companion")
