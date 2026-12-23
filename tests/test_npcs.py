"""NPC identity and relationship rules (cogs/rpg_system/npcs.py)."""
from datetime import datetime, timedelta

from cogs.rpg_system import npcs

T0 = datetime(2026, 12, 14, 7, 0)


def make(name, **attrs):
    return {"name": name, "details": f"{name} details", "status": "active", "last_updated": T0, "attributes": dict(attrs)}


def test_new_npc_starts_unnamed_and_neutral():
    reg, key, _ = npcs.upsert({}, "Lira", descriptor="the thin girl in the torn dress", now=T0)
    a = reg[key]["attributes"]
    assert a["name_known"] is False and a["relationship"] == 0
    assert npcs.display_name(reg[key]) == "the thin girl in the torn dress"


def test_description_updates_the_same_person():
    reg = {"Lira": make("Lira", aliases=["The Captive Girl"], name_known=False)}
    reg, key, _ = npcs.upsert(reg, "the captive girl", memory_add="A stranger pulled me out of the mud.", now=T0)
    assert list(reg) == ["Lira"] and key == "Lira"
    assert reg["Lira"]["attributes"]["history"][0]["text"].startswith("A stranger")


def test_learning_a_name_renames_and_keeps_history():
    reg = {"The Captive Girl": make("The Captive Girl", name_known=False, history=[{"text": "I ran.", "timestamp": "1"}])}
    reg, key, notes = npcs.upsert(reg, "Lira", previous_name="The Captive Girl", name_known=True, now=T0)
    assert list(reg) == ["Lira"] and key == "Lira"
    a = reg["Lira"]["attributes"]
    assert a["aliases"] == ["The Captive Girl"] and a["name_known"] is True and a["history"][0]["text"] == "I ran."
    assert any("Renamed" in n for n in notes)


def test_previous_name_merges_two_existing_entries():
    reg = {"Lira": make("Lira", relationship=10), "The Captive Girl": make("The Captive Girl", history=[{"text": "Boot on my dress.", "timestamp": "1"}])}
    reg, key, _ = npcs.upsert(reg, "Lira", previous_name="The Captive Girl", now=T0)
    assert list(reg) == ["Lira"]
    a = reg["Lira"]["attributes"]
    assert "The Captive Girl" in a["aliases"] and a["relationship"] == 10 and a["history"][0]["text"] == "Boot on my dress."


def test_merge_tool():
    reg = {"Lira": make("Lira", name_known=False), "The Captive Girl": make("The Captive Girl", name_known=True)}
    reg, err = npcs.merge(reg, "Lira", "the captive girl")
    assert err is None and list(reg) == ["Lira"]
    assert reg["Lira"]["attributes"]["name_known"] is True  # either entry knowing the name is enough
    _, err = npcs.merge(reg, "Lira", "Nobody")
    assert err


def test_relationship_is_clamped_logged_and_labelled():
    reg = {"Lira": make("Lira")}
    reg, _, _ = npcs.upsert(reg, "Lira", relationship_change=80, relationship_reason="Saved her life", now=T0)
    a = reg["Lira"]["attributes"]
    assert a["relationship"] == npcs.MAX_STEP and a["relationship_log"][-1]["reason"] == "Saved her life"
    assert npcs.relationship_label(25) == "Friendly" and npcs.relationship_label(-70) == "Hostile"
    assert npcs.relationship_label(0) == "Neutral" and npcs.relationship_label(100) == "Devoted"
    # the score cannot be set directly through attributes, only moved
    reg, _, _ = npcs.upsert(reg, "Lira", attributes={"relationship": 100}, now=T0 + timedelta(minutes=1))
    assert reg["Lira"]["attributes"]["relationship"] == npcs.MAX_STEP


def test_status_words_are_normalised():
    reg = {"Lira": make("Lira")}
    reg, _, _ = npcs.upsert(reg, "Lira", status="follower", now=T0)
    assert reg["Lira"]["status"] == "companion" and npcs.in_scene(reg["Lira"])
    reg, _, _ = npcs.upsert(reg, "Lira", status="deceased", now=T0)
    assert reg["Lira"]["status"] == "dead" and reg["Lira"]["attributes"]["state"] == "Dead"


def test_similar_names_are_not_merged():
    reg = {"Kayn": make("Kayn")}
    reg, key, _ = npcs.upsert(reg, "Kayne the Elder", now=T0)
    assert set(reg) == {"Kayn", "Kayne the Elder"}


