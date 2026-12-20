# Library process manager

The process manager is a separate, loopback-only supervisor. It owns at most one
ImageVault worker and starts that worker with the selected registered library's
existing `data_dir`.

## Start the manager

From the ImageVault project directory and its active Python environment:

```powershell
python -m launcher.manager
```

The manager listens on `http://127.0.0.1:8764`. It is a single instance:

1. The port is probed first. If another ImageVault manager answers `/health`
   there, the second launch attaches to it: it opens the browser at the active
   library (`/gallery`) or at the manager UI and exits.
2. Otherwise it takes an exclusive OS lock (`manager.lock` in the registry
   directory, released automatically when the owning process dies).
3. Only then does it bind the port with `SO_EXCLUSIVEADDRUSE`, so a second
   manager can never silently share 8764. A foreign (non-ImageVault) process
   on the port produces a clear "port occupied" error instead of a hang.

There is a brief window in step 2→3: the first manager holds the lock while it
restores the last-used library, before the port is open. A second launch that
falls inside this window finds the lock held but `/health` not yet answering,
so it does not report a false failure. It waits (bounded, `MANAGER_JOIN_WAIT_SECONDS`)
for `/health` to appear, then attaches and exits normally; it never starts a
second worker and never steals or removes the first manager's lock. If the
owner is alive but the port never opens within the timeout, it reports a clear
diagnostic naming the owner pid and the cause.

It attempts to restore the registry's last-used library at startup and opens
the browser at that library's gallery. If the registry is empty (first run) or
the last-used library cannot start (disk offline, database lock conflict), the
manager still starts and opens its own UI with a clear reason, so another
library can be selected.

## Routes

- `GET /` — always the manager UI, even while a worker is running. The manager
  has a stable address; the gallery is not served from its root.
- `GET /gallery` — redirects (303) to the active worker, or shows a small page
  explaining that no library is open with a link back to the manager.
- `GET /health` — manager health: `{"ok": true, "service": "imagevault-manager", "pid": ...}`.
  The `service` marker is what distinguishes a live manager from any other
  local HTTP service on the port.
- `GET /libraries` — registered libraries; the response also carries `home_dir`,
  the standard library home container (see «Library home directory» below).
- `GET /libraries/size?library_id=...` — size-metric snapshot for one library
  (size metrics, stages 1–2). The response is memory-only — it never touches
  the filesystem — and is safe for the regular UI poll. All four metrics
  share one block shape: `{"db": …, "thumbnails": …, "source": …,
  "full": …}`, each block `{"state", "cached", "running", "last_attempt"}`.
  - `db` — the stage-1 synchronous SQLite stat (see `POST /libraries/size/db`).
  - `source` — the logical size of the registered originals: the manager
    reads the catalog (images + videos joined with volumes) through a
    strictly read-only SQLite connection and stats each concrete file.
    `cached` carries `bytes_total`, `files_count`, `missing_count`,
    `errors_count`, a capped `errors` list and `unavailable_volumes`.
  - `thumbnails` — the thumbnails component of the data_dir walk.
  - `full` — source + service volume with duplicate control:
    `bytes_total = source_bytes + service_bytes`, where the service side
    (the whole `data_dir` walk: database, WAL/SHM, thumbnails, backups,
    logs, anything else) already excludes files counted in the source
    category; `duplicates` reports what was excluded, `components` breaks
    the service volume into `database | thumbnails | backups | logs |
    other`. Sizes are logical file sizes (`st_size`), not guaranteed
    on-disk usage; rounding happens only in the UI.
  - `state` is one of `not_computed | ok | partial | stale | error |
    running`, with a fixed priority: an active background task (`running`)
    wins over cached data; a fresh result with per-file errors is
    `partial` and is never presented as fully accurate `ok`. `cached`
    carries the last successful result with its `computed_at` (the time of
    that measurement, not of the last attempt) and a `stale` flag;
    `last_attempt` describes the most recent attempt (`complete | partial
    | failed | cancelled`). A cancelled computation keeps the previous
    successful results valid (not zeroed, not marked stale).
