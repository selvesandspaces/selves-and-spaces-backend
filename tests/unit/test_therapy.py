"""Consultations, assessments, sessions and session notes. Supabase is faked in memory."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, MANAGER, T1, T2, T3, CUSTOMER, SPEC, FELLOW = (str(uuid4()) for _ in range(8))
CONTACT, OTHER = str(uuid4()), str(uuid4())
WHEN = {"start_at": "2026-12-01T10:00:00+05:30", "end_at": "2026-12-01T11:00:00+05:30"}


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"]),
        make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(T1, "t1@x.com", ["consultant"]),
        make_user(T2, "t2@x.com", ["consultant"]),
        make_user(T3, "t3@x.com", ["consultant"]),
        make_user(CUSTOMER, "c@x.com"),
        make_user(SPEC, "s@x.com", ["specialist"]),
        make_user(FELLOW, "f@x.com", ["fellow"]),
    ]
    db = FakeDB(users, T1)
    for table in ("consultations", "assessments", "therapy_sessions"):
        db.defaults[table] = {"status": "scheduled", "appointment_id": None}
    db.t["contacts"] = [{"id": CONTACT, "full_name": "Meera"}, {"id": OTHER, "full_name": "Ben"}]
    db.t["therapist_assignments"] = [
        {"id": "a1", "contact_id": CONTACT, "therapist_id": T1, "status": "active"},
        {"id": "a2", "contact_id": CONTACT, "therapist_id": T2, "status": "active"},   # several therapists at once
        {"id": "a3", "contact_id": OTHER, "therapist_id": T3, "status": "active"},
        {"id": "a4", "contact_id": CONTACT, "therapist_id": SPEC, "status": "active"},
        {"id": "a5", "contact_id": CONTACT, "therapist_id": FELLOW, "status": "active"},
    ]
    patch_supabase(monkeypatch, db, "app.therapy.router", "app.crm.router")
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


def new_session(c, status="scheduled", contact=CONTACT, **extra):
    r = c.post("/sessions", json={"contact_id": contact, **WHEN, **extra})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    if status == "completed":                          # a session can only be completed once it has a note
        assert c.patch(f"/sessions/{sid}", json={"status": "in_progress"}).status_code == 200
        assert c.post(f"/sessions/{sid}/notes", json={"summary": "Session summary"}).status_code == 201
    if status != "scheduled":
        assert c.patch(f"/sessions/{sid}", json={"status": status}).status_code == 200
    return sid


# --- creating records and who may -----------------------------------------------------------------


def test_therapist_records_consultation_assessment_and_session_for_assigned_client(env):
    c, db = env
    r = c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00+05:30",
                                       "duration_minutes": 45, "notes": "Initial intake", "outcome": "Proceed to assessment"})
    assert r.status_code == 201 and r.json()["therapist_id"] == T1 and r.json()["status"] == "scheduled"
    a = c.post("/assessments", json={"contact_id": CONTACT, "assessment_date": "2026-12-02T10:00:00+05:30"})
    assert a.status_code == 201 and a.json()["therapist_id"] == T1
    assert c.post("/assessments", json={"contact_id": CONTACT, "assessment_date": "2026-12-02T10:00:00+05:30", "findings": "x"}).status_code == 422  # no clinical fields
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "session_type": "CBT"}).status_code == 201
    assert {x["action"] for x in db.t["audit_log"]} >= {"consultation.create", "assessment.create", "session.create"}


def test_unassigned_client_does_not_exist_to_a_therapist(env):
    c, _ = env
    assert c.post("/sessions", json={"contact_id": OTHER, **WHEN}).status_code == 404
    assert c.get(f"/contacts/{OTHER}/sessions").status_code == 404
    assert c.post("/sessions", json={"contact_id": str(uuid4()), **WHEN}).status_code == 404


def test_therapist_cannot_record_work_for_someone_else(env):
    c, _ = env
    assert c.post("/sessions", json={"contact_id": CONTACT, "therapist_id": T2, **WHEN}).status_code == 403


def test_managers_and_customers_have_no_clinical_access(env):
    c, db = env
    sid = new_session(c)
    for who in (MANAGER, CUSTOMER):
        db.set_caller(who)
        assert c.get(f"/contacts/{CONTACT}/sessions").status_code == 403
        assert c.get(f"/sessions/{sid}").status_code == 403
        assert c.get(f"/sessions/{sid}/notes").status_code == 403
        assert c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00Z"}).status_code == 403


def test_admin_must_name_an_assigned_therapist(env):
    c, db = env
    db.set_caller(ADMIN)
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN}).status_code == 422
    assert c.post("/sessions", json={"contact_id": CONTACT, "therapist_id": T3, **WHEN}).status_code == 422  # not assigned to CONTACT
    assert c.post("/sessions", json={"contact_id": CONTACT, "therapist_id": CUSTOMER, **WHEN}).status_code == 422
    ok = c.post("/sessions", json={"contact_id": CONTACT, "therapist_id": T2, **WHEN})
    assert ok.status_code == 201 and ok.json()["therapist_id"] == T2


def test_validation(env):
    c, _ = env
    assert c.post("/sessions", json={"contact_id": CONTACT, "start_at": "2026-12-01T10:00:00", "end_at": "2026-12-01T11:00:00"}).status_code == 422
    assert c.post("/sessions", json={"contact_id": CONTACT, "start_at": WHEN["end_at"], "end_at": WHEN["start_at"]}).status_code == 422
    assert c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00Z", "duration_minutes": 0}).status_code == 422
    sid = new_session(c)
    assert c.patch(f"/sessions/{sid}", json={}).status_code == 400
    assert c.patch(f"/sessions/{sid}", json={"therapist_id": T2}).status_code == 422


# --- appointment links ----------------------------------------------------------------------------


def make_appt(db, kind="therapy", contact=CONTACT, therapist=T1):
    aid = str(uuid4())
    db.t.setdefault("appointments", []).append({"id": aid, "contact_id": contact, "therapist_id": therapist,
                                                "appointment_type": kind, "status": "scheduled"})
    return aid


def test_record_links_to_a_matching_appointment_once_and_closes_it(env):
    c, db = env
    good = make_appt(db)
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": make_appt(db, "consultation")}).status_code == 422  # wrong type
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": make_appt(db, contact=OTHER)}).status_code == 422
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": make_appt(db, therapist=T2)}).status_code == 422
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": str(uuid4())}).status_code == 422
    sid = c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": good}).json()["id"]
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN, "appointment_id": good}).status_code == 409
    c.patch(f"/sessions/{sid}", json={"status": "in_progress"})
    c.post(f"/sessions/{sid}/notes", json=NOTE)
    assert c.patch(f"/sessions/{sid}", json={"status": "completed"}).status_code == 200
    assert next(a for a in db.t["appointments"] if a["id"] == good)["status"] == "completed"


# --- status flow ----------------------------------------------------------------------------------


def test_session_lifecycle_and_terminal_states(env):
    c, db = env
    sid = new_session(c)
    assert c.patch(f"/sessions/{sid}", json={"status": "in_progress"}).json()["status"] == "in_progress"
    r = c.patch(f"/sessions/{sid}", json={"status": "completed", "attended": True, "progress": "Good"})
    assert r.status_code == 409 and "session note" in r.json()["detail"]                       # no note yet: can't complete
    assert c.post(f"/sessions/{sid}/notes", json=NOTE).status_code == 201
    assert c.patch(f"/sessions/{sid}", json={"status": "completed", "attended": True, "progress": "Good"}).json()["attended"] is True
    assert c.patch(f"/sessions/{sid}", json={"status": "scheduled"}).status_code == 409
    assert c.patch(f"/sessions/{sid}", json={"status": "cancelled"}).status_code == 409
    other = new_session(c)
    assert c.patch(f"/sessions/{other}", json={"status": "no_show"}).json()["status"] == "no_show"
    assert any(a["action"] == "session.status" for a in db.t["audit_log"])
    cid = c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00Z"}).json()["id"]
    assert c.patch(f"/consultations/{cid}", json={"status": "in_progress"}).status_code == 422  # not a consultation status
    assert c.patch(f"/consultations/{cid}", json={"status": "completed"}).json()["status"] == "completed"
    assert c.patch(f"/consultations/{cid}", json={"status": "cancelled"}).status_code == 409


# --- who sees and edits records -------------------------------------------------------------------


def test_assigned_therapists_share_history_but_only_the_author_edits(env):
    c, db = env
    sid = new_session(c)                                  # T1's
    db.set_caller(T2)                                     # also assigned to CONTACT
    assert [x["id"] for x in c.get(f"/contacts/{CONTACT}/sessions").json()] == [sid]
    assert c.get(f"/sessions/{sid}").status_code == 200
    assert c.patch(f"/sessions/{sid}", json={"progress": "x"}).status_code == 403
    db.set_caller(T3)                                     # not assigned
    assert c.get(f"/sessions/{sid}").status_code == 404
    assert c.get(f"/contacts/{CONTACT}/sessions").status_code == 404
    assert c.patch(f"/sessions/{sid}", json={"progress": "x"}).status_code == 404


def test_therapist_loses_access_when_assignment_ends(env):
    c, db = env
    sid = new_session(c)
    next(a for a in db.t["therapist_assignments"] if a["id"] == "a1")["status"] = "ended"
    assert c.get(f"/sessions/{sid}").status_code == 404
    assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN}).status_code == 404


def test_admin_reads_everything_and_every_read_is_audited(env):
    c, db = env
    sid = new_session(c)
    db.set_caller(ADMIN)
    assert c.get(f"/sessions/{sid}").status_code == 200
    assert len(c.get(f"/contacts/{CONTACT}/sessions").json()) == 1
    reads = [a for a in db.t["audit_log"] if a["action"] == "clinical.read"]
    assert len(reads) == 2 and all(a["actor_id"] == ADMIN for a in reads)
    assert c.patch(f"/sessions/{sid}", json={"progress": "Admin edit"}).status_code == 200
    db.set_caller(T1)
    c.get(f"/sessions/{sid}")
    therapist_reads = [a for a in db.t["audit_log"] if a["action"] == "clinical.read" and a["actor_id"] == T1]
    assert len(therapist_reads) == 1  # the therapist's reads of health data are recorded too


# --- session notes ----------------------------------------------------------------------------------


NOTE = {"summary": "Worked on breathing", "observations": "Calmer", "private_notes": "Consider referral"}


def test_notes_need_a_started_session(env):
    c, _ = env
    sid = new_session(c)
    assert c.post(f"/sessions/{sid}/notes", json=NOTE).status_code == 409
    c.patch(f"/sessions/{sid}", json={"status": "cancelled"})
    assert c.post(f"/sessions/{sid}/notes", json=NOTE).status_code == 409


def test_notes_are_timestamped_authored_and_private_notes_stay_private(env):
    c, db = env
    sid = new_session(c, "in_progress")
    n = c.post(f"/sessions/{sid}/notes", json=NOTE)
    assert n.status_code == 201
    body = n.json()
    assert body["author_id"] == T1 and body["revision"] == 1 and body["created_at"] and body["private_notes"] == "Consider referral"
    db.set_caller(T2)                                      # assigned, but not the author
    seen = c.get(f"/sessions/{sid}/notes").json()
    assert seen[0]["summary"] == "Worked on breathing" and seen[0]["private_notes"] is None
    assert c.post(f"/sessions/{sid}/notes", json=NOTE).status_code == 403   # only the session's therapist writes
    db.set_caller(ADMIN)
    assert c.get(f"/sessions/{sid}/notes").json()[0]["private_notes"] == "Consider referral"
    db.set_caller(T3)
    assert c.get(f"/sessions/{sid}/notes").status_code == 404


def test_editing_a_note_adds_a_revision_and_never_overwrites(env):
    c, db = env
    sid = new_session(c, "in_progress")
    group = c.post(f"/sessions/{sid}/notes", json=NOTE).json()["note_group"]
    r = c.patch(f"/sessions/{sid}/notes/{group}", json={"summary": "Updated summary"})
    assert r.status_code == 200 and r.json()["revision"] == 2
    assert r.json()["observations"] == "Calmer"            # untouched fields carry over
    current = c.get(f"/sessions/{sid}/notes").json()
    assert len(current) == 1 and current[0]["summary"] == "Updated summary" and current[0]["revision"] == 2
    history = c.get(f"/sessions/{sid}/notes/{group}/history").json()
    assert [h["revision"] for h in history] == [1, 2] and history[0]["summary"] == "Worked on breathing"
    assert len(db.t["session_notes"]) == 2                 # both revisions are kept
    revise = next(a for a in db.t["audit_log"] if a["action"] == "session_note.revise")
    assert revise["metadata"]["revision"] == 2 and "Updated" not in str(revise)   # audited without the text
    assert c.patch(f"/sessions/{sid}/notes/{uuid4()}", json={"summary": "x"}).status_code == 404
    assert c.patch(f"/sessions/{sid}/notes/{group}", json={}).status_code == 400
    db.set_caller(T2)
    assert c.patch(f"/sessions/{sid}/notes/{group}", json={"summary": "hijack"}).status_code == 403


# --- private notes never cross to another person -------------------------------------------------------


def test_a_therapist_revising_an_admins_note_never_receives_the_admins_private_text(env):
    c, db = env
    sid = new_session(c, "in_progress")                       # T1's session
    db.set_caller(ADMIN)
    note = c.post(f"/sessions/{sid}/notes", json={"summary": "Admin review", "private_notes": "ADMIN-ONLY concern"}).json()
    group = note["note_group"]
    db.set_caller(T1)
    revised = c.patch(f"/sessions/{sid}/notes/{group}", json={"summary": "Therapist update"})
    assert revised.status_code == 200 and revised.json()["revision"] == 2
    assert revised.json()["private_notes"] is None                                   # not shown in the response ...
    stored = [n for n in db.t["session_notes"] if n["revision"] == 2][0]
    assert stored.get("private_notes") is None and "ADMIN-ONLY" not in str(stored)    # ... and never copied into the new revision
    for path in (f"/sessions/{sid}/notes", f"/sessions/{sid}/notes/{group}/history"):
        assert "ADMIN-ONLY" not in c.get(path).text                                    # nor visible anywhere T1 can look
    db.set_caller(ADMIN)
    history = c.get(f"/sessions/{sid}/notes/{group}/history").json()
    assert history[0]["private_notes"] == "ADMIN-ONLY concern"                         # the admin's original is intact in the history
    assert history[1]["summary"] == "Therapist update" and history[1]["revision"] == 2


def test_a_therapist_keeps_their_own_private_notes_across_their_own_revisions(env):
    c, db = env
    sid = new_session(c, "in_progress")
    group = c.post(f"/sessions/{sid}/notes", json={"summary": "S", "private_notes": "my private thought"}).json()["note_group"]
    again = c.patch(f"/sessions/{sid}/notes/{group}", json={"summary": "S2"}).json()
    assert again["private_notes"] == "my private thought"                               # carried over: same author
    replaced = c.patch(f"/sessions/{sid}/notes/{group}", json={"private_notes": "new private thought"}).json()
    assert replaced["private_notes"] == "new private thought" and replaced["summary"] == "S2"


def test_admin_revising_a_therapists_note_cannot_expose_it_to_the_therapist(env):
    c, db = env
    sid = new_session(c, "in_progress")
    group = c.post(f"/sessions/{sid}/notes", json={"summary": "S", "private_notes": "therapist private"}).json()["note_group"]
    db.set_caller(ADMIN)
    r = c.patch(f"/sessions/{sid}/notes/{group}", json={"summary": "Admin edit"}).json()
    assert r["private_notes"] == "therapist private"                                    # the admin sees everything, nothing is lost
    db.set_caller(T2)                                                                   # another assigned therapist
    assert all(n["private_notes"] is None for n in c.get(f"/sessions/{sid}/notes").json())


def test_listing_all_records_admin_sees_all_therapist_only_own_managers_none(env):
    c, db = env
    mine = c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00+05:30"}).json()["id"]
    db.set_caller(T2)                                      # also assigned to CONTACT
    theirs = c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-03T10:00:00+05:30"}).json()["id"]
    assert [r["id"] for r in c.get("/consultations").json()] == [theirs]
    db.set_caller(T1)
    assert [r["id"] for r in c.get("/consultations").json()] == [mine]
    db.set_caller(ADMIN)
    assert {r["id"] for r in c.get("/consultations").json()} == {mine, theirs}
    db.set_caller(MANAGER)
    assert c.get("/consultations").status_code == 403


def test_next_session_date_needs_completion_and_a_later_day(env):
    c, db = env
    sid = new_session(c, "in_progress")
    c.post(f"/sessions/{sid}/notes", json=NOTE)
    row = c.get(f"/sessions/{sid}").json()
    day = lambda n: (datetime.fromisoformat(row["end_at"]).astimezone(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=n)).isoformat()
    assert c.patch(f"/sessions/{sid}", json={"next_session_date": day(7)}).status_code == 409           # not completed yet
    assert c.patch(f"/sessions/{sid}", json={"status": "completed", "next_session_date": day(0)}).status_code == 409
    assert c.patch(f"/sessions/{sid}", json={"status": "completed", "next_session_date": day(7)}).status_code == 200


def test_a_psychiatrist_is_a_clinician_with_the_same_own_clients_scoping(env):
    c, db = env
    psy = str(uuid4())
    db.admin.users[psy] = make_user(psy, "psy@x.com", ["consultant"])
    db.t["therapist_assignments"].append({"id": "a9", "contact_id": CONTACT, "therapist_id": psy, "status": "active"})
    db.set_caller(psy)
    assert c.post("/consultations", json={"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00Z"}).status_code == 201
    assert c.get(f"/contacts/{CONTACT}/consultations").status_code == 200
    assert c.get(f"/contacts/{OTHER}/consultations").status_code == 404           # not their client
    assert c.get("/dashboard/therapist").status_code == 200


def test_specialists_and_fellows_do_therapy_but_no_consultations(env):
    c, db = env
    consult = {"contact_id": CONTACT, "consultation_date": "2026-12-01T10:00:00+05:30"}
    for who in (SPEC, FELLOW):
        db.set_caller(who)
        assert c.post("/consultations", json=consult).status_code == 403
        assert c.get("/consultations").status_code == 403
        assert c.get(f"/contacts/{CONTACT}/consultations").status_code == 403
        assert c.post("/sessions", json={"contact_id": CONTACT, **WHEN}).status_code == 201
        assert c.post("/assessments", json={"contact_id": CONTACT, "assessment_date": "2026-12-02T10:00:00+05:30"}).status_code == 201
    db.set_caller(T1)  # a consultant does consultations too
    assert c.post("/consultations", json=consult).status_code == 201
    db.set_caller(MANAGER)
    assert c.get("/sessions").status_code == 403


def test_sessions_of_a_case_are_worked_through_in_order(env):
    c, db = env
    case, other_case = str(uuid4()), str(uuid4())

    def row(day, case_id=case):
        r = {"id": str(uuid4()), "contact_id": CONTACT, "therapist_id": T1, "case_id": case_id, "status": "scheduled",
             "start_at": f"2026-12-0{day}T10:00:00+05:30", "end_at": f"2026-12-0{day}T11:00:00+05:30", "appointment_id": None,
             "created_at": "2026-11-01T00:00:00+05:30", "updated_at": "2026-11-01T00:00:00+05:30"}
        db.t.setdefault("therapy_sessions", []).append(r)
        return r["id"]

    s1, s2, s3, elsewhere = row(1), row(2), row(3), row(1, other_case)
    blocked = c.patch(f"/sessions/{s2}", json={"status": "in_progress"})
    assert blocked.status_code == 409 and "complete session 1 first" in blocked.text
    assert c.patch(f"/sessions/{s1}", json={"status": "in_progress"}).status_code == 200
    assert c.patch(f"/sessions/{s2}", json={"status": "in_progress"}).status_code == 409  # session 1 is still open
    assert c.patch(f"/sessions/{elsewhere}", json={"status": "in_progress"}).status_code == 200  # another case is independent
    assert c.post(f"/sessions/{s1}/notes", json={"summary": "Done"}).status_code == 201
    assert c.patch(f"/sessions/{s1}", json={"status": "completed"}).status_code == 200
    assert c.patch(f"/sessions/{s2}", json={"status": "in_progress"}).status_code == 200
    assert c.patch(f"/sessions/{s3}", json={"status": "in_progress"}).status_code == 409
    assert c.patch(f"/sessions/{s2}", json={"status": "cancelled"}).status_code == 200  # a cancelled session no longer blocks
    assert c.patch(f"/sessions/{s3}", json={"status": "in_progress"}).status_code == 200
