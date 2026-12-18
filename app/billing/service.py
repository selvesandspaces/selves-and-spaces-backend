import logging
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from postgrest.exceptions import APIError as PostgrestError

from app.billing.pdf import render_invoice_pdf
from app.config import get_settings
from app.crm.service import NotFoundError

logger = logging.getLogger("audit")
CENT = Decimal("0.01")
MIN_PAYABLE = Decimal("1.00")  # an invoice must total at least this to be issued
PAYABLE = ("issued", "partially_paid")
FINAL = ("issued", "partially_paid", "paid")

# invoice-item column -> (table, service category it must match)
RECORDS = {
    "consultation_id": ("consultations", "consultation"),
    "assessment_id": ("assessments", "assessment"),
    "therapy_session_id": ("therapy_sessions", "therapy"),
}


class InvalidServiceError(Exception):
    pass


class InvalidRecordError(Exception):
    pass


class RecordAlreadyBilledError(Exception):
    pass


class InvalidDiscountError(Exception):
    pass


class NotDraftError(Exception):
    pass


class NotCancellableError(Exception):
    pass


class InvalidAmountError(Exception):
    pass


class InvalidCaseError(Exception):
    pass


class NotSettlableError(Exception):
    pass


def q(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _all(build, page: int = 1000) -> list[dict]:
    """PostgREST returns at most ~1000 rows per request, so reports page through everything (ordered by id, so
    pages never overlap or skip rows)."""
    out: list[dict] = []
    offset = 0
    while True:
        rows = build().order("id").range(offset, offset + page - 1).execute().data
        out += rows
        if len(rows) < page:
            return out
        offset += page


# --- services ----------------------------------------------------------------------------------


def create_service(db, data: dict) -> dict:
    if data.get("category") == "assessment":
        data = {**data, "units_included": 1}  # one unit unlocks the case's whole assessment plan
    return db.table("services").insert(data).execute().data[0]


def get_service(db, service_id: str) -> dict:
    rows = db.table("services").select("*").eq("id", service_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(service_id)
    return rows[0]


def list_services(db, active_only: bool, category: str | None, limit: int, offset: int) -> list[dict]:
    query = db.table("services").select("*")
    if active_only:
        query = query.eq("status", "active")
    if category:
        query = query.eq("category", category)
    return query.order("category").order("name").range(offset, offset + limit - 1).execute().data


def update_service(db, service_id: str, changes: dict) -> dict:
    current = get_service(db, service_id)
    if changes.get("category", current["category"]) == "assessment":
        changes = {**changes, "units_included": 1}
    return db.table("services").update({**changes, "updated_at": _now()}).eq("id", service_id).execute().data[0]


# --- invoices ----------------------------------------------------------------------------------


def price_items(db, items: list[dict], contact_id: str, therapist_id: str) -> tuple[list[dict], Decimal, Decimal]:
    """Lines priced from the service (never from the caller), checked against the records they bill."""
    lines, subtotal, tax, seen = [], Decimal("0"), Decimal("0"), set()
    for item in items:
        try:
            svc = get_service(db, str(item["service_id"]))
        except NotFoundError:
            raise InvalidServiceError("unknown service") from None
        if svc["status"] != "active":
            raise InvalidServiceError(f"service '{svc['name']}' is not active")
        line = {c: None for c in RECORDS}
        for col, (table, category) in RECORDS.items():
            record_id = item.get(col)
            if not record_id:
                continue
            record_id = str(record_id)
            if svc["category"] != category:
                raise InvalidRecordError(f"a {svc['category']} service can't bill a {category} record")
            if (col, record_id) in seen:
                raise InvalidRecordError("the same record is listed twice")
            seen.add((col, record_id))
            rows = db.table(table).select("*").eq("id", record_id).limit(1).execute().data
            # An assessment is handled by one person and billed under another (the consultant), so only its
            # client is checked; consultations and sessions are billed by whoever recorded them.
            owner_ok = category == "assessment" or (rows and rows[0]["therapist_id"] == therapist_id)
            if not rows or rows[0]["contact_id"] != contact_id or not owner_ok:
                raise InvalidRecordError("record not found for this client and therapist")
            if rows[0]["status"] == "cancelled":
                raise InvalidRecordError("cancelled records can't be billed")
            line[col] = record_id
        qty = int(item.get("quantity") or 1)
        unit, rate = q(svc["default_price"]), q(svc["tax_rate"])
        line_total = q(unit * qty)
        line_tax = q(line_total * rate / 100)
        subtotal += line_total
        tax += line_tax
        lines.append({**line, "service_id": svc["id"], "category": svc["category"],
                      "units": qty * int(svc.get("units_included") or 1), "description": item.get("description") or svc["name"], "quantity": qty,
                      "unit_price": str(unit), "tax_rate": str(rate), "line_total": str(line_total), "tax_amount": str(line_tax)})
    return lines, subtotal, tax


def has_assessment_line(db, items: list[dict]) -> bool:
    """True when any line is an assessment service: those are billed under the consultant or admin."""
    for item in items:
        try:
            if get_service(db, str(item["service_id"]))["category"] == "assessment":
                return True
        except NotFoundError:
            continue  # price_items reports the unknown service
    return False


def has_consultation_line(db, items: list[dict]) -> bool:
    """True when any line is a consultation service: only the admin or a consultant may issue those."""
    for item in items:
        try:
            if get_service(db, str(item["service_id"]))["category"] == "consultation":
                return True
        except NotFoundError:
            continue
    return False


def create_invoice(db, data: dict, therapist_id: str, actor_id: str) -> dict:
    lines, subtotal, tax = price_items(db, data["items"], str(data["contact_id"]), therapist_id)
    discount = q(data.get("discount_amount") or 0)
    if discount > subtotal + tax:
        raise InvalidDiscountError()
    invoice = {
        "contact_id": str(data["contact_id"]), "therapist_id": therapist_id, "due_date": data.get("due_date"),
        "subtotal": str(subtotal), "tax_amount": str(tax), "discount_amount": str(discount),
        "total_amount": str(subtotal + tax - discount), "notes": data.get("notes"), "created_by": actor_id,
        "case_id": None, "case_step": None,
    }
    if data.get("case_id"):
        # The case must belong to this client, or paying the invoice would touch somebody else's case.
        case = db.table("cases").select("id").eq("id", str(data["case_id"])).eq("contact_id", str(data["contact_id"])).limit(1).execute().data
        if not case:
            raise InvalidCaseError("That case doesn't belong to this client")
        invoice.update(case_id=str(data["case_id"]))
    try:
        invoice_id = db.rpc("create_invoice", {"p": {"invoice": invoice, "items": lines}}).execute().data
    except PostgrestError as e:
        if e.code == "23505":  # a record is already on a live invoice
            raise RecordAlreadyBilledError() from e
        raise
    return get_invoice_full(db, invoice_id)


def pay_manually(db, inv: dict) -> dict:
    """Records the whole remaining balance as a manual payment (money received by hand)."""
    outcome = db.rpc("pay_invoice_manually", {"iid": inv["id"]}).execute().data
    if outcome == "not_found":
        raise NotFoundError(inv["id"])
    if outcome != "paid":
        raise NotSettlableError()
    return get_invoice_full(db, inv["id"])


def waive(db, inv: dict) -> dict:
    """Waives the fee: allowed only before any payment arrived."""
    outcome = db.rpc("waive_invoice", {"iid": inv["id"]}).execute().data
    if outcome == "not_found":
        raise NotFoundError(inv["id"])
    if outcome != "waived":
        raise NotSettlableError()
    return get_invoice_full(db, inv["id"])


def get_invoice(db, invoice_id: str) -> dict:
    rows = db.table("invoices").select("*").eq("id", invoice_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(invoice_id)
    return rows[0]


def display_status(inv: dict, today: date) -> str:
    if inv["status"] in PAYABLE and inv.get("due_date") and date.fromisoformat(str(inv["due_date"])) < today:
        return "overdue"
    return inv["status"]


def attach_names(db, invoices: list[dict]) -> list[dict]:
    """Add contact_name / therapist_name. One query for all the contacts; therapist names come from the staff directory."""
    contact_ids = sorted({i["contact_id"] for i in invoices})
    contacts: dict[str, str] = {}
    for n in range(0, len(contact_ids), 100):
        for c in db.table("contacts").select("id, full_name").in_("id", contact_ids[n : n + 100]).execute().data:
            contacts[c["id"]] = c["full_name"]
    therapists: dict[str, str | None] = {}
    wanted = {i["therapist_id"] for i in invoices}
    if wanted:
        from app.users.service import cached_users

        try:
            directory = {str(u.id): u for u in cached_users(db.auth.admin)}
        except Exception:
            directory = {}
        for tid in wanted:
            user = directory.get(tid)
            therapists[tid] = ((user.user_metadata or {}).get("name") or user.email) if user else None
    return [{**i, "contact_name": contacts.get(i["contact_id"]), "therapist_name": therapists.get(i["therapist_id"])} for i in invoices]


def items_of(db, invoice_id: str) -> list[dict]:
    return db.table("invoice_items").select("*").eq("invoice_id", invoice_id).execute().data


def payments_of(db, invoice_id: str) -> list[dict]:
    return db.table("invoice_payments").select("*").eq("invoice_id", invoice_id).order("paid_at").execute().data


def get_invoice_full(db, invoice_id: str) -> dict:
    inv = get_invoice(db, invoice_id)
    return {**inv, "items": items_of(db, invoice_id), "payments": payments_of(db, invoice_id)}


def list_invoices(db, therapist_id: str | None, contact_id: str | None, status: str | None,
                  date_from: date | None, date_to: date | None, limit: int, offset: int) -> list[dict]:
    query = db.table("invoices").select("*")
    if therapist_id:
        query = query.eq("therapist_id", therapist_id)
    if contact_id:
        query = query.eq("contact_id", contact_id)
    if status:
        query = query.eq("status", status)
    if date_from:
        query = query.gte("invoice_date", date_from.isoformat())
    if date_to:
        query = query.lte("invoice_date", date_to.isoformat())
    return query.order("invoice_date", desc=True).order("id").range(offset, offset + limit - 1).execute().data


def update_draft(db, inv: dict, changes: dict) -> dict:
    if inv["status"] != "draft":
        raise NotDraftError()
    update = {k: v for k, v in changes.items() if k in ("due_date", "notes")}
    if "discount_amount" in changes and changes["discount_amount"] is not None:
        items = items_of(db, inv["id"])
        subtotal = sum((q(i["line_total"]) for i in items), Decimal("0"))
        tax = sum((q(i["tax_amount"]) for i in items), Decimal("0"))
        discount = q(changes["discount_amount"])
        if discount > subtotal + tax:
            raise InvalidDiscountError()
        total = subtotal + tax - discount
        update.update(discount_amount=str(discount), total_amount=str(total), balance_due=str(total))
    if not update:
        return inv
    update["updated_at"] = _now()
    rows = db.table("invoices").update(update).eq("id", inv["id"]).eq("status", "draft").execute().data
    if not rows:
        raise NotDraftError()
    return rows[0]


def issue_invoice(db, inv: dict, today: date) -> dict:
    if inv["status"] != "draft":
        raise NotDraftError()
    if q(inv["total_amount"]) < MIN_PAYABLE:
        raise InvalidAmountError()
    due = inv.get("due_date") or (today + timedelta(days=get_settings().invoice_due_days)).isoformat()
    rows = (
        db.table("invoices").update({"status": "issued", "issued_at": _now(), "invoice_date": today.isoformat(),  # the invoice is dated the day it is issued, in business time
                                       "due_date": due, "updated_at": _now()})
        .eq("id", inv["id"]).eq("status", "draft").execute().data
    )
    if not rows:
        raise NotDraftError()
    return rows[0]


def cancel_invoice(db, inv: dict) -> dict:
    outcome = db.rpc("cancel_invoice", {"iid": inv["id"]}).execute().data
    if outcome == "not_found":
        raise NotFoundError(inv["id"])
    if outcome == "has_payments_or_closed":
        raise NotCancellableError()
    return get_invoice(db, inv["id"])


# --- PDF -----------------------------------------------------------------------------


def _party(db, inv: dict) -> tuple[dict, str | None]:
    client = db.table("contacts").select("*").eq("id", inv["contact_id"]).limit(1).execute().data[0]
    name = None
    try:
        user = db.auth.admin.get_user_by_id(inv["therapist_id"]).user
        name = (user.user_metadata or {}).get("name") or user.email
    except Exception:
        pass
    return client, name


def invoice_pdf(db, invoice_id: str) -> tuple[bytes, dict]:
    inv = get_invoice(db, invoice_id)
    client, therapist = _party(db, inv)
    pdf = render_invoice_pdf(inv, items_of(db, invoice_id), client["full_name"], client.get("email"), therapist,
                             get_settings().business_name)
    return pdf, inv


# --- reports -----------------------------------------------------------------------------------


def revenue_report(db, auth_admin, date_from: date, date_to: date, therapist_id: str | None, tz: ZoneInfo) -> dict:
    """Service (therapy) revenue and workload per therapist for an inclusive date range. E-commerce is not here.
    revenue_generated counts each finalized invoice once; collected_revenue only counts payments actually received."""
    from app.auth.roles import CLINICIAN_VALUES, Role
    from app.users.service import cached_users, effective_roles, is_banned

    start = datetime.combine(date_from, dtime.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    end = datetime.combine(date_to + timedelta(days=1), dtime.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    d0, d1 = date_from.isoformat(), date_to.isoformat()

    names: dict[str, str | None] = {}
    for user in cached_users(auth_admin):
        # The admin bills too (consultations, therapy, assessments), so counts as a row like any clinician.
        if {*CLINICIAN_VALUES, Role.ADMIN.value} & set(effective_roles(user)) and not is_banned(user):
            names[str(user.id)] = (user.user_metadata or {}).get("name") or user.email
    if therapist_id:
        names = {therapist_id: names.get(therapist_id)}

    rows = {tid: {"therapist_id": tid, "name": name, "attended": set()} for tid, name in names.items()}
    zero = Decimal("0.00")
    for r in rows.values():
        r.update(clients_assigned=0, sessions_scheduled=0, sessions_completed=0, consultations_completed=0,
                 assessments_completed=0, revenue_generated=zero, collected_revenue=zero, pending_invoice_amount=zero)

    def scoped(query):
        return query.eq("therapist_id", therapist_id) if therapist_id else query

    for a in _all(lambda: scoped(db.table("therapist_assignments").select("therapist_id").eq("status", "active"))):
        if a["therapist_id"] in rows:
            rows[a["therapist_id"]]["clients_assigned"] += 1

    sessions = _all(lambda: scoped(db.table("therapy_sessions").select("therapist_id, contact_id, status")
                                   .gte("start_at", start).lt("start_at", end)))
    for s in sessions:
        r = rows.get(s["therapist_id"])
        if r is None or s["status"] == "cancelled":
            continue
        r["sessions_scheduled"] += 1
        if s["status"] == "completed":
            r["sessions_completed"] += 1
            r["attended"].add(s["contact_id"])

    for table, col, field in (("consultations", "consultation_date", "consultations_completed"),
                              ("assessments", "assessment_date", "assessments_completed")):
        for rec in _all(lambda: scoped(db.table(table).select("therapist_id").eq("status", "completed").gte(col, start).lt(col, end))):
            if rec["therapist_id"] in rows:
                rows[rec["therapist_id"]][field] += 1

    invoices = _all(lambda: scoped(db.table("invoices").select("id, therapist_id, total_amount, balance_due, status")
                                   .in_("status", list(FINAL)).gte("invoice_date", d0).lte("invoice_date", d1)))
    for inv in invoices:
        r = rows.get(inv["therapist_id"])
        if r is None:
            continue
        r["revenue_generated"] += q(inv["total_amount"])
        if inv["status"] in PAYABLE:
            r["pending_invoice_amount"] += q(inv["balance_due"])

    payments = _all(lambda: db.table("invoice_payments").select("invoice_id, amount").gte("paid_at", start).lt("paid_at", end))
    owner: dict[str, str] = {}
    ids = sorted({p["invoice_id"] for p in payments})
    for n in range(0, len(ids), 100):
        for inv in db.table("invoices").select("id, therapist_id").in_("id", ids[n : n + 100]).execute().data:
            owner[inv["id"]] = inv["therapist_id"]
    for p in payments:
        r = rows.get(owner.get(p["invoice_id"]))
        if r is not None:
            r["collected_revenue"] += q(p["amount"])

    therapists = []
    for r in sorted(rows.values(), key=lambda x: (x["name"] or "").lower()):
        r["clients_attended"] = len(r.pop("attended"))
        therapists.append(r)
    keys = ("clients_assigned", "clients_attended", "sessions_scheduled", "sessions_completed", "consultations_completed",
            "assessments_completed", "revenue_generated", "collected_revenue", "pending_invoice_amount")
    totals = {"therapist_id": "all", "name": "All therapists", **{k: sum((t[k] for t in therapists), 0 if k.startswith(("clients", "sessions", "consult", "assess")) else zero) for k in keys}}
    return {"date_from": date_from, "date_to": date_to, "therapists": therapists, "totals": totals}
