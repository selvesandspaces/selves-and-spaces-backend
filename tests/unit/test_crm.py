"""Leads, contacts and therapist assignments. Supabase is faked in memory."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from supabase_auth.types import User

from app.main import app

NOW = datetime.now(timezone.utc)
ADMIN, MANAGER, T1, T2, CUSTOMER = (str(uuid4()) for _ in range(5))


def make_user(id, email, roles=None, banned=None):
    return User(id=id, email=email, app_metadata={"roles": roles} if roles else {}, user_metadata={"name": email},
                aud="authenticated", created_at=NOW, banned_until=banned)


class FakeAdmin:
    def __init__(self):
        self.users = {
            ADMIN: make_user(ADMIN, "admin@x.com", ["admin"]),
            MANAGER: make_user(MANAGER, "mgr@x.com", ["coordinator"]),
            T1: make_user(T1, "t1@x.com", ["specialist"]),
            T2: make_user(T2, "t2@x.com", ["specialist"]),
            CUSTOMER: make_user(CUSTOMER, "c@x.com"),
        }

    def get_user_by_id(self, uid):
        return SimpleNamespace(user=self.users[uid])

    def list_users(self, page=None, per_page=None):
        users = list(self.users.values())
        return users[(page - 1) * per_page : page * per_page]


class Q:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload = db, name, "select", None
        self.f, self.inn, self.win, self.ne = {}, None, None, {}

    def select(self, *_): return self
    def eq(self, k, v): self.f[k] = v; return self
    def neq(self, k, v): self.ne[k] = v; return self
    def in_(self, k, vs): self.inn = (k, set(vs)); return self
    def or_(self, _): return self
    def order(self, *_, **__): return self
    def limit(self, *_): return self
    def range(self, a, b): self.win = (a, b); return self
    def insert(self, row): self.op, self.payload = "insert", row; return self
    def update(self, row): self.op, self.payload = "update", row; return self

    def execute(self):
        rows = self.db.t[self.name]
        if self.op == "insert":
            row = {"id": str(uuid4()), "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(), **self.db.defaults[self.name], **self.payload}
            if self.name == "therapist_assignments":
                row.setdefault("assignment_start", NOW.isoformat())
                row.setdefault("assignment_end", None)
                if any(r["contact_id"] == row["contact_id"] and r["therapist_id"] == row["therapist_id"] and r["status"] == "active" for r in rows):
                    raise APIError({"message": "duplicate", "code": "23505"})
            rows.append(row)
            return SimpleNamespace(data=[row])
        match = [r for r in rows if all(r.get(k) == v for k, v in self.f.items()) and all(r.get(k) != v for k, v in self.ne.items()) and (not self.inn or r[self.inn[0]] in self.inn[1])]
        if self.op == "update":
            for r in match:
                r.update(self.payload)
            return SimpleNamespace(data=match)
        if self.win:
            match = match[self.win[0] : self.win[1] + 1]
        return SimpleNamespace(data=match)


class FakeDB:
    def __init__(self, caller):
        self.admin = FakeAdmin()
        self.t = {"leads": [], "contacts": [], "therapist_assignments": [], "audit_log": []}
        self.defaults = {
            "leads": {"qualification_status": "new", "converted_contact_id": None, "disqualification_reason": None,
                      "email": None, "phone": None, "source": None, "service_interest": None, "enquiry_description": None,
                      "preferred_time": None, "preferred_communication": None, "notes": None, "assigned_manager_id": None},
            "contacts": {"email": None, "phone": None, "date_of_birth": None, "address": None, "status": "active",
                         "source_lead_id": None, "created_by": None},
            "therapist_assignments": {"status": "active", "reason": None, "assigned_by": None},
            "audit_log": {},
        }
        roles = self.admin.users[caller].app_metadata.get("roles", [])
        self.claims = {"sub": caller, "app_metadata": {"roles": roles}}
        self.auth = SimpleNamespace(admin=self.admin, get_claims=lambda t: {"claims": self.claims})

    def table(self, name): return Q(self, name)

    def rpc(self, name, params):
        db = self
        class R:
            def execute(_):
                lead = next((l for l in db.t["leads"] if l["id"] == params["lid"]), None)
                if not lead: raise APIError({"message": "lead_not_found", "code": "P0001"})
                if lead["converted_contact_id"]: raise APIError({"message": "lead_already_converted", "code": "P0001"})
                if lead["qualification_status"] != "qualified": raise APIError({"message": "lead_not_qualified", "code": "P0001"})
                c = {"id": str(uuid4()), "full_name": lead["full_name"], "email": lead["email"], "phone": lead["phone"],
                     "date_of_birth": None, "address": None, "status": "active", "source_lead_id": lead["id"],
                     "created_by": params["actor"], "created_at": NOW.isoformat(), "updated_at": NOW.isoformat()}
                db.t["contacts"].append(c)
                lead.update(converted_contact_id=c["id"], qualification_status="converted")
                return SimpleNamespace(data=c["id"])
        return R()


@pytest.fixture
def as_user(monkeypatch):
    def build(caller):
        db = FakeDB(caller)
        for target in ("app.auth.deps.get_supabase", "app.crm.router.get_supabase"):
            monkeypatch.setattr(target, lambda: db)
        return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db
    return build


def new_lead(client, **extra):
    return client.post("/leads", json={"full_name": "Meera", "email": "m@x.com", **extra}).json()["id"]


def qualified_lead(client):
    lid = new_lead(client)
    assert client.patch(f"/leads/{lid}", json={"qualification_status": "qualified"}).status_code == 200
    return lid


# --- leads ---------------------------------------------------------------------------------


def test_manager_creates_and_qualifies_lead(as_user):
    c, db = as_user(MANAGER)
    lid = new_lead(c)
    assert c.get(f"/leads/{lid}").json()["qualification_status"] == "new"
    assert c.patch(f"/leads/{lid}", json={"qualification_status": "contacted"}).json()["qualification_status"] == "contacted"
    assert any(a["action"] == "lead.create" for a in db.t["audit_log"])


def test_disqualifying_needs_a_reason_and_converted_cannot_be_set_by_patch(as_user):
    c, _ = as_user(MANAGER)
    lid = new_lead(c)
    assert c.patch(f"/leads/{lid}", json={"qualification_status": "disqualified"}).status_code == 422
    assert c.patch(f"/leads/{lid}", json={"qualification_status": "disqualified", "disqualification_reason": "Out of area"}).status_code == 200
    assert c.patch(f"/leads/{lid}", json={"qualification_status": "converted"}).status_code == 422


def test_only_qualified_leads_convert_and_only_once(as_user):
    c, db = as_user(MANAGER)
    lid = new_lead(c)
    assert c.post(f"/leads/{lid}/convert").status_code == 409
    c.patch(f"/leads/{lid}", json={"qualification_status": "qualified"})
    r = c.post(f"/leads/{lid}/convert")
    assert r.status_code == 201 and r.json()["source_lead_id"] == lid
    assert c.post(f"/leads/{lid}/convert").status_code == 409
    assert len(db.t["contacts"]) == 1
    kept = c.get(f"/leads/{lid}").json()  # the lead stays as history
    assert kept["qualification_status"] == "converted" and kept["converted_contact_id"] == r.json()["id"]
    assert c.patch(f"/leads/{lid}", json={"qualification_status": "new"}).status_code == 409
    other = new_lead(c)
    assert {x["id"] for x in c.get("/leads").json()} == {lid, other}
    assert [x["id"] for x in c.get("/leads?exclude_converted=true").json()] == [other]   # converted leads leave the list


def test_unknown_lead_is_404(as_user):
    c, _ = as_user(MANAGER)
    assert c.post(f"/leads/{uuid4()}/convert").status_code == 404
    assert c.get(f"/leads/{uuid4()}").status_code == 404


@pytest.mark.parametrize("caller", [T1, CUSTOMER])
def test_therapists_and_customers_cannot_touch_leads(as_user, caller):
    c, _ = as_user(caller)
    assert c.get("/leads").status_code == 403
    assert c.post("/leads", json={"full_name": "X"}).status_code == 403
    assert c.post(f"/leads/{uuid4()}/convert").status_code == 403


# --- assignments: several therapists at once ----------------------------------------------------


def test_contact_can_have_several_active_therapists(as_user):
    c, db = as_user(MANAGER)
    contact = c.post(f"/leads/{qualified_lead(c)}/convert").json()["id"]
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": T1}).status_code == 201
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": T2}).status_code == 201
    active = c.get(f"/contacts/{contact}/assignments").json()
    assert {a["therapist_id"] for a in active} == {T1, T2}
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": T1}).status_code == 409


def test_assignment_validates_therapist_and_contact(as_user):
    c, _ = as_user(MANAGER)
    contact = c.post(f"/leads/{qualified_lead(c)}/convert").json()["id"]
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": CUSTOMER}).status_code == 422
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": MANAGER}).status_code == 422
    assert c.post("/assignments", json={"contact_id": str(uuid4()), "therapist_id": T1}).status_code == 404


def test_deactivated_therapist_cannot_be_assigned(as_user):
    c, db = as_user(MANAGER)
    contact = c.post(f"/leads/{qualified_lead(c)}/convert").json()["id"]
    db.admin.users[T1].banned_until = "2999-01-01T00:00:00Z"
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": T1}).status_code == 422


def test_ending_assignment_keeps_history_and_allows_reassigning(as_user):
    c, _ = as_user(MANAGER)
    contact = c.post(f"/leads/{qualified_lead(c)}/convert").json()["id"]
    aid = c.post("/assignments", json={"contact_id": contact, "therapist_id": T1}).json()["id"]
    ended = c.post(f"/assignments/{aid}/end").json()
    assert ended["status"] == "ended" and ended["assignment_end"]
    assert c.post(f"/assignments/{aid}/end").status_code == 404
    assert c.post("/assignments", json={"contact_id": contact, "therapist_id": T1}).status_code == 201
    assert len(c.get(f"/contacts/{contact}/assignments").json()) == 2


def test_therapist_list_shows_active_client_counts_for_review(as_user):
    c, db = as_user(MANAGER)
    contact = c.post(f"/leads/{qualified_lead(c)}/convert").json()["id"]
    c.post("/assignments", json={"contact_id": contact, "therapist_id": T1})
    counts = {t["id"]: t["active_clients"] for t in c.get("/therapists").json()}
    assert counts == {T1: 1, T2: 0}
    db.admin.users[T2].banned_until = "2999-01-01T00:00:00Z"
    assert {t["id"] for t in c.get("/therapists").json()} == {T1}
    assert [a["therapist_id"] for a in c.get(f"/assignments?therapist_id={T1}&status=active").json()] == [T1]


# --- therapist isolation and therapist-created contacts ------------------------------------------


def test_therapist_sees_only_assigned_contacts(as_user, monkeypatch):
    mgr, db = as_user(MANAGER)
    mine = mgr.post(f"/leads/{qualified_lead(mgr)}/convert").json()["id"]
    other = mgr.post(f"/leads/{qualified_lead(mgr)}/convert").json()["id"]
    mgr.post("/assignments", json={"contact_id": mine, "therapist_id": T1})
    mgr.post("/assignments", json={"contact_id": other, "therapist_id": T2})

    db.claims = {"sub": T1, "app_metadata": {"roles": ["specialist"]}}
    t = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    assert [x["id"] for x in t.get("/contacts").json()] == [mine]
    assert t.get(f"/contacts/{mine}").status_code == 200
    assert t.get(f"/contacts/{other}").status_code == 404
    assert t.patch(f"/contacts/{other}", json={"phone": "+91 98765 43210"}).status_code == 404
    assert t.get(f"/contacts/{other}/assignments").status_code == 404
    assert t.get("/assignments").status_code == 403 and t.post("/assignments", json={"contact_id": mine, "therapist_id": T1}).status_code == 403


def test_therapist_created_contact_is_assigned_to_them_and_audited(as_user):
    t, db = as_user(T1)
    r = t.post("/contacts", json={"full_name": "Walk-in Client"})
    assert r.status_code == 201 and r.json()["created_by"] == T1
    cid = r.json()["id"]
    assert [x["id"] for x in t.get("/contacts").json()] == [cid]
    assigned = t.get(f"/contacts/{cid}/assignments").json()
    assert len(assigned) == 1 and assigned[0]["therapist_id"] == T1 and assigned[0]["assigned_by"] == T1
    assert {"contact.create", "assignment.create"} <= {a["action"] for a in db.t["audit_log"]}


def test_manager_created_contact_has_no_assignment_and_customers_blocked(as_user):
    c, db = as_user(MANAGER)
    cid = c.post("/contacts", json={"full_name": "Direct"}).json()["id"]
    assert c.get(f"/contacts/{cid}/assignments").json() == []
    assert len(c.get("/contacts").json()) == 1
    cust, _ = as_user(CUSTOMER)
    assert cust.get("/contacts").status_code == 403 and cust.post("/contacts", json={"full_name": "x"}).status_code == 403


def test_admin_sees_all_contacts(as_user):
    c, _ = as_user(ADMIN)
    c.post("/contacts", json={"full_name": "A"})
    c.post("/contacts", json={"full_name": "B"})
    assert len(c.get("/contacts").json()) == 2


def test_search_input_cannot_inject_postgrest_filter_syntax():
    from app.crm.service import _clean, _search

    assert not set(_clean("a,b),(email.eq.x%_*\\")) & set(",()%*_\\")
    seen = []
    q = type("Q", (), {"or_": lambda self, expr: seen.append(expr) or self})()
    _search(q, "x),id.not.is.null,(y", "full_name", "email")
    assert seen == ["full_name.ilike.%x  id.not.is.null  y%,email.ilike.%x  id.not.is.null  y%"]
