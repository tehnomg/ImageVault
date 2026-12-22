from __future__ import annotations
import argparse, logging, secrets, sys
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from config import Config, WEB_DIR, load_config
from core.auth import AuthService
from core.errors import ServiceError, HTTP_CODES
from core.job_manager import JobManager
from core.process_lock import DatabaseProcessLock, lock_owner_pid
from database.db import Database
from services.catalog import CatalogService
from services.scan_pipeline import run_scan_with_auto_embeddings
from api import routes_auth, routes_volumes, routes_images, routes_jobs, routes_duplicates, routes_ocr, routes_embeddings, routes_system, routes_gallery, routes_sample, routes_videos

log = logging.getLogger("imagevault.app")
# Keep ownership locks alive if a worker cannot stop cleanly; OS releases them at process exit.
_RETAINED_DATABASE_LOCKS = []
AUTH_EXEMPT = {"/api/auth/login", "/api/auth/logout", "/api/auth/status"}
# Non-zero, distinct exit code: lifespan startup failed (lock conflict, missing
# data directory, or a genuine startup error). See the lifespan handler.
STARTUP_ERROR_EXIT_CODE = 70

def setup_logging(cfg: Config):
    logger = logging.getLogger("imagevault")
    if logger.handlers:
        return
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(cfg.logs_dir / "imagevault.log", maxBytes=5 * 1024 * 1024, backupCount=4, encoding="utf-8")
    sh = logging.StreamHandler()
    for h in (fh, sh):
        h.setFormatter(fmt)
        logger.addHandler(h)

def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    cfg.validate()
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg)
    db = Database(cfg.db_path)
    jm = JobManager(db, workers=cfg.workers)
    catalog = CatalogService(db, cfg)
    auth = AuthService(db, cfg)
    jm.register("scan_root", lambda payload, ctx: run_scan_with_auto_embeddings(catalog, payload, ctx))
    jm.register("thumbnail", catalog.run_thumbnail)
    jm.register("fingerprint_root", catalog.run_fingerprint_root)
    jm.register("confirm_duplicates_root", catalog.run_duplicate_confirmation_root)
    jm.register("ocr_images", catalog.run_ocr_images)
    jm.register("ocr_root", catalog.run_ocr_images)
    jm.register("embedding_images", catalog.run_embedding_images)
    jm.register("embedding_root", catalog.run_embedding_images)
    jm.register("video_probe_root", catalog.run_video_probe_root)
    jm.register("video_poster_root", catalog.run_video_poster_root)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Acquire ownership before touching SQLite: schema bootstrap and
        # stale-job recovery must never race another process using this database.
        lock = DatabaseProcessLock(cfg.db_path)
        try:
            lock.acquire()
        except Exception as exc:
            # Uvicorn swallows lifespan startup failures and exits with code 0,
            # so record the reason on app.state: main() turns it into a non-zero
            # exit code, and the manager shows the diagnostic to the user.
            owner = lock_owner_pid(cfg.db_path.with_name(cfg.db_path.name + ".lock"))
            owner_info = f" (блокировку держит процесс pid {owner})" if owner is not None else ""
            app.state.startup_error = exc
            log.error("ImageVault worker failed to start: %s%s", exc, owner_info)
            request_shutdown = getattr(app.state, "request_shutdown", None)
            if callable(request_shutdown):
                request_shutdown()
            raise
        try:
            db.init()
            jm.start()
            log.info("ImageVault started (data_dir=%s)", cfg.data_dir)
            yield
        except Exception as exc:
            # Also record startup-phase failures (e.g. an unavailable data
            # directory breaking db.init) so main() can exit non-zero.
            if getattr(app.state, "startup_error", None) is None:
                app.state.startup_error = exc
                log.error("ImageVault worker failed during startup: %s", exc)
            raise
        finally:
            workers_stopped = jm.stop()
            if workers_stopped:
                lock.release()
            else:
                # A handler may still be mutating the DB. Keep a strong reference
                # so the lock file is not closed before this process exits.
                _RETAINED_DATABASE_LOCKS.append(lock)
                log.critical(
                    "ImageVault worker did not stop; database lock retained until process exit "
                    "(data_dir=%s)", cfg.data_dir,
                )

    app = FastAPI(title="ImageVault", version="0.2.0", lifespan=lifespan,
                  docs_url=None if cfg.auth_token else "/docs")
    app.state.cfg, app.state.db, app.state.jobs = cfg, db, jm
    app.state.catalog, app.state.auth = catalog, auth

    @app.exception_handler(ServiceError)
    async def service_error_handler(request: Request, exc: ServiceError):
        return JSONResponse({"error": exc.code, "message": exc.message},
                            status_code=HTTP_CODES.get(exc.code, 400))

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if cfg.auth_token and path.startswith("/api") and path not in AUTH_EXEMPT:
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.url.netloc:
                return JSONResponse({"error": "forbidden_origin"}, status_code=403)
            if not auth.request_authorized(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    for r in (routes_auth.router, routes_volumes.router,
              routes_images.router, routes_jobs.router, routes_duplicates.router, routes_ocr.router, routes_embeddings.router, routes_system.router, routes_gallery.router, routes_sample.router, routes_videos.router):
        app.include_router(r)

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app

def main():
    parser = argparse.ArgumentParser(description="ImageVault — local media catalog")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="directory for this instance database, thumbnails, logs, and config")
    parser.add_argument("--show-token", action="store_true",
                        help="print access token to console and exit")
    args = parser.parse_args()
    cfg = load_config(args.data_dir)
    if args.show_token:
        print(cfg.auth_token or "auth token is not set (localhost mode)")
        return
    if args.host: cfg.host = args.host
    if args.port: cfg.port = args.port
    if cfg.host not in ("127.0.0.1", "localhost", "::1") and not cfg.auth_token:
        cfg.auth_token = secrets.token_urlsafe(32)
        cfg.save()
        print("\n[ImageVault] LAN mode. Access token (console only, never logged):")
        print("  " + cfg.auth_token)
        print("  Enter it in the browser login form. Token is NOT passed via URL.\n")
    print(f"[ImageVault] http://{cfg.host}:{cfg.port}/")
    application = create_app(cfg)
    server = uvicorn.Server(uvicorn.Config(application, host=cfg.host, port=cfg.port, log_level="info"))
    application.state.request_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()
    # Uvicorn exits with code 0 even when lifespan startup failed. Surface the
    # failure so supervisors (the library manager, scripts) can see it.
    if getattr(application.state, "startup_error", None) is not None:
        sys.exit(STARTUP_ERROR_EXIT_CODE)

if __name__ == "__main__":
    main()
