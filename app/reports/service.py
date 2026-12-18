"""Admin reports and the dashboard's KPI numbers. supabase-py has no SQL aggregation, so rows are loaded
(paged by `_all`) and summed here, like billing.revenue_report. Money is Decimal; the API sends it as strings."""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.billing.service import FINAL, PAYABLE, _all, q
from app.users.service import cached_users

ZERO = Decimal("0.00")
OPEN_TASK = ("todo", "in_progress")


def bounds(date_from: date, date_to: date, tz: ZoneInfo) -> tuple[str, str]:
    """[start, end) in UTC for an inclusive local date range."""
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    return start, end


def pct(part: int, whole: int) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def names(auth_admin) -> dict[str, str]:
    out: dict[str, str] = {}
    for u in cached_users(auth_admin):
        out[str(u.id)] = (u.user_metadata or {}).get("name") or u.email or str(u.id)
    return out


def rows_of(counter: Counter, order: tuple[str, ...] = ()) -> list[dict]:
    keys = [k for k in order if k in counter] + sorted(k for k in counter if k not in order)
    return [{"label": k, "count": counter[k]} for k in keys]


def month_key(value) -> str:
    return str(value)[:7]


def last_months(today: date, n: int = 12) -> list[str]:
    y, m = today.year, today.month
    keys = []
    for _ in range(n):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return keys[::-1]


# --- dashboard KPIs ----------------------------------------------------------------------------

def lead_kpis(db, start: str, end: str) -> dict:
    leads = _all(lambda: db.table("leads").select("qualification_status, created_at, updated_at"))
    in_range = [l for l in leads if start <= _utc(l.get("created_at")) < end]
    converted = [l for l in leads if l["qualification_status"] == "converted" and start <= _utc(l.get("updated_at")) < end]
    return {"total_leads": len(leads), "new_leads": len(in_range), "converted_leads": len(converted),
            "lead_conversion_rate": pct(sum(1 for l in leads if l["qualification_status"] == "converted"), len(leads))}


def invoice_kpis(db, d0: str, d1: str, today: date) -> dict:
    invoices = _all(lambda: db.table("invoices").select("status, invoice_date, due_date, total_amount, balance_due"))
    final_in_range = [i for i in invoices if i["status"] in FINAL and d0 <= str(i.get("invoice_date")) <= d1]
    overdue = [i for i in invoices if i["status"] in PAYABLE and i.get("due_date") and str(i["due_date"]) < today.isoformat()]
    return {
        "invoiced_amount": sum((q(i.get("total_amount") or 0) for i in final_in_range), ZERO),
        "overdue_invoice_amount": sum((q(i.get("balance_due") or 0) for i in overdue), ZERO),
        "overdue_invoice_count": len(overdue),
        "invoices_by_status": rows_of(Counter(i["status"] for i in invoices),
                                      ("draft", "issued", "partially_paid", "paid", "cancelled", "refunded")),
    }


def task_kpis(db, today: date) -> dict:
    tasks = _all(lambda: db.table("tasks").select("status, due_date"))
    open_ = [t for t in tasks if t["status"] in OPEN_TASK]
    return {"open_tasks": len(open_), "overdue_tasks": sum(1 for t in open_ if str(t["due_date"]) < today.isoformat())}


def revenue_by_month(db, today: date, tz: ZoneInfo) -> list[dict]:
    keys = last_months(today)
    first = date(int(keys[0][:4]), int(keys[0][5:]), 1)
    start = datetime.combine(first, time.min, tzinfo=tz).astimezone(timezone.utc).isoformat()
    service = defaultdict(lambda: ZERO)
    shop = defaultdict(lambda: ZERO)
    for p in _all(lambda: db.table("invoice_payments").select("amount, paid_at").gte("paid_at", start)):
        service[month_key(_local(p["paid_at"], tz))] += q(p["amount"])
    for o in _all(lambda: db.table("orders").select("total_amount, paid_at").gte("paid_at", start)):
        shop[month_key(_local(o["paid_at"], tz))] += q(o["total_amount"])
    return [{"month": k, "service_collected": service[k], "ecommerce": shop[k]} for k in keys]


