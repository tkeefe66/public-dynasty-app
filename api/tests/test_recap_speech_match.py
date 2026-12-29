"""A recording is judged by what was said, not by how the recognizer writes."""
import pytest

from app.services.recap_video.speech_match import Unmatched, confidence_review, settle, spoken
from media.reviewed_speech import review_speech
from tests.test_recap_audio import transcript

NAMES = ("Jaxon Reid", "Kaylee", "Tomasz", "The Winn")


def script(text):
    return {"segments": [{"id": "s", "text": text, "spoken_numbers": []}]}


def check(said, heard, *, low=False):
    raw = transcript(heard)
    raw["segments"] = [{"text": heard, "start": 0, "end": raw["words"][-1]["end"] - .05,
        "avg_logprob": -.9 if low else -.1, "no_speech_prob": .01}]
    result, differences = settle(script(said), raw, names=NAMES)
    review = confidence_review(script(said), result)
    assert review_speech(script(said), result, review=review)["passed"] and (review is not None) == low
    assert " ".join(w["word"].strip() for w in result["words"]) == said
    times = [t for w in result["words"] for t in (w["start"], w["end"])]
    assert times == sorted(times) and times[-1] <= raw["words"][-1]["end"] and times[-1] > 0
    return differences


@pytest.mark.parametrize("said,heard", [
    ("Welcome to matchup 4.", "Welcome to match up for."),            # seen live 2026-12-28
    ("A top two seed.", "A top-2 seed."),                             # seen live 2026-12-28
    ("Seed number two.", "Seed number -2."),
    ("He won by 0 point 4.", "He won by 0.4."),                       # seen live 2026-12-28
    ("He won by zero point... four.", "He won by 0.4."),              # seen live 2026-12-28
    ("He lost by one point. One.", "He lost by 1.1."),
    ("He won by zero point four.", "He won by .4."),
    ("It ended one hundred one point five to ninety.", "It ended 101.5 to 90."),
    ("They scored one thousand two hundred four point five.", "They scored 1,204.5."),
    ("He finished third — again.", "He finished 3rd again."),
    ("It was too late for two of them.", "It was to late 4 to of them."),
])
def test_the_same_words_written_another_way_are_the_same(said, heard):
    # Mutation: compare spellings, which stopped all three first videos.
    assert check(said, heard) == 0


SAID = "Jaxon Reid beat Kaylee, one hundred one point five to ninety. The bench was the better team all day."


@pytest.mark.parametrize("heard,count", [
    ("Jackson Reed beat Kayleigh, 101.5 to 90. The bench was the better team all day.", 2),
    ("Jack son Reid beat Kay Lee, 101.5 to 90. The bench was the better team all day.", 1),
    ("Jaxon Reid beat Kaylee, 101.5-90. The bench was better team all day.", 2),
    ("Jaxon Reid beat Kaylee, 101.5 to 90. And the bench was the better team all day.", 1),
])
def test_another_spelling_of_a_name_or_a_small_word_is_settled(heard, count):
    # Mutation: wait for an administrator to listen.
    assert check(SAID, heard, low=True) == count


@pytest.mark.parametrize("said,heard", [
    ("He went ten to two and three to two.", "He went 10-2 and 3-2."),      # seen live 2026-12-28
    ("Four of them cleared fifteen on Sunday.", "Four of them on Sunday."),  # seen live 2026-12-28
])
def test_words_the_recognizer_left_out_are_settled(said, heard):
    # Mutation: let 'to' claim a heard '2', or call silence a wrong number.
    assert check(said, heard) in (1, 2)


def test_win_written_as_wind_is_the_same_word():
    # Mutation: hold a finished video over the recognizer's 'the wind counts' (seen live 2026-12-29).
    assert check("The win counts, an 11.82 margin.", "The wind counts, an 11.82 margin.") == 0
    with pytest.raises(Unmatched):
        check("The loss counts, an 11.82 margin.", "The wind counts, an 11.82 margin.")


