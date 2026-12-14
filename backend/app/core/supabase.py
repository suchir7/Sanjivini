from __future__ import annotations

from supabase import Client, create_client
from app.core.config import settings


supabase: Client = create_client(
    settings.supabase_url,
    settings.supabase_service_role_key,
)


def table(name: str):
    """Return a Supabase table query builder."""
    return supabase.table(name)


def insert_one(name: str, payload: dict) -> dict:
    response = table(name).insert(payload).execute()
    rows = response.data or []
    if not rows:
        raise RuntimeError(f"Supabase insert returned no row for {name}")
    return rows[0]


def update_one(name: str, row_id: int, payload: dict) -> dict:
    response = table(name).update(payload).eq("id", row_id).execute()
    rows = response.data or []
    if not rows:
        raise RuntimeError(f"Supabase update returned no row for {name}/{row_id}")
    return rows[0]


def upload_bytes(bucket_name: str, path: str, data: bytes, content_type: str) -> str:
    """Upload a private file to Supabase Storage and return its object path."""
    supabase.storage.from_(bucket_name).upload(
        path, data, {"content-type": content_type, "upsert": "false"}
    )
    return path


def rpc(name: str, params: dict):
    return supabase.rpc(name, params).execute()


def upsert_many(name: str, payload: list[dict], on_conflict: str = "facility_code"):
    if not payload: return []
    return (table(name).upsert(payload, on_conflict=on_conflict).execute()).data or []
