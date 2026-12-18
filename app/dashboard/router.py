from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, CLINICIAN_VALUES, Role
from app.billing.schemas import TherapistReport
from app.billing.service import FINAL, PAYABLE, _all, q, revenue_report
from app.concurrency import run_parallel
from app.config import get_settings
from app.reports import service as reports
from app.scheduling import service as scheduling
from app.supabase_client import get_supabase
from app.users.service import cached_users, effective_roles, is_banned

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

Therapist = Annotated[CurrentUser, Depends(require_roles(*CLINICIAN_ROLES))]
Admin = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN))]
Ops = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR))]


# "Current" = not finished: open assessments, sessions that are scheduled or running, and bookings from today on.
OPEN_SESSION = ["scheduled", "in_progress"]


def _current(db, *, therapist_id: str | None, day_start: datetime) -> dict:
    """Clinic-wide (or one person's) current assessments, sessions and bookings (bookings split by type)."""
    def scoped(table: str):
        query = db.table(table).select("id", count="exact")
        return query.eq("therapist_id", therapist_id) if therapist_id else query

    def bookings():
        query = db.table("appointments").select("appointment_type")
        if therapist_id:
            query = query.eq("therapist_id", therapist_id)
        return query.in_("status", list(scheduling.ACTIVE)).gte("start_at", day_start.isoformat())

    rows = _all(bookings)
    by_type = {t: sum(1 for r in rows if r["appointment_type"] == t) for t in ("consultation", "assessment", "therapy")}
    return {
        "current_assessments": _count(scoped("assessments").eq("status", "scheduled")),
        "current_sessions": _count(scoped("therapy_sessions").in_("status", OPEN_SESSION)),
        "current_bookings": len(rows),
        "bookings_by_type": by_type,
    }


class TherapistDashboard(BaseModel):
    assigned_clients: int
    todays_appointments: list[dict]
    upcoming_sessions: list[dict]
    pending_session_notes: int
    completed_sessions: int
    draft_invoices: int
    unpaid_invoices: int
    unpaid_balance: Decimal
    current_assessments: int = 0    # assessments handled by me that are still scheduled
    current_sessions: int = 0       # my therapy sessions that are scheduled or in progress
    current_bookings: int = 0       # my active appointments from today on
    completed_assessments: int = 0
    # Consultants only; left out of the response for specialists and fellows.
    upcoming_consultations: int | None = None
    assessments_to_bill: int | None = None