def _utc(value) -> str:
    if not value:
        return ""
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()


def _local(value, tz: ZoneInfo) -> date:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(tz).date()


# --- reports -----------------------------------------------------------------------------------

def revenue_summary(db, date_from: date, date_to: date, tz: ZoneInfo) -> dict:
    start, end = bounds(date_from, date_to, tz)
    d0, d1 = date_from.isoformat(), date_to.isoformat()
    invoices = {i["id"]: i for i in _all(lambda: db.table("invoices").select("id, status, invoice_date, total_amount")
                                         .in_("status", list(FINAL)).gte("invoice_date", d0).lte("invoice_date", d1))}
    services = {s["id"]: s["category"] for s in _all(lambda: db.table("services").select("id, category"))}
    by_cat: dict[str, Decimal] = defaultdict(lambda: ZERO)
    ids = sorted(invoices)
    for n in range(0, len(ids), 100):
        for it in db.table("invoice_items").select("service_id, line_total").in_("invoice_id", ids[n : n + 100]).execute().data:
            by_cat[services.get(it["service_id"], "other")] += q(it["line_total"])
    payments = _all(lambda: db.table("invoice_payments").select("amount, method, paid_at").gte("paid_at", start).lt("paid_at", end))
    by_method: dict[str, Decimal] = defaultdict(lambda: ZERO)
    by_month: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for p in payments:
        by_method[p.get("method") or "manual"] += q(p["amount"])
        by_month[month_key(_local(p["paid_at"], tz))] += q(p["amount"])
    return {
        "date_from": date_from, "date_to": date_to,
        "invoiced": sum((q(i.get("total_amount") or 0) for i in invoices.values()), ZERO),
        "collected": sum((q(p["amount"]) for p in payments), ZERO),
        "by_category": [{"label": k, "amount": v} for k, v in sorted(by_cat.items())],
        "by_method": [{"label": k, "amount": v} for k, v in sorted(by_method.items())],
        "by_month": [{"label": k, "amount": v} for k, v in sorted(by_month.items())],
    }


def leads_report(db, date_from: date, date_to: date, tz: ZoneInfo) -> dict:
    start, end = bounds(date_from, date_to, tz)
    leads = [l for l in _all(lambda: db.table("leads").select("qualification_status, source, created_at, updated_at"))
             if start <= _utc(l.get("created_at")) < end]
    converted = [l for l in leads if l["qualification_status"] == "converted"]
    days = [(datetime.fromisoformat(_utc(l.get("updated_at"))) - datetime.fromisoformat(_utc(l.get("created_at")))).total_seconds() / 86400 for l in converted]
    by_source: dict[str, dict] = defaultdict(lambda: {"leads": 0, "converted": 0})
    for l in leads:
        row = by_source[(l.get("source") or "Unknown").strip() or "Unknown"]
        row["leads"] += 1
        row["converted"] += l["qualification_status"] == "converted"
    return {
        "date_from": date_from, "date_to": date_to, "total": len(leads), "converted": len(converted),
        "conversion_rate": pct(len(converted), len(leads)),
        "avg_days_to_convert": round(sum(days) / len(days), 1) if days else 0.0,
        "by_status": rows_of(Counter(l["qualification_status"] for l in leads),
                             ("new", "contacted", "in_qualification", "qualified", "disqualified", "converted")),
        "by_source": [{"label": k, "leads": v["leads"], "converted": v["converted"], "conversion_rate": pct(v["converted"], v["leads"])}
                      for k, v in sorted(by_source.items(), key=lambda kv: -kv[1]["leads"])],
    }


