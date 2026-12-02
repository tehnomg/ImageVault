# Full-resolution duplicate confirmation

This stage consumes candidates from the perceptual-hash index and checks the originals.
It does not scan the catalog and does not create/delete duplicate groups.

- Same-frame files are compared using SSIM after normalization to a common preview size.
- Small edge trims are checked with ORB feature correspondences and a RANSAC homography.
- The overlap fraction is measured against the larger aligned frame. The default allows
  at most 10% area loss. A 25% crop is therefore a new image.
- Feature-poor images may return a negative/uncertain result rather than a false positive.
- Every result carries method, confidence, overlap, inlier counts and a reason.

The 10% threshold is an initial configurable policy. It must be validated on the user's
real-world examples before the confirmation result is used to create persistent groups.