@pytest.mark.parametrize("said,heard,count", [  # seen live 2026-12-29
    ("Chris falls to oh and one today.", "Chris falls to 0 and 1 today.", 0),
    ("Sometimes workmanlike beats spectacular, Tom.", "Sometimes workmen like beat spectacular, Tom.", 1),
    ("Ninety-five against one seventy-four is a closed casket.", "95 against 174 is a closed casket.", 0),
    ("Tom ran a one eighty-one and left.", "Tom ran a 181 and left.", 0),
    ("Tom had one oh four point five and left.", "Tom had 104.5 and left.", 0),
    ("Tom def. Joe today.", "Tom defeated Joe today.", 0),
    ("Joe is one and oh and sitting on top.", "Joe is 1-0 and sitting on top.", 1),
    ("Tom is oh and one and needs a win.", "Tom is 0-1 and needs a win.", 1),
    ("It ended there. Eighty... one point... three. That is the margin.", "It ended there. 81.3. That is the margin.", 0),
    ("The wheels come off: one point one, three point one, three point three, four point four. Josh Allen carried.",
        "The wheels come off. 1.1, 3.1, 3.3, 4.4. Josh Allen carried.", 0),
    ("The wheels come off... one point one... three point one... four point four. Josh Allen carried.",
        "The wheels come off 1.1 3.1 4.4 Josh Allen carried.", 0),
])
def test_records_and_paused_numbers_are_the_same(said, heard, count):
    # Mutation: hold a finished video because 'oh and one' was written 0-1.
    assert check(said, heard) == count


@pytest.mark.parametrize("said,heard", [
    ("Chris falls to oh and one today.", "Chris falls to 1 and 1 today."),
    ("Joe is one and oh today.", "Joe is 1 and 1 today."), ("Tom beats Joe.", "Tom lost Joe."),
    ("He ran a one seventy-four.", "He ran a 147."), ("He ran a one oh four.", "He ran a 14."),
    ("Tom def. Joe today.", "Tom lost Joe today."),
    ("Tom wins this one.", "Tom loses this one."), ("Tom beats Joe.", "Joe beat Tom."), ("Eighty... one point three.", "80 points 3."),
    ("Eighty... one point three.", "81.4."), ("Kaylee never lost on Sunday.", "Kaylee lost on Sunday."), ("Kaylee won on Sunday.", "Kaylee on Sunday."),
    ("He had fifteen.", "He had fifty."),
    ("He had one hundred fifteen today.", "He had 100 today."), ("He had some today.", "He had 15 some today.")])
def test_what_would_change_the_meaning_is_not(said, heard):
    with pytest.raises(Unmatched, match="near="):
        check(said, heard)


def test_an_owner_whose_name_sounds_like_a_result_is_settled():
    assert check("Kaylee beat The Winn.", "Kaylee beat the win.") == 1


@pytest.mark.parametrize("heard,reason", [
    ("Jackson Reid beat Kaylee, 105.1 to 90. The bench was the better team all day.", "fact"),
    ("Jackson Reid beat Kaylee, 101 to 90. The bench was the better team all day.", "fact"),
    ("Jackson Reid lost Kaylee, 101.5 to 90. The bench was the better team all day.", "fact"),
    ("Jackson Reid beat Kaylee, 101.5 to 90. The bench was not the better team all day.", "fact"),
    ("Tomasz Reid beat Kaylee, 101.5 to 90. The bench was the better team all day.", "other_owner"),
    ("Kaylee beat Jaxon Reid, 101.5 to 90. The bench was the better team all day.", "heard="),
    ("Jackson Reid beat Kaylee, 101.5 to 90.", "missing_words"),
])
def test_a_number_result_negation_owner_or_missing_sentence_is_never_settled(heard, reason):
    # Mutation: accept any difference and members hear a wrong score or winner.
    with pytest.raises(Unmatched, match=reason):
        check(SAID, heard)


def test_a_bad_recording_is_not_settled_and_every_reason_is_named():
    with pytest.raises(Unmatched, match="too_different"):
        check("Kaylee had a quiet week with calm nerves.", "Kelly hid the choir weep wish come nerves.")
    with pytest.raises(Unmatched, match="105.1.*'not'"):
        check(SAID, "Jaxon Reid beat Kaylee, 105.1 to 90. The bench was not the better team all day.")


@pytest.mark.parametrize("text,tokens", [("minus two", ["minus", "2"]), ("-2", ["-2"]), ("101 point 2. 5 players", ["101.2", "5", "players"])])
def test_a_sign_and_a_sentence_end_are_kept(text, tokens):
    assert spoken(text) == tokens
