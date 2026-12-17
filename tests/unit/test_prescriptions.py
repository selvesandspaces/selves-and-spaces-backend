"""Prescriptions under a consultation: admin and psychiatrists only. Supabase is faked in memory."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, MANAGER, THERAPIST, PSY1, PSY2, PSY3, CUSTOMER = (str(uuid4()) for _ in range(7))
CONTACT, OTHER = str(uuid4()), str(uuid4())
CONSULT, CANCELLED, OTHER_CONSULT = str(uuid4()), str(uuid4()), str(uuid4())
ITEM = {"medicine_name": "Sertraline", "dosage": "50 mg", "frequency": "1-0-0-1", "duration_days": 14, "food_timing": "after_food"}


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"]), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(THERAPIST, "t@x.com", ["specialist"]), make_user(PSY1, "p1@x.com", ["consultant"]),
        make_user(PSY2, "p2@x.com", ["consultant"]), make_user(PSY3, "p3@x.com", ["consultant"]),
        make_user(CUSTOMER, "c@x.com"),
    ]
    db = FakeDB(users, PSY1)
    db.t["contacts"] = [{"id": CONTACT, "full_name": "Meera"}, {"id": OTHER, "full_name": "Ben"}]
    db.t["therapist_assignments"] = [
        {"id": "a1", "contact_id": CONTACT, "therapist_id": PSY1, "status": "active"},
        {"id": "a2", "contact_id": CONTACT, "therapist_id": PSY2, "status": "active"},
        {"id": "a3", "contact_id": CONTACT, "therapist_id": THERAPIST, "status": "active"},
        {"id": "a4", "contact_id": OTHER, "therapist_id": PSY3, "status": "active"},
    ]
    base = {"appointment_id": None, "consultation_date": "2026-12-01T10:00:00+05:30", "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z"}
    db.t["consultations"] = [
        {**base, "id": CONSULT, "contact_id": CONTACT, "therapist_id": THERAPIST, "status": "completed"},
        {**base, "id": CANCELLED, "contact_id": CONTACT, "therapist_id": THERAPIST, "status": "cancelled"},
        {**base, "id": OTHER_CONSULT, "contact_id": OTHER, "therapist_id": PSY3, "status": "completed"},
    ]
    db.t["prescriptions"], db.t["prescription_items"], db.t["audit_log"] = [], [], []
    patch_supabase(monkeypatch, db, "app.prescriptions.router", "app.therapy.router", "app.crm.router")
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


def write(c, items=None, consult=CONSULT, **extra):
    return c.post(f"/consultations/{consult}/prescriptions", json={"items": items or [ITEM], **extra})


def test_psychiatrist_writes_and_reads_a_prescription_with_several_medicines(env):
    c, db = env
    second = {"medicine_name": "Clonazepam", "frequency": "0-0-0-1", "duration_days": 7, "food_timing": "before_food"}
    r = write(c, [ITEM, second], notes="Review in two weeks")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["prescribed_by"] == PSY1 and body["notes"] == "Review in two weeks"
    assert [i["medicine_name"] for i in body["items"]] == ["Sertraline", "Clonazepam"]
    assert body["items"][0]["frequency"] == "1-0-0-1" and body["items"][0]["food_timing"] == "after_food"
    listed = c.get(f"/consultations/{CONSULT}/prescriptions").json()
    assert len(listed) == 1 and len(listed[0]["items"]) == 2
    assert c.get(f"/prescriptions/{body['id']}").json()["id"] == body["id"]
    assert any(a["action"] == "prescription.create" for a in db.t["audit_log"])
    assert "Sertraline" not in str(db.t["audit_log"])                      # the trail never copies clinical text


def test_a_plain_therapist_manager_and_customer_never_reach_prescriptions(env):
    c, db = env
    pid = write(c).json()["id"]
    for who in (THERAPIST, MANAGER, CUSTOMER):
        db.set_caller(who)
        assert c.get(f"/consultations/{CONSULT}/prescriptions").status_code == 403
        assert write(c).status_code == 403
        assert c.get(f"/prescriptions/{pid}").status_code == 403
        assert c.patch(f"/prescriptions/{pid}", json={"notes": "x"}).status_code == 403
        assert c.delete(f"/prescriptions/{pid}").status_code == 403


def test_prescriptions_never_leak_into_the_consultation_payload(env):
    c, db = env
    write(c)
    db.set_caller(THERAPIST)
    row = c.get(f"/consultations/{CONSULT}").json()
    assert "prescriptions" not in row and "Sertraline" not in str(row)


def test_only_assigned_psychiatrists_reach_a_client_and_only_the_author_edits(env):
    c, db = env
    pid = write(c).json()["id"]
    db.set_caller(PSY3)                                                    # not assigned to this client: it does not exist
    assert c.get(f"/consultations/{CONSULT}/prescriptions").status_code == 404
    assert c.get(f"/prescriptions/{pid}").status_code == 404
    db.set_caller(PSY2)                                                    # assigned, but not the prescriber
    assert c.get(f"/prescriptions/{pid}").status_code == 200
    assert c.patch(f"/prescriptions/{pid}", json={"notes": "hijack"}).status_code == 403
    assert c.delete(f"/prescriptions/{pid}").status_code == 403
    db.set_caller(ADMIN)
    assert c.patch(f"/prescriptions/{pid}", json={"notes": "admin note"}).status_code == 200
    assert any(a["action"] == "prescription.update" for a in db.t["audit_log"])


def test_update_replaces_the_medicine_list_and_delete_removes_everything(env):
    c, db = env
    pid = write(c).json()["id"]
    new = {"medicine_name": "Escitalopram", "frequency": "1-0-1", "duration_days": 30}
    r = c.patch(f"/prescriptions/{pid}", json={"items": [new]})
    assert r.status_code == 200 and [i["medicine_name"] for i in r.json()["items"]] == ["Escitalopram"]
    assert len(db.t["prescription_items"]) == 1
    assert c.patch(f"/prescriptions/{pid}", json={}).status_code == 400
    assert c.delete(f"/prescriptions/{pid}").status_code == 204
    assert db.t["prescriptions"] == [] and db.t["prescription_items"] == []
    assert c.get(f"/prescriptions/{pid}").status_code == 404


@pytest.mark.parametrize("bad", [
    {"frequency": "1"}, {"frequency": "1-0"}, {"frequency": "morning"}, {"frequency": "1-0-0-1-1"}, {"frequency": "1-0-0-x"},
    {"duration_days": 0}, {"duration_days": 400}, {"medicine_name": "  "}, {"food_timing": "during"},
])
def test_validation(env, bad):
    c, _ = env
    assert write(c, [{**ITEM, **bad}]).status_code == 422


@pytest.mark.parametrize("ok", ["1-0-0-1", "1-0-1", "0.5-0-0-1", "2-1-1-1"])
def test_frequency_formats_accepted(env, ok):
    c, _ = env
    assert write(c, [{**ITEM, "frequency": ok}]).status_code == 201


def test_empty_list_unknown_consultation_and_cancelled_consultation(env):
    c, _ = env
    assert c.post(f"/consultations/{CONSULT}/prescriptions", json={"items": []}).status_code == 422
    assert write(c, consult=str(uuid4())).status_code == 404
    assert write(c, consult=CANCELLED).status_code == 409
    assert write(c, consult=OTHER_CONSULT).status_code == 404               # another client's consultation


def test_prescription_pdf_for_prescribers_only_and_scoped_to_their_clients(env):
    c, db = env
    pid = write(c, [ITEM]).json()["id"]
    r = c.get(f"/prescriptions/{pid}/pdf")
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and r.headers["content-type"] == "application/pdf"
    assert "attachment" in r.headers["content-disposition"]
    db.set_caller(ADMIN)
    assert c.get(f"/prescriptions/{pid}/pdf").status_code == 200
    db.set_caller(PSY3)                       # a psychiatrist with no access to this client
    assert c.get(f"/prescriptions/{pid}/pdf").status_code == 404
    for who in (THERAPIST, MANAGER, CUSTOMER):
        db.set_caller(who)
        assert c.get(f"/prescriptions/{pid}/pdf").status_code == 403