def clients_report(db, date_from: date, date_to: date, tz: ZoneInfo) -> dict:
    start, end = bounds(date_from, date_to, tz)
    clients = _all(lambda: db.table("contacts").select("id, status, source_lead_id, created_at"))
    assigned = {a["contact_id"] for a in _all(lambda: db.table("therapist_assignments").select("contact_id").eq("status", "active"))}
    new = [c for c in clients if start <= _utc(c["created_at"]) < end]
    by_month = Counter(month_key(_local(c["created_at"], tz)) for c in new)
    active = [c for c in clients if c["status"] == "active"]
    return {
        "date_from": date_from, "date_to": date_to, "total": len(clients), "new_in_range": len(new),
        "from_leads_in_range": sum(1 for c in new if c.get("source_lead_id")),
        "active_assigned": sum(1 for c in active if c["id"] in assigned),
        "active_unassigned": sum(1 for c in active if c["id"] not in assigned),
        "by_status": rows_of(Counter(c["status"] for c in clients)),
        "new_by_month": rows_of(by_month),
    }


AGE_BUCKETS = (("Not yet due", None, 0), ("1-30 days overdue", 1, 30), ("31-60 days overdue", 31, 60), ("Over 60 days overdue", 61, None))


def invoices_report(db, date_from: date, date_to: date, today: date) -> dict:
    d0, d1 = date_from.isoformat(), date_to.isoformat()
    invoices = _all(lambda: db.table("invoices").select("id, invoice_number, contact_id, status, invoice_date, due_date, total_amount, balance_due"))
    in_range = [i for i in invoices if d0 <= str(i.get("invoice_date")) <= d1]
    by_status: dict[str, dict] = defaultdict(lambda: {"count": 0, "amount": ZERO})
    for i in in_range:
        by_status[i["status"]]["count"] += 1
        by_status[i["status"]]["amount"] += q(i.get("total_amount") or 0)
    open_ = [i for i in invoices if i["status"] in PAYABLE]
    contact_ids = sorted({i["contact_id"] for i in open_})
    cname: dict[str, str] = {}
    for n in range(0, len(contact_ids), 100):
        for c in db.table("contacts").select("id, full_name").in_("id", contact_ids[n : n + 100]).execute().data:
            cname[c["id"]] = c["full_name"]
    ageing = {label: {"label": label, "count": 0, "amount": ZERO} for label, _, _ in AGE_BUCKETS}
    overdue_rows = []
    for i in open_:
        late = (today - date.fromisoformat(str(i["due_date"]))).days if i.get("due_date") else 0
        label = AGE_BUCKETS[0][0] if late <= 0 else next(b[0] for b in AGE_BUCKETS[1:] if late >= b[1] and (b[2] is None or late <= b[2]))
        ageing[label]["count"] += 1
        ageing[label]["amount"] += q(i.get("balance_due") or 0)
        if late > 0:
            overdue_rows.append({"invoice_id": i["id"], "number": i["invoice_number"], "client": cname.get(i["contact_id"], ""),
                                 "due_date": i["due_date"], "days_overdue": late, "balance_due": q(i.get("balance_due") or 0)})
    overdue_rows.sort(key=lambda r: -r["days_overdue"])
    return {
        "date_from": date_from, "date_to": date_to, "total": len(in_range),
        "by_status": [{"label": k, **v} for k, v in sorted(by_status.items())],
        "outstanding": sum((q(i.get("balance_due") or 0) for i in open_), ZERO),
        "ageing": list(ageing.values()), "overdue": overdue_rows,
    }


def appointments_report(db, auth_admin, date_from: date, date_to: date, tz: ZoneInfo) -> dict:
    start, end = bounds(date_from, date_to, tz)
    appts = _all(lambda: db.table("appointments").select("therapist_id, appointment_type, status").gte("start_at", start).lt("start_at", end))
    who = names(auth_admin)
    per: dict[str, Counter] = defaultdict(Counter)
    for a in appts:
        per[a["therapist_id"]][a["status"]] += 1
    rows = []
    for tid, c in per.items():
        total = sum(c.values())
        rows.append({"therapist_id": tid, "name": who.get(tid, tid), "total": total, "completed": c["completed"],
                     "no_show": c["no_show"], "cancelled": c["cancelled"],
                     "no_show_rate": pct(c["no_show"], total), "cancellation_rate": pct(c["cancelled"], total)})
    rows.sort(key=lambda r: r["name"].lower())
    total = len(appts)
    return {
        "date_from": date_from, "date_to": date_to, "total": total,
        "no_show_rate": pct(sum(1 for a in appts if a["status"] == "no_show"), total),
        "cancellation_rate": pct(sum(1 for a in appts if a["status"] == "cancelled"), total),
        "by_status": rows_of(Counter(a["status"] for a in appts), ("scheduled", "confirmed", "completed", "rescheduled", "cancelled", "no_show")),
        "by_type": rows_of(Counter(a["appointment_type"] for a in appts)),
        "by_therapist": rows,
    }


