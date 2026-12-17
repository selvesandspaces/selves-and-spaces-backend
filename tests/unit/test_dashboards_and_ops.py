"""Admin and manager dashboards, audit-log filters, health checks and response headers."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, MANAGER, T1, T2, CUSTOMER = (str(uuid4()) for _ in range(5))
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
C1, C2, C3 = (str(uuid4()) for _ in range(3))


def stamp(**kw):
    return {"created_at": NOW.isoformat(), "updated_at": NOW.isoformat(), **kw}


@pytest.fixture
def env(monkeypatch):
    users = [make_user(ADMIN, "admin@x.com", ["admin"]), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
             make_user(T1, "t1@x.com", ["specialist"], name="Dr One"),
             make_user(T2, "t2@x.com", ["specialist"], name="Dr Two", banned_until="2999-01-01T00:00:00Z"),   # deactivated
             make_user(CUSTOMER, "c@x.com")]
    db = FakeDB(users, ADMIN)
    db.t.update({
        "contacts": [{"id": C1, "status": "active"}, {"id": C2, "status": "active"}, {"id": C3, "status": "inactive"}],
        "therapist_assignments": [{"id": "a1", "contact_id": C1, "therapist_id": T1, "status": "active"}],   # C2 is unassigned
        "consultations": [{"id": "k1", "therapist_id": T1, "contact_id": C1, "status": "completed", "consultation_date": NOW.isoformat()},
                          {"id": "k2", "therapist_id": T1, "contact_id": C1, "status": "cancelled", "consultation_date": NOW.isoformat()},
                          {"id": "k3", "therapist_id": T1, "contact_id": C1, "status": "completed",
                           "consultation_date": (NOW - timedelta(days=200)).isoformat()}],           # outside the default range
        "assessments": [{"id": "e1", "therapist_id": T1, "contact_id": C1, "status": "scheduled", "assessment_date": NOW.isoformat()}],
        "therapy_sessions": [{"id": f"s{i}", "therapist_id": T1, "contact_id": C1, "status": "completed" if i < 3 else "scheduled",
                              "start_at": NOW.isoformat()} for i in range(4)],
        "invoices": [{"id": "i1", "therapist_id": T1, "status": "partially_paid", "total_amount": "2360.00", "balance_due": "1360.00",
                      "invoice_date": TODAY.isoformat()},
                     {"id": "i2", "therapist_id": T1, "status": "issued", "total_amount": "500.00", "balance_due": "500.00",
                      "invoice_date": TODAY.isoformat()},
                     {"id": "i3", "therapist_id": T1, "status": "draft", "total_amount": "900.00", "balance_due": "900.00",
                      "invoice_date": TODAY.isoformat()}],
        "invoice_payments": [{"id": "p1", "invoice_id": "i1", "amount": "1000.00", "paid_at": NOW.isoformat()},
                             {"id": "p2", "invoice_id": "i1", "amount": "250.50", "paid_at": (NOW - timedelta(days=100)).isoformat()}],
        "orders": [{"id": "o1", "total_amount": "300.00", "paid_at": NOW.isoformat()},
                   {"id": "o2", "total_amount": "199.99", "paid_at": NOW.isoformat()},
                   {"id": "o3", "total_amount": "999.00", "paid_at": (NOW - timedelta(days=90)).isoformat()}],
        "leads": [{"id": "l1", "qualification_status": "new", "updated_at": NOW.isoformat()},
                  {"id": "l2", "qualification_status": "contacted", "updated_at": NOW.isoformat()},
                  {"id": "l3", "qualification_status": "in_qualification", "updated_at": NOW.isoformat()},
                  {"id": "l4", "qualification_status": "qualified", "updated_at": NOW.isoformat()},
                  {"id": "l5", "qualification_status": "converted", "updated_at": NOW.isoformat()},
                  {"id": "l6", "qualification_status": "converted", "updated_at": (NOW - timedelta(days=90)).isoformat()}],
        "appointments": [], "therapist_availability": [], "availability_blocks": [], "audit_log": [],
    })
    patch_supabase(monkeypatch, db, "app.dashboard.router", "app.audit.router")
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


# --- admin dashboard ---------------------------------------------------------------------------


def test_admin_dashboard_numbers_and_separation_of_revenues(env):
    c, _ = env
    d = c.get("/dashboard/admin").json()
    assert (d["total_clients"], d["active_clients"]) == (3, 2)
    assert d["active_therapists"] == 1 and d["operational_managers"] == 1            # the deactivated therapist doesn't count
    assert d["consultations"] == {"total": 1, "completed": 1}                         # cancelled and out-of-range excluded
    assert d["assessments"] == {"total": 1, "completed": 0} and d["sessions"] == {"total": 4, "completed": 3}
    assert d["invoices_issued"] == 2                                                   # the draft isn't counted
    assert d["outstanding_invoice_balance"] == "1860.00"                               # current, from payable invoices only
    assert d["collected_service_revenue"] == "1000.00"                                 # in range; the 100-day-old payment is out
    assert (d["ecommerce_orders"], d["ecommerce_revenue"]) == (2, "499.99")           # separate from service revenue
    t1 = next(t for t in d["therapists"] if t["therapist_id"] == T1)
    assert t1["name"] == "Dr One" and t1["sessions_completed"] == 3 and t1["collected_revenue"] == "1000.00"


def test_admin_dashboard_date_filters(env):
    c, _ = env
    wide = c.get(f"/dashboard/admin?date_from={TODAY - timedelta(days=365)}&date_to={TODAY}").json()
    assert wide["consultations"]["total"] == 2 and wide["collected_service_revenue"] == "1250.50" and wide["ecommerce_orders"] == 3
    future = c.get(f"/dashboard/admin?date_from={TODAY + timedelta(days=5)}&date_to={TODAY + timedelta(days=9)}").json()
    assert future["consultations"]["total"] == 0 and future["collected_service_revenue"] == "0.00" and future["ecommerce_revenue"] == "0.00"
    assert c.get(f"/dashboard/admin?date_from={TODAY}&date_to={TODAY - timedelta(days=1)}").status_code == 422
    assert c.get(f"/dashboard/admin?date_from={TODAY - timedelta(days=900)}&date_to={TODAY}").status_code == 422


# --- manager dashboard -------------------------------------------------------------------------


def test_manager_dashboard_shows_the_pipeline_and_no_clinical_content(env):
    c, db = env
    db.set_caller(MANAGER)
    db.t["therapist_availability"] = [{"id": "w", "therapist_id": T1, "day_of_week": d, "start_time": "09:00:00", "end_time": "17:00:00",
                                       "effective_from": "2020-01-01", "effective_until": None} for d in range(7)]
    soon = (NOW + timedelta(hours=30)).replace(minute=0, second=0, microsecond=0)
    db.t["appointments"] = [
        {"id": "ap1", "contact_id": C1, "therapist_id": T1, "appointment_type": "consultation", "status": "scheduled",
         "start_at": soon.isoformat(), "end_at": (soon + timedelta(hours=1)).isoformat()},
        {"id": "ap2", "contact_id": C1, "therapist_id": T1, "appointment_type": "consultation", "status": "cancelled",
         "start_at": soon.isoformat(), "end_at": (soon + timedelta(hours=1)).isoformat()}]
    db.t["contacts"][0]["full_name"] = "Meera"
    d = c.get("/dashboard/manager").json()
    assert (d["new_leads"], d["awaiting_qualification"], d["qualified_leads"], d["converted_contacts"]) == (1, 2, 1, 2)
    assert d["converted_last_30_days"] == 1
    assert d["unassigned_clients"] == 1                                                # C2 (active, no therapist); C3 is inactive
    assert [a["id"] for a in d["upcoming_consultations"]] == ["ap1"] and d["upcoming_consultations"][0]["contact_name"] == "Meera"
    avail = {a["therapist_id"]: a for a in d["therapist_availability"]}
    assert set(avail) == {T1} and avail[T1]["has_working_hours"] and avail[T1]["next_free_slot"]   # deactivated T2 is not listed
    assert "notes" not in str(d) and "clinician" not in str(d)


def test_manager_dashboard_flags_a_therapist_with_no_hours(env):
    c, db = env
    db.set_caller(MANAGER)
    avail = c.get("/dashboard/manager").json()["therapist_availability"]
    # No hours configured: still flagged, but open on the default window so booking isn't blocked.
    assert len(avail) == 1 and avail[0]["has_working_hours"] is False and avail[0]["next_free_slot"]


def test_dashboards_are_role_scoped(env):
    c, db = env
    for who, allowed in ((MANAGER, {"/dashboard/manager"}), (T1, {"/dashboard/therapist"}), (CUSTOMER, set()), (ADMIN, {"/dashboard/admin", "/dashboard/manager"})):
        db.set_caller(who)
        for path in ("/dashboard/admin", "/dashboard/manager", "/dashboard/therapist"):
            assert (c.get(path).status_code != 403) == (path in allowed), f"{who} on {path}"


# --- audit log ---------------------------------------------------------------------------------


def test_audit_log_filters_by_entity_and_time_and_is_admin_only(env):
    c, db = env
    old = (NOW - timedelta(days=3)).isoformat()
    db.t["audit_log"] = [
        {"id": 1, "actor_id": ADMIN, "actor_role": "admin", "action": "invoice.issue", "entity_type": "invoice", "entity_id": "i1",
         "metadata": {}, "created_at": NOW.isoformat()},
        {"id": 2, "actor_id": T1, "actor_role": "specialist", "action": "session.create", "entity_type": "session", "entity_id": "s1",
         "metadata": {}, "created_at": NOW.isoformat()},
        {"id": 3, "actor_id": None, "actor_role": None, "action": "invoice.payment", "entity_type": "invoice", "entity_id": "i1",
         "metadata": {"source": "webhook"}, "created_at": old}]
    assert {e["id"] for e in c.get("/admin/audit-log").json()} == {1, 2, 3}
    assert {e["id"] for e in c.get("/admin/audit-log?entity_type=invoice&entity_id=i1").json()} == {1, 3}   # the whole story of one invoice
    since = (NOW - timedelta(days=1)).isoformat().replace("+", "%2B")
    assert {e["id"] for e in c.get(f"/admin/audit-log?since={since}").json()} == {1, 2}
    assert [e["id"] for e in c.get(f"/admin/audit-log?actor_id={T1}").json()] == [2]
    db.set_caller(MANAGER)
    assert c.get("/admin/audit-log").status_code == 403


# --- health, readiness and headers -------------------------------------------------------------


def test_health_is_public_and_touches_nothing(env):
    c, db = env
    db.t = None   # any database access would explode
    r = TestClient(app).get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_readiness_reports_database_availability_without_details(env, monkeypatch):
    c, db = env
    monkeypatch.setattr("app.main.get_supabase", lambda: db)
    db.t["services"] = []
    assert TestClient(app).get("/readyz").json() == {"status": "ok"}

    def broken(_):
        raise RuntimeError("connection refused: postgres://user:secret@host")
    monkeypatch.setattr(db, "table", broken)
    r = TestClient(app).get("/readyz")
    assert r.status_code == 503 and r.json() == {"status": "unavailable"} and "secret" not in r.text


def test_security_headers_and_no_caching_of_signed_in_responses(env):
    c, _ = env
    anon = TestClient(app).get("/healthz")
    assert anon.headers["x-content-type-options"] == "nosniff" and anon.headers["x-frame-options"] == "DENY"
    assert anon.headers["referrer-policy"] == "no-referrer" and "no-store" not in anon.headers.get("cache-control", "")
    signed_in = c.get("/dashboard/admin")
    assert signed_in.headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in signed_in.headers          # dev only; production adds HSTS


def test_hsts_is_added_in_production(env, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr("app.main.get_settings", lambda: SimpleNamespace(is_production=True))
    assert "max-age" in TestClient(app).get("/healthz").headers["strict-transport-security"]


def test_dashboards_carry_the_current_kpis_and_specialists_get_no_consultation_fields(env):
    c, db = env
    db.set_caller(MANAGER)
    m = c.get("/dashboard/manager").json()
    assert {"open_cases", "awaiting_confirmation", "assessments_awaiting_next_step", "current_bookings", "bookings_by_type",
            "unpaid_invoices", "unpaid_balance"} <= set(m)
    db.set_caller(ADMIN)
    a = c.get("/dashboard/admin").json()
    assert {"current_assessments", "current_sessions", "current_bookings"} <= set(a)
    db.set_caller(T1)
    t = c.get("/dashboard/therapist").json()
    assert {"current_assessments", "current_sessions", "current_bookings", "completed_assessments"} <= set(t)
    assert "upcoming_consultations" not in t and "assessments_to_bill" not in t          # T1 is a specialist here
    db.admin.users[T1].app_metadata["roles"] = ["consultant"]                            # promoted: now gets the consultation numbers
    db.set_caller(T1)
    t = c.get("/dashboard/therapist").json()
    assert t["upcoming_consultations"] == 0 and t["assessments_to_bill"] == 0
