import logging
import time
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from postgrest.exceptions import APIError as PostgrestError
from supabase_auth.errors import AuthApiError

from app.auth.deps import CurrentUser, get_current_user, require_roles
from app.auth.roles import Role
from app.audit.router import router as audit_router
from app.config import get_settings
from app.crm.router import assignments_router, contacts_router, leads_router, therapists_router
from app.scheduling.router import appointments_router, availability_router, calendar_router, therapist_calendar_router
from app.therapy.router import router as therapy_router
from app.prescriptions.router import router as prescriptions_router
from app.tasks.router import router as tasks_router
from app.cases.router import router as cases_router
from app.billing.router import invoices_router, reports_router, services_router
from app.dashboard.router import router as dashboard_router
from app.reports.router import router as admin_reports_router
from app.staff.router import router as staff_router
from app.logging_config import setup_logging
from app.supabase_client import CALL_STATS, get_supabase
from app.orders.router import admin_router as admin_orders_router
from app.orders.router import checkout_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.products.router import router as products_router
from app.users.router import router as users_router

setup_logging(get_settings().log_level, get_settings().log_dir)
logger = logging.getLogger(__name__)

# Don't advertise the API surface in production.
_docs = None if get_settings().is_production else "/docs"
app = FastAPI(
    title="Selves and Spaces",
    docs_url=_docs,
    redoc_url=None,
    openapi_url=None if get_settings().is_production else "/openapi.json",
)
# Browsers block a SPA on another origin from calling this API unless it is explicitly allowed.
# Auth is a bearer token in a header (never a cookie), so credentials stay off.
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=4)  # big lists shrink several-fold; level 4 keeps CPU low on a small instance
app.include_router(users_router)
app.include_router(products_router)
app.include_router(checkout_router)
app.include_router(orders_router)
app.include_router(admin_orders_router)
app.include_router(payments_router)
app.include_router(audit_router)
app.include_router(staff_router)
app.include_router(therapy_router)
app.include_router(prescriptions_router)
app.include_router(tasks_router)
app.include_router(cases_router)
for _r in (services_router, invoices_router, reports_router, dashboard_router, admin_reports_router):
    app.include_router(_r)
for _r in (availability_router, therapist_calendar_router, appointments_router, calendar_router):
    app.include_router(_r)
for _r in (leads_router, contacts_router, assignments_router, therapists_router):
    app.include_router(_r)


@app.exception_handler(AuthApiError)
def supabase_auth_error(_: Request, exc: AuthApiError) -> JSONResponse:
    # Only "not found" is the caller's problem. Anything else (bad/rotated secret key, rate
    # limits, outages) is an upstream failure: never relay its status or message to the client.
    if exc.status == 404:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    logger.error("Supabase auth error: status=%s code=%s", exc.status, exc.code)
    if exc.status == 429:
        return JSONResponse({"detail": "Too many requests to the authentication service, try again later"}, status_code=429)
    return JSONResponse({"detail": "Upstream authentication service error"}, status_code=502)


@app.exception_handler(httpx.TransportError)
def upstream_unreachable(_: Request, exc: httpx.TransportError) -> JSONResponse:
    # The database / auth service dropped the connection even after retries: tell the client to try again.
    logger.error("Upstream connection error: %s", type(exc).__name__)
    return JSONResponse({"detail": "Upstream service unavailable, retry"}, status_code=503)


@app.exception_handler(PostgrestError)
def database_error(_: Request, exc: PostgrestError) -> JSONResponse:
    logger.error("Database error: code=%s message=%s", exc.code, exc.message)
    return JSONResponse({"detail": "Database error"}, status_code=502)


perf_logger = logging.getLogger("perf")
SLOW_REQUEST_SECONDS = 1.0


@app.middleware("http")
async def security_headers(request: Request, call_next):
    stats = {"calls": 0, "seconds": 0.0}
    CALL_STATS.set(stats)
    started = time.perf_counter()
    response = await call_next(request)
    total = time.perf_counter() - started
    # Server-Timing shows in the browser's network tab: how long the request took and how much of it was Supabase round trips.
    response.headers["Server-Timing"] = f'total;dur={total * 1000:.0f}, db;dur={stats["seconds"] * 1000:.0f};desc="{stats["calls"]} calls"'
    if stats["calls"] or total >= SLOW_REQUEST_SECONDS:
        (perf_logger.warning if total >= SLOW_REQUEST_SECONDS else perf_logger.info)(
            "%s %s -> %s %.0fms (supabase: %d calls, %.0fms)", request.method, request.url.path, response.status_code,
            total * 1000, stats["calls"], stats["seconds"] * 1000)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.headers.get("authorization"):
        # Responses to signed-in staff can hold clinical or financial data: never let a cache keep them.
        response.headers["Cache-Control"] = "no-store"
    if get_settings().is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    """Liveness: the process is up. No database call, so a database outage can't make the host kill the app."""
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readyz() -> JSONResponse:
    """Readiness: can we reach the database? Reveals nothing beyond ok / unavailable."""
    try:
        get_supabase().table("services").select("id").limit(1).execute()
    except Exception:
        logger.error("readyz.database_unavailable")
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})


@app.get("/me")
def me(user: Annotated[CurrentUser, Depends(get_current_user)]) -> CurrentUser:
    return user


@app.get("/admin/ping")
def admin_ping(
    user: Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))],
) -> dict:
    return {"ok": True, "user": user.id}
