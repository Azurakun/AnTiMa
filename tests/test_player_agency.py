"""OOC notes, the story's point of view, and lines the player never gave their character."""
from cogs.rpg_system import player_input, prompts, style_check

NAMES = ["Azura", "Nakamoto"]

OPENING = """Morning light came through the curtains in thin strips, and I could smell rice from the kitchen.

I was still half under the blanket when my door banged open.

"Onii-chan, it's already seven!" My little sister, Yuki, stood in the doorway in her blazer.

"Morning," I said, sitting up.

Yuki flopped onto the edge of my bed. "She's been practicing. For you, obviously."

"Uh-huh."

"You're supposed to react!" She grabbed my pillow and hugged it."""

TURN = """Azura pulled out the chair and sat, the plate warm under his fingers. The egg was soft and a little sweet.

Yuki slid into the seat across from him, elbows on the table, watching him chew.

"Well?" she said. "Say something. She's been standing at that stove all morning."

Ayaka had her back to them, running water over the pan. The tap hissed while Yuki drummed her fingers on the table
and kicked at his ankle under it, grinning like she had already won something.

"It's good," Azura said.

The water stopped. Ayaka turned. "Of course it's good," she said. "I used the good soy sauce." """


def test_ooc_note_is_split_from_the_action():
    action, note = player_input.split_ooc(
        "azura4678: I sat down and started to eat\n\nOOC: please translate the Russian to English")
    assert action == "azura4678: I sat down and started to eat"
    assert note == "please translate the Russian to English"
    assert player_input.split_ooc("azura4678: I wave. ((rain later please)) Then I sit.") == (
        "azura4678: I wave. Then I sit.", "rain later please")
    assert player_input.split_ooc("azura4678: (OOC: is it Monday?)") == ("", "is it Monday?")
    assert player_input.split_ooc("azura4678: I look outside (it's raining).") == (
        "azura4678: I look outside (it's raining).", "")


def test_standing_ooc_rules_are_parsed_kept_and_reach_the_system_prompt():
    assert player_input.parse_rule("NONE") == ""
    rule = player_input.parse_rule('"Russian lines are followed by their English meaning."')
    assert rule == "Russian lines are followed by their English meaning."
    rules = player_input.add_rule([], rule, 2)
    assert player_input.add_rule(rules, rule.upper(), 3) == rules  # no duplicates
    prompt = prompts.build_system_prompt({"ooc_rules": rules}, "MEMORY")
    assert rule in prompt and "STORY PREFERENCES" in prompt
    block = player_input.ooc_block("translate the Russian", "Azura")
    assert "nobody in the" in block and "every reply from now on" in block
    assert player_input.ooc_block("", "Azura") == ""


def test_point_of_view_is_detected_and_a_switch_is_flagged():
    assert style_check.narration_person(OPENING, NAMES) == "first"
    assert style_check.narration_person(TURN, NAMES) == "third"
    assert style_check.perspective_from_rules(["Narrate in third person."]) == "third"
    # Asked for later, out of character: the newer wish wins.
    assert style_check.perspective_from_rules(["Narrate in third person.", "Write in first person."]) == "first"
    kinds = [t["kind"] for t in style_check.find_tells(TURN, "I sit down and eat", None, "first", NAMES)]
    assert "wrong perspective" in kinds
    kinds = [t["kind"] for t in style_check.find_tells(TURN, "I sit down and eat", None, "third", NAMES)]
    assert "wrong perspective" not in kinds
    line = prompts.point_of_view_line("first", "Azura")
    assert "First person" in line and "Never \"Azura sat\"" in line
    assert "{point_of_view}" in prompts.GAME_TURN and "{ooc_note}" in prompts.GAME_TURN


def test_lines_the_player_never_wrote_are_flagged():
    lines = [(q, tagged) for q, _, tagged in style_check._player_lines(OPENING, "", NAMES)]
    assert ('"Morning,"', True) in lines and ('"Uh-huh."', False) in lines
    assert [q for q, _, _ in style_check._player_lines(TURN, "I sit down and eat", NAMES)] == ['"It\'s good,"']
    # The player's own words may be quoted.
    assert not style_check._player_lines(TURN, 'I sit down and say "it\'s good"', NAMES)
    kinds = [t["kind"] for t in style_check.find_tells(TURN, "I sit down and eat", None, "third", NAMES)]
    assert "player line" in kinds
    assert "never speaks a word the player did not write" in prompts.SYSTEM_PRIME
    assert "protagonist is silent" in prompts.ADVENTURE_START


def test_a_line_spoken_for_the_player_is_cut_out():
    cut = style_check.strip_player_lines(TURN, "I sit down and eat", NAMES)
    assert "It's good" not in cut and cut.endswith("grinning like she had already won something.")
    # Too little story before it: only the line itself goes.
    short = '"Well?" she said.\n\n"Fine," I said.\n\nShe laughed and turned back to the stove.'
    assert style_check.strip_player_lines(short, "", NAMES) == '"Well?" she said.\n\nShe laughed and turned back to the stove.'
    assert style_check.strip_player_lines(short, 'I say "fine"', NAMES) == short


def test_back_and_forth_bare_lines_count_but_answers_to_someone_named_do_not():
    text = ("My door slid open. Mio stood in the doorway in her uniform.\n\n\"Brother. It's seven-fifteen.\"\n\n"
            "\"I know.\"\n\n\"You're not up.\"\n\n\"Me neither.\"\n\nShe sat down on my bed.")
    assert [q for q, _, _ in style_check._player_lines(text, "", NAMES)] == ['"I know."', '"Me neither."']
    named = ("Ayaka pointed at her. \"Yuki.\"\n\n\"What?\"\n\n\"Don't.\"\n\n\"Don't what?\"\n\nYuki grinned.")
    assert style_check._player_lines(named, "", NAMES) == []
    trope = '"It\'s not like I made extra for you," she said.'
    assert "trope line" in [t["kind"] for t in style_check.find_tells(trope)]
    assert "stock phrase" in [t["kind"] for t in style_check.find_tells(
        "She stirred her miso with more attention than it needed. Her face was carefully blank.")]
