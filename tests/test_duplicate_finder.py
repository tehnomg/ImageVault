import pytest

from core.duplicate_finder import (
    BKTree,
    exact_duplicate_pairs,
    visual_candidate_pairs,
)


def test_bk_tree_finds_values_within_hamming_radius():
    tree = BKTree()
    tree.add(0b0000, "a")
    tree.add(0b0011, "b")
    tree.add(0b1111, "c")
    assert set(tree.search(0b0001, 1)) == {(1, "a"), (1, "b")}


def test_exact_duplicates_ignore_names_and_paths():
    rows = [
        {"id": "a", "sha256": "same"},
        {"id": "b", "sha256": "same"},
        {"id": "c", "sha256": "other"},
    ]
    assert [(p.left_id, p.right_id, p.kind) for p in exact_duplicate_pairs(rows)] == [
        ("a", "b", "byte")
    ]


def test_visual_candidates_are_pairwise_and_sorted():
    rows = [
        {"id": "a", "phash": 0, "dhash": 0, "pixel_width": 100, "pixel_height": 100},
        {"id": "b", "phash": 1, "dhash": 1, "pixel_width": 200, "pixel_height": 200},
        {"id": "c", "phash": 3, "dhash": 3, "pixel_width": 300, "pixel_height": 300},
    ]
    pairs = visual_candidate_pairs(rows, phash_threshold=2, dhash_threshold=2)
    assert [(p.left_id, p.right_id) for p in pairs] == [("a", "b"), ("a", "c"), ("b", "c")]
    assert all(p.kind == "visual" for p in pairs)


def test_visual_candidates_reject_different_aspect_ratios():
    rows = [
        {"id": "a", "phash": 0, "dhash": 0, "pixel_width": 100, "pixel_height": 100},
        {"id": "b", "phash": 0, "dhash": 0, "pixel_width": 200, "pixel_height": 100},
    ]
    assert visual_candidate_pairs(rows) == []


def test_invalid_thresholds_are_rejected():
    with pytest.raises(ValueError):
        visual_candidate_pairs([], phash_threshold=-1)
