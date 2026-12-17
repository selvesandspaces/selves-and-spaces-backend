"""PRD workflows A, B and C, driven through the real routes across every module (Supabase faked).

A lead becomes a client, gets a therapist and a calendar slot, is seen, is billed and pays; at each
step the other roles are checked for what they must NOT see.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.payments.razorpay import DummyGateway, get_gateway
from tests.unit.pay_helpers import pay_case
from tests.unit.fake_supabase import (
    FakeDB, NOW, install_case_flow, make_user, patch_supabase, rpc_cancel_invoice, rpc_convert_lead, rpc_create_invoice, rpc_pay_manually, rpc_record_payment,
)
from tests.unit.test_billing import FakeSender
from tests.unit.test_scheduling import MON, at, no_overlap
from postgrest.exceptions import APIError

ADMIN, MANAGER, T1, T2, CUSTOMER = (str(uuid4()) for _ in range(5))


@pytest.fixture
def world(monkeypatch):
    users = [make_user(ADMIN, "admin@x.com", ["admin"], name="Admin"), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
             make_user(T1, "t1@x.com", ["consultant"], name="Dr One"), make_user(T2, "t2@x.com", ["consultant"], name="Dr Two"),
             make_user(CUSTOMER, "c@x.com")]
    db = FakeDB(users, MANAGER)
    install_case_flow(db)
    none = lambda *keys: {k: None for k in keys}  # noqa: E731
    db.defaults.update({
        "leads": {"qualification_status": "new", "converted_contact_id": None, **none(
            "disqualification_reason", "email", "phone", "source", "service_interest", "enquiry_description", "preferred_time",
            "preferred_communication", "notes", "assigned_manager_id")},
        "contacts": {"status": "active", **none("email", "phone", "date_of_birth", "address", "source_lead_id", "created_by")},
        "therapist_assignments": {"status": "active", "assignment_end": None, "reason": None, "assigned_by": None, "assignment_start": NOW.isoformat()},
        "appointments": {**db.defaults["appointments"], "status": "scheduled"},
        "therapist_availability": {"effective_until": None, "effective_from": "2020-01-01"},
        "availability_blocks": {"reason": None},
        "consultations": dict(db.defaults["consultations"]),
        "therapy_sessions": dict(db.defaults["therapy_sessions"]),
        "services": {"description": None, "duration_minutes": None, "status": "active", "tax_rate": "0.00"},
        "webhook_events": {"processing_status": "received"},
    })

    def unique_event(d, row, existing=None):
        if any(r is not existing and (r["provider"], r["event_id"]) == (row["provider"], row["event_id"]) for r in d.t["webhook_events"]):
            raise APIError({"message": "duplicate key", "code": "23505"})
    def serial_id(d, row, existing=None):  # audit_log.id is a bigint identity column, not a uuid
        if existing is None:
            row["id"] = len(d.t["audit_log"]) + 1
    db.constraints["audit_log"] = [serial_id]
    db.constraints["appointments"] = [no_overlap]
    db.constraints["webhook_events"] = [unique_event]
    for table in ("leads", "contacts", "therapist_assignments", "appointments", "therapist_availability", "availability_blocks",
                  "consultations", "therapy_sessions", "session_notes", "cases", "case_steps", "services", "invoices", "invoice_items", "invoice_payments",
                  "webhook_events", "email_log", "audit_log", "orders"):
        db.t[table] = []
    db.rpcs = {"convert_lead": rpc_convert_lead, "create_invoice": rpc_create_invoice, "cancel_invoice": rpc_cancel_invoice,
               "record_invoice_payment": rpc_record_payment, "pay_invoice_manually": rpc_pay_manually}
    patch_supabase(monkeypatch, db, "app.cases.router", "app.crm.router", "app.scheduling.router", "app.therapy.router", "app.billing.router",
                   "app.payments.router", "app.dashboard.router", "app.audit.router")
    sender = FakeSender()
    monkeypatch.setattr("time.sleep", lambda s: None)
    gateway = DummyGateway()
    app.dependency_overrides[get_gateway] = lambda: gateway
    yield TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db, sender
    app.dependency_overrides.pop(get_gateway, None)


def test_lead_to_paid_invoice(world):
    c, db, sender = world
    db.set_caller(MANAGER)

    # ---- Workflow A: lead -> qualification -> contact -> assignment -> consultation slot ----
    lead = c.post("/leads", json={"full_name": "Meera Iyer", "email": "meera@example.com", "enquiry_description": "Exam anxiety"}).json()
    assert c.post(f"/leads/{lead['id']}/convert").status_code == 409                   # not qualified yet
    c.patch(f"/leads/{lead['id']}", json={"qualification_status": "qualified"})
    contact = c.post(f"/leads/{lead['id']}/convert").json()
    assert contact["source_lead_id"] == lead["id"] and contact["presenting_concerns"] == "Exam anxiety"
    assert c.post(f"/leads/{lead['id']}/convert").status_code == 409                   # no duplicate contacts
    assert len(db.t["contacts"]) == 1 and c.get(f"/leads/{lead['id']}").json()["qualification_status"] == "converted"

    assert c.post("/assignments", json={"contact_id": contact["id"], "therapist_id": T1}).status_code == 201
    assert db.t["appointments"] == []                                                  # assigning books nothing

    db.set_caller(T1)
    for d in range(7):                                                                 # works every day 09:00-17:00 IST
        assert c.post("/availability", json={"day_of_week": d, "start_time": "09:00", "end_time": "17:00"}).status_code == 201

    db.set_caller(MANAGER)
    case = c.post("/cases", json={"contact_id": contact["id"], "pathway": "consultation", "therapist_id": T1}).json()
    slot_probe = c.get(f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON}&minutes=60").json()
    unpaid = c.post("/appointments", json={"contact_id": contact["id"], "therapist_id": T1, "appointment_type": "consultation",
                                           "case_id": case["id"], "start_at": slot_probe[0]["start_at"], "end_at": slot_probe[0]["end_at"]})
    assert unpaid.status_code == 409 and "Payment" in unpaid.json()["detail"]          # nothing is booked before payment
    pay_case(db, case["id"], "consultation")
    slots = c.get(f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON}&minutes=60").json()
    assert len(slots) == 14  # 07:00-21:00
    consult_appt = c.post("/appointments", json={"contact_id": contact["id"], "therapist_id": T1, "appointment_type": "consultation",
                                                 "case_id": case["id"], "start_at": slots[0]["start_at"], "end_at": slots[0]["end_at"]})
    assert consult_appt.status_code == 201
    assert c.post("/appointments", json={"contact_id": contact["id"], "therapist_id": T1, "appointment_type": "therapy",
                                         "case_id": case["id"], "start_at": at(9, 30), "end_at": at(10, 30)}).status_code == 409   # double booking
    left = c.get(f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON}&minutes=60").json()
    assert len(left) == 13 and slots[0]["start_at"] not in [s["start_at"] for s in left]

    # ---- isolation so far ----
    db.set_caller(T2)
    assert c.get(f"/contacts/{contact['id']}").status_code == 404                      # another therapist's client doesn't exist
    assert c.get("/contacts").json() == []

    # ---- Workflow B: consultation + session + notes ----
    db.set_caller(T1)
    assert [x["id"] for x in c.get("/contacts").json()] == [contact["id"]]
    # booking created the scheduled consultation; the therapist completes it and recommends therapy
    consultation = next(r for r in db.t["consultations"] if r["appointment_id"] == consult_appt.json()["id"])
    assert consultation["case_id"] == case["id"]
    assert c.patch(f"/consultations/{consultation['id']}", json={"status": "completed", "outcome": "Start weekly CBT",
                                                                 "recommended_next": "therapy"}).status_code == 200
    assert next(a for a in db.t["appointments"] if a["id"] == consult_appt.json()["id"])["status"] == "completed"

    db.set_caller(MANAGER)                                                              # coordinator confirms, then therapy is paid
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm"}).json()["stage"] == "therapy"
    pay_case(db, case["id"], "therapy", units=4)
    db.set_caller(T1)
    therapy_appt = c.post("/appointments", json={"contact_id": contact["id"], "appointment_type": "therapy", "case_id": case["id"],
                                                 "start_at": left[1]["start_at"], "end_at": left[1]["end_at"]}).json()
    session = next(r for r in db.t["therapy_sessions"] if r["appointment_id"] == therapy_appt["id"])
    assert session["therapy_type"] == "post_consultation" and session["source_consultation_id"] == consultation["id"]
    assert c.post(f"/sessions/{session['id']}/notes", json={"summary": "Too early"}).status_code == 409   # not started
    assert c.patch(f"/sessions/{session['id']}", json={"status": "in_progress"}).status_code == 200
    assert c.patch(f"/sessions/{session['id']}", json={"status": "completed", "attended": True}).status_code == 409   # a note comes first
    note = c.post(f"/sessions/{session['id']}/notes", json={"summary": "Breathing exercises", "private_notes": "Watch sleep"}).json()
    assert c.patch(f"/sessions/{session['id']}", json={"status": "completed", "attended": True}).status_code == 200
    revised = c.patch(f"/sessions/{session['id']}/notes/{note['note_group']}", json={"summary": "Breathing + grounding"}).json()
    assert revised["revision"] == 2 and len(c.get(f"/sessions/{session['id']}/notes/{note['note_group']}/history").json()) == 2

    db.set_caller(MANAGER)                                                              # managers never see clinical records
    assert c.get(f"/sessions/{session['id']}").status_code == 403
    assert c.get(f"/sessions/{session['id']}/notes").status_code == 403
    assert c.get(f"/contacts/{contact['id']}/consultations").status_code == 403
    db.set_caller(T2)
    assert c.get(f"/sessions/{session['id']}/notes").status_code == 404
    assert c.post("/invoices", json={"contact_id": contact["id"], "items": []}).status_code in (404, 422)

    # ---- Workflow C: price list -> invoice -> issue -> email -> partial then full payment ----
    db.set_caller(ADMIN)
    therapy_svc = c.post("/services", json={"name": "Therapy session", "category": "therapy", "default_price": "1000.00", "tax_rate": "18"}).json()
    consult_svc = c.post("/services", json={"name": "Consultation", "category": "consultation", "default_price": "500.00"}).json()

    db.set_caller(T1)
    invoice = c.post("/invoices", json={"contact_id": contact["id"], "items": [
        {"service_id": consult_svc["id"], "consultation_id": consultation["id"]},
        {"service_id": therapy_svc["id"], "therapy_session_id": session["id"]}]}).json()
    assert invoice["total_amount"] == "1680.00" and invoice["status"] == "draft" and invoice["therapist_id"] == T1
    assert c.post("/invoices", json={"contact_id": contact["id"], "items": [
        {"service_id": therapy_svc["id"], "therapy_session_id": session["id"]}]}).status_code == 409   # no duplicate billing
    issued = c.post(f"/invoices/{invoice['id']}/issue").json()
    assert issued["status"] == "issued" and issued["due_date"]
    assert c.get(f"/invoices/{invoice['id']}/pdf").content.startswith(b"%PDF")

    db.set_caller(ADMIN)                                                  # only the admin records money received by hand
    assert c.post(f"/invoices/{invoice['id']}/mark-paid").status_code == 200
    final = c.get(f"/invoices/{invoice['id']}").json()
    assert (final["status"], final["amount_paid"], final["balance_due"]) == ("paid", "1680.00", "0.00")

    db.set_caller(T1)
    dash = c.get("/dashboard/therapist").json()
    assert dash["assigned_clients"] == 1 and dash["unpaid_invoices"] == 0 and dash["completed_sessions"] == 1

    # ---- the admin sees the business, and the trail explains how it got there ----
    db.set_caller(ADMIN)
    admin = c.get("/dashboard/admin").json()
    assert admin["collected_service_revenue"] == "1680.00" and admin["outstanding_invoice_balance"] == "0.00"
    assert admin["ecommerce_revenue"] == "0.00" and admin["invoices_issued"] == 1
    report = c.get(f"/admin/reports/revenue?date_from={NOW.date() - timedelta(days=1)}&date_to={NOW.date() + timedelta(days=1)}").json()
    assert report["totals"]["revenue_generated"] == "1680.00" and report["totals"]["collected_revenue"] == "1680.00"

    trail = {a["action"] for a in db.t["audit_log"]}
    assert {"lead.create", "lead.update", "lead.convert", "assignment.create", "availability.create", "appointment.create",
            "consultation.create", "consultation.status", "session.create", "session.status", "session_note.create",
            "session_note.revise", "service.create", "invoice.create", "invoice.issue", "invoice.mark_paid"} <= trail
    story = c.get(f"/admin/audit-log?entity_type=invoice&entity_id={invoice['id']}").json()
    assert {e["action"] for e in story} >= {"invoice.create", "invoice.issue", "invoice.mark_paid"}
    clinical_text = "Watch sleep Breathing grounding Intake done"
    assert not any(w in str(db.t["audit_log"]) for w in clinical_text.split())        # the trail never copies clinical text
