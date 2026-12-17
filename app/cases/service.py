from collections import defaultdict
from datetime import datetime, timezone

from postgrest.exceptions import APIError as PostgrestError

from app.crm.service import NotFoundError, get_contact

NEXT_STAGE = {"assessment": "assessment", "therapy": "therapy", "none": "closed"}
RECORDS = {"consultation": ("consultations", "consultation_date"), "assessment": ("assessments", "assessment_date")}
ACTIVE = ("scheduled", "confirmed")
# Where a case must be for each kind of booking.
BOOKABLE_FROM = {"consultation": ("triaged", "consultation_scheduled"), "assessment": ("assessment",), "therapy": ("therapy",)}
STAGE_STEP = {
    "triaged": "consultation", "consultation_scheduled": "consultation", "consultation_done": "consultation",
    "assessment": "assessment", "assessment_done": "assessment", "therapy": "therapy",
}


CATEGORIES = ("consultation", "assessment", "therapy")
BOOKED = (*ACTIVE, "completed")
DEFAULT_ASSESSMENTS = 3        # a case starts with assessment 1, 2 and 3, then the review and report discussion
MAX_ASSESSMENTS = 20
CATEGORY_LABELS = {"consultation": "consultation", "assessment": "assessments", "therapy": "therapy sessions"}


def assessment_count(case: dict) -> int:
    """How many numbered assessments the case plans before its review (the review is always one more stage)."""
    return int(case.get("assessment_count") or DEFAULT_ASSESSMENTS)


def is_review(record: dict) -> bool:
    """The review and report discussion is the last stage. A record with no stage stands alone and counts as one."""
    return bool(record.get("is_review")) or record.get("stage") is None


class LeadDisqualifiedError(Exception):
    pass


class NoPendingRecommendationError(Exception):
    pass


class OpenCaseExistsError(Exception):
    pass


class BookingBlockedError(Exception):
    pass


class CaseClosedError(Exception):
    pass


