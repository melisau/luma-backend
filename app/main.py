import asyncio
from starlette.concurrency import run_in_threadpool
from app.api.event_access import router as access_router, require_event_access
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import mimetypes
import uuid
import time

from fastapi import FastAPI, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.event_data import router as event_data_router
from app.api.events import router as events_router
from app.api.accounts import router as accounts_router
from app.api.admin_events import router as admin_events_router
from app.api.photos import router as photos_router
from app.core.config import get_settings
from app.core.security import generate_event_token, hash_password, mask_token
from app.db import database as db_module
from app.db.database import init_db
from app.db.models import AdminUser, Event

logger = logging.getLogger(__name__)
# Some OS mime tables lack these; static files would otherwise go out as octet-stream.
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")
if get_settings().sentry_dsn:
    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=get_settings().sentry_dsn, environment=get_settings().environment, send_default_pii=False
        )
    except ImportError:
        logger.warning("SENTRY_DSN ayarlı ancak sentry-sdk kurulu değil")

# Same rules as luma-frontend/_headers; keep them in sync.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "font-src 'self'",
        "img-src 'self' data: blob: https:",
        "media-src 'self' data: blob: https:",
        "connect-src 'self' https:",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "object-src 'none'",
    ]
)
PAGE_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
STATIC_CACHE = {
    "/assets/": "public, max-age=2592000",
    "/css/": "public, max-age=86400",
    "/js/": "public, max-age=86400",
}
EDITOR_HEADERS = {
    "X-Robots-Tag": "noindex, nofollow, noimageindex",
    "Cache-Control": "private, no-cache",
}


def site_headers(path: str) -> dict[str, str]:
    """Security and cache headers for the pages and files the backend serves."""
    for prefix, cache in STATIC_CACHE.items():
        if path.startswith(prefix):
            return {"Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
    if path.startswith("/api/"):
        return {}
    headers = dict(PAGE_HEADERS)
    if path == "/app.html":
        headers.update(EDITOR_HEADERS)
    elif not path.startswith("/e/"):
        headers["Cache-Control"] = "no-cache"
    return headers


PRIVATE_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex, nofollow, noimageindex",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def seed_database() -> None:
    settings = get_settings()
    if not settings.admin_password:
        raise RuntimeError("Yerel seed için ADMIN_PASSWORD ayarlanmalı.")
    db: Session = db_module.SessionLocal()
    try:
        admin = db.query(AdminUser).filter(AdminUser.email == settings.admin_email.lower()).one_or_none()
        if not admin:
            admin = AdminUser(
                email=settings.admin_email.lower(),
                password_hash=hash_password(settings.admin_password.get_secret_value()),
            )
            db.add(admin)
            db.flush()

        if not db.query(Event).filter(Event.admin_id == admin.id).first():
            token = settings.seed_event_token or generate_event_token()
            db.add(
                Event(
                    admin_id=admin.id,
                    name=settings.seed_event_name,
                    slug="ornek-etkinlik",
                    private_token=token,
                    event_date=datetime(2026, 9, 6, 15, 30, tzinfo=timezone.utc),
                )
            )
            db.commit()
            logger.info("Seed event created with token prefix %s", mask_token(token))
        else:
            db.commit()
    finally:
        db.close()


def mount_frontend(app: FastAPI, frontend_dir) -> None:
    @app.get("/e/{event_token}")
    def public_invitation(event_token: str):
        return FileResponse(frontend_dir / "app.html", headers=PRIVATE_HEADERS)

    @app.get("/e/{event_token}/upload")
    def public_upload_invitation(event_token: str):
        return FileResponse(frontend_dir / "app.html", headers=PRIVATE_HEADERS)

    @app.get("/e/{event_token}/slayt")
    def public_slideshow_page(event_token: str):
        return FileResponse(frontend_dir / "slideshow.html", headers=PRIVATE_HEADERS)

    @app.get("/app.html")
    def invitation_editor():
        return FileResponse(frontend_dir / "app.html")

    @app.get("/landing.html")
    def landing_alias():
        return FileResponse(frontend_dir / "index.html")

    # Legal pages: /gizlilik, /aydinlatma, /kosullar
    for slug in ("gizlilik", "aydinlatma", "kosullar"):

        def legal_page(_slug: str = slug):
            return FileResponse(frontend_dir / f"{_slug}.html")

        app.add_api_route(f"/{slug}", legal_page, methods=["GET"], include_in_schema=False)

    @app.get("/")
    def landing_page():
        return FileResponse(frontend_dir / "index.html")

    app.mount("/assets", StaticFiles(directory=frontend_dir / "assets"), name="assets")
    app.mount("/css", StaticFiles(directory=frontend_dir / "css"), name="css")
    app.mount("/js", StaticFiles(directory=frontend_dir / "js"), name="js")
    logger.info("Frontend served from %s", frontend_dir)


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings().validate_production()
    init_db()
    if get_settings().environment != "production" and get_settings().bootstrap_admin_enabled:
        seed_database()

    async def cleanup_loop():
        from app.services.memory_retention import purge_expired_memories

        while True:
            try:
                result = await run_in_threadpool(purge_expired_memories)
                if any(result.values()):
                    logger.info("Expired memories removed: %s", result)
            except Exception:
                logger.exception("Memory cleanup cycle failed; will retry")
            await asyncio.sleep(max(60, get_settings().memory_cleanup_interval_seconds))

    async def reminder_loop():
        from app.services.reminder_service import send_due_reminders

        while True:
            try:
                await run_in_threadpool(send_due_reminders)
            except Exception:
                logger.exception("RSVP reminder cycle failed; will retry")
            await asyncio.sleep(60)

    task = asyncio.create_task(cleanup_loop()) if get_settings().memory_cleanup_enabled else None
    reminder_task = asyncio.create_task(reminder_loop())
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        reminder_task.cancel()
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Liora Planner API", version="0.2.0", lifespan=lifespan)
settings = get_settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Event-Token", "X-Upload-Key"],
)

