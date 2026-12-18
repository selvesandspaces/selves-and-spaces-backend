"""The coordinator's journey: triage -> consultation -> recommendation -> confirmation -> assessment / therapy."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit import pay_helpers
from tests.unit.fake_supabase import FakeDB, install_case_flow, make_user, patch_supabase

ADMIN, MANAGER, T1, T2, CUSTOMER, SPEC = (str(uuid4()) for _ in range(6))
LEAD = str(uuid4())
WHEN = {"start_at": "2026-12-01T10:00:00+05:30", "end_at": "2026-12-01T11:00:00+05:30"}
CONSULT = {"consultation_date": "2026-12-01T10:00:00+05:30"}


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"]),
        make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(T1, "t1@x.com", ["consultant"]),
        make_user(T2, "t2@x.com", ["consultant"]),
        make_user(CUSTOMER, "c@x.com"),
        make_user(SPEC, "spec@x.com", ["specialist"]),
    ]
    db = FakeDB(users, MANAGER)
    install_case_flow(db)
    db.t["leads"] = [{"id": LEAD, "full_name": "Meera", "qualification_status": "new", "converted_contact_id": None}]
    db.t["therapist_assignments"] = []
    patch_supabase(monkeypatch, db, "app.cases.router", "app.therapy.router", "app.crm.router", "app.scheduling.router")
    pay_helpers.DB = db
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


def as_(db, uid):
    db.set_caller(uid)


def triage(c, paid=True, **extra):
    r = c.post("/cases", json={"lead_id": LEAD, "pathway": "consultation", **extra})
    assert r.status_code == 201, r.text
    pathway = extra.get("pathway", "consultation")
    if paid:
        pay(c, r.json(), pathway, **({"sessions_allowed": 5} if pathway == "therapy" else {}))
    return r.json()


def pay(c, case, pathway="consultation", **extra):
    pay_helpers.pay_case(None, case["id"], pathway, units=extra.get("sessions_allowed"))


def book(c, db, case, kind, therapist=T1):
    """Booking (as the coordinator) is what creates the scheduled record."""
    db.t["therapist_availability"] = []
    as_(db, MANAGER)
    r = c.post("/appointments", json={"contact_id": case["contact_id"], "therapist_id": therapist, "appointment_type": kind,
                                      "case_id": case["id"], "override_hours": True, **WHEN})
    assert r.status_code == 201, r.text
    return r.json()


def assign(db, contact, therapist):
    db.t["therapist_assignments"].append({"id": str(uuid4()), "contact_id": contact, "therapist_id": therapist, "status": "active"})


def test_the_case_shows_its_coordinators_name(env):
    c, db = env
    case = triage(c)
    got = c.get(f"/cases/{case['id']}").json()
    assert got["coordinator_name"] == "mgr"
    db.admin.users[MANAGER].user_metadata = {"name": "Asha"}
    assert c.get(f"/cases/{case['id']}").json()["coordinator_name"] == "Asha"


def test_the_consultant_is_cleared_when_the_consultation_completes(env):
    c, db = env
    case = triage(c, therapist_id=T1)
    assert case["therapist_id"] == T1
    run_consultation(c, db, case, next_step="assessment")
    as_(db, MANAGER)
    assert c.get(f"/cases/{case['id']}").json()["therapist_id"] is None


def test_confirming_an_assessment_needs_a_coordinator_and_no_therapist(env):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case, next_step="assessment")
    as_(db, MANAGER)
    url = f"/cases/{case['id']}/confirm-next"
    assert c.post(url, json={"decision": "confirm"}).status_code == 422                                   # no coordinator
    assert c.post(url, json={"decision": "confirm", "assessment_coordinator_id": CUSTOMER}).status_code == 422
    assert c.post(url, json={"decision": "confirm", "assessment_coordinator_id": T1, "therapist_id": T2}).status_code == 422
    r = c.post(url, json={"decision": "confirm", "assessment_coordinator_id": T1})
    assert r.status_code == 200 and r.json()["stage"] == "assessment" and r.json()["assessment_coordinator_id"] == T1


def test_a_consultation_case_only_takes_the_admin_or_a_consultant(env):
    c, db = env
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    r = c.post("/cases", json={"lead_id": LEAD, "pathway": "consultation", "therapist_id": T2})
    assert r.status_code == 422 and "consultant" in r.json()["detail"]
    assert c.post("/cases", json={"lead_id": LEAD, "pathway": "consultation", "therapist_id": ADMIN}).status_code == 201


def test_a_therapy_case_takes_a_specialist_or_the_admin(env):
    c, db = env
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    assert c.post("/cases", json={"lead_id": LEAD, "pathway": "therapy", "therapist_id": T2}).status_code == 201


def test_triage_converts_the_lead_and_opens_a_case(env):
    c, db = env
    case = triage(c, triage_notes="Anxious, wants to talk first")
    assert case["stage"] == "triaged" and case["pathway"] == "consultation" and case["coordinator_id"] == MANAGER
    assert db.t["leads"][0]["qualification_status"] == "converted"
    assert any(a["action"] == "case.open" for a in db.t["audit_log"])


@pytest.mark.parametrize("pathway", ["assessment", "therapy"])
def test_direct_pathways_skip_the_consultation(env, pathway):
    c, _ = env
    assert triage(c, pathway=pathway)["stage"] == pathway


def test_disqualified_lead_cannot_open_a_case(env):
    c, db = env
    db.t["leads"][0]["qualification_status"] = "disqualified"
    assert c.post("/cases", json={"lead_id": LEAD, "pathway": "consultation"}).status_code == 409


def test_case_needs_exactly_one_subject(env):
    c, _ = env
    assert c.post("/cases", json={"pathway": "therapy"}).status_code == 422
    assert c.post("/cases", json={"lead_id": LEAD, "contact_id": str(uuid4()), "pathway": "therapy"}).status_code == 422


def test_returning_client_gets_a_second_case(env):
    c, _ = env
    first = triage(c)
    second = c.post("/cases", json={"contact_id": first["contact_id"], "pathway": "therapy"})
    assert second.status_code == 201 and second.json()["id"] != first["id"]
    assert c.post("/cases", json={"contact_id": str(uuid4()), "pathway": "therapy"}).status_code == 404


def test_only_ops_staff_triage_a_lead(env):
    c, db = env
    for uid in (T1, SPEC, CUSTOMER):
        as_(db, uid)
        assert c.post("/cases", json={"lead_id": LEAD, "pathway": "consultation"}).status_code == 403


def new_client(db, assigned_to=None):
    contact = str(uuid4())
    db.t["contacts"] = [{"id": contact, "full_name": "Meera"}]
    if assigned_to:
        assign(db, contact, assigned_to)
    return contact


def test_a_clinician_opens_a_case_for_their_own_client(env):
    c, db = env
    contact = new_client(db, assigned_to=SPEC)
    as_(db, SPEC)
    r = c.post("/cases", json={"contact_id": contact, "pathway": "therapy"})
    assert r.status_code == 201, r.text
    assert r.json()["therapist_id"] == SPEC and r.json()["contact_id"] == contact
    assert [x["id"] for x in c.get("/cases").json()] == [r.json()["id"]]  # and it is theirs to see


def test_a_consultant_may_open_any_pathway_but_a_specialist_only_therapy(env):
    c, db = env
    contact = new_client(db, assigned_to=T1)
    assign(db, contact, SPEC)
    as_(db, SPEC)
    assert c.post("/cases", json={"contact_id": contact, "pathway": "consultation"}).status_code == 403
    assert c.post("/cases", json={"contact_id": contact, "pathway": "assessment"}).status_code == 403
    as_(db, T1)
    r = c.post("/cases", json={"contact_id": contact, "pathway": "consultation"})
    assert r.status_code == 201 and r.json()["therapist_id"] == T1


def test_a_clinician_cannot_open_a_case_for_someone_elses_client_or_name_another_therapist(env):
    c, db = env
    contact = new_client(db, assigned_to=T1)
    as_(db, SPEC)
    assert c.post("/cases", json={"contact_id": contact, "pathway": "therapy"}).status_code == 404
    assign(db, contact, SPEC)
    assert c.post("/cases", json={"contact_id": contact, "pathway": "therapy", "therapist_id": T2}).status_code == 403


def run_consultation(c, db, case, next_step="therapy", complete=True):
    """Coordinator assigns T1; T1 records the consultation and (optionally) completes it."""
    assign(db, case["contact_id"], T1)
    book(c, db, case, "consultation")
    cid = db.t["consultations"][-1]["id"]
    as_(db, T1)
    assert db.t["cases"][0]["stage"] == "consultation_scheduled"
    if complete:
        body = {"status": "completed"}
        if next_step:
            body["recommended_next"] = next_step
        assert c.patch(f"/consultations/{cid}", json=body).status_code == 200
    return cid


def test_completed_consultation_with_recommendation_awaits_the_coordinator(env):
    c, db = env
    case = triage(c)
    cid = run_consultation(c, db, case)
    assert db.t["cases"][0]["stage"] == "awaiting_confirmation"
    as_(db, MANAGER)
    got = c.get(f"/cases/{case['id']}").json()
    assert got["recommended_next"] == "therapy" and got["recommendation_status"] == "pending"
    # the manager sees the structured value but never which clinical record it came from
    assert got["consultation_id"] is None and got["recommendation_id"] is None
    as_(db, T1)
    assert c.get(f"/cases/{case['id']}").json()["consultation_id"] == cid
    as_(db, MANAGER)
    assert c.get(f"/consultations/{cid}").status_code == 403


def test_consultation_without_recommendation_does_not_wait(env):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case, next_step=None)
    assert db.t["cases"][0]["stage"] == "consultation_done"


def test_recommendation_needs_a_completed_consultation(env):
    c, db = env
    case = triage(c)
    cid = run_consultation(c, db, case, complete=False)
    assert c.patch(f"/consultations/{cid}", json={"recommended_next": "therapy"}).status_code == 409


@pytest.mark.parametrize("next_step,stage", [("assessment", "assessment"), ("therapy", "therapy"), ("none", "closed")])
def test_coordinator_confirms_the_next_step(env, next_step, stage):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case, next_step=next_step)
    as_(db, MANAGER)
    body = {"decision": "confirm", **({"assessment_coordinator_id": T1} if next_step == "assessment" else {})}
    r = c.post(f"/cases/{case['id']}/confirm-next", json=body)
    assert r.status_code == 200 and r.json()["stage"] == stage and r.json()["recommendation_status"] == "confirmed"
    # a second click can't confirm it again
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm"}).status_code == 409


def test_declining_keeps_the_case_open(env):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case)
    as_(db, MANAGER)
    r = c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "decline"})
    assert r.json()["stage"] == "consultation_done" and r.json()["recommendation_status"] == "declined"


def test_confirming_can_assign_the_next_therapist(env):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case)
    as_(db, MANAGER)
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm", "therapist_id": CUSTOMER}).status_code == 422
    r = c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm", "therapist_id": T2})
    assert r.status_code == 200
    assert any(a["therapist_id"] == T2 and a["contact_id"] == case["contact_id"] for a in db.t["therapist_assignments"])


def test_therapist_cannot_confirm_and_sees_only_own_clients_cases(env):
    c, db = env
    case = triage(c)
    run_consultation(c, db, case)  # now acting as T1, who is assigned
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm"}).status_code == 403
    assert [x["id"] for x in c.get("/cases").json()] == [case["id"]]
    as_(db, T2)
    assert c.get("/cases").json() == [] and c.get(f"/cases/{case['id']}").status_code == 404


def test_post_consultation_therapy_requires_a_confirmed_recommendation(env):
    c, db = env
    case = triage(c)
    cid = run_consultation(c, db, case)
    body = {"contact_id": case["contact_id"], "source_consultation_id": cid, **WHEN}
    assert c.post("/sessions", json=body).status_code == 422          # still pending: coordinator hasn't confirmed
    as_(db, MANAGER)
    c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm"})
    pay(c, case, "therapy", sessions_allowed=3)
    as_(db, T1)
    assert c.post("/sessions", json=body).status_code == 422          # scheduled records come from bookings
    book(c, db, case, "therapy")
    session = db.t["therapy_sessions"][-1]
    assert session["therapy_type"] == "post_consultation" and session["source_consultation_id"] == cid
    assert session["case_id"] == case["id"]


def test_direct_therapy_is_tagged_direct(env):
    c, db = env
    case = triage(c, pathway="therapy")
    assign(db, case["contact_id"], T1)
    book(c, db, case, "therapy")
    session = db.t["therapy_sessions"][-1]
    assert session["therapy_type"] == "direct" and session["source_consultation_id"] is None


def test_links_must_belong_to_the_same_client(env):
    c, db = env
    case = triage(c)
    other = str(uuid4())
    db.t["contacts"].append({"id": other, "full_name": "Ben"})
    assign(db, other, T1)
    cid = run_consultation(c, db, case)
    assert c.post("/sessions", json={"contact_id": other, "case_id": case["id"], **WHEN}).status_code == 422
    assert c.post("/sessions", json={"contact_id": other, "source_consultation_id": cid, **WHEN}).status_code == 422
    assert c.post("/consultations", json={"contact_id": other, "case_id": case["id"], **CONSULT}).status_code == 422


def test_recommendation_is_frozen_once_confirmed(env):
    c, db = env
    case = triage(c)
    cid = run_consultation(c, db, case)
    as_(db, MANAGER)
    c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm"})
    as_(db, T1)
    assert c.patch(f"/consultations/{cid}", json={"recommended_next": "assessment"}).status_code == 409


def test_consultation_can_be_created_already_completed_with_a_recommendation(env):
    c, db = env
    case = triage(c)
    assign(db, case["contact_id"], T1)
    as_(db, T1)
    base = {"contact_id": case["contact_id"], "case_id": case["id"], **CONSULT}
    r = c.post("/consultations", json={**base, "status": "completed", "recommended_next": "assessment"})
    assert r.status_code == 201 and r.json()["recommended_next"] == "assessment"
    assert db.t["cases"][0]["stage"] == "awaiting_confirmation"
    # a recommendation without completion is rejected up front
    assert c.post("/consultations", json={**base, "recommended_next": "therapy"}).status_code == 422


def test_appointment_can_be_tied_to_a_case(env):
    c, db = env
    case = triage(c, paid=False)
    assign(db, case["contact_id"], T1)
    db.t["therapist_availability"] = []
    as_(db, MANAGER)
    body = {"contact_id": case["contact_id"], "therapist_id": T1, "appointment_type": "consultation",
            "override_hours": True, **WHEN}
    assert c.post("/appointments", json={**body, "case_id": str(uuid4())}).status_code == 422
    assert c.post("/appointments", json={**body, "case_id": case["id"]}).status_code == 409   # payment pending
    pay_helpers.pay_case(db, case["id"], "consultation")
    r = c.post("/appointments", json={**body, "case_id": case["id"]})
    assert r.status_code == 201, r.text
    assert r.json()["case_id"] == case["id"]
    assert [x["case_id"] for x in db.t["consultations"]] == [case["id"]]   # booking created the record
    assert db.t["cases"][0]["stage"] == "consultation_scheduled"
