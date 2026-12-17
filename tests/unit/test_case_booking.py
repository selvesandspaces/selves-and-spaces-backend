"""Payment gate, guarded booking and the case lifecycle: pay -> book -> complete -> recommend -> confirm -> close."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.unit import pay_helpers
from tests.unit.fake_supabase import FakeDB, install_case_flow, make_user, patch_supabase
from tests.unit.test_scheduling import MON, at

ADMIN, MANAGER, T1, T2, CUSTOMER = (str(uuid4()) for _ in range(5))
C1, C2 = str(uuid4()), str(uuid4())


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"]), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(T1, "t1@x.com", ["consultant"]), make_user(T2, "t2@x.com", ["consultant"]), make_user(CUSTOMER, "c@x.com"),
    ]
    db = FakeDB(users, MANAGER)
    install_case_flow(db)
    db.defaults["appointments"] = {"case_id": None, "notes": None}
    db.defaults["therapist_availability"] = {"effective_until": None, "effective_from": "2020-01-01"}
    db.defaults["availability_blocks"] = {"reason": None}
    db.defaults["therapist_assignments"] = {"status": "active"}
    db.t["contacts"] = [{"id": C1, "full_name": "Meera"}, {"id": C2, "full_name": "Ben"}]
    db.t["therapist_assignments"] = [
        {"id": str(uuid4()), "contact_id": C1, "therapist_id": T1, "status": "active"},
        {"id": str(uuid4()), "contact_id": C2, "therapist_id": T2, "status": "active"},
    ]
    patch_supabase(monkeypatch, db, "app.cases.router", "app.therapy.router", "app.crm.router", "app.scheduling.router")
    pay_helpers.DB = db
    c = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    for t in (T1, T2):
        assert c.post("/availability", json={"therapist_id": t, "day_of_week": 0, "start_time": "09:00", "end_time": "17:00"}).status_code == 201
    return c, db


def open_case(c, contact=C1, pathway="consultation", **extra):
    r = c.post("/cases", json={"contact_id": contact, "pathway": pathway, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def pay(c, case, step="consultation", **extra):
    pay_helpers.pay_case(None, case["id"], step, units=extra.get("sessions_allowed"))
    return c.get(f"/cases/{case['id']}").json()


def book(c, case, hour=10, kind="consultation", contact=C1, therapist=T1):
    return c.post("/appointments", json={"contact_id": contact, "therapist_id": therapist, "appointment_type": kind,
                                         "case_id": case["id"], "start_at": at(hour), "end_at": at(hour + 1)})


def stage(db, case):
    return next(x for x in db.t["cases"] if x["id"] == case["id"])["stage"]


def test_opening_a_case_creates_an_unpaid_step_and_booking_waits_for_payment(env):
    c, _ = env
    case = open_case(c)
    assert case["payment_status"] == "unpaid" and [s["step"] for s in case["steps"]] == ["consultation"]
    r = book(c, case)
    assert r.status_code == 409 and "Payment" in r.json()["detail"]
    pay(c, case)
    assert book(c, case).status_code == 201


def test_waived_counts_as_paid_and_a_cancelled_booking_frees_its_unit(env):
    c, _ = env
    case = open_case(c)
    pay_helpers.pay_case(None, case["id"], "consultation", status="waived")
    assert c.get(f"/cases/{case['id']}").json()["payment_status"] == "waived"
    appt = book(c, case).json()
    assert book(c, case, 12).status_code == 409                    # the only paid consultation is booked
    c.delete(f"/appointments/{appt['id']}")
    assert book(c, case, 12).status_code == 201                    # cancelling gave the booking back


def test_the_booking_must_match_the_case_stage(env):
    c, _ = env
    case = open_case(c)
    pay(c, case)
    assert book(c, case, kind="therapy").status_code == 409        # a consultation case isn't at therapy
    assert book(c, case, kind="assessment").status_code == 409
    assert book(c, case, 10).status_code == 201
    assert book(c, case, 12).status_code == 409                     # one consultation per case


def test_booking_creates_the_record_and_moves_the_case_and_cancelling_moves_it_back(env):
    c, db = env
    case = open_case(c)
    pay(c, case)
    appt = book(c, case).json()
    cons = db.t["consultations"][0]
    assert cons["appointment_id"] == appt["id"] and cons["case_id"] == case["id"] and stage(db, case) == "consultation_scheduled"
    got = c.get(f"/cases/{case['id']}").json()
    assert got["next_appointment"]["id"] == appt["id"]
    c.delete(f"/appointments/{appt['id']}")
    assert db.t["consultations"][0]["status"] == "cancelled" and stage(db, case) == "triaged"
    assert c.get(f"/cases/{case['id']}").json()["payment_status"] == "paid"   # paid stays paid
    assert book(c, case, 14).status_code == 201                              # can be rebooked


def test_rescheduling_moves_the_record(env):
    c, db = env
    case = open_case(c)
    pay(c, case)
    appt = book(c, case).json()
    assert c.patch(f"/appointments/{appt['id']}", json={"start_at": at(13), "end_at": at(14)}).status_code == 200
    assert datetime.fromisoformat(db.t["consultations"][0]["consultation_date"]) == datetime.fromisoformat(at(13))


def test_a_client_cannot_be_in_two_places_but_other_clients_can_share_the_hour(env):
    c, db = env
    first = open_case(c)
    pay(c, first)
    assert book(c, first, 10).status_code == 201
    db.t["therapist_assignments"].append({"id": str(uuid4()), "contact_id": C1, "therapist_id": T2, "status": "active"})
    second = open_case(c, C1, "assessment")
    pay(c, second, "assessment")
    clash = book(c, second, 10, "assessment", therapist=T2)
    assert clash.status_code == 409 and "client already" in clash.json()["detail"]
    other = open_case(c, C2)
    pay(c, other)
    assert book(c, other, 10, contact=C2, therapist=T2).status_code == 201     # same hour, different client and therapist
    slots = c.get(f"/scheduling/slots?therapist_id={T2}&date_from={MON}&date_to={MON}&minutes=60&contact_id={C1}").json()
    assert at(10) not in [s["start_at"] for s in slots]


def test_therapy_is_a_package_of_sessions(env):
    c, _ = env
    case = open_case(c, pathway="therapy")
    paid = pay(c, case, "therapy", sessions_allowed=2)
    assert paid["sessions_allowed"] == 2
    assert book(c, case, 10, "therapy").status_code == 201
    assert book(c, case, 12, "therapy").status_code == 201
    assert book(c, case, 14, "therapy").status_code == 409                       # package used up
    assert c.get(f"/cases/{case['id']}").json()["sessions_used"] == 2
    pay(c, case, "therapy", sessions_allowed=3)                              # a second invoice adds three more
    assert c.get(f"/cases/{case['id']}").json()["sessions_allowed"] == 5
    assert book(c, case, 14, "therapy").status_code == 201


def run_stages(c, db, case, upto):
    """Books and completes assessment stages 1..upto (booked by the coordinator, completed by the therapist)."""
    for n in range(1, upto + 1):
        db.set_caller(MANAGER)
        assert book(c, case, 6 + 2 * n, "assessment").status_code == 201
        db.set_caller(T1)
        rec = db.t["assessments"][-1]
        assert rec["stage"] == n
        assert c.patch(f"/assessments/{rec['id']}", json={"status": "completed"}).status_code == 200
    db.set_caller(MANAGER)


def test_assessment_has_four_stages_and_only_the_review_moves_the_case(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")                                             # one invoice, four bookable stages
    got = c.get(f"/cases/{case['id']}").json()
    assert got["assessment_stage"] == 1 and {e["category"]: e["paid"] for e in got["entitlements"]}["assessment"] == 4
    assert book(c, case, 8, "assessment").status_code == 201
    assert book(c, case, 10, "assessment").status_code == 409              # finish stage 1 first
    db.set_caller(T1)
    first = db.t["assessments"][0]
    assert c.patch(f"/assessments/{first['id']}", json={"status": "completed"}).status_code == 200
    assert stage(db, case) == "assessment"                                 # stages 1-3 never move the case
    db.set_caller(MANAGER)
    for n in (2, 3):
        assert book(c, case, 6 + 2 * n, "assessment").status_code == 201
        db.set_caller(T1)
        assert c.patch(f"/assessments/{db.t['assessments'][-1]['id']}", json={"status": "completed"}).status_code == 200
        db.set_caller(MANAGER)
    assert c.get(f"/cases/{case['id']}").json()["assessment_stage"] == 4
    assert book(c, case, 16, "assessment").status_code == 201              # the review and report discussion
    assert db.t["assessments"][-1]["stage"] == 4
    db.set_caller(T1)
    rec = db.t["assessments"][-1]
    assert c.patch(f"/assessments/{rec['id']}", json={"status": "completed"}).status_code == 200
    assert stage(db, case) == "assessment_done"
    db.set_caller(MANAGER)
    assert book(c, case, 18, "assessment").status_code == 409              # all four stages are done


def plan(c, case, count):
    return c.patch(f"/cases/{case['id']}/assessment-plan", json={"assessment_count": count})


def test_a_new_case_plans_three_assessments_and_a_review_from_one_paid_unit(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    assert c.get(f"/cases/{case['id']}").json()["assessment_count"] == 3
    pay(c, case, "assessment", units=1)
    got = c.get(f"/cases/{case['id']}").json()
    assert {e["category"]: e["paid"] for e in got["entitlements"]}["assessment"] == 4      # 3 assessments + the review


def test_dropping_an_assessment_shortens_the_plan_and_the_review_follows_it(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    assert plan(c, case, 2).json()["assessment_count"] == 2
    assert {e["category"]: e["paid"] for e in c.get(f"/cases/{case['id']}").json()["entitlements"]}["assessment"] == 3
    run_stages(c, db, case, 2)
    assert c.get(f"/cases/{case['id']}").json()["assessment_stage"] == 3                   # stage 3 is now the review
    assert book(c, case, 16, "assessment").status_code == 201
    assert db.t["assessments"][-1]["stage"] == 3 and db.t["assessments"][-1]["is_review"] is True
    db.set_caller(T1)
    rec = db.t["assessments"][-1]
    assert c.patch(f"/assessments/{rec['id']}", json={"status": "completed"}).status_code == 200
    assert stage(db, case) == "assessment_done"
    db.set_caller(MANAGER)
    assert book(c, case, 18, "assessment").status_code == 409                               # nothing left in the plan


def test_adding_assessments_before_the_review(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    assert plan(c, case, 5).json()["assessment_count"] == 5
    run_stages(c, db, case, 4)
    assert stage(db, case) == "assessment"                                                  # stage 4 is a numbered assessment
    assert book(c, case, 16, "assessment").status_code == 201
    assert db.t["assessments"][-1]["stage"] == 5 and not db.t["assessments"][-1]["is_review"]
    db.set_caller(T1)
    rec = db.t["assessments"][-1]
    c.patch(f"/assessments/{rec['id']}", json={"status": "completed"})
    db.set_caller(MANAGER)
    assert book(c, case, 18, "assessment").status_code == 201                               # the review is stage 6
    assert db.t["assessments"][-1]["stage"] == 6 and db.t["assessments"][-1]["is_review"] is True


def test_the_plan_cannot_shrink_below_what_is_booked_or_change_once_the_review_is_booked(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    run_stages(c, db, case, 2)
    r = plan(c, case, 1)
    assert r.status_code == 409 and "Assessment 2" in r.json()["detail"]
    assert plan(c, case, 2).status_code == 200
    assert book(c, case, 16, "assessment").status_code == 201                               # stage 3 = the review
    assert plan(c, case, 4).status_code == 409                                               # review booked: fixed
    assert plan(c, case, 0).status_code == 422 and plan(c, case, 21).status_code == 422


def test_only_staff_who_can_see_the_case_edit_its_plan(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    db.set_caller(T2)                                                                        # a therapist the client is not assigned to
    assert plan(c, case, 4).status_code == 404


def test_assessment_drives_the_case_to_therapy_and_then_closes(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    run_stages(c, db, case, 3)
    assert stage(db, case) == "assessment"
    assert book(c, case, 16, "assessment").status_code == 201
    db.set_caller(T1)
    rec = db.t["assessments"][-1]
    assert c.patch(f"/assessments/{rec['id']}", json={"status": "completed"}).status_code == 200
    assert stage(db, case) == "assessment_done"
    db.set_caller(MANAGER)
    assert c.post(f"/cases/{case['id']}/next-step", json={"next": "therapy"}).json()["stage"] == "therapy"
    confirmed = c.get(f"/cases/{case['id']}").json()
    assert confirmed["payment_status"] == "unpaid"   # the new step awaits payment
    assert book(c, case, 12, "therapy").status_code == 409
    closed = c.post(f"/cases/{case['id']}/close", json={"reason": "Goals met"})
    assert closed.status_code == 200 and closed.json()["stage"] == "closed" and closed.json()["closed_reason"] == "Goals met"
    assert c.post(f"/cases/{case['id']}/close", json={"reason": "again"}).status_code == 409
    assert any(a["action"] == "case.close" for a in db.t["audit_log"])


def test_after_the_assessment_the_coordinator_can_close_the_case(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    run_stages(c, db, case, 3)
    assert c.post(f"/cases/{case['id']}/next-step", json={"next": "none"}).status_code == 409   # not done yet
    assert book(c, case, 16, "assessment").status_code == 201
    db.set_caller(T1)
    rec = db.t["assessments"][-1]
    c.patch(f"/assessments/{rec['id']}", json={"status": "completed"})
    assert stage(db, case) == "assessment_done"
    db.set_caller(MANAGER)
    assert c.post(f"/cases/{case['id']}/next-step", json={"next": "none"}).json()["stage"] == "closed"


def test_therapists_close_only_their_own_clients_cases(env):
    c, db = env
    mine, theirs = open_case(c, C1, "therapy"), open_case(c, C2, "therapy")
    db.set_caller(T1)
    assert c.post(f"/cases/{theirs['id']}/close", json={"reason": "x"}).status_code == 404
    assert c.post(f"/cases/{mine['id']}/close", json={"reason": "Done"}).status_code == 200
    db.set_caller(CUSTOMER)
    assert c.post(f"/cases/{theirs['id']}/close", json={"reason": "x"}).status_code == 403


def test_one_open_case_per_client_and_pathway(env):
    c, _ = env
    open_case(c)
    assert c.post("/cases", json={"contact_id": C1, "pathway": "consultation"}).status_code == 409
    assert c.post("/cases", json={"contact_id": C1, "pathway": "assessment"}).status_code == 201


def test_case_therapist_is_assigned_and_used_as_the_booking_default(env):
    c, db = env
    db.t["therapist_assignments"].clear()
    case = open_case(c, therapist_id=T1)
    assert case["therapist_id"] == T1 and [a["therapist_id"] for a in db.t["therapist_assignments"]] == [T1]
    pay(c, case)
    body = {"contact_id": C1, "appointment_type": "consultation", "case_id": case["id"], "start_at": at(10), "end_at": at(11)}
    r = c.post("/appointments", json=body)                                       # no therapist_id: the case's therapist is used
    assert r.status_code == 201 and r.json()["therapist_id"] == T1, r.text


def test_payment_queue_filter_and_toggle_roles(env):
    c, db = env
    a, b = open_case(c, C1), open_case(c, C2)
    pay(c, b)
    waiting = c.get("/cases?payment_status=unpaid").json()
    assert [x["id"] for x in waiting] == [a["id"]]
    # Payment is only ever recorded on invoices now: the old manual step toggle is gone.
    assert c.patch(f"/cases/{a['id']}/steps/consultation", json={"payment_status": "paid"}).status_code == 404


def test_managers_see_neither_clinical_ids_nor_other_peoples_appointment_notes(env):
    c, db = env
    case = open_case(c)
    pay(c, case)
    db.set_caller(T1)
    r = c.post("/appointments", json={"contact_id": C1, "appointment_type": "consultation", "case_id": case["id"],
                                      "start_at": at(10), "end_at": at(11), "notes": "Mentioned self-harm"})
    assert r.status_code == 201 and r.json()["notes"] == "Mentioned self-harm"
    db.set_caller(MANAGER)
    cal = c.get(f"/calendar?start={at(0)}&end={at(23)}".replace("+", "%2B")).json()
    assert cal[0]["notes"] is None and cal[0]["payment_status"] == "paid" and cal[0]["case_stage"] == "consultation_scheduled"


def test_records_cannot_bypass_the_payment_and_booking_gate(env):
    c, db = env
    case = open_case(c)
    db.set_caller(T1)
    base = {"contact_id": C1, "case_id": case["id"], "consultation_date": at(10)}
    assert c.post("/consultations", json=base).status_code == 422                      # unpaid
    db.set_caller(MANAGER)
    pay(c, case)
    db.set_caller(T1)
    assert c.post("/consultations", json=base).status_code == 422                      # paid, but no booking behind it
    assert c.post("/consultations", json={**base, "status": "completed"}).status_code == 201   # history can be entered


def test_a_declined_recommendation_can_be_revised_by_the_therapist(env):
    c, db = env
    case = open_case(c)
    pay(c, case)
    book(c, case)
    db.set_caller(T1)
    rec = db.t["consultations"][0]["id"]
    c.patch(f"/consultations/{rec}", json={"status": "completed", "recommended_next": "therapy"})
    db.set_caller(MANAGER)
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "decline"}).json()["stage"] == "consultation_done"
    db.set_caller(T1)
    assert c.patch(f"/consultations/{rec}", json={"recommended_next": "assessment"}).status_code == 200
    assert stage(db, case) == "awaiting_confirmation"
    db.set_caller(MANAGER)
    assert c.post(f"/cases/{case['id']}/confirm-next", json={"decision": "confirm", "assessment_coordinator_id": T1}).json()["stage"] == "assessment"


def test_closing_a_case_cancels_its_bookings_and_frees_the_slots(env):
    c, db = env
    case = open_case(c, pathway="therapy")
    pay(c, case, "therapy", sessions_allowed=3)
    book(c, case, 10, "therapy")
    book(c, case, 12, "therapy")
    assert c.post(f"/cases/{case['id']}/close", json={"reason": "Moved away"}).status_code == 200
    assert {a["status"] for a in db.t["appointments"]} == {"cancelled"}
    assert {s["status"] for s in db.t["therapy_sessions"]} == {"cancelled"}
    assert any(a["action"] == "case.close" and a["metadata"].get("appointments_cancelled") == 2 for a in db.t["audit_log"])


def test_case_reports_the_suggested_next_session_until_it_is_booked(env):
    c, db = env
    case = open_case(c, pathway="therapy")
    pay(c, case, "therapy", sessions_allowed=3)
    assert book(c, case, 10, "therapy").status_code == 201
    db.set_caller(T1)
    sess = db.t["therapy_sessions"][-1]
    assert c.get(f"/cases/{case['id']}").json()["next_session_date"] is None
    end = datetime.fromisoformat(sess["end_at"])
    later = (end + timedelta(days=7)).date().isoformat()
    c.patch(f"/sessions/{sess['id']}", json={"status": "in_progress"})
    c.post(f"/sessions/{sess['id']}/notes", json={"summary": "Done"})
    assert c.patch(f"/sessions/{sess['id']}", json={"status": "completed", "next_session_date": later}).status_code == 200
    db.set_caller(MANAGER)
    assert c.get(f"/cases/{case['id']}").json()["next_session_date"] == later
    assert book(c, case, 14, "therapy").status_code == 201                       # a later session gets booked
    assert c.get(f"/cases/{case['id']}").json()["next_session_date"] is None


def test_an_assessment_reports_its_cases_plan(env):
    c, db = env
    case = open_case(c, pathway="assessment")
    pay(c, case, "assessment")
    plan(c, case, 4)
    db.set_caller(MANAGER)
    assert book(c, case, 8, "assessment").status_code == 201
    db.set_caller(T1)
    rec = db.t["assessments"][0]
    assert c.get(f"/assessments/{rec['id']}").json()["plan_count"] == 4
    assert c.get(f"/contacts/{C1}/assessments").json()[0]["plan_count"] == 4
    assert c.get("/assessments").json()[0]["plan_count"] == 4
