from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app.crm.service import NotFoundError

CLINIC_TZ = ZoneInfo("Asia/Kolkata")
OPEN = ("todo", "in_progress")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def today() -> date:
    return datetime.now(CLINIC_TZ).date()


def _names(db, rows: list[dict]) -> tuple[dict[str, str | None], dict[str, str | None]]:
    people: dict[str, str | None] = {}
    for uid in {r[k] for r in rows for k in ("assignee_id", "created_by")}:
        try:
            user = db.auth.admin.get_user_by_id(uid).user
            people[uid] = (user.user_metadata or {}).get("name") or user.email
        except Exception:
            people[uid] = None
    contacts: dict[str, str | None] = {}
    ids = sorted({r["contact_id"] for r in rows if r.get("contact_id")})
    if ids:
        for c in db.table("contacts").select("id, full_name").in_("id", ids).execute().data:
            contacts[c["id"]] = c["full_name"]
    return people, contacts


def decorate(db, rows: list[dict]) -> list[dict]:
    """Names instead of bare ids (staff and client), and whether the task is overdue."""
    people, contacts = _names(db, rows)
    now = today().isoformat()
    return [{**r, "assignee_name": people.get(r["assignee_id"]), "created_by_name": people.get(r["created_by"]),
             "contact_name": contacts.get(r.get("contact_id")),
             "overdue": r["status"] in OPEN and str(r["due_date"]) < now} for r in rows]


def get_task(db, task_id: str) -> dict:
    rows = db.table("tasks").select("*").eq("id", task_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(task_id)
    return rows[0]


def can_see(user_id: str, is_admin: bool, task: dict) -> bool:
    return is_admin or user_id in (task["assignee_id"], task["created_by"])


def list_tasks(db, viewer_id: str, is_admin: bool, *, scope: str, status: str | None, assignee_id: str | None,
               contact_id: str | None, due_from: date | None, due_to: date | None, overdue: bool,
               limit: int, offset: int) -> list[dict]:
    """The admin sees every task; anyone else only tasks assigned to or created by them. `scope` narrows it:
    mine = assigned to the viewer, created = created by the viewer, all = everything they may see."""
    def base():
        q = db.table("tasks").select("*")
        for col, val in (("status", status), ("contact_id", contact_id)):
            if val:
                q = q.eq(col, val)
        if due_from:
            q = q.gte("due_date", due_from.isoformat())
        if due_to:
            q = q.lte("due_date", due_to.isoformat())
        return q

    if is_admin and scope == "all":
        rows = base().eq("assignee_id", assignee_id).execute().data if assignee_id else base().execute().data
    else:
        wanted = []
        if scope in ("mine", "all"):
            wanted.append(base().eq("assignee_id", viewer_id).execute().data)
        if scope in ("created", "all"):
            wanted.append(base().eq("created_by", viewer_id).execute().data)
        merged = {r["id"]: r for batch in wanted for r in batch}
        rows = list(merged.values())
        if assignee_id:
            rows = [r for r in rows if r["assignee_id"] == assignee_id]
    if overdue:
        now = today().isoformat()
        rows = [r for r in rows if r["status"] in OPEN and str(r["due_date"]) < now]
    rows.sort(key=lambda r: (r["status"] not in OPEN, str(r["due_date"]), r["created_at"]))
    return rows[offset : offset + limit]


def create_task(db, data: dict, assignee_id: str, actor_id: str) -> dict:
    row = {k: v for k, v in data.items() if v is not None and k != "assignee_id"}
    row.update(assignee_id=assignee_id, created_by=actor_id)
    return db.table("tasks").insert(row).execute().data[0]


def update_task(db, task: dict, changes: dict) -> dict:
    changes = dict(changes)
    status = changes.get("status")
    if status and status != task["status"]:
        changes["completed_at"] = _now() if status == "done" else None
    changes["updated_at"] = _now()
    return db.table("tasks").update(changes).eq("id", task["id"]).execute().data[0]


def delete_task(db, task_id: str) -> None:
    db.table("tasks").delete().eq("id", task_id).execute()
