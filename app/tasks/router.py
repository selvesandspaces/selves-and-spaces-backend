import logging
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.audit import service as audit
from app.auth.deps import CurrentUser, require_roles
from app.auth.roles import CLINICIAN_ROLES, Role
from app.crm import service as crm
from app.supabase_client import get_supabase
from app.tasks import service
from app.tasks.schemas import TaskCreate, TaskOut, TaskStatus, TaskUpdate

logger = logging.getLogger("audit")

# Every staff role has tasks; customers never reach them.
AnyStaff = Annotated[CurrentUser, Depends(require_roles(Role.ADMIN, Role.COORDINATOR, *CLINICIAN_ROLES))]

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _is_admin(user: CurrentUser) -> bool:
    return Role.ADMIN in user.roles


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _check_assignee(db, assignee_id: str) -> None:
    try:
        crm.check_staff(db.auth.admin, assignee_id)
    except crm.InvalidStaffError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "assignee_id must be an active staff member") from None


def _check_contact(db, user: CurrentUser, contact_id: str) -> None:
    """A task may point at a client. Clinicians only reach their own clients; to them anyone else's doesn't exist."""
    try:
        crm.get_contact(db, contact_id)
    except crm.NotFoundError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The selected client does not exist") from None
    clinician = set(CLINICIAN_ROLES) & set(user.roles) and not ({Role.ADMIN, Role.COORDINATOR} & set(user.roles))
    if clinician and not crm.is_assigned(db, user.id, contact_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The selected client does not exist")


def _visible(db, user: CurrentUser, task_id: UUID) -> dict:
    try:
        task = service.get_task(db, str(task_id))
    except crm.NotFoundError:
        raise _not_found() from None
    if not service.can_see(user.id, _is_admin(user), task):
        raise _not_found()
    return task


def _out(db, row: dict) -> TaskOut:
    return TaskOut(**service.decorate(db, [row])[0])


@router.get("")
def list_tasks(
    current: AnyStaff,
    scope: Literal["mine", "created", "all"] = "mine",
    task_status: Annotated[TaskStatus | None, Query(alias="status")] = None,
    assignee_id: UUID | None = None,
    contact_id: UUID | None = None,
    due_from: date | None = None,
    due_to: date | None = None,
    overdue: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[TaskOut]:
    """Your tasks by default (assigned to you). The admin can use scope=all (with assignee_id) to see everyone's."""
    db = get_supabase()
    rows = service.list_tasks(
        db, current.id, _is_admin(current), scope=scope, status=task_status,
        assignee_id=str(assignee_id) if assignee_id else None, contact_id=str(contact_id) if contact_id else None,
        due_from=due_from, due_to=due_to, overdue=overdue, limit=limit, offset=offset,
    )
    return [TaskOut(**r) for r in service.decorate(db, rows)]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_task(data: TaskCreate, current: AnyStaff) -> TaskOut:
    db = get_supabase()
    assignee = str(data.assignee_id) if data.assignee_id else current.id
    if assignee != current.id:
        if not _is_admin(current):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the admin can assign a task to someone else")
        _check_assignee(db, assignee)
    if data.contact_id:
        _check_contact(db, current, str(data.contact_id))
    row = service.create_task(db, data.model_dump(mode="json"), assignee, current.id)
    audit.record(db, current, "task.create", "task", row["id"], assignee=assignee)
    return _out(db, row)


@router.get("/{task_id}")
def get_task(task_id: UUID, current: AnyStaff) -> TaskOut:
    db = get_supabase()
    return _out(db, _visible(db, current, task_id))


@router.patch("/{task_id}")
def update_task(task_id: UUID, data: TaskUpdate, current: AnyStaff) -> TaskOut:
    db = get_supabase()
    changes = data.model_dump(mode="json", exclude_unset=True)
    if not changes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send at least one field to update")
    if any(changes.get(k) is None for k in ("title", "due_date", "priority", "status", "assignee_id") if k in changes):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "title, due_date, priority, status and assignee_id can't be empty")
    task = _visible(db, current, task_id)
    admin, creator = _is_admin(current), task["created_by"] == current.id
    if not (admin or creator) and set(changes) != {"status"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only change the status of a task someone else gave you")
    if "assignee_id" in changes and changes["assignee_id"] != task["assignee_id"]:
        if not admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the admin can assign a task to someone else")
        _check_assignee(db, changes["assignee_id"])
    if changes.get("contact_id"):
        _check_contact(db, current, changes["contact_id"])
    updated = service.update_task(db, task, changes)
    audit.record(db, current, "task.update", "task", task["id"], fields=sorted(changes))
    if "status" in changes and changes["status"] != task["status"]:
        audit.record(db, current, "task.status", "task", task["id"], old=task["status"], new=changes["status"])
    return _out(db, updated)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(task_id: UUID, current: AnyStaff) -> Response:
    db = get_supabase()
    task = _visible(db, current, task_id)
    if not (_is_admin(current) or task["created_by"] == current.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the person who created a task (or the admin) can delete it")
    service.delete_task(db, task["id"])
    audit.record(db, current, "task.delete", "task", task["id"])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
