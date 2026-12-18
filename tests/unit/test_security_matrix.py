"""Security regression tests: every route's authentication, and the role walls between staff types."""

from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.main import app
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, MANAGER, T1, CUSTOMER = (str(uuid4()) for _ in range(4))
ID = str(uuid4())

# Routes that are intentionally reachable without a bearer token. Anything NOT here must refuse
# anonymous callers, so adding a route and forgetting its auth fails this file immediately.
PUBLIC = {
    ("GET", "/products"),
    ("GET", "/products/{product_id}"),
    ("POST", "/webhooks/razorpay"),   # authenticated by the HMAC signature over the body instead
    ("GET", "/healthz"),
    ("GET", "/readyz"),
}


def _flatten(routes, prefix=""):
    """Every APIRoute, including those inside routers added with include_router (FastAPI wraps them)."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _flatten(inner.routes, prefix + (getattr(getattr(route, "include_context", None), "prefix", "") or ""))


def all_routes():
    for path, route in _flatten(app.routes):
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            yield method, path


def test_route_enumeration_actually_sees_the_whole_api():
    # Guards the guard: if FastAPI changes how routers are wrapped, this fails instead of silently testing nothing.
    found = set(all_routes())
    assert len(found) >= 90
    assert {("GET", "/products"), ("POST", "/invoices"), ("POST", "/webhooks/razorpay"), ("GET", "/dashboard/admin")} <= found


def fill(path: str) -> str:
    out = path
    while "{" in out:
        start, end = out.index("{"), out.index("}")
        out = out[:start] + ID + out[end + 1 :]
    return out


@pytest.fixture
def env(monkeypatch):
    users = [make_user(ADMIN, "admin@x.com", ["admin"]), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
             make_user(T1, "t1@x.com", ["specialist"]), make_user(CUSTOMER, "c@x.com")]
    db = FakeDB(users, ADMIN)
    patch_supabase(monkeypatch, db)
    return db


def test_the_public_route_list_is_exactly_what_we_intend():
    existing = set(all_routes())
    assert PUBLIC <= existing, f"allowlisted route no longer exists: {PUBLIC - existing}"


@pytest.mark.parametrize("method,path", [r for r in all_routes() if r not in PUBLIC])
def test_every_non_public_route_rejects_anonymous_callers(env, method, path):
    client = TestClient(app)
    response = client.request(method, fill(path), json={})
    assert response.status_code in (401, 403), f"{method} {path} answered {response.status_code} without a token"


@pytest.mark.parametrize("method,path", [r for r in all_routes() if r not in PUBLIC])
def test_a_garbage_token_is_never_accepted(env, method, path, monkeypatch):
    def reject(token):
        from supabase_auth.errors import AuthApiError
        raise AuthApiError("bad jwt", 401, "bad_jwt")
    env.auth.get_claims = reject
    response = TestClient(app, headers={"Authorization": "Bearer not.a.token"}).request(method, fill(path), json={})
    assert response.status_code in (401, 403), f"{method} {path} accepted a bad token ({response.status_code})"


# Admin-only: nobody else, whatever their role.
ADMIN_ONLY = [
    ("GET", "/admin/audit-log"), ("GET", "/admin/reports/revenue"), ("GET", "/dashboard/admin"),
    *[("GET", f"/admin/reports/{r}") for r in ("revenue-summary", "leads", "clients", "invoices", "appointments", "cases", "tasks")],
    ("GET", "/users"), ("POST", "/users/invite"), ("PATCH", f"/users/{ID}/role"), ("POST", f"/users/{ID}/deactivate"),
    ("GET", "/staff"), ("GET", f"/staff/{ID}"), ("PATCH", f"/staff/{ID}"),
    ("POST", "/services"), ("PATCH", f"/services/{ID}"), ("DELETE", f"/services/{ID}"),
    ("POST", "/products"), ("DELETE", f"/products/{ID}"), ("GET", "/admin/orders"),
]
# Clinical and money: admin and therapists only, never managers or customers.
CLINICAL_AND_BILLING = [
    ("GET", f"/contacts/{ID}/sessions"), ("GET", f"/sessions/{ID}"), ("GET", f"/sessions/{ID}/notes"), ("POST", "/sessions"),
    ("GET", f"/contacts/{ID}/consultations"), ("GET", f"/contacts/{ID}/assessments"), ("POST", "/consultations"),
]
# Invoices: customers never; coordinators may (they bill services against a case, never clinical records).
INVOICES = [("GET", "/invoices"), ("POST", "/invoices"), ("GET", f"/invoices/{ID}"), ("GET", f"/invoices/{ID}/pdf"),
            ("POST", f"/invoices/{ID}/mark-paid"), ("POST", f"/invoices/{ID}/waive")]
# Prescriptions: admin and psychiatrists only. A plain therapist is refused as firmly as a manager.
PRESCRIPTIONS = [
    ("GET", f"/consultations/{ID}/prescriptions"), ("POST", f"/consultations/{ID}/prescriptions"),
    ("GET", f"/prescriptions/{ID}"), ("GET", f"/prescriptions/{ID}/pdf"), ("PATCH", f"/prescriptions/{ID}"), ("DELETE", f"/prescriptions/{ID}"),
]
# Tasks belong to staff of every role, never to customers.
TASKS = [("GET", "/tasks"), ("POST", "/tasks"), ("GET", f"/tasks/{ID}"), ("PATCH", f"/tasks/{ID}"), ("DELETE", f"/tasks/{ID}")]
# Intake pipeline: admin and managers, never therapists or customers.
OPS_ONLY = [
    ("GET", "/leads"), ("POST", "/leads"), ("POST", f"/leads/{ID}/convert"), ("GET", "/assignments"), ("POST", "/assignments"),
    ("GET", "/therapists"), ("GET", "/dashboard/manager"), ("GET", "/staff/billers"),
    ("POST", f"/cases/{ID}/confirm-next"),
]
# Opening a case is open to every staff role (clinicians only for their own clients), never to customers.
OPEN_CASE = [("POST", "/cases")]


def as_role(env, uid):
    env.set_caller(uid)
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"})


@pytest.mark.parametrize("method,path", ADMIN_ONLY)
@pytest.mark.parametrize("who", [MANAGER, T1, CUSTOMER], ids=["manager", "specialist", "customer"])
def test_admin_only_routes_refuse_everyone_else(env, who, method, path):
    assert as_role(env, who).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", CLINICAL_AND_BILLING)
@pytest.mark.parametrize("who", [MANAGER, CUSTOMER], ids=["manager", "customer"])
def test_managers_and_customers_never_reach_clinical_or_billing_routes(env, who, method, path):
    assert as_role(env, who).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", PRESCRIPTIONS)
@pytest.mark.parametrize("who", [MANAGER, T1, CUSTOMER], ids=["manager", "specialist", "customer"])
def test_prescriptions_refuse_everyone_but_admin_and_psychiatrists(env, who, method, path):
    assert as_role(env, who).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", TASKS)
def test_customers_never_reach_tasks(env, method, path):
    assert as_role(env, CUSTOMER).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", OPEN_CASE)
def test_customers_never_open_cases(env, method, path):
    assert as_role(env, CUSTOMER).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", OPS_ONLY)
@pytest.mark.parametrize("who", [T1, CUSTOMER], ids=["specialist", "customer"])
def test_therapists_and_customers_never_reach_the_intake_pipeline(env, who, method, path):
    assert as_role(env, who).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", ADMIN_ONLY + CLINICAL_AND_BILLING + OPS_ONLY + OPEN_CASE + PRESCRIPTIONS + TASKS)
def test_a_deactivated_admin_is_locked_out_immediately(env, method, path):
    env.admin.users[ADMIN].banned_until = "2999-01-01T00:00:00Z"   # token still valid, account is not
    assert as_role(env, ADMIN).request(method, path, json={}).status_code == 403


def test_role_in_the_token_cannot_be_forged_by_a_customer(env):
    # A customer whose token *claims* super_admin: the server re-reads the real roles.
    env.claims = {"sub": CUSTOMER, "app_metadata": {"roles": ["admin"]}}
    client = TestClient(app, headers={"Authorization": "Bearer t.t.t"})
    assert client.get("/admin/audit-log").status_code == 403
    assert client.post("/users/invite", json={"email": "x@y.com", "role": "specialist"}).status_code == 403


def test_nobody_can_invite_or_promote_to_admin(env):
    client = as_role(env, ADMIN)
    assert client.post("/users/invite", json={"email": "x@y.com", "role": "admin"}).status_code == 422
    assert client.patch(f"/users/{T1}/role", json={"role": "admin"}).status_code == 422


@pytest.mark.parametrize("method,path", INVOICES)
def test_customers_never_reach_invoices(env, method, path):
    assert as_role(env, CUSTOMER).request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("method,path", [("GET", "/invoices"), ("GET", f"/invoices/{ID}")])
def test_coordinators_reach_invoices(env, method, path):
    assert as_role(env, MANAGER).request(method, path).status_code != 403
