"""Tests for deterministic trade-story validation + repair.

The story writer is a weak model (Haiku). The persona bans a lot it cannot be
trusted to obey: reversed trade direction, bare positional epithets, em dashes,
over-long headlines. These backstops enforce the rules the prose keeps breaking
-- repairing the cheap mechanical ones and flagging the semantic ones for
regeneration.
"""

from sleeper_dynasty.llm.story_validation import (
    repair_prose, tidy_headline, find_violations,
)
from sleeper_dynasty.models.trade_story import TradeStoryFacts


def _facts(tom_received="Mike Evans (WR)", tom_given="2026 3rd pick · 2027 2nd pick"):
    """A Mike-Evans-shaped trade: Taylor received the WR and gave the picks."""
    return TradeStoryFacts(
        trade_id="t", season=2026, is_offseason=True,
        winner_user_id="u_amir", lopsidedness=0.5, margins={},
        sides=[
            {"user_id": "u_tom", "owner_name": "Taylor",
             "received_summary": tom_received, "given_summary": tom_given},
            {"user_id": "u_amir", "owner_name": "Avery",
             "received_summary": tom_given, "given_summary": tom_received},
        ],
        owners={},
    )


# --- repair (always applied, no regeneration) ---

def test_repair_strips_em_dash_and_double_hyphen():
    assert "—" not in repair_prose("a heist — plain and simple")
    assert "--" not in repair_prose("a heist -- plain and simple")
    # replaced with a comma+space, prose still reads
    assert repair_prose("a heist — plain") == "a heist, plain"


def test_repair_is_idempotent_and_leaves_clean_text():
    clean = "Avery robbed the vault and never looked back."
    assert repair_prose(clean) == clean


def test_tidy_headline_strips_trailing_period_and_markdown():
    assert tidy_headline("Avery robs the vault.") == "Avery robs the vault"
    assert tidy_headline("## Avery robs the vault") == "Avery robs the vault"
    assert tidy_headline("**Avery robs the vault**") == "Avery robs the vault"


# --- violations (trigger regeneration) ---

def test_clean_story_has_no_violations():
    facts = _facts()
    v = find_violations(
        "Avery fleeces Taylor on the Evans deal",
        "Avery shipped Mike Evans and walked off with two picks. Taylor bought "
        "high on a fading receiver's market.",
        facts,
    )
    # "bought high on ... receiver's market" -> contains an epithet, see below;
    # keep the clean case epithet-free:
    v = find_violations(
        "Avery fleeces Taylor on the Evans deal",
        "Avery shipped Mike Evans for two future picks. Taylor is betting the "
        "picks beat the veteran.",
        facts,
    )
    assert v == []


def test_reversal_received_player_described_as_sold():
    # Taylor RECEIVED Mike Evans; saying Taylor "sold" him is the reversal bug.
    facts = _facts()
    v = find_violations(
        "Taylor sells low again",
        "Taylor sold Mike Evans for a bag of future picks.",
        facts,
    )
    assert any("revers" in s.lower() or "direction" in s.lower() for s in v)


def test_reversal_given_player_described_as_acquired():
    # Avery GAVE Mike Evans; saying Avery "acquired" him is reversed.
    facts = _facts()
    v = find_violations(
        "Avery loads up",
        "Avery acquired Mike Evans to chase a title.",
        facts,
    )
    assert any("revers" in s.lower() or "direction" in s.lower() for s in v)


def test_flipping_a_received_player_is_not_a_reversal():
    # The persona explicitly allows "flipped him" for a received player.
    facts = _facts()
    v = find_violations(
        "Taylor keeps wheeling",
        "Taylor flipped Mike Evans days later for even more picks.",
        facts,
    )
    assert v == []


def test_bare_positional_epithet_is_flagged():
    # The exact reported prose: Taylor received the WR, but the story calls him
    # "the veteran receiver" and reverses the direction around the epithet.
    facts = _facts()
    v = find_violations(
        "Taylor sells low on the vet",
        "Taylor sold low on the veteran receiver and bought high on picks.",
        facts,
    )
    assert any("epithet" in s.lower() for s in v)