app.include_router(events_router, prefix="/api", dependencies=[Depends(require_event_access)])
app.include_router(photos_router, prefix="/api", dependencies=[Depends(require_event_access)])
app.include_router(accounts_router, prefix="/api", dependencies=[Depends(require_event_access)])
app.include_router(admin_events_router, prefix="/api", dependencies=[Depends(require_event_access)])
app.include_router(event_data_router, prefix="/api", dependencies=[Depends(require_event_access)])

app.include_router(access_router, prefix="/api")

frontend_dir = settings.resolved_frontend_path
if frontend_dir:
    mount_frontend(app, frontend_dir)


@app.middleware("http")
async def privacy_headers_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    route = request.scope.get("route")
    safe_route = getattr(route, "path", "[unmatched]")
    logger.info(
        "request method=%s route=%s status=%s duration_ms=%.1f request_id=%s",
        request.method,
        safe_route,
        response.status_code,
        (time.perf_counter() - started) * 1000,
        request_id,
    )
    if request.url.path.startswith(("/e/", "/api/")):
        for key, value in PRIVATE_HEADERS.items():
            response.headers.setdefault(key, value)
    if frontend_dir:
        for key, value in site_headers(request.url.path).items():
            response.headers.setdefault(key, value)
    return response


@app.exception_handler(StarletteHTTPException)
async def friendly_not_found_handler(request: Request, exc: StarletteHTTPException):
    """Visitors who open a missing page get the branded 404 page; the API keeps its JSON errors."""
    page = frontend_dir / "404.html" if frontend_dir else None
    if (
        exc.status_code == 404
        and request.method in ("GET", "HEAD")
        and not request.url.path.startswith("/api/")
        and "text/html" in request.headers.get("accept", "")
        and page is not None
        and page.is_file()
    ):
        return FileResponse(page, status_code=404, headers={"Cache-Control": "no-cache"})
    return await http_exception_handler(request, exc)


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    route = request.scope.get("route")
    safe_route = getattr(route, "path", "[unmatched]")
    logger.error("Unhandled request error route=%s type=%s", safe_route, type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={"detail": "Beklenmeyen bir hata oluştu. Lütfen tekrar deneyin."},
    )


@app.get("/health")
def health():
    payload: dict[str, str | bool] = {
        "status": "ok",
        "frontend": bool(frontend_dir),
    }

    db = db_module.SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        payload["database"] = "ok"
    except Exception:
        logger.exception("Health check database probe failed")
        payload["status"] = "degraded"
        payload["database"] = "error"
        return JSONResponse(status_code=503, content=payload)
    finally:
        db.close()

    settings = get_settings()
    try:
        if settings.storage_backend == "local":
            storage_path = settings.local_storage_path.expanduser()
            storage_path.mkdir(parents=True, exist_ok=True)
            payload["storage"] = "ok" if storage_path.is_dir() else "error"
        elif settings.storage_bucket and settings.storage_access_key_id:
            payload["storage"] = "configured"
        else:
            payload["storage"] = "error"
    except Exception:
        logger.exception("Health check storage probe failed")
        payload["storage"] = "error"

    if payload.get("storage") == "error":
        payload["status"] = "degraded"
        return JSONResponse(status_code=503, content=payload)

    return payload


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    icon = frontend_dir / "assets" / "icons" / "favicon.ico" if frontend_dir else None
    if icon is not None and icon.is_file():
        return FileResponse(
            icon, media_type="image/x-icon", headers={"Cache-Control": "public, max-age=604800"}
        )
    return Response(status_code=404)


@app.get("/sitemap.xml")
def sitemap_xml():
    if frontend_dir and (frontend_dir / "sitemap.xml").is_file():
        return FileResponse(frontend_dir / "sitemap.xml", media_type="application/xml")
    return Response(status_code=404)


@app.get("/robots.txt")
def robots_txt():
    if frontend_dir and (frontend_dir / "robots.txt").is_file():
        return FileResponse(frontend_dir / "robots.txt", media_type="text/plain")
    content = "User-agent: *\nDisallow: /api/\n"
    return JSONResponse(content=content, media_type="text/plain")
