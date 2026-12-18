"""Calendar, availability and appointments. Supabase is faked in memory."""

from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.main import app
from tests.unit.fake_supabase import FakeDB, install_case_flow, make_user, patch_supabase

IST = ZoneInfo("Asia/Kolkata")
ADMIN, MANAGER, T1, T2, CUSTOMER = (str(uuid4()) for _ in range(5))
CONTACT, OTHER_CONTACT = str(uuid4()), str(uuid4())


def next_monday() -> date:
    today = datetime.now(IST).date()
    return today + timedelta(days=(7 - today.weekday()) or 7)


MON = next_monday()


def at(hour, minute=0, day=MON) -> str:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST).isoformat()


def no_overlap(db, row, existing=None):
    if row["status"] not in ("scheduled", "confirmed"):
        return
    for r in db.t["appointments"]:
        if r is existing or r["id"] == row.get("id"):
            continue
        if (r["therapist_id"] == row["therapist_id"] and r["status"] in ("scheduled", "confirmed")
                and datetime.fromisoformat(r["start_at"]) < datetime.fromisoformat(row["end_at"])
                and datetime.fromisoformat(row["start_at"]) < datetime.fromisoformat(r["end_at"])):
            raise APIError({"message": "conflicting key value violates exclusion constraint", "code": "23P01"})


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"]),
        make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(T1, "t1@x.com", ["consultant"]),
        make_user(T2, "t2@x.com", ["consultant"]),
        make_user(CUSTOMER, "c@x.com"),
    ]
    db = FakeDB(users, MANAGER)
    install_case_flow(db)
    db.constraints.pop("cases")  # these tests open many throwaway cases per client
    db.defaults["appointments"] = {"status": "scheduled", "notes": None, "case_id": None}
    db.defaults["therapist_availability"] = {"effective_until": None, "effective_from": "2020-01-01"}
    db.defaults["availability_blocks"] = {"reason": None}
    db.constraints["appointments"] = [no_overlap]
    db.t["contacts"] = [{"id": CONTACT, "full_name": "Meera"}, {"id": OTHER_CONTACT, "full_name": "Ben"}]
    db.t["therapist_assignments"] = [
        {"id": str(uuid4()), "contact_id": CONTACT, "therapist_id": T1, "status": "active"},
        {"id": str(uuid4()), "contact_id": OTHER_CONTACT, "therapist_id": T2, "status": "active"},
    ]
    patch_supabase(monkeypatch, db, "app.scheduling.router", "app.crm.router")
    client = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    client.db = db
    # T1 and T2 both work Mondays 09:00-17:00 IST.
    for t in (T1, T2):
        assert client.post("/availability", json={"therapist_id": t, "day_of_week": 0, "start_time": "09:00", "end_time": "17:00"}).status_code == 201
    return client, db


def make_case(db, contact, kind="consultation") -> str:
    """A case at the right stage with its step paid, so these tests exercise the calendar rather than the gate."""
    cid = str(uuid4())
    db.t.setdefault("cases", []).append({
        "id": cid, "contact_id": contact, "pathway": kind, "stage": "triaged" if kind == "consultation" else kind,
        "lead_id": None, "triage_notes": None, "coordinator_id": None, "therapist_id": None, "closed_reason": None,
        "closed_at": None, "created_at": at(0), "updated_at": at(0)})
    db.t.setdefault("case_steps", []).append({
        "id": str(uuid4()), "case_id": cid, "step": kind, "payment_status": "paid", "sessions_allowed": 99,
        "paid_at": None, "paid_by": None, "amount": None, "note": None})
    return cid


def post_appt(client, body):
    return client.post("/appointments", json={**body, "case_id": body.get("case_id") or make_case(client.db, body["contact_id"], body["appointment_type"])})


def book(client, start=(10, 0), end=(11, 0), contact=CONTACT, therapist=T1, **extra):
    return post_appt(client, {
        "contact_id": contact, "therapist_id": therapist, "appointment_type": "consultation",
        "start_at": at(*start), "end_at": at(*end), **extra,
    })


# --- working hours and slots --------------------------------------------------------------------


def block_as_t1(c, db, start, end, **extra):
    db.set_caller(T1)
    r = c.post("/availability/blocks", json={"start_at": start, "end_at": end, **extra})
    db.set_caller(MANAGER)
    return r


