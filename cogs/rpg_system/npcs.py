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
  mood, mood_log     how they feel now, and their earlier moods [{mood, timestamp}], newest last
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
MOOD_KEEP = 6        # earlier moods kept in mood_log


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


def record_mood(attrs: dict, mood, now=None):
    """Sets the current mood and keeps the ones before it in mood_log, so the narrator can see how a
    person's feelings have been moving instead of only where they are now."""
    mood = str(mood or "").strip()
    if not mood:
        return
    old = str(attrs.get("mood") or "").strip()
    if old and norm(old) != norm(mood):
        log = list(attrs.get("mood_log") or [])
        log.append({"mood": old[:200], "timestamp": (now or datetime.utcnow()).isoformat()})
        attrs["mood_log"] = log[-MOOD_KEEP:]
    attrs["mood"] = mood


def recent_moods(attrs: dict, count=2) -> list[str]:
    """The moods before the current one, oldest first."""
    return [str(e.get("mood", "")) for e in (attrs.get("mood_log") or [])[-count:] if e.get("mood")]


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
    record_mood(attrs, attrs_in.pop("mood", None), now)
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


# --- Age ---------------------------------------------------------------------
# How people of each age talk and cope, written for the game master. Drawn from child-trauma guidance
# (NCTSN, Merck Manual: young children cling, cry and freeze; school-age children regress and blame
# themselves; adolescents feel shame and swing between moods) and adolescent-development research
# (emotion regulation and decision-making under stress keep maturing into the twenties).

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_AGE_WORDS = [  # checked in order; first match wins
    (("toddler", "infant", "baby"), 3),
    (("little girl", "little boy", "small child", "young child"), 7),
    (("preteen", "pre-teen"), 11),
    (("child", "kid"), 8),
    (("early teen", "young teen"), 13),
    (("late teen",), 17),
    (("teen", "adolescent", "youth"), 15),
    (("twenties",), 23), (("thirties",), 35), (("forties",), 45), (("fifties",), 55),
    (("sixties",), 65), (("seventies",), 75), (("eighties",), 85),
    (("elder", "elderly", "old man", "old woman", "crone", "aged", "ancient"), 70),
    (("middle-aged", "middle aged"), 45),
    (("young man", "young woman", "young adult"), 22),
    (("adult", "grown"), 35),
]

AGE_GUIDES = [  # (upper age bound, band label, guide)
    (6, "SMALL CHILD",
     "Says a few words at a time, simple and concrete. Cannot explain what happened or why. Wants a parent. "
     "Under stress: cries, clings to whoever feels safe, freezes, hides, or goes silent."),
    (10, "CHILD",
     "Simple words, short sentences, lots of questions, says exactly what they feel. Thinks concretely and "
     "may believe odd or magical explanations. Cannot weigh options or plan. Under stress: cries, freezes or "
     "hides, asks for family, may blame themself, obeys whoever seems in charge."),
    (13, "PRETEEN",
     "Fuller sentences but a child's logic. Tries to act brave and it cracks. Thinks about right now: home, "
     "family, pain, being in trouble. Easily embarrassed. Under stress: panics, babbles or shuts down, needs "
     "an adult to decide, does what they are told."),
    (16, "YOUNG TEEN",
     "Talks in bursts and half-sentences, trails off, repeats themself. Big feelings that swing fast; hides fear "
     "behind defiance or sulking, then is ashamed of crying. Knows what a kid in their world knows (family, "
     "neighbours, chores, rumours) but not how adult things really work. Rarely thinks more than one step ahead. "
     "Under stress: impulsive, blurts things out, clings or snaps, follows the adult's lead. What they know comes "
     "out in scraps, mixed with their own worries, often only when asked."),
    (18, "OLDER TEEN",
     "Nearly adult speech, but acts surer than they are. Shows fear as anger or bravado and takes risks. Can "
     "make a plan, but a shaky one under pressure."),
    (26, "YOUNG ADULT",
     "Adult speech and reasoning, but little experience. Under stress copes about as well as their background allows."),
    (60, "ADULT",
     "Full adult speech and judgement, shaped by their job and life. How well they handle danger depends on "
     "their background (a soldier copes, a baker does not)."),
    (200, "ELDER",
     "Slower, unhurried speech, long memories, set in their ways; compares things to the past. Body may be frail "
     "even if the mind is sharp."),
]


def parse_age(value) -> int | None:
    """Best guess at an age in years from what the Scribe wrote ("13", "about thirteen", "early teens")."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    text = str(value).lower().replace("-", " ")
    digits = re.findall(r"\d+", text)
    if digits:
        return int(digits[0])
    words = re.findall(r"[a-z]+", text)
    total = 0
    for w in words:  # "twenty five", "thirteen"
        if w in _NUMBER_WORDS:
            total += _NUMBER_WORDS[w]
    if total:
        return total
    raw = str(value).lower()
    for keys, age in _AGE_WORDS:
        if any(k in raw for k in keys):
            return age
    return None


def age_guide(value) -> tuple[str, str] | None:
    """(band label, how they talk and cope) for an age, or None when the age is unknown."""
    age = parse_age(value)
    if age is None:
        return None
    for bound, label, guide in AGE_GUIDES:
        if age < bound:
            return label, guide
    return AGE_GUIDES[-1][1], AGE_GUIDES[-1][2]
