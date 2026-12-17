import logging

logger = logging.getLogger("audit")


def record(db, actor, action: str, entity_type: str, entity_id: str | None = None, **metadata) -> None:
    """Append one row to the audit trail.

    A failure here is logged loudly but never blocks the action itself, so an audit outage can't
    lock the admin out. Never put secrets or clinical text in `metadata`.
    """
    try:
        db.table("audit_log").insert(
            {
                "actor_id": getattr(actor, "id", None),
                "actor_role": ",".join(str(r) for r in getattr(actor, "roles", [])) or None,
                "action": action,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "metadata": metadata,
            }
        ).execute()
    except Exception:
        logger.error("audit.write_failed action=%s entity=%s", action, entity_type)


def list_entries(db, limit: int, offset: int, action: str | None, actor_id: str | None, entity_type: str | None = None,
                 entity_id: str | None = None, since: str | None = None, until: str | None = None) -> list[dict]:
    query = db.table("audit_log").select("*")
    for column, value in (("action", action), ("actor_id", actor_id), ("entity_type", entity_type), ("entity_id", entity_id)):
        if value:
            query = query.eq(column, value)
    if since:
        query = query.gte("created_at", since)
    if until:
        query = query.lt("created_at", until)
    return query.order("created_at", desc=True).order("id", desc=True).range(offset, offset + limit - 1).execute().data