def test_free_slots_follow_blocks_and_bookings(env):
    c, db = env
    assert book(c, (10, 0), (11, 0)).status_code == 201
    block_as_t1(c, db, at(13), at(15), reason="Lunch + admin")
    slots = c.get(f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON}&minutes=60").json()
    starts = [datetime.fromisoformat(s["start_at"]).astimezone(IST).hour for s in slots]
    assert starts == [7, 8, 9, 11, 12, 15, 16, 17, 18, 19, 20]  # 10:00 booked, 13:00-15:00 blocked, 07:00-21:00 offered
    assert c.get(f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON + timedelta(days=40)}").status_code == 422
    assert c.get(f"/scheduling/slots?therapist_id={CUSTOMER}&date_from={MON}&date_to={MON}").status_code == 404


def test_free_slots_keep_a_buffer_around_other_bookings_and_use_the_service_length(env):
    c, db = env
    assert book(c, (10, 0), (11, 0)).status_code == 201
    url = f"/scheduling/slots?therapist_id={T1}&date_from={MON}&date_to={MON}&minutes=75&step_minutes=15&buffer_minutes=15"
    slots = c.get(url).json()
    spans = [(datetime.fromisoformat(s["start_at"]).astimezone(IST), datetime.fromisoformat(s["end_at"]).astimezone(IST)) for s in slots]
    assert all(e - s == timedelta(minutes=75) for s, e in spans)
    busy_from, busy_to = at(10, 0), at(11, 0)
    assert spans[0][0].hour == 7 and spans[0][0].minute == 0              # working-hour edges are not padded
    for s, e in spans:                                                    # nothing within 15 min of the 10:00-11:00 booking
        assert e <= datetime.fromisoformat(busy_from) - timedelta(minutes=15) or s >= datetime.fromisoformat(busy_to) + timedelta(minutes=15)
    starts = {s.strftime("%H:%M") for s, _ in spans}
    assert "08:30" in starts and "08:45" not in starts                    # 75 min + 15 buffer must end by 09:45
    assert "11:15" in starts and "11:00" not in starts                    # and nothing starts before 11:15


def test_working_hours_cannot_overlap_and_inputs_are_validated(env):
    c, _ = env
    assert c.post("/availability", json={"therapist_id": T1, "day_of_week": 0, "start_time": "16:00", "end_time": "18:00"}).status_code == 409
    assert c.post("/availability", json={"therapist_id": T1, "day_of_week": 1, "start_time": "16:00", "end_time": "09:00"}).status_code == 422
    assert c.post("/availability", json={"day_of_week": 1, "start_time": "09:00", "end_time": "10:00"}).status_code == 422  # manager must name one
    assert c.post("/availability", json={"therapist_id": CUSTOMER, "day_of_week": 1, "start_time": "09:00", "end_time": "10:00"}).status_code == 422


def test_therapist_manages_only_their_own_hours(env):
    c, db = env
    db.set_caller(T1)
    assert c.post("/availability", json={"day_of_week": 1, "start_time": "09:00", "end_time": "12:00"}).status_code == 201
    assert c.post("/availability", json={"therapist_id": T2, "day_of_week": 2, "start_time": "09:00", "end_time": "12:00"}).status_code == 403
    other_row = next(r for r in db.t["therapist_availability"] if r["therapist_id"] == T2)
    assert c.delete(f"/availability/{other_row['id']}").status_code == 404
    mine = next(r for r in db.t["therapist_availability"] if r["therapist_id"] == T1)
    assert c.delete(f"/availability/{mine['id']}").status_code == 204


# --- booking rules ------------------------------------------------------------------------------


def test_manager_books_and_therapist_is_assigned_client_only(env):
    c, db = env
    r = book(c)
    assert r.status_code == 201 and r.json()["contact_name"] == "Meera" and r.json()["status"] == "scheduled"
    assert book(c, (12, 0), (13, 0), contact=OTHER_CONTACT).status_code == 422  # not assigned to T1
    assert book(c, (12, 0), (13, 0), contact=str(uuid4())).status_code == 404
    assert book(c, therapist=CUSTOMER).status_code == 422
    assert any(a["action"] == "appointment.create" for a in db.t["audit_log"])


