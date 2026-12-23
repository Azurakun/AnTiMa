"""Machine-sounding prose detection and the one-pass line edit (cogs/rpg_system/style_check.py)."""
import asyncio
from types import SimpleNamespace

import pytest

from cogs.rpg_system import engine as engine_mod
from cogs.rpg_system import style_check
from cogs.rpg_system.engine import RPGEngine


@pytest.mark.parametrize("text,kind", [
    ('"He\'s scared," she whispered. "He\'s never scared."', "mirrored reversal"),
    ("It wasn't fear. It was something worse.", "negative parallelism"),
    ("Not a bark. Not a growl. Nothing at all.", "countdown"),
    ("That was the threat. That was the promise.", "repeated frame"),
    ("She let out a breath she didn't know she was holding.", "stock phrase"),
    ("Why did he stay? Because she asked.", "question then answer"),
])
def test_finds_the_usual_tells(text, kind):
    assert kind in [t["kind"] for t in style_check.find_tells(text)]


@pytest.mark.parametrize("text", [
    '"Is it gonna bite? Don\'t let it bite," she said. The dog made no sound at all.',
    '"I\'m not sure," he said. "But the mill is that way."',
    "He was tired. She was hungry. It was not far now, and the road was dry.",
])
def test_plain_prose_is_left_alone(text):
    assert style_check.find_tells(text) == []


def _fake_client(monkeypatch, reply):
    calls = []

    async def throttled(fn):
        return fn()

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    monkeypatch.setattr(engine_mod, "throttled_create", throttled)
    monkeypatch.setattr(engine_mod, "get_client",
                        lambda: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))

    async def broadcast(*a, **k):
        return None
    monkeypatch.setattr(engine_mod.RPGLogger, "broadcast", broadcast)
    return calls


BAD = 'The man took a step back and lowered the rope.\n\n"He\'s scared," she whispered. "He\'s never scared."'
FIXED = 'The man took a step back and lowered the rope.\n\n"Is he going?" she whispered. "Is he really going?"'


def test_flagged_reply_is_edited(monkeypatch):
    calls = _fake_client(monkeypatch, f"<narrative>{FIXED}</narrative>")
    out = asyncio.run(RPGEngine._polish_prose(None, 1, BAD))
    assert out == FIXED and len(calls) == 1
    assert "He's never scared" in calls[0]["messages"][0]["content"]


def test_clean_reply_is_not_sent_for_editing(monkeypatch):
    calls = _fake_client(monkeypatch, "<narrative>x</narrative>")
    assert asyncio.run(RPGEngine._polish_prose(None, 1, FIXED)) == FIXED and calls == []


def test_bad_edit_keeps_the_original(monkeypatch):
    _fake_client(monkeypatch, "<narrative>Too short.</narrative>")
    assert asyncio.run(RPGEngine._polish_prose(None, 1, BAD)) == BAD


@pytest.mark.parametrize("text,kind", [
    ('"He\'s — he don\'t walk away. He never walks away."', "mirrored reversal"),
    ("His face changed. Not a flinch exactly. More like a man hearing a floor creak.", "not X, just Y"),
    ("His thumb worked the rope. Not a pull. Just a rub.", "not X, just Y"),
])
def test_finds_the_softer_reversals(text, kind):
    assert kind in [t["kind"] for t in style_check.find_tells(text)]


@pytest.mark.parametrize("text", [
    "No warning bark. No growl. The black shape crossed the clearing.",
    "The dog shifted forward, not a spring, just a lean.",
    "Not a pull. He just opened his fingers and let the loop drop.",
])
def test_finds_inline_and_no_x_variants(text):
    assert style_check.find_tells(text)


def test_ordinary_negatives_are_fine():
    assert style_check.find_tells("No one answered. He was not a patient man, and the road was long.") == []


