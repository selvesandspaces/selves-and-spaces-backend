"""Test helper: pay for a case the way the system now counts it, with a paid (or waived) invoice line."""
from uuid import uuid4

DB = None  # set by a test file's env fixture so helpers that only get the client can reach the database


def pay_case(db, case_id, category="consultation", units=None, status="paid"):
    db = db or DB
    units = units or 1   # an assessment service is one unit: it unlocks the case's whole assessment plan
    iid = str(uuid4())
    db.t.setdefault("invoices", []).append({"id": iid, "case_id": case_id, "status": status})
    db.t.setdefault("invoice_items", []).append({"id": str(uuid4()), "invoice_id": iid, "category": category, "units": units})
    return iid