def test_consultations_are_for_the_admin_or_a_consultant_and_therapy_for_anyone_clinical(env):
    c, db = env
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    other = dict(contact=OTHER_CONTACT)
    assert book(c, therapist=T2, **other).status_code == 422  # a specialist can't take a consultation
    therapy = lambda who, start, **kw: post_appt(c, {"contact_id": kw.get("contact", OTHER_CONTACT), "therapist_id": who,
                                                       "appointment_type": "therapy", "start_at": at(*start), "end_at": at(start[0] + 1)})
    assert therapy(T2, (10, 0)).status_code == 201
    assert book(c, (12, 0), (13, 0)).status_code == 201  # a consultant
    # The admin may take either, with no client assignment needed.
    assert book(c, (14, 0), (15, 0), therapist=ADMIN, **other).status_code == 201
    assert therapy(ADMIN, (15, 0)).status_code == 201
    # A specialist booking their own calendar is refused a consultation too.
    db.set_caller(T2)
    assert book(c, (16, 0), (17, 0), therapist=T2, **other).status_code == 403
    db.set_caller(MANAGER)


def test_booking_an_assessment_assigns_its_handler_but_therapy_still_needs_an_assignment(env):
    c, db = env
    db.defaults["therapist_assignments"] = {"status": "active"}              # as the database does
    assert book(c, therapist=T2).status_code == 422                       # a consultation: T2 isn't assigned to CONTACT
    r = post_appt(c, {"contact_id": CONTACT, "therapist_id": T2, "appointment_type": "assessment",
                      "start_at": at(10), "end_at": at(11)})
    assert r.status_code == 201
    assert any(a["therapist_id"] == T2 and a["contact_id"] == CONTACT for a in db.t["therapist_assignments"])
    assert post_appt(c, {"contact_id": CONTACT, "therapist_id": T2, "appointment_type": "therapy",
                         "start_at": at(12), "end_at": at(13)}).status_code == 201   # now assigned, so allowed


def test_a_clinician_cannot_assign_themselves_by_booking_an_assessment(env):
    c, db = env
    db.defaults["therapist_assignments"] = {"status": "active"}
    before = len(db.t["therapist_assignments"])
    db.set_caller(T2)                                                      # T2 isn't assigned to CONTACT
    r = post_appt(c, {"contact_id": CONTACT, "appointment_type": "assessment", "start_at": at(10), "end_at": at(11)})
    assert r.status_code == 422
    assert len(db.t["therapist_assignments"]) == before


def test_billers_are_the_active_consultants_and_the_admin(env, monkeypatch):
    c, db = env
    monkeypatch.setattr("app.staff.router.get_supabase", lambda: db)
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    got = c.get("/staff/billers").json()
    assert {b["id"] for b in got} == {ADMIN, T1}
    assert all(b["name"] for b in got)
    db.set_caller(T1)
    assert c.get("/staff/billers").status_code == 403


def test_next_free_lists_who_may_take_the_step_with_their_first_slot(env):
    c, db = env
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    got = lambda step: {r["therapist_id"]: r for r in c.get("/scheduling/next-free", params={"step": step}).json()}
    assert set(got("consultation")) == {ADMIN, T1}
    assert set(got("assessment")) == {ADMIN, T1, T2}
    db.set_caller(T1)
    assert c.get("/scheduling/next-free").status_code == 403


def test_the_therapist_list_follows_the_step(env):
    c, db = env
    db.admin.users[T2].app_metadata["roles"] = ["specialist"]
    ids = lambda step: {t["id"] for t in c.get("/therapists", params={"for_step": step} if step else None).json()}
    assert ids(None) == {T1, T2}
    assert ids("consultation") == {ADMIN, T1}
    assert ids("therapy") == {ADMIN, T1, T2}
    roles = {t["id"]: t["role"] for t in c.get("/therapists", params={"for_step": "therapy"}).json()}
    assert roles == {ADMIN: "admin", T1: "consultant", T2: "specialist"}


def test_working_hours_no_longer_restrict_booking(env):
    c, _ = env
    assert book(c, (7, 0), (8, 0)).status_code == 201
    assert book(c, (16, 30), (17, 30)).status_code == 201
    tuesday = MON + timedelta(days=1)
    r = post_appt(c, {"contact_id": CONTACT, "therapist_id": T1, "appointment_type": "therapy",
                      "start_at": at(10, day=tuesday), "end_at": at(11, day=tuesday)})
    assert r.status_code == 201


