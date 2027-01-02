# -*- coding: utf-8 -*-
"""
HorScope - Neon Workspace Asset Store
Stores non-PII workspace assets (scoring criteria, tag definitions, prompts,
project context, saved custom agents, policy PDFs, and per-job uploaded inputs)
in Neon Postgres so Streamlit Cloud and GitHub Actions share the exact local setup
without committing private data files to Git.
"""

import mimetypes
import os

import db_store

ASSET_GROUPS = (
    "data_ref",       # Reference files hydrated into data/ (e.g. Maturity Scoring Criteria.xlsx, Tags.xlsx, prompts, custom agents)
    "context_doc",    # Policy / strategy documents hydrated into context_docs/
    "workspace_meta", # Structured workspace text/JSON metadata (e.g. project_context)
    "job_input",      # Ad-hoc uploaded files scoped to a specific queued job (<job_id>/<filename>)
)


def init_workspace_schema(database_url=None):
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                ALTER TABLE scan_jobs
                ADD COLUMN IF NOT EXISTS job_type TEXT NOT NULL DEFAULT 'ai_discovery';
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS workspace_assets (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    asset_group TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                    size_bytes INT NOT NULL,
                    file_bytes BYTEA NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT 'analyst',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (asset_group, filename)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_workspace_assets_group
                ON workspace_assets (asset_group);
                """
            )
        conn.commit()


def upsert_asset(
    asset_group,
    filename,
    file_bytes,
    mime_type=None,
    updated_by="analyst",
    database_url=None,
):
    if asset_group not in ASSET_GROUPS:
        raise ValueError(f"Unsupported asset_group '{asset_group}'. Allowed: {ASSET_GROUPS}")
    if not filename or not filename.strip():
        raise ValueError("filename is required.")

    raw_bytes = file_bytes.encode("utf-8") if isinstance(file_bytes, str) else bytes(file_bytes)
    guessed_mime = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO workspace_assets (asset_group, filename, mime_type, size_bytes, file_bytes, updated_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (asset_group, filename)
                DO UPDATE SET mime_type = EXCLUDED.mime_type,
                              size_bytes = EXCLUDED.size_bytes,
                              file_bytes = EXCLUDED.file_bytes,
                              updated_by = EXCLUDED.updated_by,
                              updated_at = NOW()
                RETURNING id, asset_group, filename, size_bytes, updated_at;
                """,
                (asset_group, filename.strip(), guessed_mime, len(raw_bytes), raw_bytes, updated_by),
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row)


def list_assets(asset_group=None, prefix=None, database_url=None):
    clauses = []
    params = []
    if asset_group:
        clauses.append("asset_group = %s")
        params.append(asset_group)
    if prefix:
        clauses.append("filename LIKE %s")
        params.append(f"{prefix}%")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, asset_group, filename, mime_type, size_bytes, updated_by, updated_at
                FROM workspace_assets
                {where_sql}
                ORDER BY asset_group ASC, filename ASC;
                """,
                params,
            )
            return cur.fetchall()


def get_asset_bytes(asset_group, filename, database_url=None):
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT filename, mime_type, file_bytes, updated_at
                FROM workspace_assets
                WHERE asset_group = %s AND filename = %s;
                """,
                (asset_group, filename),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "filename": row["filename"],
                "mime_type": row["mime_type"],
                "file_bytes": bytes(row["file_bytes"]),
                "updated_at": row["updated_at"],
            }


def delete_asset(asset_group, filename, database_url=None):
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM workspace_assets WHERE asset_group = %s AND filename = %s;",
                (asset_group, filename),
            )
            deleted = cur.rowcount
        conn.commit()
    return deleted > 0


def delete_assets_by_prefix(asset_group, prefix, database_url=None):
    if not prefix or not str(prefix).strip():
        raise ValueError("prefix is required to prevent accidental mass deletion.")
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM workspace_assets WHERE asset_group = %s AND filename LIKE %s;",
                (asset_group, f"{prefix}%"),
            )
            deleted = cur.rowcount
        conn.commit()
    return deleted


def hydrate_workspace_to_disk(data_dir, context_docs_dir, database_url=None):
    """Downloads all data_ref and context_doc assets from Neon onto local disk for worker.py."""
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(context_docs_dir, exist_ok=True)
    hydrated = {"data_ref": [], "context_doc": []}

    for group, target_dir in (("data_ref", data_dir), ("context_doc", context_docs_dir)):
        rows = list_assets(asset_group=group, database_url=database_url)
        for row in rows:
            blob = get_asset_bytes(group, row["filename"], database_url=database_url)
            if not blob:
                continue
            safe_name = os.path.basename(blob["filename"])
            out_path = os.path.join(target_dir, safe_name)
            with open(out_path, "wb") as f:
                f.write(blob["file_bytes"])
            hydrated[group].append(safe_name)

    return hydrated