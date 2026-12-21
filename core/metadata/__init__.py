"""ImageVault metadata infrastructure (Architecture Specification v1.0 §3).

Stage A1 provides the foundations only: raw-bytes storage with SHA-256
provenance (``store``), parsing limits (``limits``), and the repository
CRUD for sources/projections/conflicts in ``database/repository.py``.
Format parsers and normalization arrive with stage B.
"""