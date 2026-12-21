"""Parsing/storage limits for metadata sources (audit v2 D4, D9; spec §3.2, §7).

The 256 KiB inline threshold is internal and not user-configurable: raws of
at most INLINE_THRESHOLD_BYTES are stored as BLOBs in SQLite, larger raws go
to content-addressed files under ``data_dir/metadata_blobs/``.
"""

INLINE_THRESHOLD_BYTES = 256 * 1024      # spec §3.2: <= inline BLOB, > file
MAX_RAW_SIZE_BYTES = 16 * 1024 * 1024    # safety cap for a single raw source
MAX_JSON_DEPTH = 8                       # nested-JSON parsing depth cap
MAX_ZTXT_DECOMPRESSED_BYTES = 4 * 1024 * 1024  # PNG zTXt decompression cap
MAX_XMP_BYTES = 1 * 1024 * 1024          # XMP packet cap before XML parsing