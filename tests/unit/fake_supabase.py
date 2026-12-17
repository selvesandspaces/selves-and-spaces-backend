"""A small in-memory stand-in for the supabase-py client, shared by the newer unit tests."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from postgrest.exceptions import APIError
from supabase_auth.types import User

NOW = datetime.now(timezone.utc)
D = Decimal
TODAY = NOW.date()


def make_user(id, email, roles=None, name=None, banned_until=None):
    return User(
        id=id, email=email, app_metadata={"roles": roles} if roles else {},
        user_metadata={"name": name or email.split("@")[0]}, aud="authenticated",
        created_at=NOW, banned_until=banned_until,
    )


def _val(v):
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v)
        except ValueError:
            return v
    return v


# --- stand-ins for the SQL functions (the real ones were checked against Postgres) -------------


def rpc_create_invoice(db, params):
    inv, items = params["p"]["invoice"], params["p"]["items"]
    cols = ("consultation_id", "assessment_id", "therapy_session_id")
    for it in items:
        for col in cols:
            if it.get(col) and any(x.get(col) == it[col] and x["billing_active"] for x in db.t["invoice_items"]):
                raise APIError({"message": "duplicate key value violates unique constraint", "code": "23505"})
    iid = str(uuid4())
    db.t["invoices"].append({
        "id": iid, "invoice_number": f"INV-2026-{len(db.t['invoices']) + 1:06d}", "invoice_date": TODAY.isoformat(),
        "currency": "INR", "status": "draft", "amount_paid": "0.00", "balance_due": inv["total_amount"],
        "email_status": "not_sent", "razorpay_payment_link_id": None, "payment_link_url": None, "issued_at": None,
        "created_at": datetime.now(timezone.utc).isoformat(), "updated_at": datetime.now(timezone.utc).isoformat(), **inv,
    })
    for it in items:
        db.t["invoice_items"].append({"id": str(uuid4()), "invoice_id": iid, "billing_active": True, **it})
    return iid


def rpc_cancel_invoice(db, params):
    inv = next((i for i in db.t["invoices"] if i["id"] == params["iid"]), None)
    if not inv:
        return "not_found"
    if inv["status"] == "cancelled":
        return "already_cancelled"
    if inv["status"] not in ("draft", "issued") or D(inv["amount_paid"]) > 0:
        return "has_payments_or_closed"
    inv["status"] = "cancelled"
    for it in db.t["invoice_items"]:
        if it["invoice_id"] == inv["id"]:
            it["billing_active"] = False
    return "cancelled"


def rpc_record_payment(db, params):
    p = params["p"]
    inv = next((i for i in db.t["invoices"] if i["id"] == p["invoice_id"]), None)
    if not inv:
        return {"outcome": "unknown_invoice"}
    if any(x["razorpay_payment_id"] == p["razorpay_payment_id"] for x in db.t["invoice_payments"]):
        return {"outcome": "duplicate", "invoice_id": inv["id"]}
    db.t["invoice_payments"].append({"id": str(uuid4()), "invoice_id": inv["id"], "status": "captured", "currency": "INR",
                                     "paid_at": datetime.now(timezone.utc).isoformat(), **{k: p.get(k) for k in (
                                         "razorpay_payment_id", "amount", "method", "razorpay_order_id")}})
    paid = sum(D(x["amount"]) for x in db.t["invoice_payments"] if x["invoice_id"] == inv["id"])
    inv["amount_paid"], inv["balance_due"] = str(paid), str(max(D(inv["total_amount"]) - paid, D(0)))
    if inv["status"] in ("cancelled", "refunded", "draft"):
        return {"outcome": "paid_on_closed_invoice", "invoice_id": inv["id"]}
    inv["status"] = "paid" if paid >= D(inv["total_amount"]) else "partially_paid"
    return {"outcome": "recorded", "invoice_id": inv["id"], "status": inv["status"]}


def rpc_pay_manually(db, params):
    inv = next((i for i in db.t["invoices"] if i["id"] == params["iid"]), None)
    if not inv:
        return "not_found"
    if inv["status"] not in ("issued", "partially_paid") or D(inv["balance_due"]) <= 0:
        return "not_payable"
    db.t["invoice_payments"].append({"id": str(uuid4()), "invoice_id": inv["id"], "status": "captured", "currency": "INR",
                                     "paid_at": datetime.now(timezone.utc).isoformat(), "method": "manual",
                                     "razorpay_payment_id": f"manual_{uuid4()}", "amount": inv["balance_due"]})
    inv["amount_paid"], inv["balance_due"], inv["status"] = inv["total_amount"], "0.00", "paid"
    return "paid"


def rpc_waive_invoice(db, params):
    inv = next((i for i in db.t["invoices"] if i["id"] == params["iid"]), None)
    if not inv:
        return "not_found"
    if inv["status"] not in ("issued", "partially_paid") or D(inv["amount_paid"]) > 0:
        return "not_waivable"
    inv["status"], inv["balance_due"] = "waived", "0.00"
    return "waived"


def rpc_convert_lead(db, params):
    from postgrest.exceptions import APIError as _E
    lead = next((l for l in db.t["leads"] if l["id"] == params["lid"]), None)
    if not lead:
        raise _E({"message": "lead_not_found", "code": "P0001"})
    if lead.get("converted_contact_id"):
        raise _E({"message": "lead_already_converted", "code": "P0001"})
    if lead["qualification_status"] != "qualified":
        raise _E({"message": "lead_not_qualified", "code": "P0001"})
    cid = str(uuid4())
    db.t.setdefault("contacts", []).append({
        "id": cid, "full_name": lead["full_name"], "email": lead.get("email"), "phone": lead.get("phone"), "status": "active",
        "source_lead_id": lead["id"], "created_by": params["actor"], "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        "presenting_concerns": lead.get("enquiry_description"), "date_of_birth": None, "address": None})
    lead.update(converted_contact_id=cid, qualification_status="converted")
    return cid


def rpc_open_case(db, params):
    from postgrest.exceptions import APIError as _E
    lead = next((l for l in db.t["leads"] if l["id"] == params["lid"]), None)
    if not lead:
        raise _E({"message": "lead_not_found", "code": "P0001"})
    if lead["qualification_status"] == "disqualified":
        raise _E({"message": "lead_disqualified", "code": "P0001"})
    cid = lead.get("converted_contact_id")
    if not cid:
        cid = str(uuid4())
        db.t.setdefault("contacts", []).append({
            "id": cid, "full_name": lead["full_name"], "status": "active", "source_lead_id": lead["id"],
            "created_at": NOW.isoformat(), "updated_at": NOW.isoformat()})
        lead.update(converted_contact_id=cid, qualification_status="converted")
    pathway = params["case_pathway"]
    if any(c["contact_id"] == cid and c["pathway"] == pathway and c["stage"] != "closed" for c in db.t.get("cases", [])):
        raise _E({"message": "duplicate key value violates unique constraint", "code": "23505"})
    case_id = str(uuid4())
    db.t.setdefault("cases", []).append({
        "id": case_id, "lead_id": lead["id"], "contact_id": cid, "pathway": pathway,
        "stage": "triaged" if pathway == "consultation" else pathway, "triage_notes": params["notes"],
        "coordinator_id": params["actor"], "created_at": NOW.isoformat(), "updated_at": NOW.isoformat()})
    return case_id


def _one_open_case(db, row, existing=None):
    if any(c is not existing and c["contact_id"] == row["contact_id"] and c["pathway"] == row["pathway"]
           and c["stage"] != "closed" and row["stage"] != "closed" for c in db.t.get("cases", [])):
        raise APIError({"message": "duplicate key value violates unique constraint", "code": "23505"})


def install_case_flow(db):
    """Column defaults and constraints of the case tables (the fake omits null columns)."""
    db.rpcs["open_case"] = rpc_open_case
    db.defaults["cases"] = {"lead_id": None, "triage_notes": None, "coordinator_id": None, "stage": "triaged",
                            "therapist_id": None, "closed_reason": None, "closed_at": None}
    db.constraints["cases"] = [_one_open_case]
    db.defaults["case_steps"] = {"payment_status": "unpaid", "paid_at": None, "paid_by": None, "amount": None,
                                 "note": None, "sessions_allowed": None}
    for table in ("consultations", "assessments", "therapy_sessions"):
        db.defaults[table] = {"status": "scheduled", "appointment_id": None, "case_id": None}
    db.defaults["consultations"].update(recommendation_status="pending", recommended_next=None)
    db.defaults["assessments"].update(recommendation_status="pending", recommended_next=None)
    db.defaults["therapy_sessions"].update(therapy_type="direct", source_consultation_id=None)
    db.defaults["appointments"] = {"case_id": None, "notes": None}


class AuthAdmin:
    def __init__(self, users):
        self.users = {u.id: u for u in users}

    def get_user_by_id(self, uid):
        if uid not in self.users:
            raise KeyError(uid)
        return SimpleNamespace(user=self.users[uid])

    def list_users(self, page=None, per_page=None):
        users = list(self.users.values())
        return users[(page - 1) * per_page : page * per_page]

    def update_user_by_id(self, uid, attrs):
        user = self.users[uid]
        for k in ("app_metadata", "user_metadata"):
            if k in attrs:
                setattr(user, k, attrs[k])
        return SimpleNamespace(user=user)


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload = db, name, "select", None
        self.filters, self.win, self.ordering = [], None, []
        self.conflict = None

    # builders
    def select(self, *_, **__): return self
    def eq(self, k, v): self.filters.append((k, "eq", v)); return self
    def neq(self, k, v): self.filters.append((k, "neq", v)); return self
    def in_(self, k, vs): self.filters.append((k, "in", set(vs))); return self
    def lt(self, k, v): self.filters.append((k, "lt", v)); return self
    def lte(self, k, v): self.filters.append((k, "lte", v)); return self
    def gt(self, k, v): self.filters.append((k, "gt", v)); return self
    def gte(self, k, v): self.filters.append((k, "gte", v)); return self
    def is_(self, k, v): self.filters.append((k, "is", v)); return self
    def or_(self, _): return self
    def limit(self, n): self.win = (0, n - 1); return self
    def range(self, a, b): self.win = (a, b); return self
    def order(self, col, desc=False, **_): self.ordering.append((col, desc)); return self
    def insert(self, row): self.op, self.payload = "insert", row; return self
    def update(self, row): self.op, self.payload = "update", row; return self
    def delete(self): self.op = "delete"; return self
    def upsert(self, row, on_conflict=None): self.op, self.payload, self.conflict = "upsert", row, on_conflict; return self

    def _match(self, r):
        for k, op, v in self.filters:
            x = r.get(k)
            if op == "eq" and x != v: return False
            if op == "neq" and x == v: return False
            if op == "in" and x not in v: return False
            if op == "is" and not ((x is None) == (v in (None, "null"))): return False
            if op in ("lt", "lte", "gt", "gte"):
                if x is None: return False
                a, b = _val(x), _val(v)
                if not {"lt": a < b, "lte": a <= b, "gt": a > b, "gte": a >= b}[op]: return False
        return True

    def execute(self):
        db, rows = self.db, self.db.t.setdefault(self.name, [])
        if self.op in ("insert", "upsert"):
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            out = []
            for item in items:
                if self.op == "upsert":
                    key = self.conflict or db.pk.get(self.name, "id")
                    existing = next((r for r in rows if r.get(key) == item.get(key)), None)
                    if existing:
                        existing.update(item); out.append(existing); continue
                row = {"id": str(uuid4()), "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
                       **db.defaults.get(self.name, {}), **item}
                for check in db.constraints.get(self.name, []):
                    check(db, row)
                rows.append(row); out.append(row)
            return SimpleNamespace(data=out)
        match = [r for r in rows if self._match(r)]
        if self.op == "update":
            for r in match:
                trial = {**r, **self.payload}
                for check in db.constraints.get(self.name, []):
                    check(db, trial, existing=r)
                r.update(self.payload)
            return SimpleNamespace(data=match)
        if self.op == "delete":
            for r in match:
                rows.remove(r)
            return SimpleNamespace(data=match)
        for col, desc in reversed(self.ordering):
            match = sorted(match, key=lambda r: (r.get(col) is None, _val(r.get(col)) if r.get(col) is not None else 0), reverse=desc)
        total = len(match)
        if self.win:
            match = match[self.win[0] : self.win[1] + 1]
        return SimpleNamespace(data=[dict(r) for r in match], count=total)


class FakeDB:
    """`caller` is the user id the bearer token resolves to."""

    def __init__(self, users, caller):
        self.admin = AuthAdmin(users)
        self.t, self.defaults, self.constraints, self.pk, self.rpcs = {}, {}, {}, {}, {}
        self.set_caller(caller)
        self.auth = SimpleNamespace(admin=self.admin, get_claims=lambda token: {"claims": self.claims})
        self.storage = None

    def set_caller(self, uid):
        roles = self.admin.users[uid].app_metadata.get("roles", [])
        self.claims = {"sub": uid, "app_metadata": {"roles": roles}}

    def table(self, name): return Query(self, name)

    def rpc(self, name, params):
        fn = self.rpcs[name]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=fn(self, params)))


def patch_supabase(monkeypatch, db, *modules):
    for target in ("app.auth.deps", *modules):
        monkeypatch.setattr(f"{target}.get_supabase", lambda: db)
