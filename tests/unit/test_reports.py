"""Admin reports and the dashboard KPIs. Supabase is faked in memory."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, T1, MANAGER = (str(uuid4()) for _ in range(3))
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
C1, C2 = str(uuid4()), str(uuid4())
SVC_C, SVC_T = str(uuid4()), str(uuid4())
RANGE = f"date_from={TODAY - timedelta(days=5)}&date_to={TODAY + timedelta(days=1)}"


def ts(days=0):
    return (NOW - timedelta(days=days)).isoformat()


@pytest.fixture
def env(monkeypatch):
    users = [make_user(ADMIN, "a@x.com", ["admin"]), make_user(T1, "t@x.com", ["specialist"], name="Dr One"),
             make_user(MANAGER, "m@x.com", ["coordinator"])]
    db = FakeDB(users, ADMIN)
    db.t.update({
        "leads": [{"id": "l1", "qualification_status": "new", "source": "Instagram", "created_at": ts(1), "updated_at": ts(1)},
                  {"id": "l2", "qualification_status": "converted", "source": "Instagram", "created_at": ts(3), "updated_at": ts(1)},
                  {"id": "l3", "qualification_status": "qualified", "source": "Referral", "created_at": ts(2), "updated_at": ts(2)},
                  {"id": "l4", "qualification_status": "new", "source": "Old", "created_at": ts(100), "updated_at": ts(100)}],
        "contacts": [{"id": C1, "full_name": "Meera", "status": "active", "source_lead_id": "l2", "created_at": ts(1)},
                     {"id": C2, "full_name": "Ben", "status": "active", "source_lead_id": None, "created_at": ts(200)}],
        "therapist_assignments": [{"id": "a1", "contact_id": C1, "therapist_id": T1, "status": "active"}],
        "services": [{"id": SVC_C, "category": "consultation"}, {"id": SVC_T, "category": "therapy"}],
        "invoices": [
            {"id": "i1", "invoice_number": "INV-1", "contact_id": C1, "therapist_id": T1, "status": "partially_paid",
             "invoice_date": TODAY.isoformat(), "due_date": (TODAY - timedelta(days=10)).isoformat(), "total_amount": "2000.00", "balance_due": "1000.00"},
            {"id": "i2", "invoice_number": "INV-2", "contact_id": C2, "therapist_id": T1, "status": "issued",
             "invoice_date": TODAY.isoformat(), "due_date": (TODAY + timedelta(days=5)).isoformat(), "total_amount": "500.00", "balance_due": "500.00"},
            {"id": "i3", "invoice_number": "INV-3", "contact_id": C1, "therapist_id": T1, "status": "draft",
             "invoice_date": TODAY.isoformat(), "due_date": None, "total_amount": "900.00", "balance_due": "900.00"}],
        "invoice_items": [{"invoice_id": "i1", "service_id": SVC_T, "line_total": "1700.00"},
                          {"invoice_id": "i2", "service_id": SVC_C, "line_total": "400.00"}],
        "invoice_payments": [{"invoice_id": "i1", "amount": "1000.00", "method": "upi", "paid_at": ts(0)}],
        "orders": [{"id": "o1", "total_amount": "300.00", "paid_at": ts(0)}],
        "appointments": [{"therapist_id": T1, "appointment_type": "consultation", "status": "completed", "start_at": ts(1)},
                         {"therapist_id": T1, "appointment_type": "therapy", "status": "no_show", "start_at": ts(2)},
                         {"therapist_id": T1, "appointment_type": "therapy", "status": "cancelled", "start_at": ts(2)},
                         {"therapist_id": T1, "appointment_type": "therapy", "status": "completed", "start_at": ts(3)}],
        "cases": [{"id": "k1", "stage": "therapy", "pathway": "therapy", "closed_reason": None, "created_at": ts(2)},
                  {"id": "k2", "stage": "closed", "pathway": "assessment", "closed_reason": "Moved away", "created_at": ts(2)}],
        "case_steps": [{"case_id": "k1", "step": "consultation", "payment_status": "paid"},
                       {"case_id": "k1", "step": "therapy", "payment_status": "unpaid"}],
        "tasks": [{"id": "t1", "title": "Call", "status": "todo", "due_date": (TODAY - timedelta(days=2)).isoformat(), "assignee_id": T1,
                   "created_at": ts(3), "completed_at": None},
                  {"id": "t2", "title": "Send", "status": "done", "due_date": TODAY.isoformat(), "assignee_id": T1,
                   "created_at": ts(3), "completed_at": ts(1)}],
        "therapy_sessions": [], "consultations": [], "assessments": [], "audit_log": [], "availability_blocks": [], "therapist_availability": [],
    })
    patch_supabase(monkeypatch, db, "app.reports.router", "app.dashboard.router")
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


def get(c, name):
    r = c.get(f"/admin/reports/{name}?{RANGE}")
    assert r.status_code == 200, r.text
    return r.json()


def test_dashboard_kpis(env):
    c, _ = env
    d = c.get("/dashboard/admin").json()
    assert d["total_leads"] == 4 and d["new_leads"] == 3 and d["converted_leads"] == 1 and d["lead_conversion_rate"] == 25.0
    assert d["invoiced_amount"] == "2500.00"                       # issued + partly paid; the draft is not revenue
    assert d["overdue_invoice_count"] == 1 and d["overdue_invoice_amount"] == "1000.00"
    assert {s["label"]: s["count"] for s in d["invoices_by_status"]} == {"draft": 1, "issued": 1, "partially_paid": 1}
    assert d["open_tasks"] == 1 and d["overdue_tasks"] == 1
    assert len(d["revenue_by_month"]) == 12
    this = d["revenue_by_month"][-1]
    assert this["service_collected"] == "1000.00" and this["ecommerce"] == "300.00"


def test_revenue_summary(env):
    c, _ = env
    r = get(c, "revenue-summary")
    assert r["invoiced"] == "2500.00" and r["collected"] == "1000.00"
    assert {x["label"]: x["amount"] for x in r["by_category"]} == {"therapy": "1700.00", "consultation": "400.00"}
    assert r["by_method"] == [{"label": "upi", "amount": "1000.00"}]


def test_leads_and_clients(env):
    c, _ = env
    r = get(c, "leads")
    assert r["total"] == 3 and r["converted"] == 1 and r["conversion_rate"] == 33.3
    insta = next(s for s in r["by_source"] if s["label"] == "Instagram")
    assert insta["leads"] == 2 and insta["converted"] == 1 and insta["conversion_rate"] == 50.0
    cl = get(c, "clients")
    assert cl["total"] == 2 and cl["new_in_range"] == 1 and cl["from_leads_in_range"] == 1
    assert cl["active_assigned"] == 1 and cl["active_unassigned"] == 1


def test_invoices_ageing_and_overdue_list(env):
    c, _ = env
    r = get(c, "invoices")
    assert r["outstanding"] == "1500.00"
    ageing = {a["label"]: (a["count"], a["amount"]) for a in r["ageing"]}
    assert ageing["Not yet due"] == (1, "500.00") and ageing["1-30 days overdue"] == (1, "1000.00")
    assert [(o["number"], o["client"], o["days_overdue"]) for o in r["overdue"]] == [("INV-1", "Meera", 10)]


def test_appointments_cases_and_tasks(env):
    c, _ = env
    a = get(c, "appointments")
    assert a["total"] == 4 and a["no_show_rate"] == 25.0 and a["cancellation_rate"] == 25.0
    assert a["by_therapist"][0]["name"] == "Dr One" and a["by_therapist"][0]["completed"] == 2
    k = get(c, "cases")
    assert k["total"] == 2 and k["open"] == 1 and k["closed_reasons"] == [{"label": "Moved away", "count": 1}]
    assert {p["label"]: p["paid"] for p in k["payments"]} == {"consultation": 1, "therapy": 0}
    t = get(c, "tasks")
    assert t["total"] == 2 and t["overdue"] == 1 and t["avg_days_to_complete"] == 2.0
    assert t["by_assignee"] == [{"assignee_id": T1, "name": "Dr One", "total": 2, "open": 1, "done": 1, "overdue": 1}]


def test_range_validation_and_access(env):
    c, db = env
    assert c.get(f"/admin/reports/leads?date_from={TODAY}&date_to={TODAY - timedelta(days=1)}").status_code == 422
    assert c.get(f"/admin/reports/leads?date_from={TODAY - timedelta(days=500)}&date_to={TODAY}").status_code == 422
    for who in (T1, MANAGER):
        db.set_caller(who)
        assert c.get(f"/admin/reports/leads?{RANGE}").status_code == 403
