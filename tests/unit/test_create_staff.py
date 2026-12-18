from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from supabase_auth.types import User

from scripts.create_staff import create_all, parse_rows

PASSWORD = "Temp-Pass-123"


def make_user(email, roles=None, banned=None):
    return User(id=str(uuid4()), email=email, app_metadata={"roles": roles} if roles else {}, user_metadata={},
                aud="authenticated", created_at=datetime.now(timezone.utc), banned_until=banned)


class FakeAdmin:
    def __init__(self, users=()):
        self.users = list(users)
        self.created, self.updates = [], []

    def list_users(self, page=None, per_page=None):
        return self.users[(page - 1) * per_page : page * per_page]

    def create_user(self, attributes):
        if attributes["email"] == "boom@example.com":
            raise RuntimeError("upstream exploded")
        self.created.append(attributes)
        user = make_user(attributes["email"], attributes["app_metadata"]["roles"])
        self.users.append(user)
        return SimpleNamespace(user=user)

    def update_user_by_id(self, uid, attributes):
        self.updates.append((uid, attributes))
        user = next(u for u in self.users if u.id == uid)
        user.app_metadata = attributes["app_metadata"]
        return SimpleNamespace(user=user)


class FakeDb:
    def __init__(self):
        self.audit = []

    def table(self, name):
        assert name == "audit_log"
        return SimpleNamespace(insert=lambda row: SimpleNamespace(execute=lambda: self.audit.append(row)))


def test_parse_accepts_header_comments_blank_lines_and_normalises():
    rows = parse_rows("email,role\n# team\n\n A@Example.com , Fellow \nb@example.com,coordinator\n")
    assert rows == [("a@example.com", "fellow"), ("b@example.com", "coordinator")]


@pytest.mark.parametrize("text, message", [
    ("a@example.com,admin", "must be one of"),
    ("a@example.com,customer", "must be one of"),
    ("not-an-email,fellow", "not a valid email"),
    ("a@example.com", "expected 'email,role'"),
    ("a@example.com,fellow\nA@example.com,specialist", "listed twice"),
    ("# nothing\n", "no staff rows"),
])
def test_parse_rejects_bad_files(text, message):
    with pytest.raises(ValueError, match=message):
        parse_rows(text)


def test_new_accounts_are_created_confirmed_with_their_role_and_audited():
    admin, db = FakeAdmin(), FakeDb()
    out = create_all(admin, db, [("a@example.com", "fellow")], PASSWORD)
    assert out == [("a@example.com", "fellow", "created")]
    assert admin.created == [{"email": "a@example.com", "password": PASSWORD, "email_confirm": True,
                              "app_metadata": {"roles": ["fellow"]}}]
    assert db.audit[0]["action"] == "user.bulk_create" and PASSWORD not in str(db.audit)


def test_an_existing_customer_is_promoted_and_keeps_their_password():
    customer = make_user("cust@example.com")
    admin = FakeAdmin([customer])
    out = create_all(admin, FakeDb(), [("cust@example.com", "specialist")], PASSWORD)
    assert out[0][2].startswith("promoted") and not admin.created
    assert admin.updates == [(customer.id, {"app_metadata": {"roles": ["specialist"]}})]
    assert all("password" not in attrs for _, attrs in admin.updates)


def test_admin_existing_staff_and_deactivated_are_skipped():
    admin = FakeAdmin([make_user("boss@example.com", ["admin"]), make_user("staff@example.com", ["fellow"]),
                       make_user("gone@example.com", banned="2126-01-01T00:00:00Z")])
    out = {e: o for e, _, o in create_all(
        admin, FakeDb(), [("boss@example.com", "fellow"), ("staff@example.com", "specialist"), ("gone@example.com", "fellow")], PASSWORD)}
    assert "admin" in out["boss@example.com"] and "already staff" in out["staff@example.com"] and "deactivated" in out["gone@example.com"]
    assert not admin.created and not admin.updates


def test_one_failure_does_not_stop_the_rest_and_hides_nothing_secret():
    out = create_all(FakeAdmin(), FakeDb(), [("boom@example.com", "fellow"), ("ok@example.com", "fellow")], PASSWORD)
    assert out[0][2].startswith("FAILED") and out[1][2] == "created"
    assert PASSWORD not in str(out)


def test_dry_run_creates_nothing():
    admin = FakeAdmin([make_user("cust@example.com")])
    out = create_all(admin, FakeDb(), [("cust@example.com", "fellow"), ("new@example.com", "fellow")], "", dry_run=True)
    assert [o for _, _, o in out] == ["would promote (keeps their password)", "would create"]
    assert not admin.created and not admin.updates
