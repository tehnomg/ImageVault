# Duplicate candidate generation

The duplicate pipeline is intentionally staged:

1. SHA-256 groups byte-identical files, including renamed copies.
2. Decoded-pixel hashes can identify equal pixels despite metadata/container changes.
3. pHash BK-tree lookup narrows visual candidates; dHash and aspect-ratio checks reduce noise.
4. A later full-resolution confirmation stage decides whether a candidate is a duplicate.
5. The UI presents pairwise evidence for explicit user review.

`visual_candidate_pairs` returns pairs, not connected components. A~B and B~C do not
automatically imply A~C. It does not create duplicate groups and never deletes files.

Important limitation: pHash/dHash are candidate filters, not proof. A crop can still
be close to its source under perceptual hashing, including a crop that preserves the
same aspect ratio. Therefore no pair is labelled a confirmed duplicate at this stage.
The next confirmation module must compare aligned full-resolution content and reject
partial-frame matches; crop matching is not a feature.