@router.get("/therapist", response_model_exclude_none=True)
def therapist_dashboard(current: Therapist) -> TherapistDashboard:
    """Everything here is scoped to the logged-in therapist; nothing of anyone else's is read."""
    db = get_supabase()
    me = current.id
    tz = ZoneInfo(get_settings().business_timezone)
    now = datetime.now(timezone.utc)
    day_start = datetime.combine(datetime.now(tz).date(), time.min, tzinfo=tz)

    consultant = Role.CONSULTANT in current.roles

    def assigned_clients():
        return db.table("therapist_assignments").select("contact_id").eq("therapist_id", me).eq("status", "active").execute().data

    def todays():
        rows = scheduling.list_appointments(db, day_start, day_start + timedelta(days=1), me, None, None, 100, 0)
        return [a for a in scheduling.attach_contact_names(db, rows) if a["status"] in scheduling.ACTIVE]

    def my_sessions():
        sessions = _all(lambda: db.table("therapy_sessions").select("*").eq("therapist_id", me))
        completed = [s for s in sessions if s["status"] == "completed"]
        noted: set[str] = set()
        ids = [s["id"] for s in completed]
        for i in range(0, len(ids), 100):
            noted |= {n["session_id"] for n in db.table("session_notes").select("session_id").in_("session_id", ids[i : i + 100]).execute().data}
        return sessions, completed, noted

    def my_invoices():
        return _all(lambda: db.table("invoices").select("status, balance_due").eq("therapist_id", me))

    def consultant_extras():
        if not consultant:
            return {}
        upcoming_consultations = sum(
            1 for a in db.table("appointments").select("appointment_type, start_at, status").eq("therapist_id", me)
            .eq("appointment_type", "consultation").in_("status", list(scheduling.ACTIVE)).gte("start_at", day_start.isoformat()).execute().data)
        mine = _all(lambda: db.table("invoices").select("id, status").eq("therapist_id", me))
        ids = [i["id"] for i in mine if i["status"] in PAYABLE]
        billed = set()
        for n in range(0, len(ids), 100):
            billed |= {x["invoice_id"] for x in db.table("invoice_items").select("invoice_id").eq("category", "assessment")
                       .in_("invoice_id", ids[n : n + 100]).execute().data}
        return {"upcoming_consultations": upcoming_consultations, "assessments_to_bill": len(billed)}

    assigned, today, (sessions, completed, noted), invoices, cur, extras, completed_assessments = run_parallel(
        assigned_clients, todays, my_sessions, my_invoices,
        lambda: _current(db, therapist_id=me, day_start=day_start), consultant_extras,
        lambda: _count(db.table("assessments").select("id", count="exact").eq("therapist_id", me).eq("status", "completed")),
    )
    upcoming = sorted((s for s in sessions if s["status"] == "scheduled" and s["start_at"] >= now.isoformat()), key=lambda s: s["start_at"])[:10]
    unpaid = [i for i in invoices if i["status"] in PAYABLE]
    return TherapistDashboard(
        current_assessments=cur["current_assessments"], current_sessions=cur["current_sessions"],
        current_bookings=cur["current_bookings"],
        completed_assessments=completed_assessments,
        **extras,
        assigned_clients=len({a["contact_id"] for a in assigned}),
        todays_appointments=[{k: a[k] for k in ("id", "contact_id", "contact_name", "appointment_type", "start_at", "end_at", "status")} for a in today],
        upcoming_sessions=[{k: s[k] for k in ("id", "contact_id", "start_at", "end_at", "status")} for s in upcoming],
        pending_session_notes=sum(1 for s in completed if s["id"] not in noted),
        completed_sessions=len(completed),
        draft_invoices=sum(1 for i in invoices if i["status"] == "draft"),
        unpaid_invoices=len(unpaid),
        unpaid_balance=sum((q(i["balance_due"]) for i in unpaid), Decimal("0.00")),
    )


# --- admin -------------------------------------------------------------------------------------


class Counts(BaseModel):
    total: int            # everything that wasn't cancelled
    completed: int


class StatusCount(BaseModel):
    label: str
    count: int


class MonthRevenue(BaseModel):
    month: str                    # YYYY-MM
    service_collected: Decimal
    ecommerce: Decimal


class AdminDashboard(BaseModel):
    date_from: date
    date_to: date
    # Right now (not date-filtered)
    total_clients: int
    active_clients: int
    active_therapists: int
    operational_managers: int
    outstanding_invoice_balance: Decimal
    # Within the date range
    consultations: Counts
    assessments: Counts
    sessions: Counts
    invoices_issued: int
    collected_service_revenue: Decimal      # therapy payments only
    ecommerce_orders: int
    ecommerce_revenue: Decimal              # kept separate from service revenue; includes any platform fee charged
    therapists: list[TherapistReport]       # per-therapist drill-down
    # Overview KPIs
    total_leads: int = 0                    # lifetime
    new_leads: int = 0                      # created in range
    converted_leads: int = 0                # converted in range
    lead_conversion_rate: float = 0.0       # lifetime, percent
    invoiced_amount: Decimal = Decimal("0.00")        # finalized invoices dated in range
    overdue_invoice_amount: Decimal = Decimal("0.00")
    overdue_invoice_count: int = 0
    invoices_by_status: list[StatusCount] = []
    open_tasks: int = 0
    overdue_tasks: int = 0
    revenue_by_month: list[MonthRevenue] = []   # last 12 months
    # Right now, clinic-wide
    current_assessments: int = 0
    current_sessions: int = 0
    current_bookings: int = 0


def _count(query) -> int:
    return query.limit(1).execute().count or 0


def _counts(db, table: str, date_col: str, start: str, end: str) -> Counts:
    def base():
        return db.table(table).select("id", count="exact").gte(date_col, start).lt(date_col, end)

    return Counts(total=_count(base().neq("status", "cancelled")), completed=_count(base().eq("status", "completed")))


