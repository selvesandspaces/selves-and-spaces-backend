"""Staff invitations, role changes and the audit trail. Supabase is faked."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from supabase_auth.types import User

from app.main import app

ADMIN_ID = str(uuid4())
THERAPIST_ID = str(uuid4())
CUSTOMER_ID = str(uuid4())
NOW = datetime.now(timezone.utc)


def make_user(id, email, roles=None, **extra):
    return User(
        id=id, email=email, app_metadata={"roles": roles} if roles else {}, user_metadata={},
        aud="authenticated", created_at=NOW, **extra,
    )


class FakeAdmin:
    def __init__(self):
        self.users = {
            ADMIN_ID: make_user(ADMIN_ID, "boss@example.com", ["admin"]),
            THERAPIST_ID: make_user(THERAPIST_ID, "t@example.com", ["specialist"]),
            CUSTOMER_ID: make_user(CUSTOMER_ID, "c@example.com"),
        }
        self.invites = []

    def list_users(self, page=None, per_page=None):
        users = list(self.users.values())
        return users[(page - 1) * per_page : page * per_page]

    def get_user_by_id(self, uid):
        return SimpleNamespace(user=self.users[uid])

    def invite_user_by_email(self, email, options):
        self.invites.append((email, options))
        user = make_user(str(uuid4()), email, invited_at=NOW)
        self.users[user.id] = user
        return SimpleNamespace(user=user)

    def update_user_by_id(self, uid, attrs):
        user = self.users[uid]
        if "app_metadata" in attrs:
            user.app_metadata = attrs["app_metadata"]
        if "user_metadata" in attrs:
            user.user_metadata = attrs["user_metadata"]
        if "ban_duration" in attrs:
            user.banned_until = None if attrs["ban_duration"] == "none" else "2126-01-01T00:00:00Z"
        return SimpleNamespace(user=user)


class FakeTable:
    def __init__(self, rows):
        self.rows, self.filters = rows, {}
        self.pending = None

    def insert(self, row):
        self.pending = row
        return self

    def select(self, *_):
        return self

    def eq(self, k, v):
        self.filters[k] = v
        return self

    def order(self, *_, **__):
        return self

    def range(self, a, b):
        self.window = (a, b)
        return self

    def execute(self):
        if self.pending is not None:
            row = {"id": len(self.rows) + 1, "created_at": NOW.isoformat(), **self.pending}
            self.rows.append(row)
            return SimpleNamespace(data=[row])
        data = [r for r in self.rows if all(r.get(k) == v for k, v in self.filters.items())]
        a, b = getattr(self, "window", (0, len(data)))
        return SimpleNamespace(data=data[a : b + 1])


class FakeDB:
    def __init__(self, caller_id):
        self.admin = FakeAdmin()
        self.audit_rows = []
        self.caller = {"sub": caller_id, "app_metadata": {"roles": self.admin.users[caller_id].app_metadata.get("roles", [])}}
        self.auth = SimpleNamespace(admin=self.admin, get_claims=lambda t: {"claims": self.caller})

    def table(self, name):
        assert name == "audit_log"
        return FakeTable(self.audit_rows)


@pytest.fixture
def setup(monkeypatch):
    def build(caller_id=ADMIN_ID):
        db = FakeDB(caller_id)
        for target in ("app.auth.deps.get_supabase", "app.users.router.get_supabase", "app.audit.router.get_supabase"):
            monkeypatch.setattr(target, lambda: db)
        return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db

    return build


def test_invite_staff_sends_supabase_invite_and_grants_role(setup):
    client, db = setup()
    r = client.post("/users/invite", json={"email": "new@example.com", "role": "specialist", "name": "Asha"})
    assert r.status_code == 201
    assert r.json()["roles"] == ["specialist"] and r.json()["invitation_status"] == "pending"
    assert r.json()["status"] == "invited"  # not "active" until they accept
    assert db.admin.invites == [("new@example.com", {"data": {"name": "Asha"}})]
    assert db.audit_rows[-1]["action"] == "user.invite"


def test_existing_customer_is_promoted_without_an_invite_email(setup):
    client, db = setup()
    db.admin.users[CUSTOMER_ID].user_metadata = {"name": "Chosen Name"}
    r = client.post("/users/invite", json={"email": "c@example.com", "role": "specialist", "name": "Other", "phone": "+91 98765 43210"})
    assert r.status_code == 200
    assert r.json()["roles"] == ["specialist"] and r.json()["id"] == CUSTOMER_ID and r.json()["invitation_status"] is None
    assert db.admin.invites == []
    meta = db.admin.users[CUSTOMER_ID].user_metadata
    assert meta["name"] == "Chosen Name" and meta["phone"] == "+91 98765 43210"  # gaps filled, nothing overwritten
    entry = db.audit_rows[-1]
    assert entry["action"] == "user.invite" and entry["metadata"]["promoted"] is True


def test_existing_customer_can_become_operational_manager(setup):
    client, _ = setup()
    r = client.post("/users/invite", json={"email": "c@example.com", "role": "coordinator"})
    assert r.status_code == 200 and r.json()["roles"] == ["coordinator"]


def test_promoted_staff_can_still_use_customer_only_routes(setup):
    client, db = setup()
    client.post("/users/invite", json={"email": "c@example.com", "role": "specialist"})
    db.caller = {"sub": CUSTOMER_ID, "app_metadata": {"roles": ["specialist"]}}
    me = client.patch("/users/me", json={"name": "Dr Customer"})  # same get_active_customer gate as checkout
    assert me.status_code == 200 and me.json()["roles"] == ["specialist"]


@pytest.mark.parametrize(
    "email,expected",
    [("t@example.com", "already staff"), ("boss@example.com", "super admin")],
)
def test_invite_rejects_existing_staff_and_the_super_admin(setup, email, expected):
    client, db = setup()
    r = client.post("/users/invite", json={"email": email, "role": "coordinator"})
    assert r.status_code == 409 and expected in r.json()["detail"].lower()
    assert db.admin.invites == []


def test_invite_rejects_a_deactivated_customer(setup):
    client, db = setup()
    db.admin.users[CUSTOMER_ID].banned_until = "2999-01-01T00:00:00Z"
    r = client.post("/users/invite", json={"email": "c@example.com", "role": "specialist"})
    assert r.status_code == 409 and "deactivated" in r.json()["detail"]
    assert db.admin.users[CUSTOMER_ID].app_metadata == {}


@pytest.mark.parametrize("role", ["admin", "customer", "nonsense"])
def test_invite_cannot_grant_admin_or_customer(setup, role):
    client, db = setup()
    assert client.post("/users/invite", json={"email": "x@example.com", "role": role}).status_code == 422
    assert db.admin.invites == []


def test_non_admin_cannot_invite(setup):
    client, _ = setup(caller_id=THERAPIST_ID)
    assert client.post("/users/invite", json={"email": "x@example.com", "role": "specialist"}).status_code == 403


def test_change_staff_role_is_audited(setup):
    client, db = setup()
    r = client.patch(f"/users/{THERAPIST_ID}/role", json={"role": "coordinator"})
    assert r.status_code == 200 and r.json()["roles"] == ["coordinator"]
    assert db.audit_rows[-1]["action"] == "user.role_change"


def test_role_change_blocked_for_admin_self_and_customers(setup):
    client, _ = setup()
    assert client.patch(f"/users/{ADMIN_ID}/role", json={"role": "specialist"}).status_code == 400
    assert client.patch(f"/users/{CUSTOMER_ID}/role", json={"role": "specialist"}).status_code == 400
    assert client.patch(f"/users/{THERAPIST_ID}/role", json={"role": "admin"}).status_code == 422


def test_deactivate_is_audited_and_keeps_account(setup):
    client, db = setup()
    assert client.post(f"/users/{THERAPIST_ID}/deactivate").status_code == 200
    assert THERAPIST_ID in db.admin.users
    assert db.audit_rows[-1]["action"] == "user.deactivate"


def test_audit_log_is_admin_only_and_filterable(setup):
    client, db = setup()
    client.post("/users/invite", json={"email": "a@example.com", "role": "specialist"})
    client.post(f"/users/{THERAPIST_ID}/deactivate")
    assert len(client.get("/admin/audit-log").json()) == 2
    assert [e["action"] for e in client.get("/admin/audit-log?action=user.invite").json()] == ["user.invite"]
    other, _ = setup(caller_id=THERAPIST_ID)
    assert other.get("/admin/audit-log").status_code == 403


def test_audit_failure_does_not_block_the_action(setup, monkeypatch):
    client, db = setup()
    monkeypatch.setattr(db, "table", lambda name: (_ for _ in ()).throw(RuntimeError("db down")))
    assert client.post(f"/users/{THERAPIST_ID}/deactivate").status_code == 200


def test_status_moves_from_invited_to_active_to_deactivated(setup):
    client, db = setup()
    uid = client.post("/users/invite", json={"email": "n@example.com", "role": "specialist"}).json()["id"]
    assert client.get(f"/users/{uid}").json()["status"] == "invited"
    db.admin.users[uid].email_confirmed_at = NOW  # they accepted the invitation
    assert client.get(f"/users/{uid}").json()["status"] == "active"
    assert client.get(f"/users/{uid}").json()["invitation_status"] == "accepted"
    client.post(f"/users/{uid}/deactivate")
    assert client.get(f"/users/{uid}").json()["status"] == "deactivated"
    assert client.get(f"/users/{THERAPIST_ID}").json()["status"] == "active"  # never invited