def test_a_scared_character_cannot_stammer_every_line():
    text = ('"The... the men," she said. "They—they take people."\n\n"I don\'t—"\n\n'
            '"Are you gonna—you\'re not gonna leave me?"\n\n"Don\'t look at it. Uncle Ferro said—he said you don\'t run."')
    flagged = [t for t in style_check.find_tells(text) if t["kind"] == "broken speech"]
    assert len(flagged) == 5


def test_a_few_broken_lines_are_fine():
    text = ('"Wh-what was that?" she asked.\n\n"They take people from the villages. They had me three days."\n\n'
            '"I don\'t want to go back..."\n\n"Is it gonna bite?"')
    assert style_check.find_tells(text) == []


def test_one_line_stacking_breaks_is_flagged():
    text = '"They had me three days—three days, and they was gonna sell me at the—at the—"'
    assert [t["kind"] for t in style_check.find_tells(text)] == ["broken speech"]


@pytest.mark.parametrize("text", [
    "*Oh. Right. She's never seen anything like this.*",
    "*Lira,* Azura thought. The man kept smiling.",
    "He realized the gun was not a crossbow.",
])
def test_invented_thoughts_are_flagged(text):
    assert "invented thought" in [t["kind"] for t in style_check.find_tells(text)]


@pytest.mark.parametrize("text", [
    "The chain went *clink clink* against the stake.",
    "*Thk. Thk.* Two to the chest.",
    '"I thought you were dead," she said.',
    "He did it without a second thought. The thought of it made the boy grin.",
    "That was *mine*, she said.",
])
def test_sounds_emphasis_and_spoken_thoughts_are_fine(text):
    assert "invented thought" not in [t["kind"] for t in style_check.find_tells(text)]


def test_thoughts_the_player_wrote_are_kept():
    player = 'I think to myself: this is not a dream. "Who are you?"'
    text = '*This is not a dream.*\n\n"Who are you?" Azura asked.'
    assert style_check.find_tells(text, player) == []
    assert style_check.find_tells(text) != []


def test_wasnt_x_more_like_y_is_flagged():
    text = "It bared its teeth in something that wasn't a grin, more like a flinch, and backed away."
    assert "not X, just Y" in [t["kind"] for t in style_check.find_tells(text)]


def test_reactions_to_unheard_words_are_flagged():
    text = ("One of them elbowed the other one and grinned. The second girl said something that made Chiyo snort "
            "into her hand. Ayaka's ears went pink.")
    assert [t["kind"] for t in style_check.find_tells(text)] == ["unheard line"]
    far = "One of the third-years said something none of them could hear, and the whole group laughed."
    assert style_check.find_tells(far) == []
    shown = '"You two walk in like a married cou—" "Don\'t you dare say it," Ayaka said.'
    assert style_check.find_tells(shown) == []


def test_worn_threads_find_the_gag_the_last_replies_keep_returning_to():
    setting = ["The kitchen was warm. She set the bowls on the table and poured the tea.",
               "Breakfast went on. The kettle ticked on the stove while the toast cooled.",
               "They walked to the station road; the railing was cold and the gate came into view."]
    gag = ["He mussed her hair. The strand came loose and hung crooked by her ear. 'My hair!' The strand stayed crooked.",
           "'Your hair is crooked.' 'It's not crooked.' The loose strand swung. Crooked, the strand.",
           "In class the strand was still loose and crooked. She tucked the strand away; crooked hair, she said."]
    worn = style_check.worn_threads(setting + gag)
    assert "strand" in worn and "crook" in worn
    assert style_check.worn_threads(setting + gag, player_text="I fix the strand of her hair") .count("strand") == 0
    assert style_check.worn_threads(gag) == []  # too little story to judge


def test_keep_it_alive_rules_reach_the_game_master():
    from cogs.rpg_system import prompts
    p = prompts.build_system_prompt({}, "")
    for rule in ("SOMETHING CHANGES", "WANT, TACTIC, NEW TACTIC", "BRING SOMETHING NEW", "no signature habit in every reply"):
        assert rule in p
    assert "What will be different at the end?" in prompts.GAME_TURN


