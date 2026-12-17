"""Staff profiles and the client intake fields. Supabase is faked in memory."""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from supabase_auth.types import User

from app.main import app

NOW = datetime.now(timezone.utc)
ADMIN, MANAGER, T1, CUSTOMER = (str(uuid4()) for _ in range(4))


def make_user(id, email, roles=None):
    return User(id=id, email=email, app_metadata={"roles": roles} if roles else {}, user_metadata={"name": email.split("@")[0]},
                aud="authenticated", created_at=NOW)


class Admin:
    def __init__(self):
        self.users = {
            ADMIN: make_user(ADMIN, "admin@x.com", ["admin"]),
            MANAGER: make_user(MANAGER, "mgr@x.com", ["coordinator"]),
            T1: make_user(T1, "t1@x.com", ["specialist"]),
            CUSTOMER: make_user(CUSTOMER, "c@x.com"),
        }

    def get_user_by_id(self, uid):
        if uid not in self.users:
            raise KeyError(uid)
        return SimpleNamespace(user=self.users[uid])

    def list_users(self, page=None, per_page=None):
        u = list(self.users.values())
        return u[(page - 1) * per_page : page * per_page]


class Q:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload, self.f, self.inn = db, name, "select", None, {}, None

    def select(self, *_): return self
    def eq(self, k, v): self.f[k] = v; return self
    def in_(self, k, vs): self.inn = (k, set(vs)); return self
    def or_(self, _): return self
    def order(self, *_, **__): return self
    def limit(self, *_): return self
    def range(self, *_): return self
    def insert(self, row): self.op, self.payload = "insert", row; return self
    def upsert(self, row): self.op, self.payload = "upsert", row; return self
    def update(self, row): self.op, self.payload = "update", row; return self

    def execute(self):
        rows = self.db.t[self.name]
        if self.op == "upsert":
            existing = next((r for r in rows if r["user_id"] == self.payload["user_id"]), None)
            if existing: existing.update(self.payload)
            else: rows.append(dict(self.payload))
            return SimpleNamespace(data=[self.payload])
        if self.op == "insert":
            row = {"id": str(uuid4()), "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(), "email": None, "phone": None,
                   "date_of_birth": None, "address": None, "status": "active", "source_lead_id": None, "created_by": None,
                   **self.payload}
            if self.name == "therapist_assignments":
                row = {"status": "active", "assignment_start": NOW.isoformat(), "assignment_end": None, "reason": None,
                       "assigned_by": None, **row}
            rows.append(row)
            return SimpleNamespace(data=[row])
        m = [r for r in rows if all(r.get(k) == v for k, v in self.f.items()) and (not self.inn or r[self.inn[0]] in self.inn[1])]
        if self.op == "update":
            for r in m:
                r.update(self.payload)
        return SimpleNamespace(data=m)


class DB:
    def __init__(self, caller):
        self.admin = Admin()
        self.t = {"staff_profiles": [], "therapist_assignments": [], "contacts": [], "audit_log": []}
        roles = self.admin.users[caller].app_metadata.get("roles", [])
        self.claims = {"sub": caller, "app_metadata": {"roles": roles}}
        self.auth = SimpleNamespace(admin=self.admin, get_claims=lambda t: {"claims": self.claims})

    def table(self, name): return Q(self, name)


@pytest.fixture
def as_user(monkeypatch):
    def build(caller):
        db = DB(caller)
        for target in ("app.auth.deps.get_supabase", "app.staff.router.get_supabase", "app.crm.router.get_supabase"):
            monkeypatch.setattr(target, lambda: db)
        return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db
    return build


# --- staff profiles ---------------------------------------------------------------------------


def test_admin_edits_and_reads_any_staff_profile_with_metrics(as_user):
    c, db = as_user(ADMIN)
    r = c.patch(f"/staff/{T1}", json={
        "preferred_name": "Dr. T", "specialty": "CBT", "qualification": "MPhil Clinical Psychology",
        "license_number": "RCI-1234", "years_of_experience": 8, "languages": ["English", "Tamil"],
        "emergency_contact_name": "Ravi", "emergency_contact_phone": "+91 98765 43210",
        "emergency_contact_relationship": "Spouse", "supervisor_id": MANAGER, "notes": "Weekend cover",
    })
    assert r.status_code == 200
    body = c.get(f"/staff/{T1}").json()
    assert body["role"] == "specialist" and body["specialty"] == "CBT" and body["languages"] == ["English", "Tamil"]
    assert body["supervisor_id"] == MANAGER and body["metrics"] == {"active_clients": 0, "referrals_received": 0}
    entry = db.t["audit_log"][-1]
    assert entry["action"] == "staff.profile_update" and "RCI-1234" not in str(entry)  # fields only, never values


def test_list_staff_excludes_customers_and_filters_by_role(as_user):
    c, _ = as_user(ADMIN)
    assert {s["id"] for s in c.get("/staff").json()} == {ADMIN, MANAGER, T1}
    assert [s["id"] for s in c.get("/staff?role=specialist").json()] == [T1]
    assert c.get(f"/staff/{CUSTOMER}").status_code == 404
    assert c.patch(f"/staff/{CUSTOMER}", json={"specialty": "x"}).status_code == 404


