"""A misheard name is settled by the app; a misheard fact never is."""
import pytest

from app.services.recap_video.speech_match import Unmatched, automatic_review
from media.reviewed_speech import review_speech
from tests.test_recap_audio import transcript

NAMES = ("Jaxon Reid", "Kaylee", "Tomasz")


def script(text):
    return {"segments": [{"id": "s", "text": text, "spoken_numbers": []}]}


def settle(said, heard, *, low=False):
    raw = transcript(heard)
    if low:
        raw["words"][0]["probability"] = .3
    review = automatic_review(script(said), raw, names=NAMES)
    result = review_speech(script(said), raw, review=review)
    assert result["passed"]
    return review["edits"]


SAID = "Jaxon Reid beat Kaylee, one hundred one point five to ninety. The bench was the better team all day."


@pytest.mark.parametrize("heard,count", [
    ("Jackson Reed beat Kayleigh, 101.5 to 90. The bench was the better team all day.", 3),
    ("Jack son Reid beat Kay Lee, 101.5 to 90. The bench was the better team all day.", 2),
    ("Jaxon Reid beat Kaylee, 101.5 to 90. The bench was better team all day.", 1),
    ("Jaxon Reid beat Kaylee, 101.5 to 90. And the bench was the better team all day.", 1),
])
def test_another_spelling_of_a_name_or_a_small_word_is_settled(heard, count):
    # Mutation: wait for an administrator to listen, as every video did on 2026-12-28.
    assert len(settle(SAID, heard)) == count


def test_the_right_words_heard_with_low_confidence_are_settled_without_a_change():
    assert settle("Kaylee had a quiet week.", "Kaylee had a quiet week.", low=True) == []


@pytest.mark.parametrize("heard", [
    "Jackson Reid beat Kaylee, 105.1 to 90. The bench was the better team all day.",
    "Jackson Reid lost Kaylee, 101.5 to 90. The bench was the better team all day.",
    "Jackson Reid beat Kaylee, 101.5 to 90. The bench was not the better team all day.",
    "Tomasz Reid beat Kaylee, 101.5 to 90. The bench was the better team all day.",
    "Jackson Reid beat Kaylee, 101.5 to 90.",
])
def test_a_number_result_negation_owner_or_missing_sentence_is_never_settled(heard):
    # Mutation: accept any difference and members hear a wrong score or winner.
    with pytest.raises(Unmatched):
        settle(SAID, heard)


def test_a_bad_recording_is_not_settled_word_by_word():
    with pytest.raises(Unmatched, match="too_different"):
        settle("Kaylee had a quiet week with calm nerves.", "Kelly hid the choir weep wish come nerves.")