@router.get("/admin")
def admin_dashboard(_: Admin, date_from: date | None = None, date_to: date | None = None) -> AdminDashboard:
    """Business-wide numbers. Service (therapy) revenue and e-commerce revenue are always separate."""
    tz = ZoneInfo(get_settings().business_timezone)
    today = datetime.now(tz).date()
    date_to = date_to or today
    date_from = date_from or date_to - timedelta(days=29)
    if date_to < date_from or date_to - date_from > timedelta(days=366):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Range must be 1 to 366 days")
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    db = get_supabase()

    (staff_users, payments, outstanding, orders, report, total_clients, active_clients, consultations, assessments, sessions,
     invoices_issued, lead_k, invoice_k, task_k, by_month, cur) = run_parallel(
        lambda: cached_users(db.auth.admin),
        lambda: _all(lambda: db.table("invoice_payments").select("amount").gte("paid_at", start).lt("paid_at", end)),
        lambda: _all(lambda: db.table("invoices").select("balance_due").in_("status", list(PAYABLE))),
        lambda: _all(lambda: db.table("orders").select("total_amount").gte("paid_at", start).lt("paid_at", end)),
        lambda: revenue_report(db, db.auth.admin, date_from, date_to, None, tz),
        lambda: _count(db.table("contacts").select("id", count="exact")),
        lambda: _count(db.table("contacts").select("id", count="exact").eq("status", "active")),
        lambda: _counts(db, "consultations", "consultation_date", start, end),
        lambda: _counts(db, "assessments", "assessment_date", start, end),
        lambda: _counts(db, "therapy_sessions", "start_at", start, end),
        lambda: _count(db.table("invoices").select("id", count="exact").in_("status", list(FINAL))
                       .gte("invoice_date", date_from.isoformat()).lte("invoice_date", date_to.isoformat())),
        lambda: reports.lead_kpis(db, start, end),
        lambda: reports.invoice_kpis(db, date_from.isoformat(), date_to.isoformat(), today),
        lambda: reports.task_kpis(db, today),
        lambda: reports.revenue_by_month(db, today, tz),
        lambda: _current(db, therapist_id=None, day_start=datetime.combine(today, time.min, tzinfo=tz)),
    )
    staff = [(effective_roles(u), is_banned(u)) for u in staff_users]
    return AdminDashboard(
        date_from=date_from, date_to=date_to,
        total_clients=total_clients,
        active_clients=active_clients,
        active_therapists=sum(1 for roles, banned in staff if set(CLINICIAN_VALUES) & set(roles) and not banned),
        operational_managers=sum(1 for roles, banned in staff if Role.COORDINATOR.value in roles and not banned),
        outstanding_invoice_balance=sum((q(i["balance_due"]) for i in outstanding), Decimal("0.00")),
        consultations=consultations,
        assessments=assessments,
        sessions=sessions,
        invoices_issued=invoices_issued,
        collected_service_revenue=sum((q(p["amount"]) for p in payments), Decimal("0.00")),
        ecommerce_orders=len(orders),
        ecommerce_revenue=sum((q(o["total_amount"]) for o in orders), Decimal("0.00")),
        therapists=[TherapistReport(**t) for t in report["therapists"]],
        **lead_k,
        **invoice_k,
        **task_k,
        revenue_by_month=by_month,
        **{k: v for k, v in cur.items() if k != "bookings_by_type"},
    )


# --- coordinator -----------------------------------------------------------------------------


class TherapistAvailabilitySummary(BaseModel):
    therapist_id: str
    name: str | None
    has_working_hours: bool
    next_free_slot: str | None   # first open hour in the next 14 days, business timezone


class ManagerDashboard(BaseModel):
    new_leads: int
    awaiting_qualification: int
    qualified_leads: int
    converted_contacts: int
    converted_last_30_days: int
    unassigned_clients: int
    upcoming_consultations: list[dict]
    todays_appointments: list[dict]
    # Cases and money, no clinical content
    open_cases: int = 0
    awaiting_confirmation: int = 0
    assessments_awaiting_next_step: int = 0
    current_bookings: int = 0
    bookings_by_type: dict[str, int] = {}
    unpaid_invoices: int = 0
    unpaid_balance: Decimal = Decimal("0.00")
    therapist_availability: list[TherapistAvailabilitySummary]