def test_old_npcs_without_the_new_fields_count_as_known():
    old = make("Hal")
    assert npcs.display_name(old) == "Hal"


def test_tool_writes_only_the_touched_entries(monkeypatch):
    mongomock = __import__("pytest").importorskip("mongomock")
    from cogs.rpg_system import tools
    col = mongomock.MongoClient().db.world
    monkeypatch.setattr(tools, "rpg_world_state_collection", col)
    col.insert_one({"thread_id": 1, "npcs": {"Kayn": make("Kayn"), "The Captive Girl": make("The Captive Girl", name_known=False)}})
    msg = tools.update_world_entity("1", "npc", "Lira", previous_name="The Captive Girl", name_known=False,
                                    descriptor="the girl from the mud", relationship_change=20, relationship_reason="He saved me")
    assert "call them 'the girl from the mud'" in msg
    doc = col.find_one({"thread_id": 1})
    assert set(doc["npcs"]) == {"Kayn", "Lira"}
    assert doc["npcs"]["Lira"]["attributes"]["relationship"] == 20
    # other categories keep their status when an update leaves it out
    tools.update_world_entity("1", "quest", "Letter", status="completed")
    tools.update_world_entity("1", "quest", "Letter", details="Delivered.")
    assert col.find_one({"thread_id": 1})["quests"]["Letter"]["status"] == "completed"


def test_a_learned_name_stays_learned():
    reg = {"Kayn": make("Kayn", name_known=True)}
    reg, _, _ = npcs.upsert(reg, "Kayn", name_known=False, now=T0)
    assert reg["Kayn"]["attributes"]["name_known"] is True


def test_ages_are_read_from_words_and_numbers():
    assert npcs.parse_age("13") == 13
    assert npcs.parse_age("about thirteen") == 13
    assert npcs.parse_age("twenty-five") == 25
    assert npcs.parse_age("early teens") == 13
    assert npcs.parse_age("in her forties") == 45
    assert npcs.parse_age("elderly") == 70
    assert npcs.parse_age("?") is None and npcs.parse_age(None) is None


def test_each_age_gets_the_right_guide():
    assert npcs.age_guide("7")[0] == "CHILD"
    assert npcs.age_guide("12")[0] == "PRETEEN"
    assert npcs.age_guide("about thirteen")[0] == "YOUNG TEEN"
    assert npcs.age_guide("17")[0] == "OLDER TEEN"
    assert npcs.age_guide("40")[0] == "ADULT"
    assert npcs.age_guide("80")[0] == "ELDER"
    assert npcs.age_guide("unknown") is None


def test_saved_ages_become_plain_years():
    from cogs.rpg_system.utils import sanitize_age
    assert sanitize_age("about thirteen") == "13"
    assert sanitize_age("ancient beyond counting")


def test_mood_changes_keep_the_earlier_moods():
    reg, key, _ = npcs.upsert({}, "Sella", attributes={"mood": "terrified, sobbing"}, now=T0)
    reg, key, _ = npcs.upsert(reg, "Sella", attributes={"mood": "Terrified, sobbing"}, now=T0 + timedelta(minutes=1))
    assert "mood_log" not in reg[key]["attributes"]  # same mood again: nothing to log
    reg, key, _ = npcs.upsert(reg, "Sella", attributes={"mood": "shaky relief, clinging"}, now=T0 + timedelta(minutes=2))
    reg, key, _ = npcs.upsert(reg, "Sella", attributes={"mood": "exhausted, quiet"}, now=T0 + timedelta(minutes=3))
    a = reg[key]["attributes"]
    assert a["mood"] == "exhausted, quiet"
    assert npcs.recent_moods(a) == ["Terrified, sobbing", "shaky relief, clinging"]


def test_mood_log_is_capped():
    attrs = {}
    for i in range(npcs.MOOD_KEEP + 5):
        npcs.record_mood(attrs, f"mood {i}", T0)
    assert len(attrs["mood_log"]) == npcs.MOOD_KEEP and attrs["mood"] == f"mood {npcs.MOOD_KEEP + 4}"