def _kinds(text):
    return [t["kind"] for t in style_check.find_tells(text)]


def test_narrator_verdicts_on_a_line_are_flagged():
    assert "narrator verdict" in _kinds('"It\'s on our way," she said, like she was telling Azura, not them.')
    assert "narrator verdict" in _kinds(
        '"Sorry, my bad," the boy said, and it came out friendly enough, but he was looking at Ayaka.')
    assert "narrator verdict" in _kinds("She pushed it back into the pin, which was the tell that she was thinking.")
    assert "narrator verdict" not in _kinds('"Hey," she said, and looked at the boys. "We\'re kind of busy."')
    # inside a spoken line it is the character talking, not the narrator
    assert "narrator verdict" not in _kinds('"You looked at me like you were telling me off," she said.')


def test_counted_gestures_stage_directions_and_echo_lines_are_flagged():
    counted = "He bent and tapped it once against his palm. She looked back twice at the gate."
    assert "counted gesture" in _kinds(counted)
    assert "counted gesture" not in _kinds("He tapped it once against his palm.")  # one alone can be deliberate
    assert "stage direction" in _kinds('She nodded. Then, louder, to the group: "Fine. We\'ll be there."')
    assert "stage direction" in _kinds('She sat. Then, without looking up: "Ayaka, your pin."')
    assert "stage direction" not in _kinds('He said one word. "Run."')
    echo = '"Well, good luck, Ayaka."\n\n"Luck." She said it flatly.'
    assert "echo line" in _kinds(echo)
    assert "echo line" not in _kinds('"Well, good luck, Ayaka."\n\n"Luck? What for?"')  # a question is natural
    assert "echo line" not in _kinds('"Two minutes," she said. "Two minutes, and I\'m leaving."')  # same speaker
    assert "echo line" not in _kinds('"Okay, okay."\n\n"Okay." She sat down.')


def test_real_people_rules_reach_the_game_master():
    from cogs.rpg_system import prompts
    p = prompts.build_system_prompt({}, "")
    for rule in ("LET THE LINE SPEAK FOR ITSELF", '"SAID", AND FEW BEATS', "SAYING NO COSTS SOMETHING",
                 "Strangers are careful", "quick with comebacks", "CHOICES FOLLOW FROM FEELINGS"):
        assert rule in p


def test_habit_and_simile_verdicts_are_flagged():
    for line in ("She straightened her collar, which was what she did when she was pleased.",
                 "She looked at the boys the way you'd look at a dog in your kitchen.",
                 "He raised a hand in that half-wave people use when they know they've been caught.",
                 '"We could go the long way," she said, mostly to Azura.',
                 "He watched with the blankness of a kid who'd already decided this was not his business."):
        assert "narrator verdict" in _kinds(line), line


def test_speech_routines_flips_and_flat_questions_are_flagged():
    three = '"Your mom. She feeds you. She washes your dishes. She tells you to bring an umbrella."'
    assert "speech routine" in _kinds(three)
    told = '"I told you this morning. I told you at the gate. I told you twice."'
    assert [t["kind"] for t in style_check.find_tells(told)].count("speech routine") == 1  # one list, not three
    repeats = '"Excuse me? Excuse *me*?" she said.\n\n"Mom. Mom, did you hear that?"'
    assert "speech routine" in _kinds(repeats)
    assert "speech routine" not in _kinds('"Mom. Mom, did you hear that?"')  # once a reply is allowed
    assert "speech routine" not in _kinds('"I made eggs. You can have the crust if you want."')
    assert "flipped line" in _kinds('"That was not a laugh, that was the sound of a man walking into a door."')
    assert "flipped line" in _kinds('"It\'s not a slot machine. It\'s a skill."')
    flat = '"What are you standing there for." She waited. "What did you decide."'
    assert "flat question" in _kinds(flat)
    assert "flat question" not in _kinds('"What are you standing there for." She waited.')