def test_double_booking_is_rejected_but_back_to_back_is_fine(env):
    c, _ = env
    assert book(c, (10, 0), (11, 0)).status_code == 201
    assert book(c, (10, 30), (11, 30)).status_code == 409
    assert book(c, (9, 30), (10, 30)).status_code == 409
    assert book(c, (11, 0), (12, 0)).status_code == 201
    other = post_appt(c, {"contact_id": OTHER_CONTACT, "therapist_id": T2, "appointment_type": "therapy",
                                          "start_at": at(10), "end_at": at(11)})
    assert other.status_code == 201  # a different therapist is unaffected


def test_database_constraint_catches_a_booking_race(env, monkeypatch):
    c, _ = env
    assert book(c, (10, 0), (11, 0)).status_code == 201
    # Simulate two requests that both passed the pre-check: the DB constraint is the last line.
    monkeypatch.setattr("app.scheduling.service.overlapping_active", lambda *a, **k: [])
    assert book(c, (10, 0), (11, 0)).status_code == 409


def test_naive_times_and_bad_spans_are_rejected(env):
    c, _ = env
    base = {"contact_id": CONTACT, "therapist_id": T1, "appointment_type": "therapy"}
    assert post_appt(c, {**base, "start_at": "2030-01-01T10:00:00", "end_at": "2030-01-01T11:00:00"}).status_code == 422
    assert post_appt(c, {**base, "start_at": at(11), "end_at": at(10)}).status_code == 422
    assert post_appt(c, {**base, "start_at": at(1), "end_at": at(10)}).status_code == 422  # > 8h


# --- cancel and reschedule ------------------------------------------------------------------------


def test_cancelling_releases_the_slot_and_keeps_the_record(env):
    c, db = env
    aid = book(c).json()["id"]
    assert c.delete(f"/appointments/{aid}").json()["status"] == "cancelled"
    assert c.delete(f"/appointments/{aid}").status_code == 200  # idempotent
    assert len(db.t["appointments"]) == 1                          # never physically deleted
    assert book(c).status_code == 201                              # slot is free again
    assert c.patch(f"/appointments/{aid}", json={"status": "confirmed"}).status_code == 409
    assert c.patch(f"/appointments/{aid}", json={"start_at": at(14), "end_at": at(15)}).status_code == 409
    assert sum(a["action"] == "appointment.cancel" for a in db.t["audit_log"]) == 1


def test_reschedule_updates_the_same_appointment_and_is_audited(env):
    c, db = env
    aid = book(c).json()["id"]
    r = c.patch(f"/appointments/{aid}", json={"start_at": at(14), "end_at": at(15)})
    assert r.status_code == 200 and r.json()["id"] == aid
    assert len(db.t["appointments"]) == 1
    assert book(c, (10, 0), (11, 0)).status_code == 201  # old slot released
    moved = c.patch(f"/appointments/{aid}", json={"start_at": at(15, 30)}).json()  # start only: keeps the 1h length
    assert datetime.fromisoformat(moved["end_at"]) - datetime.fromisoformat(moved["start_at"]) == timedelta(hours=1)
    entry = next(a for a in db.t["audit_log"] if a["action"] == "appointment.reschedule")
    assert entry["entity_id"] == aid and "old_start" in entry["metadata"]


def test_reschedule_into_a_taken_or_blocked_slot_is_409(env):
    c, db = env
    first = book(c, (10, 0), (11, 0)).json()["id"]
    second = book(c, (12, 0), (13, 0)).json()["id"]
    assert c.patch(f"/appointments/{second}", json={"start_at": at(10, 30), "end_at": at(11, 30)}).status_code == 409
    block_as_t1(c, db, at(15), at(16))
    assert c.patch(f"/appointments/{first}", json={"start_at": at(15), "end_at": at(16)}).status_code == 409
    assert c.patch(f"/appointments/{first}", json={"start_at": at(10, 30), "end_at": at(11, 30)}).status_code == 200  # its own old slot overlaps itself: fine