def test_staff_edit_only_their_own_profile_and_not_supervisor_or_notes(as_user):
    c, _ = as_user(T1)
    assert c.patch("/staff/me", json={"work_phone": "+91 44 2345 6789", "languages": ["English"]}).status_code == 200
    assert c.get("/staff/me").json()["work_phone"] == "+91 44 2345 6789"
    assert c.patch("/staff/me", json={"supervisor_id": MANAGER}).status_code == 422
    assert c.patch("/staff/me", json={"notes": "x"}).status_code == 422
    assert c.get(f"/staff/{MANAGER}").status_code == 403 and c.get("/staff").status_code == 403
    assert c.patch(f"/staff/{MANAGER}", json={"specialty": "x"}).status_code == 403


def test_customers_have_no_staff_access_and_supervisor_must_be_staff(as_user):
    cust, _ = as_user(CUSTOMER)
    assert cust.get("/staff/me").status_code == 403
    c, _ = as_user(ADMIN)
    assert c.patch(f"/staff/{T1}", json={"supervisor_id": CUSTOMER}).status_code == 422
    assert c.patch(f"/staff/{T1}", json={"supervisor_id": T1}).status_code == 422
    assert c.patch(f"/staff/{T1}", json={"years_of_experience": 200}).status_code == 422
    assert c.patch(f"/staff/{T1}", json={}).status_code == 400


def test_metrics_count_active_clients_and_referrals(as_user):
    c, db = as_user(ADMIN)
    db.t["therapist_assignments"] += [{"therapist_id": T1, "status": "active"}, {"therapist_id": T1, "status": "ended"}]
    db.t["contacts"] += [{"referred_to_id": T1}, {"referred_to_id": T1}, {"referred_to_id": None}]
    assert c.get(f"/staff/{T1}").json()["metrics"] == {"active_clients": 1, "referrals_received": 2}


# --- client intake fields ----------------------------------------------------------------------


CLIENT = {
    "full_name": "Meera", "date_of_birth": "2000-05-17", "caseload_type": "adolescent",
    "backup_contact_name": "Anil", "backup_contact_phone": "+91 99887 76655", "backup_contact_relationship": "Father",
    "presenting_concerns": "Exam anxiety", "referred_to_id": T1, "assessment_recommendations_provided": True,
    "clinician_recommendations": "Weekly CBT",
}


def test_admin_stores_full_client_record_and_age_is_derived(as_user):
    c, _ = as_user(ADMIN)
    r = c.post("/contacts", json=CLIENT)
    assert r.status_code == 201
    body = r.json()
    dob = date(2000, 5, 17)
    today = date.today()
    assert body["age"] == today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    assert body["caseload_type"] == "adolescent" and body["referred_to_id"] == T1
    assert body["assessment_recommendations_provided"] is True
    assert c.patch(f"/contacts/{body['id']}", json={"status": "discharged"}).json()["status"] == "discharged"
    assert c.patch(f"/contacts/{body['id']}", json={"status": "on_hold"}).json()["status"] == "on_hold"
    assert c.patch(f"/contacts/{body['id']}", json={"status": "gone"}).status_code == 422


def test_manager_cannot_read_or_write_clinical_recommendations(as_user):
    admin, db = as_user(ADMIN)
    cid = admin.post("/contacts", json=CLIENT).json()["id"]
    db.claims = {"sub": MANAGER, "app_metadata": {"roles": ["coordinator"]}}
    seen = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    assert seen.get(f"/contacts/{cid}").json()["clinician_recommendations"] is None
    assert seen.get(f"/contacts/{cid}").json()["presenting_concerns"] == "Exam anxiety"  # intake info is operational
    assert seen.patch(f"/contacts/{cid}", json={"clinician_recommendations": "x"}).status_code == 403
    assert seen.post("/contacts", json={"full_name": "N", "clinician_recommendations": "x"}).status_code == 403
    assert seen.patch(f"/contacts/{cid}", json={"presenting_concerns": "Updated"}).status_code == 200


def test_referred_to_must_be_active_staff_and_caseload_validated(as_user):
    c, _ = as_user(ADMIN)
    assert c.post("/contacts", json={"full_name": "N", "referred_to_id": CUSTOMER}).status_code == 422
    assert c.post("/contacts", json={"full_name": "N", "referred_to_id": str(uuid4())}).status_code == 422
    assert c.post("/contacts", json={"full_name": "N", "caseload_type": "family"}).status_code == 422


def test_therapist_sees_clinical_fields_of_assigned_client(as_user):
    c, db = as_user(T1)
    cid = c.post("/contacts", json={"full_name": "Own", "clinician_recommendations": "Plan A"}).json()["id"]
    assert c.get(f"/contacts/{cid}").json()["clinician_recommendations"] == "Plan A"