def test_more_narrator_verdicts_are_flagged():
    for line in ("The small one looked back with an expression that said she had worked it all out.",
                 "He said nothing, which from him was the closest thing to a comment he ever made.",
                 "Something had softened in her voice without her deciding to.",
                 "Whatever she was going to say, she changed her mind and said something else.",
                 "It came out crooked, and she either didn't notice or was too mad to care.",
                 "She glanced at him, the way someone checks whether a thing has been seen.",
                 "A girl whose name Azura knew was Chiyo waved.",
                 "She tapped the bowl, a small sound that meant the matter was over.",
                 "She bit her cheek, which she did when she had something lined up."):
        assert "narrator verdict" in _kinds(line), line


def test_and_chains_are_flagged():
    chain = ("She turned and walked off, and the girls fell in behind her, and the small one looked back, and "
             "then they were gone.")
    assert "and-chain" in _kinds(chain)
    assert "and-chain" not in _kinds("She turned and walked off, and the girls fell in behind her.")


def test_routines_invented_past_and_real_names_rules_reach_the_game_master():
    from cogs.rpg_system import prompts
    p = prompts.build_system_prompt({}, "")
    for rule in ("No comedy", "things that really happened", "jokes make literal sense", "end in a question mark"):
        assert rule in p
    assert "build a voice on a verbal tic" in open(prompts.__file__, encoding="utf-8").read()  # Scribe voice rule


def _para(*lines):
    return "\n\n".join(lines)


def test_a_question_to_the_player_ends_the_reply():
    filler = " ".join(["She stacked the plates and ran water over them without washing anything."] * 8)
    lead = " ".join(["Yuki dropped her bag by the door and went straight for the rice."] * 5)
    reply = _para(lead, '"Eat, then," Ayaka said.',
                  '"You\'re not going to ask what it\'s about?" she said, watching her cup.',
                  filler, '"Come on," she said. "Let\'s go."')
    cut = style_check.cut_after_question(reply, "azura4678: \"Alright...\"", ["Azura", "Nakamoto"])
    assert cut.endswith("watching her cup.") and "Let's go" not in cut
    # a short beat after the question is kept; a short run-on is left alone
    short = _para('"Can I see it?" she asked.', "She bit the inside of her cheek.")
    assert style_check.cut_after_question(short, "", ["Azura"]) == short


def test_questions_to_someone_else_or_from_the_player_are_not_cut():
    filler = " ".join(["The rain kept on, and the crossing light ticked down toward green again."] * 8)
    names = ["Azura", "Nakamoto"]
    to_friend = _para("The two girls reached them.", '"What happened to your hair?" the small girl said.', filler)
    assert style_check.cut_after_question(to_friend, "", names) == to_friend
    by_name = _para('"Minamoto. You\'re asking *him*?" He jerked his chin at Azura.', filler)
    assert style_check.cut_after_question(by_name, "", names) == by_name
    to_mom = _para('"Mom, did you hear that?"', filler)
    assert style_check.cut_after_question(to_mom, "", names) == to_mom
    players_own = _para('"Hey Ayaka, arcade? You bought the card right?"', filler)
    assert style_check.cut_after_question(players_own, 'azura4678: "hey ayaka, arcade? You bought the card right?"',
                                          names) == players_own


def test_replies_are_shorter_and_hand_back_at_a_question():
    from cogs.rpg_system import prompts
    p = prompts.build_system_prompt({}, "")
    assert "an ordinary scene 150-300" in p and "A QUESTION ENDS THE REPLY" in p
    assert "200-400 words" in prompts.ADVENTURE_START