def test_status_transitions(env):
    c, _ = env
    aid = book(c).json()["id"]
    assert c.patch(f"/appointments/{aid}", json={"status": "confirmed"}).json()["status"] == "confirmed"
    assert c.patch(f"/appointments/{aid}", json={"status": "completed"}).json()["status"] == "completed"
    assert c.patch(f"/appointments/{aid}", json={"status": "confirmed"}).status_code == 409
    assert c.patch(f"/appointments/{aid}", json={"status": "rescheduled"}).status_code == 422
    assert c.patch(f"/appointments/{aid}", json={}).status_code == 400
    assert c.delete(f"/appointments/{aid}").status_code == 409  # completed can't be cancelled


def test_completing_an_appointment_completes_its_clinical_record(env):
    c, db = env
    aid = book(c).json()["id"]
    assert c.patch(f"/appointments/{aid}", json={"status": "completed"}).json()["status"] == "completed"
    record = next(r for r in db.t["consultations"] if r["appointment_id"] == aid)
    assert record["status"] == "completed"


def test_a_therapy_appointment_cannot_be_completed_without_a_session_note(env):
    c, db = env
    aid = post_appt(c, {"contact_id": CONTACT, "therapist_id": T1, "appointment_type": "therapy",
                        "start_at": at(10), "end_at": at(11)}).json()["id"]
    assert c.patch(f"/appointments/{aid}", json={"status": "completed"}).status_code == 409
    assert next(a for a in db.t["appointments"] if a["id"] == aid)["status"] == "scheduled"


# --- blocks ------------------------------------------------------------------------------------


def test_blocked_time_cannot_be_booked_and_cannot_cover_an_appointment(env):
    c, db = env
    assert block_as_t1(c, db, at(13), at(15), reason="Training").status_code == 201
    assert book(c, (14, 0), (15, 0)).status_code == 409
    book(c, (10, 0), (11, 0))
    assert block_as_t1(c, db, at(10, 30), at(12)).status_code == 409


def test_everyone_blocks_their_own_time_ops_see_all_therapists_only_theirs(env):
    c, db = env
    # A manager blocks their own time; naming someone else is refused.
    assert c.post("/availability/blocks", json={"therapist_id": T1, "start_at": at(13), "end_at": at(15)}).status_code == 403
    mgr = c.post("/availability/blocks", json={"start_at": at(8), "end_at": at(9), "reason": "Ops meeting"})
    assert mgr.status_code == 201 and mgr.json()["therapist_id"] == MANAGER
    db.set_caller(T1)
    assert c.post("/availability/blocks", json={"therapist_id": T2, "start_at": at(13), "end_at": at(15)}).status_code == 403
    mine = c.post("/availability/blocks", json={"start_at": at(13), "end_at": at(15), "reason": "Lunch"}).json()["id"]
    db.set_caller(ADMIN)
    assert c.post("/availability/blocks", json={"start_at": at(16), "end_at": at(17)}).status_code == 201
    # Admins and managers see everyone's blocked time (with whose it is); a therapist only their own.
    rng = f"start={at(0)}&end={at(23)}".replace("+", "%2B")
    for who in (ADMIN, MANAGER):
        db.set_caller(who)
        seen = c.get(f"/availability/blocks?{rng}").json()
        assert len(seen) == 3 and {b["therapist_id"] for b in seen} == {MANAGER, T1, ADMIN}
        assert all(b["owner_name"] for b in seen) and {b["reason"] for b in seen} >= {"Ops meeting", "Lunch"}
    db.set_caller(T2)
    assert c.get(f"/availability/blocks?{rng}").json() == []
    db.set_caller(T1)
    own = c.get(f"/availability/blocks?{rng}").json()
    assert [b["id"] for b in own] == [mine] and own[0]["mine"] is True
    db.set_caller(T2)
    # Only the owner deletes.
    assert c.delete(f"/availability/blocks/{mine}").status_code == 404
    db.set_caller(MANAGER)
    assert c.delete(f"/availability/blocks/{mine}").status_code == 404
    db.set_caller(T1)
    assert c.delete(f"/availability/blocks/{mine}").status_code == 204


# --- who sees what ---------------------------------------------------------------------------------