def test_over_long_headline_is_flagged():
    facts = _facts()
    v = find_violations(
        "Avery absolutely fleeces Taylor in the most lopsided heist of the entire offseason",
        "Avery shipped Mike Evans for picks.",
        facts,
    )
    assert any("headline" in s.lower() for s in v)


def test_short_punchy_headline_is_allowed():
    facts = _facts()
    v = find_violations("Grand larceny", "Avery shipped Mike Evans for picks.", facts)
    assert all("headline" not in s.lower() for s in v)


def test_the_exchange_sentence_is_not_a_reversal():
    # Production 2026-12-08: four of five retried stories failed on exactly
    # this shape. Taylor received Evans and gave Olave; "for" ends the object.
    facts = _facts(tom_received="Mike Evans (WR)", tom_given="Chris Olave (WR)")
    for body in (
        "Taylor acquired Mike Evans for Chris Olave and never looked back.",
        "Taylor landed Evans by sending Chris Olave to a contender.",
        "Avery shipped Mike Evans to Taylor in exchange for Chris Olave.",
        "Avery sold Evans for Olave at the peak of the market.",
    ):
        assert find_violations("Taylor wins the swap", body, facts) == [], body


def test_a_reversal_is_still_caught_with_another_player_in_the_sentence():
    facts = _facts(tom_received="Mike Evans (WR)", tom_given="Chris Olave (WR)")
    for body in (
        "Taylor acquired Chris Olave for Mike Evans.",
        "Taylor acquired Mike Evans and Chris Olave in one move.",
        "Avery sold Chris Olave for Mike Evans.",
    ):
        assert any("reversed direction" in s for s in find_violations("Taylor wins", body, facts)), body


def test_only_style_separates_house_style_from_a_wrong_fact():
    from sleeper_dynasty.llm.story_validation import only_style
    facts = _facts()
    style = find_violations("Taylor wins", "Taylor is betting on the aging slot receiver.", facts)
    wrong = find_violations("Taylor wins", "Taylor sold Mike Evans. Bet on the aging receiver.", facts)
    assert style and only_style(style)
    assert not only_style(wrong) and not only_style([])


def test_a_reversal_quotes_the_phrase_that_tripped_it():
    # Two more stories failed on 2026-12-08 and nothing recorded which sentence.
    facts = _facts(tom_received="Mike Evans (WR)", tom_given="Chris Olave (WR)")
    found = find_violations("Taylor wins", "Somehow Taylor also landed Chris Olave here.", facts)
    assert len(found) == 1 and '("Taylor also landed Chris Olave")' in found[0]


def test_a_new_clause_after_the_verb_is_not_the_verbs_object():
    facts = _facts(tom_received="Mike Evans (WR)", tom_given="Chris Olave (WR)")
    for body in (
        "Taylor acquired a star because Chris Olave had stalled.",
        "What Taylor landed cost Chris Olave and nothing more.",
        "Taylor added Evans since Olave was never going to start.",
    ):
        assert find_violations("Taylor wins the swap", body, facts) == [], body


def test_a_player_on_both_halves_of_one_side_has_no_direction_to_reverse():
    facts = _facts(tom_received="Mike Evans (WR) · Chris Olave (WR)", tom_given="Chris Olave (WR)")
    assert find_violations("Taylor wins", "Taylor acquired Chris Olave again.", facts) == []


def test_the_opposite_verb_takes_the_player_from_the_first_one():
    # A correct story failed for good on 2026-12-08: "landed Gibbs and shipped McCaffrey".
    facts = _facts(tom_received="Mike Evans (WR)", tom_given="Chris Olave (WR)")
    for body in (
        "Taylor landed Mike Evans and shipped Chris Olave.",
        "Taylor acquired Evans and gave up Olave.",
        "Taylor sold Chris Olave and landed Mike Evans.",
    ):
        assert find_violations("Taylor wins the swap", body, facts) == [], body
    for body in ("Taylor landed Chris Olave and shipped Mike Evans.", "Taylor shipped Mike Evans."):
        assert any("reversed direction" in s for s in find_violations("Taylor wins", body, facts)), body