@router.get("/manager")
def manager_dashboard(_: Ops) -> ManagerDashboard:
    """The intake pipeline and today's calendar. No clinical content, by design."""
    db = get_supabase()
    tz = ZoneInfo(get_settings().business_timezone)
    now = datetime.now(timezone.utc)
    day_start = datetime.combine(datetime.now(tz).date(), time.min, tzinfo=tz)

    def leads(*statuses):
        return _count(db.table("leads").select("id", count="exact").in_("qualification_status", list(statuses)))

    def case_count(stage: str) -> int:
        return _count(db.table("cases").select("id", count="exact").eq("stage", stage))

    fields = ("id", "contact_id", "contact_name", "therapist_id", "appointment_type", "start_at", "end_at", "status")
    clinicians = [u for u in cached_users(db.auth.admin) if set(CLINICIAN_VALUES) & set(effective_roles(u)) and not is_banned(u)]
    last_day = day_start.date() + timedelta(days=13)

    def availability_of(u):
        slots = scheduling.free_slots(db, u.id, day_start.date(), last_day, 60, 60, tz)
        return TherapistAvailabilitySummary(
            therapist_id=u.id, name=(u.user_metadata or {}).get("name") or u.email,
            has_working_hours=bool(scheduling.list_availability(db, u.id)), next_free_slot=slots[0]["start_at"] if slots else None,
        )

    # One flat batch (no nesting): the dashboard's own queries and one availability lookup per clinician run together.
    results = run_parallel(
        lambda: {c["id"] for c in _all(lambda: db.table("contacts").select("id").eq("status", "active"))},
        lambda: {a["contact_id"] for a in _all(lambda: db.table("therapist_assignments").select("contact_id").eq("status", "active"))},
        lambda: (db.table("appointments").select("*").eq("appointment_type", "consultation").in_("status", list(scheduling.ACTIVE))
                 .gte("start_at", now.isoformat()).order("start_at").limit(10).execute().data),
        lambda: scheduling.list_appointments(db, day_start, day_start + timedelta(days=1), None, None, None, 200, 0),
        lambda: _current(db, therapist_id=None, day_start=day_start),
        lambda: _all(lambda: db.table("invoices").select("balance_due").in_("status", list(PAYABLE))),
        lambda: _count(db.table("cases").select("id", count="exact").neq("stage", "closed")),
        lambda: case_count("awaiting_confirmation"),
        lambda: case_count("assessment_done"),
        lambda: leads("new"), lambda: leads("contacted", "in_qualification"), lambda: leads("qualified"), lambda: leads("converted"),
        lambda: _count(db.table("leads").select("id", count="exact").eq("qualification_status", "converted")
                       .gte("updated_at", (now - timedelta(days=30)).isoformat())),
        *[(lambda u=u: availability_of(u)) for u in clinicians],
    )
    (active_contacts, assigned, consultations, today, cur, unpaid, open_cases, awaiting_confirmation, assessment_done,
     new_leads, awaiting_qualification, qualified_leads, converted_contacts, converted_30) = results[:14]
    availability = list(results[14:])
    return ManagerDashboard(
        open_cases=open_cases,
        awaiting_confirmation=awaiting_confirmation,
        assessments_awaiting_next_step=assessment_done,
        current_bookings=cur["current_bookings"], bookings_by_type=cur["bookings_by_type"],
        unpaid_invoices=len(unpaid), unpaid_balance=sum((q(i["balance_due"]) for i in unpaid), Decimal("0.00")),
        new_leads=new_leads, awaiting_qualification=awaiting_qualification, qualified_leads=qualified_leads,
        converted_contacts=converted_contacts,
        converted_last_30_days=converted_30,
        unassigned_clients=len(active_contacts - assigned),
        upcoming_consultations=[{k: a.get(k) for k in fields} for a in scheduling.attach_contact_names(db, consultations)],
        todays_appointments=[{k: a.get(k) for k in fields} for a in scheduling.attach_contact_names(db, today) if a["status"] in scheduling.ACTIVE],
        therapist_availability=availability,
    )
