# Library process manager

The process manager is a separate, loopback-only supervisor. It owns at most one
ImageVault worker and starts that worker with the selected registered library's
existing `data_dir`.

## Start the manager

From the ImageVault project directory and its active Python environment:

```powershell
python -m launcher.manager
```

The manager listens on `http://127.0.0.1:8764`. It attempts to restore the
registry's last-used library at startup. If that library's disk is unavailable
or its worker cannot start, the manager remains available so another library
can be selected.

## Local manager API

- `GET /health` — manager health.
- `GET /libraries` — registered libraries.
- `GET /status` — active worker, library, PID, port, and URL.
- `POST /libraries` with `{"name":"...","data_dir":"absolute path"}` — create and register a new empty library directory. The endpoint validates that `name` is a non-empty string and `data_dir` is a non-empty absolute path; if the path already exists, it must be an empty directory (not a file or a non-empty directory). It then calls `LibraryRegistry.create()`, which repeats the relevant name/path and directory checks under the registry lock, rejects duplicate names and data directories, creates a missing directory, and atomically registers the library. Relative paths, files, and non-empty directories (including directories containing an existing database) are rejected. The manager does not impose a fixed parent-directory allowlist: choose a dedicated data directory on the intended local volume.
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

Open the manager home page at `http://127.0.0.1:8764/`. If a worker is active,
the manager redirects to its UI. If no worker could be restored (for example,
the last-used disk is offline), a small recovery page lets you select another
registered library or create a new one and start it.

In the worker UI, the top bar shows the active library. Selecting another
library performs a sequential switch; **New library** creates an empty
directory and switches to it. If the manager is not running, a worker opened
directly remains usable, but library controls are disabled. The UI indicates
that it is running in single-library mode and shows the command
`python -m launcher.manager` in the control's tooltip.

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