- `GET /status` — active worker, library, PID, port, and URL.
- `GET /pick-folder` — native folder picker for the create/import forms;
  falls back to manual path entry when no dialog is available.
- `POST /libraries` with `{"name":"...","data_dir":"absolute path"}` — create and register a new empty library directory. The endpoint validates that `name` is a non-empty string and `data_dir` is a non-empty absolute path; if the path already exists, it must be an empty directory (not a file or a non-empty directory). It then calls `LibraryRegistry.create()`, which repeats the relevant name/path and directory checks under the registry lock, rejects duplicate names and data directories, creates a missing directory, and atomically registers the library. Relative paths, files, and non-empty directories (including directories containing an existing database) are rejected (409). The location is additionally validated against the standard library home container (see below): the container itself is rejected, and a library inside the container must be its immediate child. Any location outside the container is allowed. The manager UI pre-fills the creation path from the library name inside the home directory; the user may replace it with any valid path via manual entry or the folder picker.
- `POST /libraries/import` with `{"name":"...","data_dir":"absolute path"}` —
  register an existing library directory. Requires an existing directory
  containing `imagevault.db`; nothing is created or modified. The same
  home-container location rules apply. This is also how a previously
  detached or unregistered library is re-registered.
- `POST /libraries/detach` with `{"library_id":"..."}` — legacy detach: the
  library is marked detached; its registry entry and files stay on disk. The
  manager UI still offers «Отключить от ImageVault» for this. An active
  library's owned worker is stopped first; a failed stop aborts the operation
  with the state untouched.
