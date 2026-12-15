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
