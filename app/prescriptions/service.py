from datetime import datetime, timezone

from app.crm.service import NotFoundError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _items_for(db, prescription_ids: list[str]) -> dict[str, list[dict]]:
    if not prescription_ids:
        return {}
    rows = db.table("prescription_items").select("*").in_("prescription_id", prescription_ids).order("position").execute().data
    out: dict[str, list[dict]] = {pid: [] for pid in prescription_ids}
    for r in rows:
        out[r["prescription_id"]].append(r)
    return out


def _with_items(db, rows: list[dict]) -> list[dict]:
    items = _items_for(db, [r["id"] for r in rows])
    return [{**r, "items": sorted(items.get(r["id"], []), key=lambda i: i["position"])} for r in rows]


def _insert_items(db, prescription_id: str, items: list[dict]) -> None:
    rows = [{**it, "prescription_id": prescription_id, "position": n} for n, it in enumerate(items)]
    db.table("prescription_items").insert(rows).execute()


def get_prescription(db, prescription_id: str) -> dict:
    rows = db.table("prescriptions").select("*").eq("id", prescription_id).limit(1).execute().data
    if not rows:
        raise NotFoundError(prescription_id)
    return _with_items(db, rows)[0]


def list_for_consultation(db, consultation_id: str) -> list[dict]:
    rows = db.table("prescriptions").select("*").eq("consultation_id", consultation_id).order("created_at", desc=True).execute().data
    return _with_items(db, rows)


def create_prescription(db, consultation: dict, prescriber_id: str, notes: str | None, items: list[dict]) -> dict:
    row = {"consultation_id": consultation["id"], "contact_id": consultation["contact_id"], "prescribed_by": prescriber_id}
    if notes:
        row["notes"] = notes
    created = db.table("prescriptions").insert(row).execute().data[0]
    _insert_items(db, created["id"], items)
    return get_prescription(db, created["id"])


def update_prescription(db, prescription: dict, changes: dict) -> dict:
    fields = {}
    if "notes" in changes:
        fields["notes"] = changes["notes"]
    if fields or "items" in changes:
        fields["updated_at"] = _now()
        db.table("prescriptions").update(fields).eq("id", prescription["id"]).execute()
    if changes.get("items") is not None:
        db.table("prescription_items").delete().eq("prescription_id", prescription["id"]).execute()
        _insert_items(db, prescription["id"], changes["items"])
    return get_prescription(db, prescription["id"])


def delete_prescription(db, prescription_id: str) -> None:
    db.table("prescription_items").delete().eq("prescription_id", prescription_id).execute()
    db.table("prescriptions").delete().eq("id", prescription_id).execute()
