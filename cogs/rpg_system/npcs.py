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
  relationship_base  the closeness they already had with the player character before the story (from the
                     backstory: family, an old friend, a rival), applied once on top of any later changes
  bonds              {other NPC's name: {tie, closeness -100..100, how}}: how this person relates to the other
                     people in the story ("her mother", 85, "bickers with her fondly, trusts her completely")
  goal, faction      what they want right now, and the group they belong to
  languages          the languages they speak, so the narrator knows who understands whom
  does_not_know      what they have not learned yet (the player character's name, what a gun is)
  fear               0..10, how afraid they are now; moves slowly unless an event explains the jump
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
MAX_FEAR_STEP = 2    # how far fear (0-10) moves in one update when nothing big happened
LOG_KEEP = 20
MOOD_KEEP = 6        # earlier moods kept in mood_log


def norm(text) -> str:
    """Comparable form of a name: lowercase, no leading article, no punctuation, single spaces."""
    t = re.sub(r"[^\w\s'-]", " ", str(text or "").lower())
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def safe_key(name: str) -> str:
    return str(name).strip().replace(".", "_").replace("$", "")


def relationship_value(value) -> int:
    """The relationship as a number. Old campaigns stored the label itself ("Neutral")."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return {"hostile": -80, "unfriendly": -40, "friendly": 40, "trusted": 75, "devoted": 95}.get(norm(value), 0)


def relationship_label(value) -> str:
    v = relationship_value(value)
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
    value = max(-100, min(100, relationship_value(attrs.get("relationship")) + change))
    attrs["relationship"] = value
    log = list(attrs.get("relationship_log") or [])
    log.append({"change": change, "value": value, "reason": str(reason or "").strip()[:200],
                "timestamp": (now or datetime.utcnow()).isoformat()})
    attrs["relationship_log"] = log[-LOG_KEEP:]


def apply_starting_relationship(attrs: dict, value, reason=None, now=None):
    """Sets how close this person already was to the player character before the story began, once. A
    childhood friend or the family that raised them does not start at Neutral. Later changes keep counting
    on top (an old friend who was annoyed this morning stays a friend)."""
    if "relationship_base" in attrs:
        return
    try:
        value = max(-100, min(100, int(value)))
    except (TypeError, ValueError):
        return
    attrs["relationship_base"] = value
    if not value:
        return
    current = max(-100, min(100, value + relationship_value(attrs.get("relationship"))))
    attrs["relationship"] = current
    log = list(attrs.get("relationship_log") or [])
    log.insert(0, {"change": value, "value": current,
                   "reason": (str(reason or "").strip() or "Bond from before the story began")[:200],
                   "timestamp": (now or datetime.utcnow()).isoformat()})
    attrs["relationship_log"] = log[-LOG_KEEP:]


def apply_bonds(attrs: dict, bonds, self_name=""):
    """Merges bonds with other NPCs into attrs["bonds"], keyed by the other person's name. `bonds` is a list
    of {with, tie, closeness, how} (or a dict keyed by name). A bond to an existing name is updated."""
    if isinstance(bonds, dict):
        bonds = [{"with": k, **(v if isinstance(v, dict) else {"how": v})} for k, v in bonds.items()]
    have = dict(attrs.get("bonds") or {})
    for b in bonds or []:
        if not isinstance(b, dict):
            continue
        other = str(b.get("with") or b.get("name") or "").strip()
        if not other or norm(other) == norm(self_name):
            continue
        key = next((k for k in have if norm(k) == norm(other)), safe_key(other))
        entry = dict(have.get(key) or {})
        for f in ("tie", "how"):
            if str(b.get(f) or "").strip():
                entry[f] = str(b[f]).strip()[:200]
        if b.get("closeness") is not None:
            try:
                entry["closeness"] = max(-100, min(100, int(b["closeness"])))
            except (TypeError, ValueError):
                pass
        if entry:
            have[key] = entry
    attrs["bonds"] = have


def apply_fear(attrs: dict, value, reason=None):
    """Sets how afraid someone is (0-10). Without a named event it moves at most MAX_FEAR_STEP at a time, so
    terror does not turn into calm (or the other way round) between two replies."""
    try:
        value = max(0, min(10, int(value)))
    except (TypeError, ValueError):
        return
    old = attrs.get("fear")
    if isinstance(old, int) and not str(reason or "").strip():
        value = max(old - MAX_FEAR_STEP, min(old + MAX_FEAR_STEP, value))
    attrs["fear"] = value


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
    elif "relationship_base" in da and "relationship_base" not in ka:
        # Only the duplicate had the closeness from before the story: it counts for the kept entry too.
        out_attrs["relationship"] = max(-100, min(100, relationship_value(ka.get("relationship"))
                                                  + relationship_value(da["relationship_base"])))
    if ka.get("bonds") or da.get("bonds"):
        selves = {norm(n) for n in names_of(keep) + names_of(dup) if n}
        out_attrs["bonds"] = {k: v for k, v in {**(da.get("bonds") or {}), **(ka.get("bonds") or {})}.items()
                              if norm(k) not in selves}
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
           relationship_change=None, relationship_reason=None, starting_relationship=None, bonds=None,
           fear=None, fear_reason=None, now=None) -> tuple[dict, str, list[str]]:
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
              ("aliases", "name_known", "descriptor", "relationship_change", "relationship_reason", "previous_name",
               "starting_relationship", "bonds", "fear", "fear_reason")}
    aliases = aliases if aliases is not None else nested["aliases"]
    name_known = name_known if name_known is not None else nested["name_known"]
    descriptor = descriptor or nested["descriptor"]
    relationship_change = relationship_change if relationship_change is not None else nested["relationship_change"]
    relationship_reason = relationship_reason or nested["relationship_reason"]
    previous_name = previous_name or nested["previous_name"]
    starting_relationship = starting_relationship if starting_relationship is not None else nested["starting_relationship"]
    bonds = bonds or nested["bonds"]
    fear = fear if fear is not None else nested["fear"]
    fear_reason = fear_reason or nested["fear_reason"]
    attrs_in.pop("relationship_base", None)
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
    if starting_relationship is not None:
        apply_starting_relationship(attrs, starting_relationship, None, now)
    if relationship_change is not None:
        apply_relationship(attrs, relationship_change, relationship_reason, now)
    if bonds:
        apply_bonds(attrs, bonds, doc["name"])
    if fear is not None:
        apply_fear(attrs, fear, fear_reason)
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
    name = str(npc.get("name") or "")
    described = name if re.match(r"(?:[Tt]he |[Aa]n? )?[a-z]", name) else None  # "the chained girl" gives no name away
    return a.get("descriptor") or next(iter(a.get("aliases") or []), None) or described or "an unnamed stranger"


def bond_lines(npc: dict, npc_map: dict) -> list[str]:
    """This person's bonds, with the other people named the way the narrator may name them."""
    out = []
    for other, b in ((npc.get("attributes") or {}).get("bonds") or {}).items():
        if not isinstance(b, dict):
            continue
        key = find_key(npc_map or {}, other)
        target = npc_map[key] if key else None
        if target and target.get("status") == "dead":
            label = f"{display_name(target)} (dead)"
        else:
            label = display_name(target) if target else other
        bits = [x for x in (b.get("tie"), f"closeness {b['closeness']:+d}" if isinstance(b.get("closeness"), int) else None,
                            b.get("how")) if x]
        out.append(f"{label}: " + ", ".join(bits))
    return out


def in_scene(npc: dict) -> bool:
    return npc.get("status") in ("active", "companion")


_FEAR_GUIDES = [  # (upper bound, how it limits what they do): fear limits tone, not intelligence
    (3, "at ease enough to act on their wants"),
    (6, "uneasy: careful, watches the threat, picks safe words"),
    (9, "frightened: staying alive comes before every other want, so no taunts, no bargaining as an equal; any "
        "scheme looks like begging, stalling or obeying"),
    (11, "terrified: obeys, begs, freezes or runs; says little, thinks only of the next few seconds"),
]


def fear_line(value) -> str:
    if not isinstance(value, int):
        return ""
    return f"{value}/10, " + next(text for bound, text in _FEAR_GUIDES if value < bound)


def _languages(npc: dict) -> set[str]:
    raw = (npc.get("attributes") or {}).get("languages") or []
    raw = re.split(r"[,;/]| and ", raw) if isinstance(raw, str) else raw
    return {norm(x) for x in raw if norm(x)}


def scene_block(world: dict, player_name: str = "") -> str:
    """The scene card and who understands whom, as settled facts for this turn's instructions."""
    npc_map = {k: v for k, v in (world.get("npcs") or {}).items() if isinstance(v, dict)}
    who = player_name or "the player character"

    def label(name):
        key = find_key(npc_map, name)
        return display_name(npc_map[key]) if key else str(name)

    scene = world.get("scene") or {}
    lines = []
    if scene.get("place"):
        lines.append(f"- Where: {scene['place']}")
    for p in scene.get("people") or []:
        state = "; ".join(x for x in (p.get("position"), p.get("condition"),
                                      f"holding {p['holding']}" if p.get("holding") else "") if x)
        if p.get("name") and state:
            lines.append(f"- {label(p['name'])}: {state}")
    if scene.get("left"):
        lines.append(f"- Gone from the scene: {scene['left']}")
    out = "**🎬 WHERE EVERYONE IS (settled facts; keep to them, do not recite them):**\n" + "\n".join(lines) + "\n" if lines else ""

    here = [n for n in npc_map.values() if in_scene(n) and _languages(n)]
    apart = [f"- {display_name(a)} and {display_name(b)} share no language. Neither understands a word the other "
             f"says: only tone, faces, pointing and names they already know. They do not answer, quote or act on "
             f"the other's words."
             for i, a in enumerate(here) for b in here[i + 1:] if not _languages(a) & _languages(b)]
    if apart:
        # shortcut: the player character is taken to understand everyone and be understood by everyone; store
        # their languages too if a story ever needs a protagonist who does not understand someone.
        out += ("**👂 WHO UNDERSTANDS WHOM (settled):**\n" + "\n".join(apart)
                + f"\n- {who} is the exception, unless the player's own instructions say otherwise: {who} understands "
                  f"every word each of them says, and each of them understands every word {who} says.\n")
    return out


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


# --- Timeline -----------------------------------------------------------------
# The game master guesses spans of time badly ("left at the school the spring you enrolled, seven years
# ago" for a 17-year-old high-school student who was 10 then). Work the sums out once, from the
# protagonist's age and the ages the lore mentions, and hand them over as facts.
# "a 17-year-old", "is 17 years old", but not the "at 10 years old" of an event
_X_YEAR_OLD_RE = re.compile(r"(?<!\bat )(?<!\bwas )(?<!\bwere )\b(\d{1,2})[- ]years?[- ]old\b", re.I)
_AT_AGE_RE = re.compile(
    r"\b(?:at(?: the age of)?|aged?|when (?:he|she|they|I) (?:was|were))\s+(\d{1,2})(?![\d:])"
    r"(?!\s*(?:am|pm|o'clock|percent|%|minutes?|hours?|days?|weeks?|months?|metres?|meters?|km))", re.I)
_SCHOOLS = [  # (stage, first age, last age + 1): Japanese school years, used by light-novel settings
    ("elementary school", 6, 12), ("middle school", 12, 15), ("high school", 15, 18), ("university", 18, 22)]


def _stage_at(age: int) -> str:
    if age < 6:
        return "not yet at school"
    for stage, lo, hi in _SCHOOLS:
        if lo <= age < hi:
            if stage == "elementary school":
                return f"in elementary school (about grade {age - 5})"
            return f"in {stage}"
    return "an adult"


def timeline_note(name: str, age_value, texts) -> str:
    """Plain facts about when things happened for the protagonist, or "" when the age is unknown.

    age_value is the character sheet's age; texts are the backstory, description and lore (searched in
    that order for "17-year-old" when the sheet has no age, and for "at 10" events)."""
    texts = [str(t) for t in texts if t]
    age = parse_age(age_value)
    if age is None:
        for t in texts:
            m = _X_YEAR_OLD_RE.search(t)
            if m:
                age = int(m.group(1))
                break
    if age is None or not 4 <= age <= 90:
        return ""
    joined = " ".join(texts)
    parts = [f"{name} is {age}."]
    seen = set()
    for m in _AT_AGE_RE.finditer(joined):
        then = int(m.group(1))
        if then >= age or then in seen:
            continue
        seen.add(then)
        ago = age - then
        parts.append(f'What the story puts "at {then}" was {ago} year{"s" if ago != 1 else ""} ago, '
                     f"when {name} was {_stage_at(then)}.")
    low = joined.lower()
    for stage, lo, hi in _SCHOOLS[1:3]:
        if lo <= age < hi and stage in low:
            most = age - lo
            parts.append(
                f"{name} is in {stage}, which lasts {hi - lo} years (ages {lo}-{hi}): {name} started at this "
                f"{stage} at most {most} year{'s' if most != 1 else ''} ago. Its teachers, staff and records "
                f"have known {name} only since then, and nothing from before {name} was {lo} was enrolled, "
                f"filed, kept or handled there.")
    return " ".join(parts) if len(parts) > 1 else ""
