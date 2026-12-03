"""
Small Supabase database client for the backend.

Uses the service role key, so it bypasses Row Level Security. Every write must
set `user_id` from the verified token, never from request data, and every read
or update on behalf of a user must filter by that user_id.
"""

from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings


class DatabaseError(Exception):
    """Raised when Supabase rejects a database request."""


def _headers() -> Dict[str, str]:
    if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
        raise DatabaseError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in backend/.env")
    key = settings.SUPABASE_SERVICE_ROLE_KEY
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def _url(table: str) -> str:
    return f"{settings.supabase_rest_url}/{table}"


def _check(resp: httpx.Response) -> Any:
    if resp.status_code >= 400:
        raise DatabaseError(f"Supabase error {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def _filters(row_id: Optional[str] = None, user_id: Optional[str] = None, **eq: str) -> Dict[str, str]:
    params = {key: f"eq.{value}" for key, value in eq.items()}
    if row_id is not None:
        params["id"] = f"eq.{row_id}"
    if user_id is not None:
        params["user_id"] = f"eq.{user_id}"
    return params


def select_one(table: str, **eq: str) -> Optional[Dict[str, Any]]:
    """First row matching all `column=value` filters, or None."""
    params = {**_filters(**eq), "select": "*", "limit": "1"}
    rows = _check(httpx.get(_url(table), headers=_headers(), params=params, timeout=10))
    return rows[0] if rows else None


def select_all(table: str, **eq: str) -> List[Dict[str, Any]]:
    """Every row matching all `column=value` filters (up to 1000)."""
    params = {**_filters(**eq), "select": "*", "limit": "1000"}
    return _check(httpx.get(_url(table), headers=_headers(), params=params, timeout=10))


def exists(table: str, **filters: str) -> bool:
    """True if any row matches. Values are PostgREST filters, e.g. status="in.(open,fixed)"."""
    params = {**filters, "select": "id", "limit": "1"}
    return bool(_check(httpx.get(_url(table), headers=_headers(), params=params, timeout=10)))


def insert(table: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """Insert one row and return it as saved (with id and defaults)."""
    return _check(httpx.post(_url(table), headers=_headers(), json=row, timeout=10))[0]


def insert_many(table: str, rows: List[Dict[str, Any]], batch_size: int = 500) -> None:
    """Insert many rows in batches (does not return them)."""
    headers = {**_headers(), "Prefer": "return=minimal"}
    for start in range(0, len(rows), batch_size):
        resp = httpx.post(_url(table), headers=headers, json=rows[start:start + batch_size], timeout=30)
        if resp.status_code >= 400:
            raise DatabaseError(f"Supabase error {resp.status_code}: {resp.text[:300]}")


def update(table: str, row_id: str, fields: Dict[str, Any], user_id: Optional[str] = None) -> Dict[str, Any]:
    """Update one row by id (and owner, when given) and return it."""
    resp = httpx.patch(
        _url(table), headers=_headers(), params=_filters(row_id, user_id), json=fields, timeout=10
    )
    rows = _check(resp)
    if not rows:
        raise DatabaseError(f"{table} row {row_id} not found")
    return rows[0]
