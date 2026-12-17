"""Tasks for every staff role; only the admin assigns to others. Supabase is faked in memory."""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.tasks.service import today
from tests.unit.fake_supabase import FakeDB, make_user, patch_supabase

ADMIN, MANAGER, T1, T2, PSY, CUSTOMER = (str(uuid4()) for _ in range(6))
CONTACT, OTHER = str(uuid4()), str(uuid4())
DAY = lambda n: (today() + timedelta(days=n)).isoformat()  # noqa: E731


@pytest.fixture
def env(monkeypatch):
    users = [
        make_user(ADMIN, "admin@x.com", ["admin"], name="Admin"), make_user(MANAGER, "mgr@x.com", ["coordinator"]),
        make_user(T1, "t1@x.com", ["specialist"], name="Dr One"), make_user(T2, "t2@x.com", ["specialist"]),
        make_user(PSY, "p@x.com", ["consultant"]), make_user(CUSTOMER, "c@x.com"),
    ]
    db = FakeDB(users, T1)
    db.t["contacts"] = [{"id": CONTACT, "full_name": "Meera"}, {"id": OTHER, "full_name": "Ben"}]
    db.t["therapist_assignments"] = [{"id": "a1", "contact_id": CONTACT, "therapist_id": T1, "status": "active"}]
    db.t["tasks"], db.t["audit_log"] = [], []
    db.defaults["tasks"] = {"status": "todo", "priority": "normal", "description": None, "contact_id": None, "completed_at": None}
    patch_supabase(monkeypatch, db, "app.tasks.router")
    return TestClient(app, headers={"Authorization": "Bearer t.t.t"}), db


def add(c, title="Call the school", due=None, **extra):
    r = c.post("/tasks", json={"title": title, "due_date": due or DAY(1), **extra})
    assert r.status_code == 201, r.text
    return r.json()


def test_every_staff_role_records_their_own_task(env):
    c, db = env
    for who in (T1, T2, PSY, MANAGER, ADMIN):
        db.set_caller(who)
        t = add(c, description="Follow up", priority="high")
        assert t["assignee_id"] == who and t["created_by"] == who and t["status"] == "todo" and t["priority"] == "high"
    db.set_caller(CUSTOMER)
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1)}).status_code == 403
    assert c.get("/tasks").status_code == 403


def test_only_the_admin_assigns_a_task_to_someone_else(env):
    c, db = env
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1), "assignee_id": T2}).status_code == 403
    db.set_caller(ADMIN)
    t = add(c, "Prepare report", assignee_id=T1)
    assert t["assignee_id"] == T1 and t["created_by"] == ADMIN and t["assignee_name"] == "Dr One" and t["created_by_name"] == "Admin"
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1), "assignee_id": CUSTOMER}).status_code == 422   # staff only
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1), "assignee_id": str(uuid4())}).status_code == 422
    db.set_caller(T1)
    mine = c.get("/tasks").json()
    assert [x["title"] for x in mine] == ["Prepare report"]                   # assigned to me by the admin


def test_visibility_you_see_only_what_you_own_or_were_given_and_the_admin_sees_all(env):
    c, db = env
    mine = add(c, "T1 own")
    db.set_caller(T2)
    other = add(c, "T2 own")
    assert [x["id"] for x in c.get("/tasks").json()] == [other["id"]]
    assert c.get(f"/tasks/{mine['id']}").status_code == 404
    assert c.patch(f"/tasks/{mine['id']}", json={"status": "done"}).status_code == 404
    assert c.delete(f"/tasks/{mine['id']}").status_code == 404
    db.set_caller(ADMIN)
    assert c.get("/tasks?scope=all").json().__len__() == 2
    assert [x["id"] for x in c.get(f"/tasks?scope=all&assignee_id={T2}").json()] == [other["id"]]
    assert c.get(f"/tasks/{mine['id']}").status_code == 200