def test_therapists_see_only_their_own_appointments_but_everyones_availability(env):
    c, db = env
    mine = book(c).json()["id"]
    theirs = post_appt(c, {"contact_id": OTHER_CONTACT, "therapist_id": T2, "appointment_type": "therapy",
                                            "start_at": at(10), "end_at": at(11)}).json()["id"]
    db.set_caller(T1)
    rng = f"start={at(0)}&end={at(23)}".replace("+", "%2B")
    assert [a["id"] for a in c.get(f"/calendar?{rng}").json()] == [mine]
    assert [a["id"] for a in c.get(f"/calendar?{rng}&therapist_id={T2}").json()] == [mine]  # filter can't widen scope
    assert c.get(f"/appointments/{theirs}").status_code == 404
    assert c.patch(f"/appointments/{theirs}", json={"notes": "x"}).status_code == 404
    assert c.delete(f"/appointments/{theirs}").status_code == 404

    c.post("/availability/blocks", json={"start_at": at(13), "end_at": at(14), "reason": "Private"})
    db.set_caller(T2)
    view = c.get(f"/therapists/{T1}/availability?start={at(0)}&end={at(23)}".replace("+", "%2B")).json()
    assert view["timezone"] == "Asia/Kolkata" and len(view["working_hours"]) == 1
    assert len(view["busy"]) == 1 and set(view["busy"][0]) == {"start_at", "end_at"}   # no client details
    assert view["blocks"][0]["reason"] is None                                          # reason stays private
    db.set_caller(T1)
    own = c.get(f"/therapists/{T1}/availability?start={at(0)}&end={at(23)}".replace("+", "%2B")).json()
    assert own["blocks"][0]["reason"] == "Private"


def test_manager_sees_everyone_on_the_calendar_and_range_is_limited(env):
    c, _ = env
    book(c)
    post_appt(c, {"contact_id": OTHER_CONTACT, "therapist_id": T2, "appointment_type": "therapy",
                                  "start_at": at(10), "end_at": at(11)})
    q = f"start={at(0)}&end={at(23)}".replace("+", "%2B")
    assert len(c.get(f"/calendar?{q}").json()) == 2
    assert [a["therapist_id"] for a in c.get(f"/calendar?{q}&therapist_id={T2}").json()] == [T2]
    wide = f"start={at(0)}&end={at(0, day=MON + timedelta(days=90))}".replace("+", "%2B")
    assert c.get(f"/calendar?{wide}").status_code == 422


def test_customers_have_no_access_and_therapists_can_reschedule_their_own(env):
    c, db = env
    aid = book(c).json()["id"]
    db.set_caller(CUSTOMER)
    assert c.get("/calendar?start=2030-01-01T00:00:00Z&end=2030-01-02T00:00:00Z").status_code == 403
    assert c.post("/availability", json={"day_of_week": 1, "start_time": "09:00", "end_time": "10:00"}).status_code == 403
    db.set_caller(T1)
    assert c.patch(f"/appointments/{aid}", json={"start_at": at(14), "end_at": at(15)}).status_code == 200
    assert c.delete(f"/appointments/{aid}").json()["status"] == "cancelled"


def test_blocked_time_has_no_length_limit(env):
    c, db = env
    db.set_caller(T1)
    week = c.post("/availability/blocks", json={"start_at": at(9), "end_at": at(9, day=MON + timedelta(days=14)), "reason": "Leave"})
    assert week.status_code == 201
    assert c.post("/availability/blocks", json={"start_at": at(10), "end_at": at(9)}).status_code == 422  # still must end after it starts


def test_a_booking_may_not_be_shorter_than_its_service(env):
    c, db = env
    svc = str(uuid4())
    db.t["services"] = [{"id": svc, "name": "Consultation", "category": "consultation", "status": "active", "duration_minutes": 60}]
    short = book(c, (10, 0), (10, 30), service_id=svc)
    assert short.status_code == 422 and "at least 60 minutes" in short.text
    assert book(c, (10, 0), (11, 0), service_id=svc).status_code == 201   # exactly the service length
    assert book(c, (12, 0), (14, 30), service_id=svc).status_code == 201  # longer is fine
    assert book(c, (15, 0), (15, 30)).status_code == 201                  # no service given: unchanged


def test_the_service_must_exist_be_active_and_match_the_booking(env):
    c, db = env
    mismatch, inactive = str(uuid4()), str(uuid4())
    db.t["services"] = [
        {"id": mismatch, "name": "Therapy", "category": "therapy", "status": "active", "duration_minutes": 30},
        {"id": inactive, "name": "Old", "category": "consultation", "status": "inactive", "duration_minutes": 30},
    ]
    for sid in (mismatch, inactive, str(uuid4())):
        assert book(c, (10, 0), (11, 0), service_id=sid).status_code == 422
