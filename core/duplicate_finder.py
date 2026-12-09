from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from core.fingerprints import hamming_distance


@dataclass(frozen=True, order=True)
class ImagePair:
    left_id: str
    right_id: str
    kind: str
    phash_distance: int | None = None
    dhash_distance: int | None = None
    aspect_ratio_delta: float | None = None


class BKTree:
    """BK-tree for integer perceptual hashes using Hamming distance."""

    class _Node:
        __slots__ = ("value", "items", "children")

        def __init__(self, value: int, item: str):
            self.value = int(value)
            self.items = [item]
            self.children: dict[int, BKTree._Node] = {}

    def __init__(self):
        self.root: BKTree._Node | None = None

    def add(self, value: int, item: str) -> None:
        value = int(value)
        if self.root is None:
            self.root = self._Node(value, item)
            return
        node = self.root
        while True:
            distance = hamming_distance(value, node.value)
            if distance == 0:
                node.items.append(item)
                return
            child = node.children.get(distance)
            if child is None:
                node.children[distance] = self._Node(value, item)
                return
            node = child

    def search(self, value: int, max_distance: int) -> list[tuple[int, str]]:
        if max_distance < 0 or self.root is None:
            return []
        found: list[tuple[int, str]] = []
        stack = [self.root]
        while stack:
            node = stack.pop()
            distance = hamming_distance(int(value), node.value)
            if distance <= max_distance:
                found.extend((distance, item) for item in node.items)
            low, high = distance - max_distance, distance + max_distance
            stack.extend(
                child for edge, child in node.children.items()
                if low <= edge <= high
            )
        return found


def _aspect_ratio(row: Mapping) -> float | None:
    width, height = row.get("pixel_width"), row.get("pixel_height")
    if not width or not height:
        return None
    return float(width) / float(height)


def exact_duplicate_pairs(
    rows: Iterable[Mapping], *, max_pairs: int | None = 2001
) -> list[ImagePair]:
    """Return byte-identical pairs. File names and paths are deliberately ignored."""
    by_hash: dict[str, list[str]] = {}
    for row in rows:
        digest = row.get("sha256")
        image_id = row.get("image_id") or row.get("id")
        if digest and image_id:
            by_hash.setdefault(str(digest), []).append(str(image_id))
    pairs = []
    for ids in by_hash.values():
        ids = sorted(set(ids))
        for index, left in enumerate(ids):
            for right in ids[index + 1:]:
                pairs.append(ImagePair(left, right, "byte"))
                if max_pairs is not None and len(pairs) >= max_pairs:
                    return sorted(pairs)
    return sorted(pairs)


def visual_candidate_pairs(
    rows: Iterable[Mapping],
    *,
    phash_threshold: int = 8,
    dhash_threshold: int = 12,
    max_aspect_ratio_delta: float = 0.15,
    max_pairs: int | None = 2001,
) -> list[ImagePair]:
    """Find review candidates, not confirmed duplicates.

    The pHash BK-tree narrows the search; dHash and aspect ratio are secondary
    candidate filters. No transitive grouping is performed. A pair still needs
    full-resolution confirmation before it can become a duplicate group.
    """
    if phash_threshold < 0 or dhash_threshold < 0:
        raise ValueError("hash thresholds must be non-negative")
    if max_aspect_ratio_delta < 0:
        raise ValueError("aspect ratio tolerance must be non-negative")

    valid = []
    tree = BKTree()
    by_id: dict[str, Mapping] = {}
    for row in rows:
        image_id = row.get("image_id") or row.get("id")
        phash, dhash = row.get("phash"), row.get("dhash")
        if image_id is None or phash is None or dhash is None:
            continue
        image_id = str(image_id)
        if image_id in by_id:
            continue
        normalized = dict(row)
        normalized["image_id"] = image_id
        by_id[image_id] = normalized
        tree.add(int(phash), image_id)
        valid.append(normalized)

    pairs: dict[tuple[str, str], ImagePair] = {}
    for row in valid:
        left = row["image_id"]
        left_ratio = _aspect_ratio(row)
        for phash_distance, right in tree.search(
            int(row["phash"]), phash_threshold
        ):
            if right <= left:
                continue
            other = by_id[right]
            dhash_distance = hamming_distance(int(row["dhash"]), int(other["dhash"]))
            if dhash_distance > dhash_threshold:
                continue
            right_ratio = _aspect_ratio(other)
            ratio_delta = None
            if left_ratio is not None and right_ratio is not None:
                ratio_delta = abs(left_ratio - right_ratio) / max(left_ratio, right_ratio)
                if ratio_delta > max_aspect_ratio_delta:
                    continue
            pair = ImagePair(
                left, right, "visual", phash_distance,
                dhash_distance, ratio_delta,
            )
            pairs[(left, right)] = pair
            if max_pairs is not None and len(pairs) >= max_pairs:
                return sorted(pairs.values())
    return sorted(pairs.values())
