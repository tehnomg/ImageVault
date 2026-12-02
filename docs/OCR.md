# OCR workflow

ImageVault uses an optional local Tesseract installation. No OCR model is downloaded
or started by ImageVault, and the original image is never modified.

## Setup

1. Install Tesseract OCR for Windows and the required language data.
2. Ensure `tesseract.exe` is on PATH, or set `tesseract_cmd` in
   `data/config.json` to its full path.
3. Set `ocr_languages` to installed language codes joined by `+`, for example
   `rus+eng`. The default is Russian plus English.
4. Check `GET /api/ocr/status` before queueing work.

Tesseract is an external executable; the Python requirements do not install it.
The adapter normalizes EXIF orientation and converts a temporary copy to PNG before
recognition. The temporary file is removed after each image. The OCR analysis uses the
Tesseract engine configured by the user; ImageVault does not manage its installation.

## API

- `POST /api/ocr/images` with `{"image_ids":["..."]}` queues selected images
  (up to 500 per job).
- `POST /api/roots/{root_id}/ocr` queues all readable images under one registered root.
- `GET /api/jobs/{job_id}` reports progress and counts.
- `GET /api/ocr/search?q=...` searches completed OCR text through SQLite FTS5.
- `POST /api/ocr/export` with the same `image_ids` body downloads selected OCR text as UTF-8 plain text.

OCR runs in cancellable background jobs. A result stores engine/version, languages,
confidence, source SHA-256 and status. Re-running the same engine/version/language on
an unchanged source reuses the stored result. A changed source invalidates derived
results and fingerprints. OCR full-text search verifies the current SHA-256 for online
sources; cached results for offline volumes remain available but are marked unverified.

The initial adapter is Tesseract. The storage and service layer remain independent
of the OCR engine so another local OCR backend can be added without changing the
database contract. No automatic file deletion or modification occurs.