def test_starting_relationship_applies_once_on_top_of_changes():
    npcs_map, key, _ = npcs.upsert({}, "Ayaka", relationship_change=5, relationship_reason="Teased him")
    npcs_map, key, _ = npcs.upsert(npcs_map, "Ayaka", starting_relationship=75)
    a = npcs_map[key]["attributes"]
    assert a["relationship"] == 80 and a["relationship_base"] == 75
    assert a["relationship_log"][0]["change"] == 75
    npcs_map, key, _ = npcs.upsert(npcs_map, "Ayaka", starting_relationship=10)  # only once
    assert npcs_map[key]["attributes"]["relationship"] == 80
    assert npcs.relationship_label(80) == "Trusted"


def test_bonds_merge_by_name_and_show_with_known_names():
    npcs_map, _, _ = npcs.upsert({}, "Ayaka", bonds=[{"with": "Ayaka's mother", "tie": "her mother", "closeness": 90,
                                                      "how": "bickers fondly"}])
    npcs_map, _, _ = npcs.upsert(npcs_map, "Ayaka", attributes={"bonds": [{"with": "ayaka's mother", "closeness": 70}]})
    npcs_map, _, _ = npcs.upsert(npcs_map, "Ayaka's mother", bonds=[{"with": "Ayaka", "tie": "her daughter", "closeness": 95},
                                                                   {"with": "Ayaka's mother", "tie": "self"}])
    bonds = npcs_map["Ayaka"]["attributes"]["bonds"]
    assert bonds == {"Ayaka's mother": {"tie": "her mother", "closeness": 70, "how": "bickers fondly"}}
    assert list(npcs_map["Ayaka's mother"]["attributes"]["bonds"]) == ["Ayaka"]  # no bond with herself
    npcs_map["Ayaka's mother"]["attributes"].update(name_known=False, descriptor="the woman at the stove")
    assert npcs.bond_lines(npcs_map["Ayaka"], npcs_map) == [
        "the woman at the stove: her mother, closeness +70, bickers fondly"]


def test_narrator_sees_bonds():
    from cogs.rpg_system.memory import RPGContextManager
    npcs_map, _, _ = npcs.upsert({}, "Hollis", status="active",
                                 bonds=[{"with": "The scarred man", "tie": "his boss", "closeness": 30, "how": "half-fears him"}])
    lines, _ = RPGContextManager._format_npcs(npcs_map, [], "")
    assert "BONDS WITH OTHERS:** The scarred man: his boss, closeness +30, half-fears him" in lines[0]


def test_every_entity_field_in_the_tool_schema_reaches_the_tool():
    from cogs.rpg_system import engine
    tool = next(t for t in engine.RPG_SCRIBE_TOOLS if t["function"]["name"] == "update_world_entity")
    assert set(tool["function"]["parameters"]["properties"]) <= engine.ENTITY_ARGS


def test_timeline_works_out_years_ago_and_school_years():
    lore = ("Azura Nakamoto is a 17-year-old boy who lost his parents at 10 years old. "
            "Since then he has lived with the family of his childhood friend.")
    backstory = "Lost both parents at 10 years old. They left him only an apartment and a black card."
    note = npcs.timeline_note("Azura", None, [backstory, "High School Student", lore])
    assert "Azura is 17." in note  # the "at 10 years old" event is not mistaken for his age
    assert '"at 10" was 7 years ago' in note and "elementary school" in note
    assert "at most 2 years ago" in note and "nothing from before Azura was 15" in note


def test_timeline_is_empty_without_an_age_or_events():
    assert npcs.timeline_note("Kai", None, ["A pilot."]) == ""
    assert npcs.timeline_note("Kai", "30", ["Flies at 7am every day, aged 30 now."]) == ""
    note = npcs.timeline_note("Mei", "13", ["A middle school girl who moved to Tokyo when she was 9."])
    assert '"at 9" was 4 years ago' in note and "middle school" in note


def test_timeline_and_date_rules_reach_the_game_master_and_scribe(monkeypatch):
    from cogs.rpg_system import memory, prompts

    class NoInventory:
        def find_one(self, *a, **k):
            return None

    monkeypatch.setattr(memory, "rpg_inventory_collection", NoInventory())
    session = {"lore": "A 17-year-old high school student who lost his parents at 10.",
               "player_stats": {"1": {"name": "Azura", "class": "High School Student"}}}
    text = memory.RPGContextManager._format_player_profiles(object.__new__(memory.RPGContextManager), session)
    assert "Timeline" in text and "7 years ago" in text
    assert "THE NUMBERS ADD UP" in prompts.SYSTEM_PRIME and "ONE OF A KIND STAYS ONE" in prompts.SYSTEM_PRIME
    assert "never the parents' age" in prompts.SCRIBE_ANALYSIS
