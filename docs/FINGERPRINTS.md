# Fingerprint module

The first duplicate-detection module computes and caches:
- SHA-256 for byte-identical files (including renamed copies);
- normalized decoded-pixel SHA-256 for identical pixels across metadata/format wrappers;
- pHash and dHash for candidate discovery across recompression and format conversion.

EXIF orientation is normalized before visual hashes. Animated files use frame 1, matching
thumbnail behavior. Cropping is not normalized or compensated for: crop matching is out
of scope and cropped images remain independent catalog items.

This module does not declare duplicate groups or delete files. Similarity thresholds,
candidate generation, pairwise evidence and review workflow belong to the next module.
Derived results must be revalidated against the source SHA-256 before database commit.
