from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status

from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import Role
from app.config import get_settings
from app.reports import service
from app.supabase_client import get_supabase

Admin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]

router = APIRouter(prefix="/admin/reports", tags=["reports"])


def _ctx(date_from: date, date_to: date) -> tuple[ZoneInfo, date]:
    if date_to < date_from or date_to - date_from > timedelta(days=366):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Range must be 1 to 366 days")
    tz = ZoneInfo(get_settings().business_timezone)
    return tz, datetime.now(tz).date()


def plain(value):
    """JSON-ready: money as 2-decimal strings (like the rest of the API), dates as ISO strings."""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


@router.get("/revenue-summary")
def revenue_summary(_: Admin, date_from: date, date_to: date) -> dict:
    tz, _today = _ctx(date_from, date_to)
    return plain(service.revenue_summary(get_supabase(), date_from, date_to, tz))


@router.get("/leads")
def leads(_: Admin, date_from: date, date_to: date) -> dict:
    tz, _today = _ctx(date_from, date_to)
    return plain(service.leads_report(get_supabase(), date_from, date_to, tz))


@router.get("/clients")
def clients(_: Admin, date_from: date, date_to: date) -> dict:
    tz, _today = _ctx(date_from, date_to)
    return plain(service.clients_report(get_supabase(), date_from, date_to, tz))


@router.get("/invoices")
def invoices(_: Admin, date_from: date, date_to: date) -> dict:
    _tz, today = _ctx(date_from, date_to)
    return plain(service.invoices_report(get_supabase(), date_from, date_to, today))


@router.get("/appointments")
def appointments(_: Admin, date_from: date, date_to: date) -> dict:
    tz, _today = _ctx(date_from, date_to)
    db = get_supabase()
    return plain(service.appointments_report(db, db.auth.admin, date_from, date_to, tz))


@router.get("/cases")
def cases(_: Admin, date_from: date, date_to: date) -> dict:
    tz, _today = _ctx(date_from, date_to)
    return plain(service.cases_report(get_supabase(), date_from, date_to, tz))


@router.get("/tasks")
def tasks(_: Admin, date_from: date, date_to: date) -> dict:
    tz, today = _ctx(date_from, date_to)
    db = get_supabase()
    return plain(service.tasks_report(db, db.auth.admin, date_from, date_to, tz, today))