def test_an_assignee_may_only_change_the_status_of_a_task_the_admin_gave_them(env):
    c, db = env
    db.set_caller(ADMIN)
    t = add(c, assignee_id=T1)
    db.set_caller(T1)
    assert c.patch(f"/tasks/{t['id']}", json={"title": "renamed"}).status_code == 403
    assert c.patch(f"/tasks/{t['id']}", json={"due_date": DAY(9)}).status_code == 403
    assert c.patch(f"/tasks/{t['id']}", json={"assignee_id": T2}).status_code == 403
    assert c.delete(f"/tasks/{t['id']}").status_code == 403
    r = c.patch(f"/tasks/{t['id']}", json={"status": "in_progress"})
    assert r.status_code == 200 and r.json()["status"] == "in_progress" and r.json()["completed_at"] is None
    r = c.patch(f"/tasks/{t['id']}", json={"status": "done"})
    assert r.json()["status"] == "done" and r.json()["completed_at"]
    assert c.patch(f"/tasks/{t['id']}", json={"status": "todo"}).json()["completed_at"] is None       # reopened


def test_a_creator_edits_everything_but_cannot_hand_the_task_to_someone_else(env):
    c, db = env
    t = add(c, "Draft")
    r = c.patch(f"/tasks/{t['id']}", json={"title": "Final", "description": "More", "due_date": DAY(5), "priority": "low"})
    assert r.status_code == 200 and r.json()["title"] == "Final" and r.json()["due_date"] == DAY(5)
    assert c.patch(f"/tasks/{t['id']}", json={"assignee_id": T2}).status_code == 403
    db.set_caller(ADMIN)
    assert c.patch(f"/tasks/{t['id']}", json={"assignee_id": T2}).json()["assignee_id"] == T2     # the admin reassigns
    db.set_caller(T1)                                                                           # T1 still created it
    assert c.delete(f"/tasks/{t['id']}").status_code == 204
    assert c.get(f"/tasks/{t['id']}").status_code == 404
    assert any(a["action"] == "task.delete" for a in db.t["audit_log"])


def test_overdue_and_filters(env):
    c, _ = env
    add(c, "late", due=DAY(-3))
    add(c, "soon", due=DAY(2))
    done = add(c, "late but done", due=DAY(-5))
    c.patch(f"/tasks/{done['id']}", json={"status": "done"})
    got = c.get("/tasks?overdue=true").json()
    assert [t["title"] for t in got] == ["late"] and got[0]["overdue"] is True
    assert c.get("/tasks?status=done").json()[0]["title"] == "late but done"
    assert [t["title"] for t in c.get(f"/tasks?due_from={DAY(0)}").json()] == ["soon"]
    assert [t["title"] for t in c.get("/tasks").json()] == ["late", "soon", "late but done"]    # open first, by due date
    assert c.get("/tasks?scope=created").json().__len__() == 3


def test_linking_a_client(env):
    c, db = env
    t = add(c, contact_id=CONTACT)
    assert t["contact_id"] == CONTACT and t["contact_name"] == "Meera"
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1), "contact_id": OTHER}).status_code == 422   # not their client
    assert c.post("/tasks", json={"title": "x", "due_date": DAY(1), "contact_id": str(uuid4())}).status_code == 422
    db.set_caller(MANAGER)
    assert add(c, contact_id=OTHER)["contact_name"] == "Ben"                                              # ops see every client


@pytest.mark.parametrize("bad", [{"title": ""}, {"title": "  "}, {"due_date": "not-a-date"}, {"priority": "urgent"}, {"title": "x" * 201}])
def test_validation(env, bad):
    c, _ = env
    assert c.post("/tasks", json={"title": "ok", "due_date": DAY(1), **bad}).status_code == 422


def test_due_date_is_required_and_empty_updates_are_refused(env):
    c, _ = env
    assert c.post("/tasks", json={"title": "no date"}).status_code == 422
    t = add(c)
    assert c.patch(f"/tasks/{t['id']}", json={}).status_code == 400
    assert c.patch(f"/tasks/{t['id']}", json={"title": None}).status_code == 422