TRAIN_7 = ('The doors slid shut behind him, and the carriage pulled out of the station.\n\n'
           '"Okay, so." Ayaka spoke to the window. "Don\'t laugh."\n\n'
           '"Two more stops," she said. "It\'s fine. You don\'t have to say anything."')
TRAIN_8 = ('The train rocked through a curve and Ayaka\'s hand slipped on the strap.\n\n'
           '"The box," she said. "The one my mom mentioned."\n\n'
           '"One more stop," she said. "Then we don\'t have to talk about it again until you want to. Really."')
TRAIN_9 = ('The train rocked once, gently, easing off a long curve.\n\n'
           '"Later," she said.\n\nShe stepped down onto the platform and headed for the stairs.')


def _k(tells):
    return [t["kind"] for t in tells]


def test_let_off_lines_are_flagged():
    assert "let-off line" in _k(style_check.find_tells(TRAIN_7))
    assert "let-off line" not in _k(style_check.find_tells('"You have to eat," she said.'))


def test_a_reply_ending_or_opening_like_the_last_ones_is_flagged():
    assert style_check.ending_kinds(TRAIN_8) == {"countdown", "let-off"}
    kinds = _k(style_check.find_tells(TRAIN_8, "", [TRAIN_7]))
    assert "same ending" in kinds
    assert "same opening" in _k(style_check.find_tells(TRAIN_9, "", [TRAIN_7, TRAIN_8]))
    assert "same ending" not in _k(style_check.find_tells(TRAIN_9, "", [TRAIN_7, TRAIN_8]))
    # no history, no shape tells
    assert not {"same ending", "same opening"} & set(_k(style_check.find_tells(TRAIN_8)))
    # a new place or a requested event may open on the setting
    stairs = "The stairs were steep and still wet.\n\n\"Hey. Minamoto.\""
    assert not style_check.opens_on_setting(stairs)
    scenery = 'She nodded.\n\nThe rain tapped harder. From somewhere upstairs, the old wall clock ticked.'
    assert style_check.ending_kinds(scenery) == {"scenery"}


def test_shape_hint_and_no_template_rule_reach_the_game_master():
    hint = style_check.shape_hint([TRAIN_7, TRAIN_8])
    assert "time running out" in hint and "doesn't have to answer" in hint
    assert style_check.shape_hint([]) == "" and style_check.shape_hint(['"Hi," she said.']) == ""
    from cogs.rpg_system import prompts
    assert "NO TEMPLATE" in prompts.SYSTEM_PRIME
    assert "let-off line" in style_check.revision_prompt(TRAIN_7, style_check.find_tells(TRAIN_7))


def test_habit_verdicts_on_a_voice_or_look_are_flagged():
    assert "narrator verdict" in _kinds('Her voice had gone steady, the way it did when she\'d decided something.')
    assert "narrator verdict" in _kinds("Her mouth had gone flat, the look she got when a sum wouldn't work.")
    assert "narrator verdict" not in _kinds("She looked at the way the river went.")


def test_teased_questions_and_train_endings_count_as_endings():
    teaser = '"Hey." She looked at him. "About the card. I just want to know one thing, and then I\'ll drop it."'
    assert {"teaser", "let-off"} <= style_check.ending_kinds("She nodded.\n\n" + teaser)
    asked = '"I just want to know one thing. Did your mom ever open it?"'
    assert "teaser" not in style_check.ending_kinds(asked)
    train = '"Hey," she said.\n\nThe train leaned into a curve, and she leaned with it, eyes on him.'
    assert "scenery" in style_check.ending_kinds(train)


def test_a_train_doing_what_it_always_does_is_not_a_verdict():
    assert "narrator verdict" not in _kinds("The train rocked once, the way it did when it was easing off a curve.")


def test_like_she_was_checking_the_word_is_a_verdict():
    assert "narrator verdict" in _kinds('"The box," she said, like she was making sure of the word.')
    assert "narrator verdict" in _kinds('"The box," she said, like she was checking a word she\'d used wrong.')
