# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Neon Postgres + pgvector Cloud Store
Manages the shared PII-scrubbed innovation pool, longitudinal observations,
scan queue/registry with semantic duplicate detection, downloadable artifacts,
and chunked policy PDFs.
"""

import io
import json
import os
import re
import secrets
import time

import numpy as np
import pandas as pd
import atexit
import threading

import psycopg
from psycopg_pool import ConnectionPool
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
import requests

import groq_discovery

FASTEMBED_MODEL_ID = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384

_FASTEMBED_INSTANCE = None

CANONICAL_DB_FIELDS = {
    "company_name": "Company name",
    "product_name": "Product Name",
    "description": "Description",
    "benefits": "Benefits",
    "impact": "Impact",
    "case_studies": "Case-studies",
    "evidence": "Evidence",
    "regulatory": "Regulatory",
    "implementation_sites": "Implementation sites",
    "interoperability": "Interoperability",
    "care_setting": "Care setting",
    "clinical_specialty": "Clinical Specialty?",
    "ai_flag": "AI?",
    "maturity": "Maturity",
    "costs": "Costs",
    "website": "Website",
}

HEADER_ALIASES = {
    "company_name": ("company name", "company", "organisation", "organization", "vendor", "supplier", "innovator"),
    "product_name": ("product name", "product", "solution", "innovation", "platform", "tool name"),
    "description": ("description", "overview", "summary", "product description", "about"),
    "benefits": ("benefits", "value proposition", "clinical benefits", "outcomes"),
    "impact": ("impact", "system impact", "economic impact"),
    "case_studies": ("case-studies", "case studies", "case study", "deployments"),
    "evidence": ("evidence", "clinical evidence", "publications", "trials", "validation"),
    "regulatory": ("regulatory", "regulation", "ukca", "ce mark", "dtac", "compliance", "mhra"),
    "implementation_sites": ("implementation sites", "nhs sites", "sites", "trusts", "customers", "adoption"),
    "interoperability": ("interoperability", "integrations", "epr", "fhir", "api"),
    "care_setting": ("care setting", "setting", "pathway setting", "sector"),
    "clinical_specialty": ("clinical specialty?", "clinical specialty", "specialty", "speciality", "clinical area", "therapy area"),
    "ai_flag": ("ai?", "uses ai", "ai", "artificial intelligence"),
    "maturity": ("maturity", "trl", "stage", "readiness"),
    "costs": ("costs", "cost", "pricing", "commercial model"),
    "website": ("website", "url", "web", "link", "source url"),
}

LEGAL_SUFFIX_RE = re.compile(
    r"\b(ltd|limited|llc|inc|incorporated|plc|corp|corporation|gmbh|bv|sa|pty)\b",
    re.IGNORECASE,
)


def get_database_url(explicit_url=None):
    url = (explicit_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise ValueError(
            "DATABASE_URL is not set. Set the DATABASE_URL environment variable "
            "or pass your Neon Postgres connection string explicitly."
        )
    return url


_POOLS = {}
_POOLS_LOCK = threading.Lock()


def _close_all_pools():
    with _POOLS_LOCK:
        for pool in _POOLS.values():
            try:
                pool.close()
            except Exception:
                pass
        _POOLS.clear()


atexit.register(_close_all_pools)


def _get_pool(url, register_vec=True):
    key = (url, bool(register_vec))
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            pool = ConnectionPool(
                conninfo=url,
                min_size=0,
                max_size=6,
                max_idle=120,
                open=True,
                check=ConnectionPool.check_connection,
                configure=(register_vector if register_vec else None),
                kwargs={"row_factory": dict_row, "prepare_threshold": None},
            )
            _POOLS[key] = pool
        return pool


def get_connection(database_url=None, register_vec=True):
    url = get_database_url(database_url)
    return _get_pool(url, register_vec=register_vec).connection()


def get_embedder():
    global _FASTEMBED_INSTANCE
    if _FASTEMBED_INSTANCE is None:
        from fastembed import TextEmbedding

        _FASTEMBED_INSTANCE = TextEmbedding(model_name=FASTEMBED_MODEL_ID)
    return _FASTEMBED_INSTANCE


def embed_texts_windowed(texts, window_words=320, overlap_words=50):
    """
    Generates L2-normalised 384-dim vectors via FastEmbed (ONNX, zero PyTorch).
    Long texts are split into overlapping windows and mean-pooled to avoid truncation.
    """
    if not texts:
        return np.zeros((0, EMBED_DIM), dtype=np.float32)

    embedder = get_embedder()
    flat_chunks = []
    spans = []

    for txt in texts:
        words = str(txt or "").split()
        if len(words) <= window_words:
            s = len(flat_chunks)
            flat_chunks.append(" ".join(words) if words else "empty")
            spans.append((s, s + 1))
        else:
            s = len(flat_chunks)
            step = max(window_words - overlap_words, 1)
            for pos in range(0, len(words), step):
                flat_chunks.append(" ".join(words[pos : pos + window_words]))
                if pos + window_words >= len(words):
                    break
            spans.append((s, len(flat_chunks)))

    chunk_vecs = np.vstack(list(embedder.embed(flat_chunks))).astype(np.float32)
    out = np.zeros((len(texts), chunk_vecs.shape[1]), dtype=np.float32)
    for i, (s, e) in enumerate(spans):
        vec = chunk_vecs[s] if (e - s) == 1 else chunk_vecs[s:e].mean(axis=0)
        norm = float(np.linalg.norm(vec))
        out[i] = (vec / norm) if norm > 0.0 else vec

    return out


def normalize_entity_key(text):
    cleaned = LEGAL_SUFFIX_RE.sub("", str(text or "").lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return cleaned


def _slugify(text, max_len=48):
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (s[:max_len].strip("-")) or "scan"


def _is_pii_column(col_name):
    c = str(col_name).strip().lower()
    return any(term in c for term in groq_discovery.SENSITIVE_COLUMN_TERMS)


def suggest_column_mapping(columns):
    """Maps raw Excel headers to canonical database fields while flagging PII columns."""
    mapping = {}
    pii_columns = []
    used_fields = set()

    for col in columns:
        col_str = str(col).strip()
        if _is_pii_column(col_str):
            pii_columns.append(col_str)
            continue

        col_lower = col_str.lower()
        matched_field = None
        for db_field, aliases in HEADER_ALIASES.items():
            if db_field in used_fields:
                continue
            if col_lower in aliases:
                matched_field = db_field
                break

        if matched_field is None:
            for db_field, aliases in HEADER_ALIASES.items():
                if db_field in used_fields:
                    continue
                if any(alias in col_lower for alias in aliases if len(alias) >= 5):
                    matched_field = db_field
                    break

        if matched_field:
            mapping[col_str] = matched_field
            used_fields.add(matched_field)

    return mapping, pii_columns


def build_combined_text_from_fields(record_dict):
    ordered_keys = [
        "company_name",
        "product_name",
        "description",
        "benefits",
        "impact",
        "case_studies",
        "evidence",
        "regulatory",
        "implementation_sites",
        "interoperability",
        "care_setting",
        "clinical_specialty",
        "maturity",
        "ai_flag",
    ]
    parts = []
    for k in ordered_keys:
        val = (record_dict.get(k) or "").strip()
        if val:
            parts.append(f"{CANONICAL_DB_FIELDS[k]}: {val}")
    return " | ".join(parts)


# ==========================================
# 1. SCHEMA INITIALISATION
# ==========================================
def init_schema(database_url=None):
    # Step 1: Enable extensions before registering pgvector types on the connection
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            cur.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto;")
        conn.commit()

    # Step 2: Create tables and vector/FTS indexes
    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS upload_batches (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    filename TEXT NOT NULL,
                    uploaded_by TEXT NOT NULL,
                    visibility TEXT NOT NULL DEFAULT 'shared_pool',
                    rows_total INT NOT NULL DEFAULT 0,
                    rows_inserted INT NOT NULL DEFAULT 0,
                    rows_merged INT NOT NULL DEFAULT 0,
                    rows_skipped INT NOT NULL DEFAULT 0,
                    pii_columns_dropped JSONB NOT NULL DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS innovations (
                    id BIGSERIAL PRIMARY KEY,
                    norm_company TEXT NOT NULL,
                    norm_product TEXT NOT NULL DEFAULT '',
                    company_name TEXT NOT NULL,
                    product_name TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    benefits TEXT NOT NULL DEFAULT '',
                    impact TEXT NOT NULL DEFAULT '',
                    case_studies TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    regulatory TEXT NOT NULL DEFAULT '',
                    implementation_sites TEXT NOT NULL DEFAULT '',
                    interoperability TEXT NOT NULL DEFAULT '',
                    care_setting TEXT NOT NULL DEFAULT '',
                    clinical_specialty TEXT NOT NULL DEFAULT '',
                    ai_flag TEXT NOT NULL DEFAULT '',
                    maturity TEXT NOT NULL DEFAULT '',
                    costs TEXT NOT NULL DEFAULT '',
                    website TEXT NOT NULL DEFAULT '',
                    extra_attributes JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    combined_text TEXT NOT NULL DEFAULT '',
                    embedding halfvec({EMBED_DIM}),
                    visibility TEXT NOT NULL DEFAULT 'shared_pool',
                    owner_id TEXT NOT NULL DEFAULT 'shared',
                    created_by_batch_id UUID REFERENCES upload_batches(id) ON DELETE SET NULL,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (norm_company, norm_product, visibility, owner_id)
                );
                """
            )

            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_innovations_emb
                ON innovations USING hnsw (embedding halfvec_cosine_ops);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_innovations_fts
                ON innovations USING gin (to_tsvector('english', combined_text));
                """
            )
            cur.execute(
                f"""
                ALTER TABLE innovations
                ADD COLUMN IF NOT EXISTS base_embedding halfvec({EMBED_DIM}),
                ADD COLUMN IF NOT EXISTS trained_embedding halfvec({EMBED_DIM}),
                ADD COLUMN IF NOT EXISTS trained_model_tag TEXT NOT NULL DEFAULT '';
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS scan_observations (
                    id BIGSERIAL PRIMARY KEY,
                    innovation_id BIGINT NOT NULL REFERENCES innovations(id) ON DELETE CASCADE,
                    batch_id UUID REFERENCES upload_batches(id) ON DELETE CASCADE,
                    source_file TEXT NOT NULL,
                    scan_date TEXT NOT NULL DEFAULT '',
                    uploaded_by TEXT NOT NULL,
                    snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS scan_jobs (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    slug TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    commissioning_brief TEXT NOT NULL,
                    exclusion_rules TEXT NOT NULL DEFAULT '',
                    metadata_filters JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    job_config JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    search_plan JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress_pct INT NOT NULL DEFAULT 0,
                    progress_message TEXT NOT NULL DEFAULT 'Queued',
                    tokens_used INT NOT NULL DEFAULT 0,
                    engines_used JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    counts_summary JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    requested_by TEXT NOT NULL DEFAULT 'analyst',
                    visibility TEXT NOT NULL DEFAULT 'link_only',
                    share_token TEXT NOT NULL,
                    brief_embedding halfvec({EMBED_DIM}),
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    started_at TIMESTAMPTZ,
                    completed_at TIMESTAMPTZ
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_scan_jobs_emb
                ON scan_jobs USING hnsw (brief_embedding halfvec_cosine_ops);
                """
            )
            cur.execute(
                """
                ALTER TABLE scan_jobs
                ADD COLUMN IF NOT EXISTS job_type TEXT NOT NULL DEFAULT 'ai_discovery';
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS scan_artifacts (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    job_id UUID NOT NULL REFERENCES scan_jobs(id) ON DELETE CASCADE,
                    artifact_type TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size_bytes INT NOT NULL,
                    file_bytes BYTEA NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (job_id, artifact_type)
                );
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS context_documents (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    filename TEXT UNIQUE NOT NULL,
                    uploaded_by TEXT NOT NULL,
                    page_count INT NOT NULL DEFAULT 0,
                    chunk_count INT NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS document_chunks (
                    id BIGSERIAL PRIMARY KEY,
                    document_id UUID NOT NULL REFERENCES context_documents(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    page_number INT NOT NULL,
                    chunk_index INT NOT NULL,
                    content TEXT NOT NULL,
                    embedding halfvec({EMBED_DIM})
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_doc_chunks_emb
                ON document_chunks USING hnsw (embedding halfvec_cosine_ops);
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


# ==========================================
# 2. EXCEL UPLOAD & SHARED POOL INGESTION
# ==========================================
def ingest_dataframe_to_pool(
    df,
    filename,
    uploaded_by="analyst",
    visibility="shared_pool",
    owner_id="shared",
    column_mapping=None,
    scan_date="",
    semantic_dedup_threshold=0.92,
    database_url=None,
):
    """
    Ingests an uploaded scan DataFrame into Neon Postgres:
    1. Drops all PII columns and scrubs residual emails/phone numbers.
    2. Computes 384-dim FastEmbed halfvec vectors.
    3. Deduplicates against existing records (exact normalised key OR cosine >= threshold).
    4. Backfills blank fields on existing innovations and appends longitudinal scan_observations.
    """
    if df is None or df.empty:
        raise ValueError(f"Uploaded file '{filename}' contains zero rows.")

    if visibility == "shared_pool":
        owner_id = "shared"

    work_df = df.copy()
    work_df.columns = [str(c).strip() for c in work_df.columns]

    auto_map, pii_cols = suggest_column_mapping(work_df.columns.tolist())
    col_map = dict(column_mapping) if column_mapping else auto_map

    # Enforce mandatory PII drop even if caller supplied a custom mapping
    pii_set = {c for c in work_df.columns if _is_pii_column(c)}
    for pcol in pii_set:
        col_map.pop(pcol, None)

    if "company_name" not in col_map.values():
        raise ValueError(
            f"Could not locate a Company Name column in '{filename}'. "
            f"Detected columns: {', '.join(work_df.columns[:12])}"
        )

    parsed_rows = []
    skipped = 0

    for _, raw_row in work_df.iterrows():
        rec = {k: "" for k in CANONICAL_DB_FIELDS.keys()}
        extra = {}

        for raw_col in work_df.columns:
            if raw_col in pii_set:
                continue
            val = raw_row[raw_col]
            if pd.isna(val):
                continue
            val_str = str(val).strip()
            if not val_str or val_str.lower() == "nan":
                continue
            clean_val = groq_discovery.sanitize_text_for_api(val_str)

            db_field = col_map.get(raw_col)
            if db_field and db_field in rec:
                if not rec[db_field]:
                    rec[db_field] = clean_val
            else:
                extra[raw_col] = clean_val

        company_name = rec["company_name"].strip()
        if not company_name:
            skipped += 1
            continue

        rec["norm_company"] = normalize_entity_key(company_name)
        rec["norm_product"] = normalize_entity_key(rec["product_name"])
        rec["extra_attributes"] = extra
        rec["combined_text"] = build_combined_text_from_fields(rec)
        if len(rec["combined_text"]) < 6:
            skipped += 1
            continue
        parsed_rows.append(rec)

    if not parsed_rows:
        raise ValueError(f"No valid innovation rows found in '{filename}' after cleaning.")

    vectors = embed_texts_windowed([r["combined_text"] for r in parsed_rows])

    inserted = 0
    merged = 0
    scan_date_val = scan_date.strip() or time.strftime("%Y-%m-%d")

    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO upload_batches (filename, uploaded_by, visibility, rows_total, pii_columns_dropped)
                VALUES (%s, %s, %s, %s, %s::jsonb)
                RETURNING id;
                """,
                (filename, uploaded_by, visibility, len(work_df), json.dumps(sorted(list(pii_set)))),
            )
            batch_id = cur.fetchone()["id"]

            for idx, rec in enumerate(parsed_rows):
                hv = HalfVector(vectors[idx].tolist())

                # 1. Exact normalised company + product match
                cur.execute(
                    """
                    SELECT * FROM innovations
                    WHERE norm_company = %s AND norm_product = %s
                      AND visibility = %s AND owner_id = %s
                    LIMIT 1;
                    """,
                    (rec["norm_company"], rec["norm_product"], visibility, owner_id),
                )
                existing = cur.fetchone()

                # 2. High-confidence semantic duplicate match within same visibility scope
                if existing is None and semantic_dedup_threshold < 1.0:
                    max_dist = 1.0 - float(semantic_dedup_threshold)
                    cur.execute(
                        """
                        SELECT *, (embedding <=> %s) AS dist
                        FROM innovations
                        WHERE visibility = %s AND owner_id = %s
                          AND embedding IS NOT NULL
                          AND (embedding <=> %s) <= %s
                        ORDER BY dist ASC
                        LIMIT 1;
                        """,
                        (hv, visibility, owner_id, hv, max_dist),
                    )
                    sem_hit = cur.fetchone()
                    if sem_hit is not None:
                        existing = sem_hit

                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO innovations (
                            norm_company, norm_product, company_name, product_name,
                            description, benefits, impact, case_studies, evidence,
                            regulatory, implementation_sites, interoperability,
                            care_setting, clinical_specialty, ai_flag, maturity,
                            costs, website, extra_attributes, combined_text,
                            embedding, visibility, owner_id, created_by_batch_id
                        )
                        VALUES (
                            %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s::jsonb, %s,
                            %s, %s, %s, %s
                        )
                        RETURNING id;
                        """,
                        (
                            rec["norm_company"],
                            rec["norm_product"],
                            rec["company_name"],
                            rec["product_name"],
                            rec["description"],
                            rec["benefits"],
                            rec["impact"],
                            rec["case_studies"],
                            rec["evidence"],
                            rec["regulatory"],
                            rec["implementation_sites"],
                            rec["interoperability"],
                            rec["care_setting"],
                            rec["clinical_specialty"],
                            rec["ai_flag"],
                            rec["maturity"],
                            rec["costs"],
                            rec["website"],
                            json.dumps(rec["extra_attributes"], ensure_ascii=False),
                            rec["combined_text"],
                            hv,
                            visibility,
                            owner_id,
                            batch_id,
                        ),
                    )
                    innovation_id = cur.fetchone()["id"]
                    inserted += 1
                else:
                    innovation_id = existing["id"]
                    merged_fields = {}
                    updated_any = False
                    for db_col in CANONICAL_DB_FIELDS.keys():
                        old_val = (existing.get(db_col) or "").strip()
                        new_val = (rec.get(db_col) or "").strip()
                        if not old_val and new_val:
                            merged_fields[db_col] = new_val
                            updated_any = True
                        else:
                            merged_fields[db_col] = old_val

                    old_extra = dict(existing.get("extra_attributes") or {})
                    for ek, ev in rec["extra_attributes"].items():
                        if ek not in old_extra and ev:
                            old_extra[ek] = ev
                            updated_any = True

                    if updated_any:
                        new_combined = build_combined_text_from_fields(merged_fields)
                        new_vec = HalfVector(embed_texts_windowed([new_combined])[0].tolist())
                        cur.execute(
                            """
                            UPDATE innovations
                            SET product_name = %s, description = %s, benefits = %s, impact = %s,
                                case_studies = %s, evidence = %s, regulatory = %s,
                                implementation_sites = %s, interoperability = %s,
                                care_setting = %s, clinical_specialty = %s, ai_flag = %s,
                                maturity = %s, costs = %s, website = %s,
                                extra_attributes = %s::jsonb, combined_text = %s,
                                embedding = %s, base_embedding = NULL, trained_embedding = NULL, trained_model_tag = '', updated_at = NOW()
                            WHERE id = %s;
                            """,
                            (
                                merged_fields["product_name"],
                                merged_fields["description"],
                                merged_fields["benefits"],
                                merged_fields["impact"],
                                merged_fields["case_studies"],
                                merged_fields["evidence"],
                                merged_fields["regulatory"],
                                merged_fields["implementation_sites"],
                                merged_fields["interoperability"],
                                merged_fields["care_setting"],
                                merged_fields["clinical_specialty"],
                                merged_fields["ai_flag"],
                                merged_fields["maturity"],
                                merged_fields["costs"],
                                merged_fields["website"],
                                json.dumps(old_extra, ensure_ascii=False),
                                new_combined,
                                new_vec,
                                innovation_id,
                            ),
                        )
                    merged += 1

                snapshot = {
                    k: rec[k]
                    for k in ("company_name", "product_name", "description", "regulatory", "implementation_sites", "evidence", "maturity")
                    if rec.get(k)
                }
                cur.execute(
                    """
                    INSERT INTO scan_observations (innovation_id, batch_id, source_file, scan_date, uploaded_by, snapshot)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb);
                    """,
                    (
                        innovation_id,
                        batch_id,
                        filename,
                        scan_date_val,
                        uploaded_by,
                        json.dumps(snapshot, ensure_ascii=False),
                    ),
                )

            cur.execute(
                """
                UPDATE upload_batches
                SET rows_inserted = %s, rows_merged = %s, rows_skipped = %s
                WHERE id = %s;
                """,
                (inserted, merged, skipped, batch_id),
            )
        conn.commit()

    return {
        "batch_id": str(batch_id),
        "filename": filename,
        "rows_total": len(work_df),
        "rows_inserted": inserted,
        "rows_merged": merged,
        "rows_skipped": skipped,
        "pii_columns_dropped": sorted(list(pii_set)),
    }


def ingest_excel_bytes_to_pool(
    file_bytes,
    filename,
    uploaded_by="analyst",
    visibility="shared_pool",
    owner_id="shared",
    column_mapping=None,
    sheet_name=None,
    database_url=None,
):
    buf = io.BytesIO(file_bytes)
    if filename.lower().endswith(".csv"):
        df = pd.read_csv(buf)
    else:
        xl = pd.ExcelFile(buf)
        chosen = sheet_name or ("Curated_Shortlist" if "Curated_Shortlist" in xl.sheet_names else xl.sheet_names[0])
        df = xl.parse(chosen)
    return ingest_dataframe_to_pool(
        df=df,
        filename=filename,
        uploaded_by=uploaded_by,
        visibility=visibility,
        owner_id=owner_id,
        column_mapping=column_mapping,
        database_url=database_url,
    )


def rollback_upload_batch(batch_id, database_url=None):
    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM scan_observations WHERE batch_id = %s;", (batch_id,))
            cur.execute(
                """
                DELETE FROM innovations i
                WHERE i.created_by_batch_id = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM scan_observations o WHERE o.innovation_id = i.id
                  );
                """,
                (batch_id,),
            )
            deleted_innovations = cur.rowcount
            cur.execute("DELETE FROM upload_batches WHERE id = %s;", (batch_id,))
        conn.commit()
    return {"batch_id": str(batch_id), "deleted_innovations": deleted_innovations}


def list_upload_batches(limit=25, database_url=None):
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, filename, uploaded_by, visibility, rows_total,
                       rows_inserted, rows_merged, rows_skipped, pii_columns_dropped, created_at
                FROM upload_batches
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                (int(limit),),
            )
            return cur.fetchall()


def get_pool_stats(database_url=None):
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM innovations WHERE visibility = 'shared_pool';")
            n_innov = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM scan_observations;")
            n_obs = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM upload_batches;")
            n_batches = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM scan_jobs WHERE status IN ('completed', 'partial_checkpoint');")
            n_scans = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM scan_jobs WHERE status IN ('queued', 'awaiting_approval', 'running');")
            n_queued = cur.fetchone()["n"]
    return {
        "shared_innovations": int(n_innov),
        "observations": int(n_obs),
        "upload_batches": int(n_batches),
        "completed_scans": int(n_scans),
        "active_queue": int(n_queued),
    }


def export_pool_dataframe(
    visibility="shared_pool",
    owner_id=None,
    include_worker_vectors=False,
    database_url=None,
):
    """Exports the Neon pool as a standard HorScope DataFrame (and optional precomputed worker vectors)."""
    with get_connection(database_url, register_vec=bool(include_worker_vectors)) as conn:
        with conn.cursor() as cur:
            if owner_id and owner_id != "shared":
                cur.execute(
                    """
                    SELECT * FROM innovations
                    WHERE visibility = 'shared_pool' OR (visibility = 'private_only' AND owner_id = %s)
                    ORDER BY id ASC;
                    """,
                    (owner_id,),
                )
            else:
                cur.execute(
                    "SELECT * FROM innovations WHERE visibility = %s ORDER BY id ASC;",
                    (visibility,),
                )
            rows = cur.fetchall()

    if not rows:
        return (pd.DataFrame(), [], [], []) if include_worker_vectors else pd.DataFrame()

    records = []
    base_vecs = []
    trained_vecs = []
    trained_tags = []

    for r in rows:
        item = {display_col: r.get(db_col, "") for db_col, display_col in CANONICAL_DB_FIELDS.items()}
        item["Combined Text"] = r.get("combined_text") or ""
        item["Neon ID"] = r["id"]
        extra = r.get("extra_attributes") or {}
        for ek, ev in extra.items():
            if ek not in item:
                item[ek] = ev
        records.append(item)

        if include_worker_vectors:
            bv = r.get("base_embedding")
            tv = r.get("trained_embedding")
            base_vecs.append(bv.to_numpy().astype(np.float32) if bv is not None else None)
            trained_vecs.append(tv.to_numpy().astype(np.float32) if tv is not None else None)
            trained_tags.append(str(r.get("trained_model_tag") or ""))

    df_out = pd.DataFrame(records)
    if include_worker_vectors:
        return df_out, base_vecs, trained_vecs, trained_tags
    return df_out


def update_worker_embeddings(updates, database_url=None):
    """
    Batch-writes precomputed SentenceTransformer vectors back into Neon innovations.
    Each entry in `updates` is a tuple: (neon_id, base_vec_or_None, trained_vec_or_None, trained_model_tag_or_None).
    """
    if not updates:
        return 0
    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            for neon_id, base_vec, trained_vec, trained_tag in updates:
                bv = HalfVector(np.asarray(base_vec, dtype=np.float32).tolist()) if base_vec is not None else None
                tv = HalfVector(np.asarray(trained_vec, dtype=np.float32).tolist()) if trained_vec is not None else None
                cur.execute(
                    """
                    UPDATE innovations
                    SET base_embedding = COALESCE(%s, base_embedding),
                        trained_embedding = COALESCE(%s, trained_embedding),
                        trained_model_tag = CASE WHEN %s IS NOT NULL THEN %s ELSE trained_model_tag END
                    WHERE id = %s;
                    """,
                    (bv, tv, trained_tag, trained_tag, int(neon_id)),
                )
        conn.commit()
    return len(updates)


def hybrid_search_pool(
    query,
    top_k=30,
    metadata_filters=None,
    visibility="shared_pool",
    owner_id=None,
    rrf_k=60,
    database_url=None,
):
    """Instant $0 zero-LLM hybrid search directly inside Neon Postgres (pgvector halfvec + FTS RRF)."""
    q_vec = HalfVector(embed_texts_windowed([query])[0].tolist())
    fetch_n = max(int(top_k) * 3, 60)

    where_clauses = ["(visibility = 'shared_pool'"]
    params_scope = []
    if owner_id and owner_id != "shared":
        where_clauses[0] += " OR (visibility = 'private_only' AND owner_id = %s))"
        params_scope.append(owner_id)
    else:
        where_clauses[0] += ")"

    filters = metadata_filters or {}
    if filters.get("ai_only"):
        where_clauses.append("LOWER(TRIM(ai_flag)) LIKE 'yes%'")
    if filters.get("regulatory_present"):
        where_clauses.append(
            "TRIM(regulatory) <> '' AND LOWER(TRIM(regulatory)) NOT IN ('none', 'n/a', 'na', 'unknown', 'no', 'not verified')"
        )
    if (filters.get("care_setting") or "").strip():
        where_clauses.append("LOWER(care_setting) LIKE %s")
        params_scope.append(f"%{filters['care_setting'].strip().lower()}%")
    if (filters.get("specialty") or "").strip():
        where_clauses.append("LOWER(clinical_specialty) LIKE %s")
        params_scope.append(f"%{filters['specialty'].strip().lower()}%")

    where_sql = " AND ".join(where_clauses)

    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, company_name, product_name, description, regulatory,
                       implementation_sites, evidence, care_setting, clinical_specialty,
                       ai_flag, maturity, website, (1.0 - (embedding <=> %s)) AS dense_sim
                FROM innovations
                WHERE {where_sql} AND embedding IS NOT NULL
                ORDER BY embedding <=> %s ASC
                LIMIT %s;
                """,
                [q_vec] + params_scope + [q_vec, fetch_n],
            )
            dense_hits = cur.fetchall()

            cur.execute(
                f"""
                SELECT id, company_name, product_name, description, regulatory,
                       implementation_sites, evidence, care_setting, clinical_specialty,
                       ai_flag, maturity, website,
                       ts_rank_cd(to_tsvector('english', combined_text), websearch_to_tsquery('english', %s)) AS fts_score
                FROM innovations
                WHERE {where_sql}
                  AND to_tsvector('english', combined_text) @@ websearch_to_tsquery('english', %s)
                ORDER BY fts_score DESC
                LIMIT %s;
                """,
                [query] + params_scope + [query, fetch_n],
            )
            fts_hits = cur.fetchall()

    rrf = {}
    records_by_id = {}
    for rank, row in enumerate(dense_hits, start=1):
        rid = row["id"]
        rrf[rid] = rrf.get(rid, 0.0) + (1.0 / (rrf_k + rank))
        records_by_id[rid] = dict(row)
        records_by_id[rid]["fts_score"] = 0.0

    for rank, row in enumerate(fts_hits, start=1):
        rid = row["id"]
        rrf[rid] = rrf.get(rid, 0.0) + (1.0 / (rrf_k + rank))
        if rid not in records_by_id:
            records_by_id[rid] = dict(row)
            records_by_id[rid]["dense_sim"] = 0.0
        else:
            records_by_id[rid]["fts_score"] = float(row["fts_score"])

    ordered_ids = sorted(rrf.keys(), key=lambda i: rrf[i], reverse=True)[: int(top_k)]
    results = []
    for rid in ordered_ids:
        rec = records_by_id[rid]
        rec["rrf_score"] = round(rrf[rid], 5)
        results.append(rec)
    return results


# ==========================================
# 3. SCAN QUEUE, REGISTRY & DUPLICATE CHECK
# ==========================================
def find_similar_scans(brief, threshold=0.82, limit=5, database_url=None):
    """Checks completed scans for semantic overlap before spending queue tokens."""
    b_vec = HalfVector(embed_texts_windowed([brief])[0].tolist())
    max_dist = 1.0 - float(threshold)

    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, slug, title, commissioning_brief, status, visibility,
                       counts_summary, completed_at, (1.0 - (brief_embedding <=> %s)) AS similarity
                FROM scan_jobs
                WHERE status IN ('completed', 'partial_checkpoint')
                  AND brief_embedding IS NOT NULL
                  AND (brief_embedding <=> %s) <= %s
                ORDER BY brief_embedding <=> %s ASC
                LIMIT %s;
                """,
                (b_vec, b_vec, max_dist, b_vec, int(limit)),
            )
            return cur.fetchall()


def create_scan_job(
    title,
    commissioning_brief,
    exclusion_rules="",
    metadata_filters=None,
    job_config=None,
    requested_by="analyst",
    visibility="link_only",
    initial_status="queued",
    job_type="ai_discovery",
    database_url=None,
):
    title_clean = title.strip()
    brief_clean = commissioning_brief.strip()
    if not title_clean or not brief_clean:
        raise ValueError("Both scan title and commissioning brief are required.")

    slug = f"{_slugify(title_clean)}-{time.strftime('%Y%m%d')}-{secrets.token_hex(2)}"
    share_token = secrets.token_urlsafe(24)
    b_vec = HalfVector(embed_texts_windowed([f"{title_clean}. {brief_clean}"])[0].tolist())

    with get_connection(database_url, register_vec=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO scan_jobs (
                    slug, job_type, title, commissioning_brief, exclusion_rules,
                    metadata_filters, job_config, status, progress_message,
                    requested_by, visibility, share_token, brief_embedding
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s::jsonb, %s::jsonb, %s, %s,
                    %s, %s, %s, %s
                )
                RETURNING id, slug, job_type, title, status, visibility, share_token, created_at;
                """,
                (
                    slug,
                    (job_type or "ai_discovery").strip(),
                    title_clean,
                    brief_clean,
                    exclusion_rules.strip(),
                    json.dumps(metadata_filters or {}),
                    json.dumps(job_config or {}),
                    initial_status,
                    "Awaiting admin approval" if initial_status == "awaiting_approval" else "Queued for worker",
                    requested_by.strip() or "analyst",
                    visibility,
                    share_token,
                    b_vec,
                ),
            )
            job = cur.fetchone()
        conn.commit()
    return dict(job)


def get_scan_job(job_id=None, slug=None, database_url=None):
    if not job_id and not slug:
        raise ValueError("Provide either job_id or slug.")
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            if job_id:
                cur.execute("SELECT * FROM scan_jobs WHERE id = %s;", (job_id,))
            else:
                cur.execute("SELECT * FROM scan_jobs WHERE slug = %s;", (slug,))
            row = cur.fetchone()
            return dict(row) if row else None


def list_scan_jobs(statuses=None, visibility=None, search_text="", job_types=None, limit=50, database_url=None):
    clauses = []
    params = []
    if statuses:
        clauses.append("status = ANY(%s)")
        params.append(list(statuses))
    if job_types:
        clauses.append("job_type = ANY(%s)")
        params.append(list(job_types))
    if visibility:
        clauses.append("visibility = %s")
        params.append(visibility)
    if search_text and search_text.strip():
        clauses.append("(LOWER(title) LIKE %s OR LOWER(commissioning_brief) LIKE %s)")
        pat = f"%{search_text.strip().lower()}%"
        params.extend([pat, pat])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, slug, job_type, title, commissioning_brief, status, progress_pct,
                       progress_message, tokens_used, engines_used, counts_summary,
                       requested_by, visibility, share_token, error_message,
                       created_at, started_at, completed_at
                FROM scan_jobs
                {where_sql}
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                params + [int(limit)],
            )
            return cur.fetchall()


def update_scan_job_progress(
    job_id,
    status=None,
    progress_pct=None,
    progress_message=None,
    tokens_used=None,
    engines_used=None,
    counts_summary=None,
    search_plan=None,
    error_message=None,
    mark_started=False,
    mark_completed=False,
    database_url=None,
):
    sets = []
    params = []

    if status is not None:
        sets.append("status = %s")
        params.append(status)
    if progress_pct is not None:
        sets.append("progress_pct = %s")
        params.append(int(progress_pct))
    if progress_message is not None:
        sets.append("progress_message = %s")
        params.append(str(progress_message))
    if tokens_used is not None:
        sets.append("tokens_used = %s")
        params.append(int(tokens_used))
    if engines_used is not None:
        sets.append("engines_used = %s::jsonb")
        params.append(json.dumps(engines_used))
    if counts_summary is not None:
        sets.append("counts_summary = %s::jsonb")
        params.append(json.dumps(counts_summary))
    if search_plan is not None:
        sets.append("search_plan = %s::jsonb")
        params.append(json.dumps(search_plan))
    if error_message is not None:
        sets.append("error_message = %s")
        params.append(str(error_message))
    if mark_started:
        sets.append("started_at = NOW()")
    if mark_completed:
        sets.append("completed_at = NOW()")

    if not sets:
        return

    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE scan_jobs SET {', '.join(sets)} WHERE id = %s;",
                params + [job_id],
            )
        conn.commit()


# ==========================================
# 4. DOWNLOADABLE ARTIFACTS & GITHUB DISPATCH
# ==========================================
def save_scan_artifact(job_id, artifact_type, filename, mime_type, file_bytes, database_url=None):
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO scan_artifacts (job_id, artifact_type, filename, mime_type, size_bytes, file_bytes)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_id, artifact_type)
                DO UPDATE SET filename = EXCLUDED.filename,
                              mime_type = EXCLUDED.mime_type,
                              size_bytes = EXCLUDED.size_bytes,
                              file_bytes = EXCLUDED.file_bytes,
                              created_at = NOW()
                RETURNING id, filename, size_bytes;
                """,
                (job_id, artifact_type, filename, mime_type, len(file_bytes), file_bytes),
            )
            res = cur.fetchone()
        conn.commit()
    return dict(res)


def list_scan_artifacts(job_id, database_url=None):
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, job_id, artifact_type, filename, mime_type, size_bytes, created_at
                FROM scan_artifacts
                WHERE job_id = %s
                ORDER BY created_at ASC;
                """,
                (job_id,),
            )
            return cur.fetchall()


def get_scan_artifact_bytes(artifact_id, database_url=None):
    with get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT filename, mime_type, file_bytes FROM scan_artifacts WHERE id = %s;",
                (artifact_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "filename": row["filename"],
                "mime_type": row["mime_type"],
                "file_bytes": bytes(row["file_bytes"]),
            }


def trigger_github_worker(
    job_id,
    repo_owner="ruizantonior82-arch",
    repo_name="HorScope",
    github_token=None,
    workflow_file="run_scan.yml",
    ref="main",
):
    token = (github_token or os.environ.get("GITHUB_DISPATCH_TOKEN") or "").strip()
    if not token:
        raise ValueError(
            "Missing GITHUB_DISPATCH_TOKEN (fine-grained GitHub PAT with Actions: Read & Write on HorScope)."
        )

    url = (
        f"https://api.github.com/repos/{repo_owner}/{repo_name}"
        f"/actions/workflows/{workflow_file}/dispatches"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resp = requests.post(
        url,
        headers=headers,
        json={"ref": ref, "inputs": {"job_id": str(job_id)}},
        timeout=20,
    )
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"GitHub Actions dispatch failed (HTTP {resp.status_code}): {resp.text[:400]}")
    return True