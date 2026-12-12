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
- `GET /libraries` — registered libraries.
- `GET /status` — active worker, library, PID, port, and URL.
- `GET /pick-folder` — native folder picker for the create/import forms;
  falls back to manual path entry when no dialog is available.
- `POST /libraries` with `{"name":"...","data_dir":"absolute path"}` — create and register a new empty library directory. The endpoint validates that `name` is a non-empty string and `data_dir` is a non-empty absolute path; if the path already exists, it must be an empty directory (not a file or a non-empty directory). It then calls `LibraryRegistry.create()`, which repeats the relevant name/path and directory checks under the registry lock, rejects duplicate names and data directories, creates a missing directory, and atomically registers the library. Relative paths, files, and non-empty directories (including directories containing an existing database) are rejected. The manager does not impose a fixed parent-directory allowlist: choose a dedicated data directory on the intended local volume.
- `POST /libraries/import` with `{"name":"...","data_dir":"absolute path"}` —
  register an existing library directory. Requires an existing directory
  containing `imagevault.db`; nothing is created or modified. This is also how
  a previously detached library is re-registered.
- `POST /libraries/detach` with `{"library_id":"..."}` — remove the library
  from the registry only. Photos, `imagevault.db`, thumbnails, logs and other
  files stay on disk; the name and path become available for re-registration.
  Detaching the active library is rejected (409) until its worker is stopped.
  If the detached library was the last-used one, the most recently used
  remaining library becomes last-used (or none remain).
- `POST /start` with `{"library_id":"..."}` — start a worker if none is active.
- `POST /switch` with `{"library_id":"..."}` — stop the current worker, wait for
  its process to exit, then start the selected library.
- `POST /stop` — stop the current worker.

The API binds only to loopback and rejects requests whose Host or Origin points
outside loopback. Requests without an Origin header (for example, local CLI
clients such as curl) are accepted when the Host header is loopback. It supports
CORS only for loopback browser origins so the
ImageVault UI (served by the worker on its own port) can call the manager at
port 8764. It is not a LAN control endpoint.

The manager UI (`http://127.0.0.1:8764/`) is the primary library-management
scenario: it lists registered libraries with the active one marked, offers
«Открыть библиотеку» and «Вернуться в галерею», detaches the selected library
(with a confirmation that files are kept), and creates or imports libraries
with a native folder picker. The list refreshes automatically.

In the worker UI, the top bar shows the active library. The «Менеджер
библиотек» button opens the manager UI in a new tab regardless of the worker
state (the manager root route never redirects away while the manager itself is
reachable). The quick-switch overlay remains for switching only; the library
chip, «Создать библиотеку» and detach/re-register flows live in the manager.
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