STAGES = ("triaged", "consultation_scheduled", "consultation_done", "awaiting_confirmation", "assessment", "therapy", "closed")


def cases_report(db, date_from: date, date_to: date, tz: ZoneInfo) -> dict:
    start, end = bounds(date_from, date_to, tz)
    cases = [c for c in _all(lambda: db.table("cases").select("id, stage, pathway, closed_reason, created_at"))
             if start <= _utc(c["created_at"]) < end]
    ids = {c["id"] for c in cases}
    steps = [s for s in _all(lambda: db.table("case_steps").select("case_id, step, payment_status")) if s["case_id"] in ids]
    pay: dict[str, Counter] = defaultdict(Counter)
    for s in steps:
        pay[s["step"]][s["payment_status"]] += 1
    return {
        "date_from": date_from, "date_to": date_to, "total": len(cases),
        "open": sum(1 for c in cases if c["stage"] != "closed"),
        "by_stage": rows_of(Counter(c["stage"] for c in cases), STAGES),
        "by_pathway": rows_of(Counter(c["pathway"] for c in cases)),
        "closed_reasons": rows_of(Counter((c.get("closed_reason") or "No reason given").strip() for c in cases if c["stage"] == "closed")),
        "payments": [{"label": step, "unpaid": c["unpaid"], "paid": c["paid"], "waived": c["waived"]} for step, c in sorted(pay.items())],
    }


def tasks_report(db, auth_admin, date_from: date, date_to: date, tz: ZoneInfo, today: date) -> dict:
    start, end = bounds(date_from, date_to, tz)
    tasks = [t for t in _all(lambda: db.table("tasks").select("id, title, status, due_date, assignee_id, created_at, completed_at"))
             if start <= _utc(t["created_at"]) < end]
    who = names(auth_admin)
    per: dict[str, Counter] = defaultdict(Counter)
    for t in tasks:
        late = t["status"] in OPEN_TASK and str(t["due_date"]) < today.isoformat()
        per[t["assignee_id"]]["total"] += 1
        per[t["assignee_id"]][t["status"]] += 1
        per[t["assignee_id"]]["overdue"] += late
    days = [(datetime.fromisoformat(_utc(t["completed_at"])) - datetime.fromisoformat(_utc(t["created_at"]))).total_seconds() / 86400
            for t in tasks if t["status"] == "done" and t.get("completed_at")]
    overdue = sorted(({"id": t["id"], "title": t["title"], "assignee": who.get(t["assignee_id"], ""), "due_date": t["due_date"],
                       "days_overdue": (today - date.fromisoformat(str(t["due_date"]))).days}
                      for t in tasks if t["status"] in OPEN_TASK and str(t["due_date"]) < today.isoformat()), key=lambda r: -r["days_overdue"])
    return {
        "date_from": date_from, "date_to": date_to, "total": len(tasks), "overdue": len(overdue),
        "avg_days_to_complete": round(sum(days) / len(days), 1) if days else 0.0,
        "by_status": rows_of(Counter(t["status"] for t in tasks), ("todo", "in_progress", "done", "cancelled")),
        "by_assignee": sorted(({"assignee_id": a, "name": who.get(a, a), "total": c["total"], "open": c["todo"] + c["in_progress"],
                                "done": c["done"], "overdue": c["overdue"]} for a, c in per.items()), key=lambda r: r["name"].lower()),
        "overdue_tasks": overdue,
    }
