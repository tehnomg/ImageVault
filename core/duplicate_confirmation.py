from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np


CONFIRMATION_VERSION = 1


@dataclass(frozen=True)
class ConfirmationResult:
    confirmed: bool
    method: str
    confidence: float
    overlap_fraction: float | None
    inliers: int
    good_matches: int
    reason: str
    version: int = CONFIRMATION_VERSION

    def to_dict(self) -> dict:
        return asdict(self)


def _read_gray(path: Path, max_side: int = 2400) -> np.ndarray:
    data = np.fromfile(str(path), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if image is None or image.size == 0:
        raise ValueError(f"cannot decode image: {path}")
    height, width = image.shape[:2]
    scale = min(1.0, max_side / max(height, width))
    if scale < 1.0:
        image = cv2.resize(
            image, (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    return image


def _ssim_score(left: np.ndarray, right: np.ndarray) -> float:
    """Small dependency-free SSIM implementation using OpenCV primitives."""
    left = left.astype(np.float32)
    right = right.astype(np.float32)
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    mu_left = cv2.GaussianBlur(left, (11, 11), 1.5)
    mu_right = cv2.GaussianBlur(right, (11, 11), 1.5)
    mu_left_sq, mu_right_sq = mu_left * mu_left, mu_right * mu_right
    mu_cross = mu_left * mu_right
    sigma_left = cv2.GaussianBlur(left * left, (11, 11), 1.5) - mu_left_sq
    sigma_right = cv2.GaussianBlur(right * right, (11, 11), 1.5) - mu_right_sq
    sigma_cross = cv2.GaussianBlur(left * right, (11, 11), 1.5) - mu_cross
    numerator = (2 * mu_cross + c1) * (2 * sigma_cross + c2)
    denominator = (mu_left_sq + mu_right_sq + c1) * (sigma_left + sigma_right + c2)
    return float(np.mean(numerator / np.maximum(denominator, 1e-12)))


def _same_frame_confirmation(
    left: np.ndarray, right: np.ndarray, *, min_ssim: float
) -> ConfirmationResult | None:
    h1, w1 = left.shape
    h2, w2 = right.shape
    # SSIM is safe only when the decoded canvases are effectively the same size.
    # Resizes and any crop (including symmetric crops preserving aspect ratio)
    # must go through geometric overlap estimation instead.
    width_delta = abs(w1 - w2) / max(w1, w2)
    height_delta = abs(h1 - h2) / max(h1, h2)
    if max(width_delta, height_delta) > 0.01:
        return None
    ratio1, ratio2 = w1 / h1, w2 / h2
    if abs(ratio1 - ratio2) / max(ratio1, ratio2) > 0.015:
        return None
    target = (512, max(1, round(512 / ((ratio1 + ratio2) / 2))))
    a = cv2.resize(left, target, interpolation=cv2.INTER_AREA)
    b = cv2.resize(right, target, interpolation=cv2.INTER_AREA)
    score = _ssim_score(a, b)
    return ConfirmationResult(
        confirmed=score >= min_ssim,
        method="ssim",
        confidence=max(0.0, min(1.0, score)),
        overlap_fraction=1.0,
        inliers=0,
        good_matches=0,
        reason="same-frame structural similarity" if score >= min_ssim
               else "same-frame structural similarity below threshold",
    )


def _feature_crop_confirmation(
    left: np.ndarray,
    right: np.ndarray,
    *,
    min_overlap: float,
    min_inliers: int,
    min_inlier_ratio: float,
) -> ConfirmationResult:
    detector = cv2.ORB_create(
        nfeatures=6000, scaleFactor=1.2, nlevels=8,
        edgeThreshold=19, fastThreshold=8,
    )
    key_a, desc_a = detector.detectAndCompute(left, None)
    key_b, desc_b = detector.detectAndCompute(right, None)
    if desc_a is None or desc_b is None or len(key_a) < min_inliers or len(key_b) < min_inliers:
        return ConfirmationResult(
            False, "orb-homography", 0.0, None, 0, 0,
            "not enough local features for safe crop confirmation",
        )

    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    raw = matcher.knnMatch(desc_a, desc_b, k=2)
    good = [m for pair in raw if len(pair) == 2
            for m, n in [pair] if m.distance < 0.72 * n.distance]
    if len(good) < min_inliers:
        return ConfirmationResult(
            False, "orb-homography", 0.0, None, 0, len(good),
            "not enough distinctive feature matches",
        )

    points_a = np.float32([key_a[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    points_b = np.float32([key_b[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    homography, mask = cv2.findHomography(
        points_a, points_b, cv2.RANSAC, 3.0, maxIters=3000, confidence=0.995
    )
    if homography is None or mask is None:
        return ConfirmationResult(
            False, "orb-homography", 0.0, None, 0, len(good),
            "geometric alignment could not be estimated",
        )

    inliers = int(mask.ravel().sum())
    inlier_ratio = inliers / len(good)
    if inliers < min_inliers or inlier_ratio < min_inlier_ratio:
        return ConfirmationResult(
            False, "orb-homography", inlier_ratio, None, inliers, len(good),
            "too few geometrically consistent matches",
        )

    ha, wa = left.shape
    hb, wb = right.shape
    corners = np.float32(
        [[0, 0], [wa - 1, 0], [wa - 1, ha - 1], [0, ha - 1]]
    ).reshape(-1, 1, 2)
    projected = cv2.perspectiveTransform(corners, homography).reshape(-1, 2)
    if not np.isfinite(projected).all():
        return ConfirmationResult(
            False, "orb-homography", 0.0, None, inliers, len(good),
            "invalid geometric transform",
        )

    area_a = abs(float(cv2.contourArea(projected.astype(np.float32))))
    area_b = float(wa * 0 + wb * hb)
    target = np.float32([[0, 0], [wb - 1, 0], [wb - 1, hb - 1], [0, hb - 1]])
    try:
        intersection_area, _ = cv2.intersectConvexConvex(
            cv2.convexHull(projected.astype(np.float32)), target
        )
    except cv2.error:
        intersection_area = 0.0

    denominator = max(area_a, area_b)
    overlap = float(intersection_area / denominator) if denominator > 0 else 0.0
    confirmed = overlap >= min_overlap
    confidence = max(0.0, min(1.0, inlier_ratio * overlap))
    return ConfirmationResult(
        confirmed=confirmed,
        method="orb-homography",
        confidence=confidence,
        overlap_fraction=overlap,
        inliers=inliers,
        good_matches=len(good),
        reason=("aligned content overlap is within crop tolerance" if confirmed
                else "too much of the original frame is missing"),
    )


def confirm_visual_duplicate(
    left_path: Path,
    right_path: Path,
    *,
    max_crop_fraction: float = 0.10,
    min_ssim: float = 0.94,
    min_inliers: int = 18,
    min_inlier_ratio: float = 0.45,
) -> ConfirmationResult:
    """Confirm near-identical images; tolerate small edge trims, reject large crops.

    max_crop_fraction is the maximum area lost from the larger aligned frame.
    A 25% crop therefore fails with the default 10% tolerance. Cropped images
    are never automatically grouped from pHash/dHash alone.
    """
    if not 0 <= max_crop_fraction < 0.25:
        raise ValueError("max_crop_fraction must be in [0, 0.25)")
    if not 0 < min_ssim <= 1:
        raise ValueError("min_ssim must be in (0, 1]")
    if min_inliers < 4:
        raise ValueError("min_inliers must be at least 4")

    left = _read_gray(Path(left_path))
    right = _read_gray(Path(right_path))
    same_frame = _same_frame_confirmation(left, right, min_ssim=min_ssim)
    if same_frame is not None and same_frame.confirmed:
        return same_frame

    result = _feature_crop_confirmation(
        left, right,
        min_overlap=1.0 - max_crop_fraction,
        min_inliers=min_inliers,
        min_inlier_ratio=min_inlier_ratio,
    )
    if result.confirmed or same_frame is None:
        return result
    # Keep the more informative failure: feature matching may still establish
    # a crop relationship when same-frame SSIM was inconclusive.
    return result if result.inliers else same_frame
