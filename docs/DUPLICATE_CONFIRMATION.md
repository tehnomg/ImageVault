# Full-resolution duplicate confirmation

This stage consumes perceptual-hash candidates from one explicitly registered root
and reads only the original files belonging to those candidate pairs. Original files
are decoded directly; the comparison raster is normalized and capped at 2400 pixels
on the longest side to bound CPU and memory. It does not
rescan the root, create transitive groups, move files, or delete anything.

## Workflow

1. Run the root fingerprint job first: `POST /api/roots/{root_id}/fingerprints`.
2. Queue full-resolution confirmation: `POST /api/roots/{root_id}/duplicate-confirmations`.
3. Poll the returned job through `GET /api/jobs/{job_id}`.
4. Review pairwise evidence through `GET /api/duplicates/candidates`.

The confirmation job scopes candidate generation to the selected root, rechecks
both source SHA-256 values before and after image comparison, and stores each
ordered pair independently. A changed source invalidates its derived confirmation
and fingerprint. A~B and B~C never imply A~C.

## Comparison policy

- Same-size canvases use SSIM after normalization to a common preview size.
- Resized images and crops use ORB feature correspondences plus a RANSAC homography.
- The overlap fraction is measured against the larger aligned frame. The default
  allows at most 10% area loss. A crop removing about 25% of the image is treated
  as a new image.
- Feature-poor images are marked uncertain rather than accepted as duplicates.
- Every stored result includes source hashes, algorithm version, method, confidence,
  overlap, inlier counts, and a reason.

The 10% threshold is an initial policy, not a universal truth. It must be validated
against real collection examples before duplicate review or group-building relies on it.
No automatic deletion or quarantine action is performed by this module.