- `POST /libraries/unregister` with `{"library_id":"..."}` — remove the registry
  entry (PR #60). Photos, `imagevault.db`, thumbnails, logs and other files
  stay on disk; the library can be re-registered later through
  `/libraries/import`. An active library's owned worker is stopped first; a
  failed stop aborts the operation with the registry untouched. Foreign
  processes are never terminated. If the unregistered library was the
  last-used one, the most recently used remaining library becomes last-used
  (or none remain).
- `POST /libraries/open-folder` with `{"library_id":"...","confirm_name":"..."}` —
  reveal-and-delete handoff (PR #60, **Windows only**). Fixed order:
  1. Validation: `confirm_name` must equal the library name exactly (no
     normalisation; surrounding whitespace counts as a mismatch), and the
     path is taken exclusively from the trusted registry record — the client
     never supplies it. Safety/eligibility checks then run (drive root, home
     directory, the `ImageVault.lib` container itself, ancestors of other
     registered libraries, symlink/junction components, non-empty directories
     without `imagevault.db`). A safety refusal is 422 with `kind: "safety"`.
  2. The worker this manager owns is stopped; a failed stop aborts.
  3. Fail-closed DB lock check on `<data_dir>/imagevault.db.lock`: a live
     foreign owner refuses the whole action and surfaces its pid; an
     unreadable/empty/invalid lock or an undecidable process state also
     refuses (409 with diagnostics); a dead or missing lock allows proceeding.
  4. The folder is opened in Windows Explorer with the folder selected
     (`explorer.exe /select,"<path>"`). ImageVault deletes nothing and keeps
     the registry entry.
  On POSIX the endpoint fails with a clear "Windows only" error without
  launching any file manager. After the user removes the folder through the
  Recycle Bin, the registry entry is removed separately with
  `/libraries/unregister`.
- `POST /libraries/size/db` with `{"library_id":"..."}` — synchronous
  measurement of the library database (size metrics, stage 1). The manager
  never opens `imagevault.db`; it stats exactly the three SQLite files at
  the library root: `imagevault.db`, `imagevault.db-wal` and
  `imagevault.db-shm` (exact name match — `imagevault.db.backup` and other
  lookalikes are not database files). Stats use `lstat` and never follow
  symlinks/reparse points: the size of an external target never enters the
  metric, and a link entry — or a directory named like a db file — counts
  as "not a database file" (for the main file it triggers the missing-db
  diagnostic). The library root itself is checked with `lstat` + reparse
  check before descending: a symlinked or junctioned `data_dir` is refused
  (failed attempt with a diagnostic) so the walk never counts files
  outside the library through the root link. Missing `-wal`/`-shm` count as zero
  (the normal case when SQLite did not create them); a missing
  `imagevault.db` is reported as a failed attempt with a diagnostic that
  says the database has not been created yet or the directory is
  inaccessible — never as a zero size. Access errors and an unavailable
  directory also fail the attempt without zeroing. A failed attempt keeps
  the previous successful result and marks it `stale`; `computed_at` always
  refers to the last successful measurement. Concurrent measurements of the
  same library are ordered by a per-library request generation: before
  writing, a request checks that its generation is still the current one
  for its library, so a stale request never changes the cache or the last
  attempt — even while a newer request is still in flight; measurements of
  different libraries never compete. While the
  library is locked by `open_folder`/`unregister` (stage 2), measurement
  returns 409 with `kind: "size_locked"`; the lock check and the
  generation assignment happen in one critical section under the service
  lock, so a measurement can never register for a library locked between
  the two steps.
- `POST /libraries/size/full` with `{"library_id":"..."}` — start the background source+full recomputation (size metrics, stage 2). Nothing lengthy runs in the request: the computation is registered (one task slot per library — a second request while running changes nothing and gets the current `running` block) and the result is read from the memory-only `GET /libraries/size`. The computation: (1) reads the catalog through a strictly read-only SQLite connection (`mode=ro`; the manager never writes to `imagevault.db`) and stats every registered original (images + videos) at its concrete anchor+relative path — no directory scans of the volumes; missing files count in `missing_files` only; per-file access errors are collected (capped list, true `errors_count`) and never abort the computation; (2) walks the whole library `data_dir` with `lstat` (symlinks/reparse points excluded, never followed) and sums every real file into the service volume, partitioned into `database | thumbnails | backups | logs | other` — no extension filter, so new service file types are counted automatically; (3) applies duplicate control: a file whose canonical (absolute, case-normalised) path is already counted as a source original — an original registered inside `data_dir` — is counted once and attributed to the source category; the service side reports it under `duplicates`; (4) writes the linked `source`, `thumbnails` and `full` results under the same per-library generation guard as stage 1; a failed attempt keeps the previous results and marks them `stale`; a cancelled computation (library lock, explicit cancel) keeps the previous results valid and records `last_attempt: cancelled`. The manager also recomputes automatically after a completed library scan while its worker runs (job-queue polling); the first observation only seeds the seen-set, so manager start never triggers a recomputation storm. `open_folder`/`unregister` lock the library for size work and cancel a running computation.
- `POST /start` with `{"library_id":"..."}` — start a worker if none is active.
- `POST /switch` with `{"library_id":"..."}` — stop the current worker, wait for
  its process to exit, then start the selected library.
- `POST /stop` — stop the current worker.

Error mapping: safety refusals are 422 (`kind: "safety"`); `ManagerError`,
`ValueError` and `OSError` are 409 with the message; a library locked for
size measurement returns 409 with `kind: "size_locked"`.

## Library home directory

Since PR #59 libraries have a standard home container:

- Windows: `%USERPROFILE%\ImageVault.lib`;
- POSIX: `~/.imagevault-lib`;
- override: `IMAGEVAULT_LIBRARY_HOME` (must be an absolute path).

Rules (validated server-side on both create and import; client input is not
trusted):

- the container itself is not a library (409);
- a library inside the container must be its immediate child — exactly one
  level of nesting (409);
- any location outside the container is allowed: the home directory is a
  default suggestion, not a mandatory place.

`GET /libraries` returns `home_dir`; the manager UI auto-fills the new-library
path from the name inside the home directory, and the user can pick any other
valid location via manual entry or the folder picker.

The API binds only to loopback and rejects requests whose Host or Origin points
outside loopback. Requests without an Origin header (for example, local CLI
clients such as curl) are accepted when the Host header is loopback. It supports
CORS only for loopback browser origins so the
ImageVault UI (served by the worker on its own port) can call the manager at
port 8764. It is not a LAN control endpoint.

The manager UI (`http://127.0.0.1:8764/`) is the primary library-management
scenario: it lists registered libraries with the active one marked, offers
«Открыть библиотеку» and «Вернуться в галерею», and creates or imports
libraries with a native folder picker — the creation path is pre-filled
inside the standard home container and can be replaced with any valid
location. The selected library can be managed with three danger actions:

- «Отключить от ImageVault» — legacy detach: the registry entry stays and the
  library is marked detached;
- «Убрать из реестра» — remove the registry entry; all files stay on disk and
  the library can be re-imported later;
- «Удалить с диска» — type the exact library name for confirmation, and the
  manager stops that library's worker and opens its folder in Windows
  Explorer. ImageVault deletes nothing: the user removes the folder
  themselves (the Recycle Bin keeps it restorable), then unregisters the
  entry separately. Windows only — on POSIX the action returns a clear error.

The list refreshes automatically.

In the worker UI, the top bar shows the active library. The «Менеджер
библиотек» button opens the manager UI in a new tab regardless of the worker
state (the manager root route never redirects away while the manager itself is
reachable). The quick-switch overlay remains for switching only; the library
chip, «Создать библиотеку» and the unregister/import flows live in the manager.
If the manager is not running, a worker opened directly remains usable, but
library controls are disabled and the control explains why.

## Worker failure diagnostics

Worker stderr is captured to `<data_dir>/logs/worker-stderr.log` instead of
being discarded. Exit code 0 is not treated as success: uvicorn can exit 0
even when the application lifespan fails. When a managed worker dies during
startup, the manager:

- reads the owner pid from `imagevault.db.lock` and checks that the owner is
  still alive; a live owner produces a "library already open by another
  ImageVault process (pid N)" message instead of a generic failure;
- distinguishes a plain non-zero failure from the confusing exit-code-0 case;
- appends the tail of the captured worker stderr to the manager's error.

A worker that fails its lifespan with a database lock conflict exits with code
70; a successful worker exit is 0 only after a clean shutdown request.

## Ownership and failure behavior

The manager does not probe and release the database lock. The worker acquires
the existing `DatabaseProcessLock` in its FastAPI lifespan before SQLite
initialization. A competing worker therefore fails at the authoritative lock
acquisition point.

A switch is strictly sequential: the manager requests authenticated worker
shutdown, waits for process exit, and only then launches the next worker. If
graceful shutdown times out, it escalates to process termination and waits
again. If the process still exists, the switch is aborted and the manager keeps
the process handle; it will not launch another worker.

Missing library directories are treated as unavailable. A non-empty directory
without `imagevault.db` is treated as incomplete rather than silently adopted
as a new empty catalog. A genuinely empty directory is allowed for a newly
created library.

The manager currently controls only workers it launched during its own
lifetime. An independently launched ImageVault process is still protected by
the database OS lock, but automatic discovery/opening of that process is a
follow-up integration task.

## Timeouts and diagnostics

The current manager defaults are:
- Worker startup/readiness: up to 20 seconds.
- Graceful worker shutdown: up to 30 seconds.
- Each forced-stop wait after terminate/kill: up to 5 seconds.

These are implementation defaults, not a guarantee that every switch completes within a fixed wall-clock duration: process creation, OS scheduling and repeated escalation can add time. If startup or shutdown fails, inspect the manager console output and the selected worker's log directory under its `data_dir` (when the worker got far enough to initialize logging). The manager logs worker start/stop events and errors; worker logs contain application-side diagnostics.