class AssessmentPlanLockedError(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dt(value) -> datetime:
    return datetime.fromisoformat(str(value))


def _recommendations(db, case_ids: list[str]) -> dict[str, dict]:
    """The latest completed consultation or assessment of each case that carries a recommendation."""
    latest: dict[str, dict] = {}
    if not case_ids:
        return latest
    for kind, (table, date_col) in RECORDS.items():
        rows = (
            db.table(table).select("*")
            .in_("case_id", case_ids).eq("status", "completed").execute().data
        )
        for r in rows:
            if not r.get("recommended_next"):
                continue
            if kind == "assessment" and not is_review(r):
                continue  # only the review stage recommends a next step
            current = latest.get(r["case_id"])
            if current is None or _dt(r[date_col]) > _dt(current["date"]):
                latest[r["case_id"]] = {"id": r["id"], "kind": kind, "date": r[date_col],
                                        "recommended_next": r["recommended_next"],
                                        "recommendation_status": r["recommendation_status"]}
    return latest


def _allowance(db, case_ids: list[str], steps: dict[str, list[dict]], counts: dict[str, int] | None = None) -> dict[str, dict[str, dict]]:
    """What each case has paid for, per category, counted from its paid or waived invoice lines:
    {case_id: {category: {"units": n, "state": "paid" | "waived"}}}. One paid assessment line unlocks the case's
    whole assessment plan (its numbered assessments plus the review). A case paid by hand before invoices
    counted this way (a paid step and no invoice line of that category) falls back to 1 consultation, the full
    assessment plan or the step's sessions_allowed, mirroring the database function case_capacity."""
    if counts is None:
        counts = {r["id"]: assessment_count(r) for r in db.table("cases").select("id, assessment_count").in_("id", case_ids).execute().data}
    out: dict[str, dict[str, dict]] = {cid: {} for cid in case_ids}
    invoices = {i["id"]: i for i in db.table("invoices").select("id, case_id, status").in_("case_id", case_ids)
                .in_("status", ["paid", "waived"]).execute().data}
    if invoices:
        for item in db.table("invoice_items").select("invoice_id, category, units").in_("invoice_id", list(invoices)).execute().data:
            inv = invoices[item["invoice_id"]]
            if not item.get("category"):
                continue
            slot = out[inv["case_id"]].setdefault(item["category"], {"units": 0, "paid": 0})
            slot["units"] += item.get("units") or 1
            slot["paid"] += inv["status"] == "paid"
    for cid in case_ids:
        for cat, slot in list(out[cid].items()):
            out[cid][cat] = {"units": slot["units"], "state": "paid" if slot["paid"] else "waived"}
        plan = counts.get(cid, DEFAULT_ASSESSMENTS) + 1
        if "assessment" in out[cid]:
            out[cid]["assessment"]["units"] = plan
        for st in steps.get(cid, []):
            cat = st["step"]
            if cat not in out[cid] and st["payment_status"] in ("paid", "waived"):
                units = {"consultation": 1, "assessment": plan}.get(cat) or (st.get("sessions_allowed") or 0)
                if units:
                    out[cid][cat] = {"units": units, "state": st["payment_status"]}
    return out


def paid_for(db, case_id: str, category: str) -> dict | None:
    """{"units": n, "state": "paid" | "waived"} for one case and category, or None when nothing is paid yet."""
    steps = {case_id: db.table("case_steps").select("*").eq("case_id", case_id).execute().data}
    return _allowance(db, [case_id], steps)[case_id].get(category)


def _entitlements(allowance: dict[str, dict], booked: dict[str, int]) -> list[dict]:
    rows = []
    for cat in CATEGORIES:
        a = allowance.get(cat)
        paid = a["units"] if a else 0
        used = booked.get(cat, 0)
        rows.append({"category": cat, "paid": paid, "booked": used, "remaining": max(paid - used, 0),
                     "payment_status": a["state"] if a else "unpaid"})
    return rows


def _enrich(db, cases: list[dict]) -> list[dict]:
    """Add the recommendation, payment steps, package use and next appointment, in a few batched queries."""
    ids = [c["id"] for c in cases]
    if not ids:
        return []
    recs = _recommendations(db, ids)
    steps: dict[str, list[dict]] = defaultdict(list)
    for s in db.table("case_steps").select("*").in_("case_id", ids).execute().data:
        steps[s["case_id"]].append(s)
    appts: dict[str, list[dict]] = defaultdict(list)
    for a in (db.table("appointments").select("id, case_id, appointment_type, status, start_at")
              .in_("case_id", ids).in_("status", list(BOOKED)).execute().data):
        appts[a["case_id"]].append(a)
    now = datetime.now(timezone.utc)
    # The therapist's suggested next session: from each case's latest completed session, until a session is booked after it.
    last_done: dict[str, dict] = {}
    for s in (db.table("therapy_sessions").select("case_id, end_at, next_session_date")
              .in_("case_id", ids).eq("status", "completed").execute().data):
        if s["case_id"] not in last_done or _dt(s["end_at"]) > _dt(last_done[s["case_id"]]["end_at"]):
            last_done[s["case_id"]] = s
    counts = {c["id"]: assessment_count(c) for c in cases}
    allowance = _allowance(db, ids, steps, counts)
    out = []
    for c in cases:
        rec = recs.get(c["id"])
        current = rec["kind"] if c["stage"] == "awaiting_confirmation" and rec else STAGE_STEP.get(c["stage"])
        booked = defaultdict(int)
        for a in appts[c["id"]]:
            booked[a["appointment_type"]] += 1
        entitlements = _entitlements(allowance[c["id"]], booked)
        by_cat = {e["category"]: e for e in entitlements}
        # The steps carry the derived payment state, so existing screens keep working.
        mine = {st["step"]: {**st, "payment_status": by_cat[st["step"]]["payment_status"],
                             **({"sessions_allowed": by_cat["therapy"]["paid"] or None} if st["step"] == "therapy" else {})}
                for st in steps[c["id"]]}
        upcoming = sorted((a for a in appts[c["id"]] if a["status"] in ACTIVE and _dt(a["start_at"]) >= now),
                          key=lambda a: _dt(a["start_at"]))
        assessments = [a for a in appts[c["id"]] if a["appointment_type"] == "assessment"]
        open_assessment = any(a["status"] in ACTIVE for a in assessments)
        done_assessments = sum(a["status"] == "completed" for a in assessments)
        done = last_done.get(c["id"])
        suggested = (done["next_session_date"] if done and done.get("next_session_date") and not any(
            a["appointment_type"] == "therapy" and _dt(a["start_at"]) > _dt(done["end_at"]) for a in appts[c["id"]]) else None)
        row = {**c, "next_session_date": suggested, "steps": list(mine.values()), "payment_status": by_cat[current]["payment_status"] if current else None,
               "entitlements": entitlements,
               "sessions_allowed": by_cat["therapy"]["paid"] or None,
               "sessions_used": booked["therapy"],
               "assessment_count": counts[c["id"]],
               # The stage the next assessment booking will be (the review is count + 1); None once every stage is
               # booked or one is still open.
               "assessment_stage": None if open_assessment or len(assessments) >= counts[c["id"]] + 1 else len(assessments) + 1,
               "assessment_done": done_assessments,
               "next_appointment": ({"id": upcoming[0]["id"], "start_at": upcoming[0]["start_at"],
                                     "appointment_type": upcoming[0]["appointment_type"]} if upcoming else None)}
        if rec:
            row.update(recommendation_kind=rec["kind"], recommendation_id=rec["id"],
                       consultation_id=rec["id"] if rec["kind"] == "consultation" else None,
                       recommended_next=rec["recommended_next"], recommendation_status=rec["recommendation_status"])
        out.append(row)
    return out


def create_step(db, case_id: str, step: str) -> None:
    if not db.table("case_steps").select("id").eq("case_id", case_id).eq("step", step).limit(1).execute().data:
        db.table("case_steps").insert({"case_id": case_id, "step": step}).execute()


def _opened(db, row: dict) -> dict:
    create_step(db, row["id"], row["pathway"])
    return get_case(db, row["id"])


def open_case(db, data: dict, actor_id: str) -> dict:
    therapist = data.get("therapist_id")
    if data.get("lead_id"):
        try:
            case_id = db.rpc("open_case", {"lid": data["lead_id"], "case_pathway": data["pathway"],
                                           "notes": data.get("triage_notes"), "actor": actor_id}).execute().data
        except PostgrestError as e:
            if e.message == "lead_not_found":
                raise NotFoundError(data["lead_id"]) from e
            if e.message == "lead_disqualified":
                raise LeadDisqualifiedError(data["lead_id"]) from e
            if e.code == "23505":
                raise OpenCaseExistsError(data["lead_id"]) from e
            raise
        if therapist:
            db.table("cases").update({"therapist_id": therapist, "updated_at": _now()}).eq("id", case_id).execute()
        return _opened(db, {"id": case_id, "pathway": data["pathway"]})
    get_contact(db, data["contact_id"])
    row = {"contact_id": data["contact_id"], "pathway": data["pathway"], "coordinator_id": actor_id,
           "stage": "triaged" if data["pathway"] == "consultation" else data["pathway"]}
    if data.get("triage_notes"):
        row["triage_notes"] = data["triage_notes"]
    if therapist:
        row["therapist_id"] = therapist
    try:
        created = db.table("cases").insert(row).execute().data[0]
    except PostgrestError as e:
        if e.code == "23505":
            raise OpenCaseExistsError(data["contact_id"]) from e
        raise
    return _opened(db, created)


def get_case(db, case_id: str) -> dict:
    rows = db.table("cases").select("*").eq("id", case_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(case_id)
    return _enrich(db, rows)[0]


def list_cases(db, limit: int, offset: int, stage: str | None, contact_ids: list[str] | None,
               contact_id: str | None = None, payment_status: str | None = None) -> list[dict]:
    query = db.table("cases").select("*")
    if contact_ids is not None:
        if not contact_ids:
            return []
        query = query.in_("contact_id", contact_ids)
    if contact_id:
        query = query.eq("contact_id", contact_id)
    if stage:
        query = query.eq("stage", stage)
    if payment_status:
        # Payment is derived from invoices, so filter after enriching (open cases only; the list is small).
        rows = query.neq("stage", "closed").order("created_at", desc=True).order("id").limit(1000).execute().data
        rows = [r for r in _enrich(db, rows) if r["payment_status"] == payment_status]
        return rows[offset:offset + limit]
    rows = query.order("created_at", desc=True).order("id").range(offset, offset + limit - 1).execute().data
    return _enrich(db, rows)


def _set_stage(db, case_id: str, stage: str, only_from: tuple[str, ...] | None = None, extra: dict | None = None) -> None:
    query = db.table("cases").update({"stage": stage, "updated_at": _now(), **(extra or {})}).eq("id", case_id)
    if only_from:
        query = query.in_("stage", list(only_from))
    query.execute()


def sync_consultation(db, consultation: dict) -> None:
    """A case follows its consultation. A late edit never drags a case backwards: each move is guarded
    by the stages it may come from."""
    case_id = consultation.get("case_id")
    if not case_id:
        return
    if consultation["status"] == "scheduled":
        _set_stage(db, case_id, "consultation_scheduled", only_from=("triaged",))
    elif consultation["status"] == "completed":
        stage = "awaiting_confirmation" if consultation.get("recommended_next") else "consultation_done"
        # The consultant is done with the case: it carries no assigned person until the next step names one.
        _set_stage(db, case_id, stage, only_from=("triaged", "consultation_scheduled", "consultation_done"),
                   extra={"therapist_id": None})


def sync_assessment(db, assessment: dict) -> None:
    """The numbered assessments never move the case. Completing the review (or a record with no stage) ends
    the assessment; the coordinator then decides the next step."""
    case_id = assessment.get("case_id")
    if not case_id or assessment["status"] != "completed":
        return
    if not is_review(assessment):
        return
    _set_stage(db, case_id, "assessment_done", only_from=("assessment", "assessment_done"))


def release_booking(db, case_id: str | None) -> None:
    """A cancelled or missed consultation sends the case back to 'triaged' so it can be rebooked
    (only when nothing else is still booked). The step's paid status is kept."""
    if not case_id:
        return
    still = db.table("appointments").select("id").eq("case_id", case_id).eq("appointment_type", "consultation") \
        .in_("status", list(ACTIVE)).limit(1).execute().data
    if not still:
        _set_stage(db, case_id, "triaged", only_from=("consultation_scheduled",))


def check_bookable(db, case: dict, appointment_type: str) -> None:
    """Booking needs the right stage and a paid or waived invoice that still has a booking left in it. What was
    paid is counted from the invoice lines, so more can never be booked than was invoiced. Assessments run in
    order: stage N+1 opens when stage N is completed."""
    if case["stage"] == "closed":
        raise BookingBlockedError("This case is closed")
    if case["stage"] not in BOOKABLE_FROM[appointment_type]:
        raise BookingBlockedError(f"A {appointment_type} can't be booked while the case is at '{case['stage']}'")
    cap = next(e for e in case["entitlements"] if e["category"] == appointment_type)
    if cap["paid"] == 0:
        raise BookingBlockedError(f"Payment is pending: raise an invoice with a {appointment_type} service and mark it paid")
    if cap["remaining"] <= 0:
        raise BookingBlockedError(f"All {cap['paid']} paid {CATEGORY_LABELS[appointment_type]} are booked. Raise another invoice for more")
    if appointment_type == "assessment" and case["assessment_stage"] is None:
        raise BookingBlockedError(
            "Every assessment, including the review, is done" if case["assessment_done"] >= assessment_count(case) + 1
            else "Complete the current assessment stage before booking the next")


def set_assessment_plan(db, case: dict, count: int) -> dict:
    """Drop or add numbered assessments before the review. Booked or finished assessments stay, and once the
    review is booked the plan is fixed (its stage number is the count plus one)."""
    if case["stage"] == "closed":
        raise CaseClosedError(case["id"])
    booked = db.table("appointments").select("stage, is_review, status").eq("case_id", case["id"]) \
        .eq("appointment_type", "assessment").in_("status", list(BOOKED)).execute().data
    if any(is_review(a) and a.get("stage") is not None for a in booked):
        raise AssessmentPlanLockedError("The review is already booked, so the assessment plan can't change")
    used = max((a["stage"] for a in booked if a.get("stage")), default=0)
    if count < used:
        raise AssessmentPlanLockedError(f"Assessment {used} is already booked, so the plan can't go below {used}")
    db.table("cases").update({"assessment_count": count, "updated_at": _now()}).eq("id", case["id"]).execute()
    return get_case(db, case["id"])


def confirm_next(db, case_id: str, decision: str, actor_id: str) -> dict:
    case = get_case(db, case_id)
    if (case.get("recommendation_status") != "pending" or case["stage"] != "awaiting_confirmation"):
        raise NoPendingRecommendationError(case_id)
    status = "confirmed" if decision == "confirm" else "declined"
    table = RECORDS[case["recommendation_kind"]][0]
    # Conditional update: of two simultaneous clicks, only the first matches 'pending'.
    won = db.table(table).update(
        {"recommendation_status": status, "confirmed_by": actor_id, "confirmed_at": _now(), "updated_at": _now()}
    ).eq("id", case["recommendation_id"]).eq("recommendation_status", "pending").execute().data
    if not won:
        raise NoPendingRecommendationError(case_id)
    if decision == "decline":
        _set_stage(db, case_id, f"{case['recommendation_kind']}_done")
    elif case["recommended_next"] == "none":
        close_case(db, case_id, "No further care recommended", only_open=False)
    else:
        create_step(db, case_id, case["recommended_next"])
        _set_stage(db, case_id, NEXT_STAGE[case["recommended_next"]])
    return get_case(db, case_id)


def start_next_step(db, case_id: str, step: str, actor_id: str) -> dict:
    """After the assessment (no clinical recommendation is recorded) the coordinator moves the case on by hand."""
    if step == "none":
        return close_case(db, case_id, "No further care needed after assessment", only_open=False)
    create_step(db, case_id, step)
    _set_stage(db, case_id, NEXT_STAGE[step])
    return get_case(db, case_id)


def close_case(db, case_id: str, reason: str, only_open: bool = True) -> dict:
    query = db.table("cases").update({"stage": "closed", "closed_reason": reason, "closed_at": _now(), "updated_at": _now()}).eq("id", case_id)
    if only_open:
        query = query.neq("stage", "closed")
    if not query.execute().data:
        raise CaseClosedError(case_id)
    return get_case(db, case_id)


def set_assessment_coordinator(db, case_id: str, user_id: str) -> dict:
    db.table("cases").update({"assessment_coordinator_id": user_id, "updated_at": _now()}).eq("id", case_id).execute()
    return get_case(db, case_id)


def set_therapist(db, case_id: str, therapist_id: str) -> None:
    db.table("cases").update({"therapist_id": therapist_id, "updated_at": _now()}).eq("id", case_id).execute()
