"""Services, invoices, PDF, email, manual settling and reports. Supabase is faked in memory."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.main import app
from tests.unit.fake_supabase import (
    FakeDB, make_user, patch_supabase, rpc_cancel_invoice, rpc_create_invoice, rpc_pay_manually, rpc_record_payment,
    rpc_waive_invoice,
)

ADMIN, MANAGER, T1, T2, CUSTOMER, CONSULTANT = (str(uuid4()) for _ in range(6))
CONTACT, OTHER, NOMAIL = str(uuid4()), str(uuid4()), str(uuid4())
THERAPY, CONSULT, ASSESS = str(uuid4()), str(uuid4()), str(uuid4())      # services
S1, S2, S3, SX, S_OTHER, C1 = (str(uuid4()) for _ in range(6))   # clinical records
TODAY = datetime.now(timezone.utc).date()
D = Decimal


class FakeSender:
    def __init__(self):
        self.sent, self.fail_times = [], 0

    def send(self, to, subject, text, attachments=None):
        if self.fail_times:
            self.fail_times -= 1
            raise OSError("smtp down")
        self.sent.append({"to": to, "subject": subject, "text": text, "attachments": attachments})


def session_row(id, status="completed", contact=CONTACT, therapist=T1):
    return {"id": id, "contact_id": contact, "therapist_id": therapist, "status": status,
            "start_at": TODAY.isoformat() + "T10:00:00+00:00", "end_at": TODAY.isoformat() + "T11:00:00+00:00"}


@pytest.fixture
def env(monkeypatch):
    users = [make_user(ADMIN, "admin@x.com", ["admin"], name="Admin"), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
             make_user(T1, "t1@x.com", ["consultant"], name="Dr One"), make_user(T2, "t2@x.com", ["specialist"], name="Dr Two"),
             make_user(CUSTOMER, "c@x.com"), make_user(CONSULTANT, "cons@x.com", ["consultant"], name="Dr Consultant")]
    db = FakeDB(users, T1)
    db.set_caller(T1)
    db.defaults["services"] = {"description": None, "tax_rate": "0.00", "duration_minutes": None, "status": "active"}
    db.t["contacts"] = [{"id": CONTACT, "full_name": "Meera", "email": "meera@example.com"},
                        {"id": OTHER, "full_name": "Ben", "email": "ben@example.com"},
                        {"id": NOMAIL, "full_name": "Noor", "email": None}]
    db.t["therapist_assignments"] = [{"id": "a1", "contact_id": CONTACT, "therapist_id": T1, "status": "active"},
                                     {"id": "a2", "contact_id": NOMAIL, "therapist_id": T1, "status": "active"},
                                     {"id": "a3", "contact_id": OTHER, "therapist_id": T2, "status": "active"}]
    stamp = {"description": None, "duration_minutes": None, "created_at": TODAY.isoformat() + "T00:00:00+00:00",
             "updated_at": TODAY.isoformat() + "T00:00:00+00:00"}
    db.t["services"] = [
        {"id": THERAPY, "name": "Therapy session", "category": "therapy", "default_price": "1000.00", "tax_rate": "18.00", "status": "active", **stamp},
        {"id": ASSESS, "name": "Assessment", "category": "assessment", "default_price": "2500.00", "tax_rate": "0.00", "status": "active", **stamp},
        {"id": CONSULT, "name": "Consultation", "category": "consultation", "default_price": "500.00", "tax_rate": "0.00", "status": "active", **stamp},
    ]
    for table in ("invoices", "invoice_items", "invoice_payments", "webhook_events", "email_log", "audit_log", "session_notes", "appointments",
                  "cases", "case_steps", "assessments"):
        db.t[table] = []

    def unique_event(d, row, existing=None):
        if any(r is not existing and r["provider"] == row["provider"] and r["event_id"] == row["event_id"] for r in d.t["webhook_events"]):
            raise APIError({"message": "duplicate key", "code": "23505"})
    db.constraints["webhook_events"] = [unique_event]
    db.defaults["webhook_events"] = {"processing_status": "received"}
    db.t["therapy_sessions"] = [session_row(S1), session_row(S2), session_row(S3), session_row(SX, "cancelled"),
                                session_row(S_OTHER, contact=OTHER, therapist=T2)]
    db.t["consultations"] = [{"id": C1, "contact_id": CONTACT, "therapist_id": T1, "status": "completed"}]
    db.rpcs = {"create_invoice": rpc_create_invoice, "cancel_invoice": rpc_cancel_invoice, "record_invoice_payment": rpc_record_payment,
               "pay_invoice_manually": rpc_pay_manually, "waive_invoice": rpc_waive_invoice}
    patch_supabase(monkeypatch, db, "app.billing.router", "app.crm.router", "app.payments.router", "app.dashboard.router")
    sender = FakeSender()
    monkeypatch.setattr("time.sleep", lambda s: None)
    client = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    yield client, db, sender


def sessions_invoice(c, *ids, **extra):
    return c.post("/invoices", json={"contact_id": CONTACT, "items": [{"service_id": THERAPY, "therapy_session_id": i} for i in ids], **extra})


def issued(c, *ids):
    inv = sessions_invoice(c, *ids).json()
    assert c.post(f"/invoices/{inv['id']}/issue").status_code == 200
    return inv["id"]


def test_assessments_are_billed_under_a_consultant_not_the_handler(env):
    c, db, _ = env
    db.admin.users[T1].app_metadata["roles"] = ["specialist"]  # the handler is a specialist, not a consultant
    assessment = {"id": str(uuid4()), "contact_id": CONTACT, "therapist_id": T1, "status": "completed"}   # handled by T1
    db.t["assessments"].append(assessment)
    body = {"contact_id": CONTACT, "items": [{"service_id": ASSESS, "assessment_id": assessment["id"]}]}
    db.set_caller(T1)                                                                   # the handler can't bill it
    assert c.post("/invoices", json=body).status_code == 403
    db.set_caller(CONSULTANT)
    assert c.post("/invoices", json=body).status_code == 404                           # not their client
    db.t["therapist_assignments"].append({"id": str(uuid4()), "contact_id": CONTACT, "therapist_id": CONSULTANT, "status": "active"})
    r = c.post("/invoices", json=body)
    assert r.status_code == 201 and r.json()["therapist_id"] == CONSULTANT
    db.set_caller(ADMIN)                                                                # the admin must name a consultant/admin
    assert c.post("/invoices", json={**body, "items": [{"service_id": ASSESS}]}).status_code == 422
    assert c.post("/invoices", json={**body, "items": [{"service_id": ASSESS}], "therapist_id": T1}).status_code == 422
    assert c.post("/invoices", json={**body, "items": [{"service_id": ASSESS}], "therapist_id": CONSULTANT}).status_code == 201


def test_an_assessment_invoice_on_a_case_waits_for_the_assessment_coordinator(env):
    c, db, _ = env
    open_case(db, stage="assessment")
    db.t["cases"][0]["assessment_coordinator_id"] = None
    db.set_caller(MANAGER)
    body = {"contact_id": CONTACT, "case_id": CASE, "items": [{"service_id": ASSESS}]}
    assert c.post("/invoices", json={**body, "therapist_id": CONSULTANT}).status_code == 422   # no coordinator on the case yet
    db.t["cases"][0]["assessment_coordinator_id"] = CONSULTANT
    r = c.post("/invoices", json=body)
    assert r.status_code == 201 and r.json()["therapist_id"] == CONSULTANT                     # issued under the coordinator


# --- price list ---------------------------------------------------------------------------------


def test_admin_manages_services_and_others_only_read_active_ones(env):
    c, db, _ = env
    db.set_caller(ADMIN)
    r = c.post("/services", json={"name": "Assessment", "category": "assessment", "default_price": "2500.00", "tax_rate": "18"})
    assert r.status_code == 201
    sid = r.json()["id"]
    assert c.patch(f"/services/{sid}", json={"default_price": "3000.00"}).json()["default_price"] == "3000.00"
    assert c.post("/services", json={"name": "x", "category": "yoga", "default_price": "1"}).status_code == 422
    assert c.post("/services", json={"name": "x", "category": "therapy", "default_price": "-1"}).status_code == 422
    assert c.post("/services", json={"name": "x", "category": "therapy", "default_price": "1.234"}).status_code == 422
    assert c.delete(f"/services/{sid}").status_code == 204
    assert sid not in [s["id"] for s in c.get("/services").json()]
    assert sid in [s["id"] for s in c.get("/services?include_inactive=true").json()]
    for who in (T1, MANAGER):
        db.set_caller(who)
        assert sid not in [s["id"] for s in c.get("/services?include_inactive=true").json()]   # only the admin sees inactive
        assert c.post("/services", json={"name": "x", "category": "therapy", "default_price": "1"}).status_code == 403
        assert c.patch(f"/services/{sid}", json={"name": "y"}).status_code == 403
    db.set_caller(CUSTOMER)
    assert c.get("/services").status_code == 403


# --- creating invoices -----------------------------------------------------------------------------


def test_invoice_prices_come_from_the_service_with_tax_and_a_snapshot(env):
    c, db, _ = env
    r = sessions_invoice(c, S1, discount_amount="80.00")
    assert r.status_code == 201
    inv = r.json()
    assert (inv["subtotal"], inv["tax_amount"], inv["discount_amount"], inv["total_amount"]) == ("1000.00", "180.00", "80.00", "1100.00")
    assert inv["status"] == "draft" and inv["balance_due"] == "1100.00" and inv["therapist_id"] == T1
    assert inv["invoice_number"].startswith("INV-") and inv["items"][0]["unit_price"] == "1000.00"
    # a later price change never alters the issued figures
    db.set_caller(ADMIN)
    c.patch(f"/services/{THERAPY}", json={"default_price": "9999.00"})
    db.set_caller(T1)
    assert c.get(f"/invoices/{inv['id']}").json()["items"][0]["unit_price"] == "1000.00"
    assert any(a["action"] == "invoice.create" for a in db.t["audit_log"])


def test_one_invoice_can_bill_several_sessions_and_mixed_services(env):
    c, _, _ = env
    r = c.post("/invoices", json={"contact_id": CONTACT, "items": [
        {"service_id": THERAPY, "therapy_session_id": S1}, {"service_id": THERAPY, "therapy_session_id": S2},
        {"service_id": CONSULT, "consultation_id": C1}, {"service_id": THERAPY, "quantity": 2, "description": "Pack of two"}]})
    assert r.status_code == 201
    assert len(r.json()["items"]) == 4 and r.json()["subtotal"] == "4500.00" and r.json()["tax_amount"] == "720.00"


def test_who_may_invoice_whom(env):
    c, db, _ = env
    assert c.post("/invoices", json={"contact_id": OTHER, "items": [{"service_id": THERAPY}]}).status_code == 404   # not T1's client
    assert c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T2, "items": [{"service_id": THERAPY}]}).status_code == 403
    db.set_caller(MANAGER)                                                             # a coordinator names the issuer, like the admin
    assert c.post("/invoices", json={"contact_id": CONTACT, "items": [{"service_id": THERAPY}]}).status_code == 422
    assert c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T2, "items": [{"service_id": THERAPY}]}).status_code == 422
    ok = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "items": [{"service_id": THERAPY}]})
    assert ok.status_code == 201 and ok.json()["therapist_id"] == T1
    assert c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1,       # never clinical records
                                     "items": [{"service_id": THERAPY, "therapy_session_id": S1}]}).status_code == 422
    assert c.get("/invoices").status_code == 200 and len(c.get("/invoices").json()) >= 1
    db.set_caller(ADMIN)
    assert c.post("/invoices", json={"contact_id": CONTACT, "items": [{"service_id": THERAPY}]}).status_code == 422   # must name one
    assert c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T2, "items": [{"service_id": THERAPY}]}).status_code == 422
    ok = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "items": [{"service_id": THERAPY}]})
    assert ok.status_code == 201 and ok.json()["therapist_id"] == T1


def test_the_admin_can_issue_without_an_assignment_and_consultations_need_admin_or_consultant(env):
    c, db, _ = env
    db.set_caller(MANAGER)
    inv = lambda who, svc: c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": who, "items": [{"service_id": svc}]})
    assert inv(ADMIN, THERAPY).status_code == 201                  # the admin needs no assignment
    assert inv(ADMIN, CONSULT).status_code == 201
    assert inv(T1, CONSULT).status_code == 201                     # an assigned consultant
    db.t["therapist_assignments"].append({"id": str(uuid4()), "contact_id": CONTACT, "therapist_id": T2, "status": "active"})
    assert inv(T2, CONSULT).status_code == 422                     # a specialist can't issue a consultation
    assert inv(T2, THERAPY).status_code == 201                     # but can issue therapy (assigned)
    assert inv(CONSULTANT, THERAPY).status_code == 422             # an unassigned clinician is still refused


def test_the_admin_is_a_row_in_the_revenue_report(env):
    c, db, _ = env
    db.set_caller(ADMIN)
    inv = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": ADMIN, "items": [{"service_id": CONSULT}]}).json()
    assert c.post(f"/invoices/{inv['id']}/issue").status_code == 200
    rng = f"date_from={TODAY - timedelta(days=1)}&date_to={TODAY + timedelta(days=1)}"
    rep = c.get(f"/admin/reports/revenue?{rng}").json()
    row = next(t for t in rep["therapists"] if t["therapist_id"] == ADMIN)
    assert row["name"] == "Admin" and Decimal(row["revenue_generated"]) > 0
    assert Decimal(rep["totals"]["revenue_generated"]) >= Decimal(row["revenue_generated"])
    only = c.get(f"/admin/reports/revenue?{rng}&therapist_id={ADMIN}").json()
    assert [t["therapist_id"] for t in only["therapists"]] == [ADMIN]


def test_invoice_validation(env):
    c, db, _ = env
    def post(items, **extra):
        return c.post("/invoices", json={"contact_id": CONTACT, "items": items, **extra})
    assert post([]).status_code == 422
    assert post([{"service_id": str(uuid4())}]).status_code == 422                                  # unknown service
    assert post([{"service_id": CONSULT, "therapy_session_id": S1}]).status_code == 422          # category mismatch
    assert post([{"service_id": THERAPY, "therapy_session_id": S_OTHER}]).status_code == 422       # another client's session
    assert post([{"service_id": THERAPY, "therapy_session_id": SX}]).status_code == 422          # cancelled
    assert post([{"service_id": THERAPY, "therapy_session_id": S1}, {"service_id": THERAPY, "therapy_session_id": S1}]).status_code == 422
    assert post([{"service_id": THERAPY}], discount_amount="5000.00").status_code == 422
    assert post([{"service_id": THERAPY, "therapy_session_id": S1, "consultation_id": C1}]).status_code == 422
    assert post([{"service_id": THERAPY, "unit_price": "1.00"}]).status_code == 422                # price can't be supplied
    next(s for s in db.t["services"] if s["id"] == THERAPY)["status"] = "inactive"
    assert post([{"service_id": THERAPY}]).status_code == 422


def test_a_record_cannot_be_billed_twice_until_the_invoice_is_cancelled(env):
    c, _, _ = env
    first = sessions_invoice(c, S1).json()
    assert sessions_invoice(c, S1).status_code == 409
    assert sessions_invoice(c, S1, S2).status_code == 409
    assert c.post(f"/invoices/{first['id']}/cancel").json()["status"] == "cancelled"
    assert sessions_invoice(c, S1).status_code == 201


# --- lifecycle ---------------------------------------------------------------------------------------


def test_draft_edits_issue_and_immutability(env):
    c, db, _ = env
    inv = sessions_invoice(c, S1).json()
    assert c.patch(f"/invoices/{inv['id']}", json={"discount_amount": "100.00", "notes": "Thanks"}).json()["total_amount"] == "1080.00"
    assert c.patch(f"/invoices/{inv['id']}", json={"discount_amount": "9999.00"}).status_code == 422
    assert c.patch(f"/invoices/{inv['id']}", json={}).status_code == 400
    r = c.post(f"/invoices/{inv['id']}/issue")
    assert r.status_code == 200 and r.json()["status"] == "issued" and r.json()["issued_at"]
    assert r.json()["due_date"] == (TODAY + timedelta(days=14)).isoformat()
    assert c.post(f"/invoices/{inv['id']}/issue").status_code == 409
    assert c.patch(f"/invoices/{inv['id']}", json={"notes": "sneaky"}).status_code == 409   # issued invoices are not silently edited
    assert {"invoice.issue", "invoice.update"} <= {a["action"] for a in db.t["audit_log"]}


def test_tiny_invoices_cannot_be_issued(env):
    c, db, _ = env
    db.t["services"][0].update(default_price="0.50", tax_rate="0.00")
    inv = c.post("/invoices", json={"contact_id": CONTACT, "items": [{"service_id": THERAPY}]}).json()
    assert c.post(f"/invoices/{inv['id']}/issue").status_code == 422


def test_overdue_is_derived_and_status_stays_issued(env):
    c, db, _ = env
    iid = issued(c, S1)
    next(i for i in db.t["invoices"] if i["id"] == iid)["due_date"] = (TODAY - timedelta(days=3)).isoformat()
    got = c.get(f"/invoices/{iid}").json()
    assert got["status"] == "issued" and got["display_status"] == "overdue"


def test_therapists_only_see_their_own_invoices(env):
    c, db, _ = env
    mine = sessions_invoice(c, S1).json()["id"]
    db.set_caller(ADMIN)
    theirs = c.post("/invoices", json={"contact_id": OTHER, "therapist_id": T2, "items": [{"service_id": THERAPY, "therapy_session_id": S_OTHER}]}).json()["id"]
    assert {i["id"] for i in c.get("/invoices").json()} == {mine, theirs}
    db.set_caller(T1)
    assert [i["id"] for i in c.get("/invoices").json()] == [mine]
    assert [i["id"] for i in c.get(f"/invoices?therapist_id={T2}").json()] == [mine]   # the filter can't widen scope
    for path in (f"/invoices/{theirs}", f"/invoices/{theirs}/pdf"):
        assert c.get(path).status_code == 404
    for action in ("issue", "cancel"):
        assert c.post(f"/invoices/{theirs}/{action}").status_code == 404
    assert [i["id"] for i in c.get(f"/invoices?contact_id={CONTACT}&status=draft").json()] == [mine]


def test_pdf_download(env):
    c, _, _ = env
    iid = issued(c, S1)
    r = c.get(f"/invoices/{iid}/pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF") and "INV-" in r.headers["content-disposition"]


# --- sending ---------------------------------------------------------------------------------------------


def part_paid(db, iid, amount):
    """A part-payment already on the books (invoices paid before online links were removed)."""
    rpc_record_payment(db, {"p": {"invoice_id": iid, "razorpay_payment_id": f"pay_{uuid4().hex[:6]}", "amount": amount, "method": "upi"}})


# --- reports and dashboard -----------------------------------------------------------------------------------


def test_revenue_report_counts_invoices_once_and_collected_only_from_payments(env):
    c, db, _ = env
    iid = issued(c, S1, S2)                                        # T1: one invoice, two sessions, total 2360
    part_paid(db, iid, "1000.00")
    draft = sessions_invoice(c, S3).json()                       # draft: not revenue yet
    db.set_caller(ADMIN)
    other = c.post("/invoices", json={"contact_id": OTHER, "therapist_id": T2, "items": [{"service_id": THERAPY, "therapy_session_id": S_OTHER}]}).json()
    c.post(f"/invoices/{other['id']}/issue")
    rng = f"date_from={TODAY - timedelta(days=1)}&date_to={TODAY + timedelta(days=1)}"
    rep = c.get(f"/admin/reports/revenue?{rng}").json()
    t1 = next(t for t in rep["therapists"] if t["therapist_id"] == T1)
    t2 = next(t for t in rep["therapists"] if t["therapist_id"] == T2)
    assert t1["revenue_generated"] == "2360.00"                     # one invoice, not one per session
    assert t1["collected_revenue"] == "1000.00" and t1["pending_invoice_amount"] == "1360.00"
    assert (t2["revenue_generated"], t2["collected_revenue"], t2["pending_invoice_amount"]) == ("1180.00", "0.00", "1180.00")
    assert t1["name"] == "Dr One" and t1["sessions_completed"] == 3 and t1["clients_attended"] == 1 and t1["clients_assigned"] == 2
    assert rep["totals"]["revenue_generated"] == "3540.00" and rep["totals"]["collected_revenue"] == "1000.00"
    only = c.get(f"/admin/reports/revenue?{rng}&therapist_id={T2}").json()
    assert [t["therapist_id"] for t in only["therapists"]] == [T2]
    empty = c.get(f"/admin/reports/revenue?date_from={TODAY + timedelta(days=30)}&date_to={TODAY + timedelta(days=31)}").json()
    assert empty["totals"]["revenue_generated"] == "0.00" and empty["totals"]["collected_revenue"] == "0.00"
    assert c.get(f"/admin/reports/revenue?date_from={TODAY}&date_to={TODAY - timedelta(days=1)}").status_code == 422
    assert c.get(f"/admin/reports/revenue?date_from={TODAY - timedelta(days=500)}&date_to={TODAY}").status_code == 422
    for who in (T1, MANAGER):
        db.set_caller(who)
        assert c.get(f"/admin/reports/revenue?{rng}").status_code == 403


def test_therapist_dashboard_is_scoped_to_the_therapist(env):
    c, db, _ = env
    iid = issued(c, S1, S2)
    part_paid(db, iid, "1000.00")
    sessions_invoice(c, S3)
    db.t["session_notes"] = [{"session_id": S1}]                  # s2, s3 have no notes yet
    db.t["appointments"] = []
    dash = c.get("/dashboard/therapist").json()
    assert dash["assigned_clients"] == 2 and dash["completed_sessions"] == 3 and dash["pending_session_notes"] == 2
    assert (dash["draft_invoices"], dash["unpaid_invoices"], dash["unpaid_balance"]) == (1, 1, "1360.00")
    db.set_caller(T2)
    other = c.get("/dashboard/therapist").json()
    assert other["assigned_clients"] == 1 and other["draft_invoices"] == 0 and other["unpaid_invoices"] == 0
    db.set_caller(ADMIN)
    assert c.get("/dashboard/therapist").status_code == 403


# --- people, not ids -------------------------------------------------------------------------------------


def test_invoices_show_client_and_therapist_names_everywhere(env):
    c, db, _ = env
    created = sessions_invoice(c, S1).json()
    assert created["contact_name"] == "Meera" and created["therapist_name"] == "Dr One"
    iid = created["id"]
    steps = [lambda: c.get(f"/invoices/{iid}"), lambda: c.patch(f"/invoices/{iid}", json={"notes": "draft edit"}),
             lambda: c.post(f"/invoices/{iid}/issue"), lambda: (db.set_caller(ADMIN), c.post(f"/invoices/{iid}/cancel"))[1]]
    for step in steps:                       # every endpoint that returns an invoice carries the names
        response = step()
        assert response.status_code in (200, 202), response.text
        assert response.json()["contact_name"] == "Meera" and response.json()["therapist_name"] == "Dr One"
    db.set_caller(T1)
    nomail = c.post("/invoices", json={"contact_id": NOMAIL, "items": [{"service_id": THERAPY}]}).json()
    listed = {i["id"]: i for i in c.get("/invoices").json()}
    assert listed[iid]["contact_name"] == "Meera" and listed[nomail["id"]]["contact_name"] == "Noor"   # a list needs no extra lookups
    db.set_caller(ADMIN)
    other = c.post("/invoices", json={"contact_id": OTHER, "therapist_id": T2, "items": [{"service_id": THERAPY}]}).json()
    names = {i["id"]: (i["contact_name"], i["therapist_name"]) for i in c.get("/invoices").json()}
    assert names[iid] == ("Meera", "Dr One") and names[other["id"]] == ("Ben", "Dr Two")


def test_names_are_present_even_if_a_lookup_fails(env):
    c, db, _ = env
    iid = sessions_invoice(c, S1).json()["id"]
    db.admin.users.pop(T1)           # therapist account vanished from auth; claims still resolve for this request
    from app.users.service import invalidate_users
    invalidate_users()               # (the staff directory is cached for a minute; a real removal invalidates it)
    row = next(i for i in db.t["invoices"] if i["id"] == iid)
    from app.billing.service import attach_names
    out = attach_names(db, [row])[0]
    assert out["contact_name"] == "Meera" and out["therapist_name"] is None


# --- GET /services/{id} ------------------------------------------------------------------------------------


def test_a_single_service_can_be_read_by_staff_with_inactive_ones_admin_only(env):
    c, db, _ = env
    got = c.get(f"/services/{THERAPY}")
    assert got.status_code == 200 and got.json()["id"] == THERAPY and got.json()["default_price"] == "1000.00"
    assert got.json()["tax_rate"] == "18.00" and got.json()["category"] == "therapy"
    next(s for s in db.t["services"] if s["id"] == CONSULT)["status"] = "inactive"
    assert c.get(f"/services/{CONSULT}").status_code == 404                  # therapist: inactive doesn't exist
    db.set_caller(MANAGER)
    assert c.get(f"/services/{THERAPY}").status_code == 200 and c.get(f"/services/{CONSULT}").status_code == 404
    db.set_caller(ADMIN)
    assert c.get(f"/services/{CONSULT}").json()["status"] == "inactive"       # admin sees everything, like the list
    assert c.get(f"/services/{uuid4()}").status_code == 404
    assert c.get("/services/not-a-uuid").status_code == 422
    db.set_caller(CUSTOMER)
    assert c.get(f"/services/{THERAPY}").status_code == 403


# --- settling by hand, and paid = bookable: the case may book what its paid invoice lines cover ---------------

CASE = str(uuid4())


def open_case(db, contact=CONTACT, stage="therapy"):
    db.t["cases"] = [{"id": CASE, "contact_id": contact, "pathway": "therapy", "stage": stage, "therapist_id": T1, "lead_id": None,
                      "triage_notes": None, "coordinator_id": None, "created_at": TODAY.isoformat() + "T00:00:00+00:00",
                      "updated_at": TODAY.isoformat() + "T00:00:00+00:00"}]
    db.t["case_steps"] = []


def entitlements(db, case=CASE):
    from app.cases import service as cases_service
    got = cases_service.get_case(db, case)
    return {e["category"]: e for e in got["entitlements"]}, got


def linked_invoice(c, items):
    r = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "case_id": CASE, "items": items})
    assert r.status_code == 201, r.text
    assert c.post(f"/invoices/{r.json()['id']}/issue").status_code == 200
    return r.json()["id"]


def test_mark_paid_settles_the_invoice_and_unlocks_what_its_lines_cover(env):
    c, db, _ = env
    open_case(db)
    db.set_caller(ADMIN)
    iid = linked_invoice(c, [{"service_id": CONSULT}, {"service_id": THERAPY, "quantity": 4}])
    assert c.get(f"/invoices/{iid}").json()["case_id"] == CASE
    e, _ = entitlements(db)
    assert e["consultation"]["paid"] == 0 and e["therapy"]["paid"] == 0               # nothing is bookable before payment
    r = c.post(f"/invoices/{iid}/mark-paid")
    assert r.status_code == 200
    assert r.json()["status"] == "paid" and r.json()["balance_due"] == "0.00" and r.json()["payments"][0]["method"] == "manual"
    e, _ = entitlements(db)
    assert (e["consultation"]["paid"], e["therapy"]["paid"], e["assessment"]["paid"]) == (1, 4, 0)
    assert e["therapy"]["payment_status"] == "paid" and e["therapy"]["remaining"] == 4
    assert c.post(f"/invoices/{iid}/mark-paid").status_code == 409                       # already paid


def test_you_cannot_book_more_than_the_invoice_covers(env):
    """Invoice for 1 consultation + 4 therapy: a 2nd consultation and a 5th session are refused."""
    from app.cases import service as cases_service
    c, db, _ = env
    open_case(db, stage="therapy")
    db.set_caller(ADMIN)
    iid = linked_invoice(c, [{"service_id": CONSULT}, {"service_id": THERAPY, "quantity": 4}])
    c.post(f"/invoices/{iid}/mark-paid")

    def booked(kind, status="scheduled"):
        db.t["appointments"].append({"id": str(uuid4()), "case_id": CASE, "appointment_type": kind, "status": status,
                                     "start_at": "2999-01-01T10:00:00+00:00"})

    for _ in range(4):
        _, case = entitlements(db)
        cases_service.check_bookable(db, case, "therapy")
        booked("therapy")
    _, case = entitlements(db)
    with pytest.raises(cases_service.BookingBlockedError, match="All 4 paid therapy sessions are booked"):
        cases_service.check_bookable(db, case, "therapy")
    db.t["cases"][0]["stage"] = "triaged"
    booked("consultation", "completed")
    _, case = entitlements(db)
    with pytest.raises(cases_service.BookingBlockedError, match="consultation are booked"):
        cases_service.check_bookable(db, case, "consultation")
    # A cancelled booking gives its unit back.
    next(a for a in db.t["appointments"] if a["appointment_type"] == "therapy")["status"] = "cancelled"
    e, _ = entitlements(db)
    assert e["therapy"]["remaining"] == 1


def test_a_package_service_covers_several_bookings(env):
    c, db, _ = env
    open_case(db)
    next(s for s in db.t["services"] if s["id"] == THERAPY)["units_included"] = 4
    db.set_caller(ADMIN)
    iid = linked_invoice(c, [{"service_id": THERAPY, "quantity": 2}])
    c.post(f"/invoices/{iid}/mark-paid")
    e, _ = entitlements(db)
    assert e["therapy"]["paid"] == 8                                                       # 2 packages x 4 sessions


def test_waive_counts_as_paid_but_draft_and_cancelled_invoices_do_not(env):
    c, db, _ = env
    open_case(db)
    db.set_caller(ADMIN)
    waived = linked_invoice(c, [{"service_id": CONSULT}])
    r = c.post(f"/invoices/{waived}/waive")
    assert r.status_code == 200 and r.json()["status"] == "waived" and r.json()["balance_due"] == "0.00"
    e, _ = entitlements(db)
    assert e["consultation"]["paid"] == 1 and e["consultation"]["payment_status"] == "waived"
    c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "case_id": CASE, "items": [{"service_id": THERAPY}]})  # draft
    cancelled = linked_invoice(c, [{"service_id": THERAPY}])
    assert c.post(f"/invoices/{cancelled}/cancel").status_code == 200
    e, _ = entitlements(db)
    assert e["therapy"]["paid"] == 0


def test_a_gateway_paid_invoice_unlocks_booking_too(env):
    c, db, _ = env
    open_case(db)
    db.set_caller(ADMIN)
    iid = linked_invoice(c, [{"service_id": CONSULT}])
    inv = next(i for i in db.t["invoices"] if i["id"] == iid)
    inv.update(status="paid", amount_paid=inv["total_amount"], balance_due="0.00")        # what the Razorpay webhook does
    e, _ = entitlements(db)
    assert e["consultation"]["paid"] == 1


def test_an_unlinked_invoice_can_still_be_marked_paid(env):
    c, db, _ = env
    iid = issued(c, S1)                    # issued by the therapist
    db.set_caller(ADMIN)
    assert c.post(f"/invoices/{iid}/mark-paid").json()["status"] == "paid"


def test_draft_invoices_cannot_be_settled_and_only_staff_who_may_see_them_can(env):
    c, db, _ = env
    open_case(db)
    db.set_caller(ADMIN)
    draft = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "items": [{"service_id": CONSULT}]}).json()["id"]
    assert c.post(f"/invoices/{draft}/mark-paid").status_code == 409
    assert c.post(f"/invoices/{draft}/waive").status_code == 409
    iid = linked_invoice(c, [{"service_id": CONSULT}])
    db.set_caller(CUSTOMER)
    assert c.post(f"/invoices/{iid}/mark-paid").status_code == 403
    db.set_caller(T2)                                                                  # a clinician cannot reach another clinician's invoice
    assert c.post(f"/invoices/{iid}/mark-paid").status_code in (403, 404)
    assert c.post(f"/invoices/{iid}/waive").status_code in (403, 404)
    e, _ = entitlements(db)
    assert e["consultation"]["paid"] == 0
    db.set_caller(MANAGER)                                                             # any staff role may settle an invoice they can see
    assert c.post(f"/invoices/{iid}/mark-paid").status_code == 200
    e, _ = entitlements(db)
    assert e["consultation"]["paid"] == 1


def test_the_issuer_can_settle_but_not_cancel_their_own_issued_invoice(env):
    c, db, _ = env
    open_case(db)
    db.set_caller(ADMIN)
    iid = linked_invoice(c, [{"service_id": CONSULT}])                                 # issued under T1
    db.set_caller(T1)
    assert c.post(f"/invoices/{iid}/cancel").status_code == 403                        # issued: only ops cancel
    assert c.post(f"/invoices/{iid}/mark-paid").status_code == 200


def test_a_case_of_another_client_cannot_be_linked(env):
    c, db, _ = env
    open_case(db, contact=OTHER)
    db.set_caller(ADMIN)
    r = c.post("/invoices", json={"contact_id": CONTACT, "therapist_id": T1, "case_id": CASE, "items": [{"service_id": CONSULT}]})
    assert r.status_code == 422


def test_an_assessment_service_is_always_one_unit(env):
    c, db, _ = env
    db.set_caller(ADMIN)
    r = c.post("/services", json={"name": "Assessment", "category": "assessment", "default_price": "5000", "units_included": 4})
    assert r.status_code == 201 and r.json()["units_included"] == 1
    sid = r.json()["id"]
    assert c.patch(f"/services/{sid}", json={"units_included": 6}).json()["units_included"] == 1
    t = c.post("/services", json={"name": "Package", "category": "therapy", "default_price": "800", "units_included": 4}).json()
    assert t["units_included"] == 4
    assert c.patch(f"/services/{t['id']}", json={"category": "assessment"}).json()["units_included"] == 1
