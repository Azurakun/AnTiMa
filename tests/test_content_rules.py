from types import SimpleNamespace

from cogs.rpg_system import prompts
from cogs.rpg_system.engine import RPGEngine


def test_mature_rules_only_when_switched_on():
    mature = prompts.build_system_prompt({}, "CTX", mature=True)
    standard = prompts.build_system_prompt({}, "CTX")
    assert "MATURE CAMPAIGN" in mature and "Smut and erotic content are encouraged" in mature
    assert "MATURE CAMPAIGN" not in standard and "fade to black" in standard


def test_hard_limit_on_minors_is_in_both_rule_sets():
    for mature in (True, False):
        text = prompts.build_system_prompt({}, "CTX", mature=mature)
        assert "under 18" in text and "childlike" in text


def test_content_rules_sit_before_the_turn_context():
    text = prompts.build_system_prompt({"style_rules": ["Third person."]}, "TURN CONTEXT", mature=True)
    assert text.index("MATURE CAMPAIGN") < text.index("PLAYER'S STORY PREFERENCES") < text.index("TURN CONTEXT")


def test_mature_only_in_age_restricted_channels(monkeypatch):
    monkeypatch.delenv("RPG_MATURE_CONTENT", raising=False)
    nsfw = SimpleNamespace(is_nsfw=lambda: True)
    sfw = SimpleNamespace(is_nsfw=lambda: False)
    assert RPGEngine._mature_allowed(nsfw) is True
    assert RPGEngine._mature_allowed(sfw) is False
    assert RPGEngine._mature_allowed(SimpleNamespace()) is False  # DMs and unknown channels
    monkeypatch.setenv("RPG_MATURE_CONTENT", "off")
    assert RPGEngine._mature_allowed(nsfw) is False


def test_pacing_and_emotion_rules_replace_forced_hooks():
    text = prompts.build_system_prompt({}, "MEMORY")
    assert "EMOTION PROTOCOL" in text and "PACING PROTOCOL" in text
    assert "Never let a turn end in a blank, safe, or peaceful status quo" not in prompts.GAME_TURN
    assert text.index("PACING PROTOCOL") < text.index("MEMORY")


def test_npcs_are_told_to_act_and_keep_their_threats():
    text = prompts.build_system_prompt({}, "MEMORY")
    assert "NPCS TAKE THE INITIATIVE" in text and "THREATS ARE KEPT" in text and "NO ENDLESS STANDOFFS" in text
    assert "People act on their wants" in prompts.GAME_TURN


def test_player_owns_their_mind_and_voices_shift_with_feelings():
    text = prompts.build_system_prompt({}, "MEMORY")
    assert "THE PLAYER OWNS THE PROTAGONIST'S MIND" in text and "THE INNER VOICE" not in text
    assert "VOICES CHANGE WITH FEELINGS" in text and "BROKEN SPEECH IS RARE" in text
    assert "No thoughts or feelings for them" in prompts.GAME_TURN


def test_reactions_fit_the_event_and_the_person():
    text = prompts.build_system_prompt({}, "MEMORY")
    assert "SHOCK COMES FIRST" in text and "Locals have no words" in text
    assert "THE REACTION FITS WHAT WAS DONE AND SEEN" in text and "BEATEN PEOPLE ACT BEATEN" in text


def test_rules_stay_short_and_do_not_approve_waiting():
    assert len(prompts.SYSTEM_PRIME) < 24_000 and len(prompts.GAME_TURN) < 2_800  # about 6,000 and 700 tokens
    text = (prompts.SYSTEM_PRIME + prompts.GAME_TURN).lower()
    assert "simply waiting" not in text and "verbatim" not in text
    for leaked in ("notched", "the mill", "papa", "lira", "mama says"):  # examples that ended up in stories
        assert leaked not in (text + prompts.SCRIBE_ANALYSIS.lower())


def test_people_know_each_other_and_clues_are_shown_once():
    text = prompts.build_system_prompt({}, "MEMORY")
    assert "PEOPLE KNOW EACH OTHER" in text and "NEVER UNCLEAR" in text and "ONE CLUE AT A TIME" in text
    assert "BONDS BETWEEN PEOPLE" in prompts.SCRIBE_ANALYSIS and "STARTING RELATIONSHIP" in prompts.SCRIBE_ANALYSIS


def test_lines_are_heard_answered_and_old_wounds_are_felt():
    from cogs.rpg_system import prompts
    p = prompts.build_system_prompt({}, "")
    assert "LET US HEAR IT" in p and "ANSWER THE LINE IN FRONT OF YOU" in p and "OLD WOUNDS ARE FELT" in p
    assert "Being interrupted by someone else is different" in p
    assert "Follow the LORE exactly" in p
