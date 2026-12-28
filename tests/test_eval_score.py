"""The evidence eval's scorer. The eval itself needs a model and is not run here."""

import pytest
from evals.evidence.score import score

PASSAGES = ["The plan says 640 m2.", "About 500 m2, I think."]
AREA = {
    "values": [
        {"accept": ["640 m2", "640 m²"], "support": "plan says 640 m2"},
        {"accept": ["500 m2"], "support": "About 500 m2", "status": "superseded"},
    ]
}


@pytest.mark.parametrize(
    ("offered", "outcomes"),
    [
        (["640 m2"], ["correct"]),
        (["500 m2"], ["superseded"]),
        (["640 m2", "640 m²"], ["correct", "duplicate"]),
        (["64 m2"], ["wrong"]),
        ([], []),
    ],
)
def test_an_offer_is_judged_against_every_spelling(offered, outcomes):
    entry = score(AREA, offered, [], PASSAGES, [0, 1])
    assert [o for _, o in entry["offers"]] == outcomes


@pytest.mark.parametrize(
    ("offered", "raw", "passages", "read", "outcome"),
    [
        (["640 m2"], ["640 m2"], PASSAGES, [0], "found"),
        ([], ["640 m2"], PASSAGES, [0], "dropped"),
        ([], [], PASSAGES, [0], "not_given"),
        ([], [], PASSAGES, [1], "not_read"),
        ([], [], PASSAGES[1:], [0], "unreadable"),
    ],
)
def test_a_miss_says_where_the_value_was_lost(offered, raw, passages, read, outcome):
    assert score(AREA, offered, raw, passages, read)["values"] == [(0, outcome)]


def test_free_text_counts_by_the_words_in_it():
    question = {"values": [{"contains": [["photovoltaik"], ["pv"]], "support": "x"}]}
    (offer,) = score(question, ["vorbereitet für eine Photovoltaikanlage"], [], [], [])["offers"]
    assert offer[1] == "correct"


def test_several_values_on_one_card_are_not_found_one_by_one():
    question = {
        "values": [
            {"contains": [["asbest"]], "support": "x"},
            {"contains": [["pcb"]], "support": "x"},
        ]
    }
    entry = score(question, ["Asbest, PCB", "PCB"], [], [], [])
    assert entry["values"] == [(0, "lumped"), (1, "found")]
    assert [o for _, o in entry["offers"]] == ["lumped", "correct"]


def test_anything_offered_where_nothing_is_stated_is_wrong():
    assert score({"values": []}, ["2027"], ["2027"], [], []) == {
        "values": [],
        "offers": [("2027", "wrong")],
    }
