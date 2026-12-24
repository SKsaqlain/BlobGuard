import os

import psycopg
from psycopg.rows import dict_row

SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    id            uuid PRIMARY KEY,
    filename      text NOT NULL,
    object_key    text NOT NULL UNIQUE,
    declared_size bigint NOT NULL,
    part_size     bigint,
    upload_id     text,
    status        text NOT NULL,
    resolved_by   text,
    error         text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
)
"""

# A row in one of these states may still change. Every other state is final.
OPEN = ("PENDING", "UPLOADING", "COMPLETING")


def query(sql: str, params: tuple = ()) -> list[dict]:
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []


def get(upload_pk) -> dict | None:
    rows = query("SELECT * FROM uploads WHERE id = %s", (upload_pk,))
    return rows[0] if rows else None


def transition(upload_pk, status: str, resolved_by=None, error=None) -> dict:
    """Move an open row to a new status. A final row is returned unchanged."""
    query(
        "UPDATE uploads SET status = %s, resolved_by = %s, error = %s, updated_at = now() "
        "WHERE id = %s AND status = ANY(%s)",
        (status, resolved_by, error, upload_pk, list(OPEN)),
    )
    return get(upload_pk)
