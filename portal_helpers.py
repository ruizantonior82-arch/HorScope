# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Cloud Portal Helpers (Zero-PyTorch Runtime)
Handles secrets/BYOK resolution, share-link verification, workbook preview parsing,
and lightweight grounded Q&A over completed Neon scan artifacts.
"""

import hmac
import io
import os
import urllib.parse

import pandas as pd
import streamlit as st

import db_store
import groq_discovery
import llm_client

CHAT_COLUMNS = [
    ("Company name", 90),
    ("Product Name", 90),
    ("AI Decision", 20),
    ("AI Relevance Score", 10),
    ("AI Curation Rationale", 220),
    ("Description", 260),
    ("Regulatory", 120),
    ("Implementation sites", 140),
    ("Evidence", 160),
    ("Care setting", 80),
    ("Clinical Specialty?", 80),
    ("AI?", 20),
    ("Maturity", 60),
    ("Review Sources & Rating", 130),
    ("End-User / Patient Themes", 160),
    ("Clinician / Operational Themes", 160),
]


def get_secret(key, default=""):
    try:
        if key in st.secrets:
            val = st.secrets[key]
            return str(val).strip() if val is not None else default
    except Exception:
        pass
    return (os.environ.get(key) or default).strip()


def resolve_session_api_key(provider):
    """Returns session BYOK key first, then Streamlit Secrets / env var (no cross-provider fallback)."""
    byok_map = {
        "Groq": "byok_groq_key",
        "Gemini": "byok_gemini_key",
        "HuggingFace": "byok_hf_key",
    }
    env_map = {
        "Groq": "GROQ_API_KEY",
        "Gemini": "GEMINI_API_KEY",
        "HuggingFace": "HF_TOKEN",
    }
    sess_key = (st.session_state.get(byok_map.get(provider, "")) or "").strip()
    if sess_key:
        return sess_key

    secret_val = get_secret(env_map.get(provider, ""))
    if secret_val:
        return secret_val
    if provider == "Gemini":
        alt = get_secret("GOOGLE_API_KEY")
        if alt:
            return alt

    raise ValueError(
        f"No API key available for {provider}. Enter your own {provider} key in the sidebar "
        f"(BYOK — kept in browser session memory only)."
    )


def verify_share_access(job, supplied_key):
    if not job:
        return False
    if job.get("visibility") == "public_registry":
        return True
    expected = str(job.get("share_token") or "")
    provided = str(supplied_key or "")
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected, provided)


def verify_admin_passcode(entered_code):
    expected = get_secret("ADMIN_PASSCODE")
    if not expected:
        return False
    return hmac.compare_digest(expected, str(entered_code or "").strip())


def build_share_url(slug, share_token, visibility):
    base = get_secret("PORTAL_BASE_URL").rstrip("/")
    params = {"scan": slug}
    if visibility != "public_registry":
        params["key"] = share_token
    qs = urllib.parse.urlencode(params)
    return f"{base}/?{qs}" if base else f"?{qs}"


def format_ts(dt_val):
    if dt_val is None:
        return "—"
    if hasattr(dt_val, "strftime"):
        return dt_val.strftime("%Y-%m-%d %H:%M UTC")
    return str(dt_val)


def load_excel_sheets_from_artifacts(job_id, database_url=None):
    """Fetches and parses the stored Excel workbook artifact for a completed scan."""
    artifacts = db_store.list_scan_artifacts(job_id=job_id, database_url=database_url)
    xl_art = next((a for a in artifacts if a["artifact_type"] == "excel_workbook"), None)
    if xl_art is None:
        return {}, artifacts

    blob = db_store.get_scan_artifact_bytes(xl_art["id"], database_url=database_url)
    if not blob:
        return {}, artifacts

    xl = pd.ExcelFile(io.BytesIO(blob["file_bytes"]))
    sheets = {}
    for sname in xl.sheet_names:
        df = xl.parse(sname)
        df.columns = [str(c).strip() for c in df.columns]
        sheets[sname] = df
    return sheets, artifacts


def _format_sheet_for_chat(df, sheet_name, max_rows=35):
    if df is None or df.empty:
        return f"Sheet '{sheet_name}' has 0 rows."

    lines = [f"SHEET: {sheet_name} (Showing {min(len(df), max_rows)} of {len(df)} total rows)"]
    for idx, row in df.head(max_rows).iterrows():
        parts = [f"Row {idx + 2}"]
        for col, cap in CHAT_COLUMNS:
            if col not in df.columns:
                continue
            val = row[col]
            if pd.isna(val):
                continue
            s = groq_discovery.sanitize_text_for_api(str(val).strip())
            if not s or s.lower() == "nan":
                continue
            if len(s) > cap:
                s = s[: cap - 3] + "..."
            parts.append(f"{col}: {s}")
        lines.append("- " + " | ".join(parts))
    return "\n".join(lines)


def answer_portal_scan_question(
    job,
    sheets,
    history,
    question,
    provider,
    model,
    api_key,
):
    """Grounded zero-PyTorch Q&A over a completed scan workbook stored in Neon."""
    primary_name = "Curated_Shortlist" if "Curated_Shortlist" in sheets else next(iter(sheets.keys()), "")
    primary_df = sheets.get(primary_name)
    borderline_df = sheets.get("Borderline_Review")
    plan_df = sheets.get("Search_Plan")

    context_blocks = [
        f"SCAN TITLE: {job['title']}",
        f"COMMISSIONING BRIEF: {groq_discovery.sanitize_text_for_api(job['commissioning_brief'])}",
        f"COUNTS SUMMARY: {job.get('counts_summary') or {}}",
        _format_sheet_for_chat(primary_df, primary_name, max_rows=35),
    ]

    if borderline_df is not None and not borderline_df.empty:
        context_blocks.append(_format_sheet_for_chat(borderline_df, "Borderline_Review", max_rows=15))

    if plan_df is not None and not plan_df.empty:
        plan_lines = []
        for _, r in plan_df.head(20).iterrows():
            plan_lines.append(f"- {r.get('Category', '')}: {r.get('Detail', '')}")
        context_blocks.append("SEARCH PLAN:\n" + "\n".join(plan_lines))

    recent_turns = []
    for turn in (history or [])[-8:]:
        role_lbl = "ANALYST" if turn["role"] == "user" else "ASSISTANT"
        recent_turns.append(f"{role_lbl}: {turn['content'][:800]}")

    system_prompt = (
        "You are the HorScope Scan Assistant for NHS healthcare analysts and commissioners. "
        "Answer strictly from the supplied scan workbook rows, counts, and search plan. "
        "Cite exact rows as [Scan: <Sheet> Row <X> - <Company Name>]. "
        "Write concisely in British English and explicitly flag any missing data or evidence gaps."
    )

    prompt = "\n\n".join(context_blocks)
    if recent_turns:
        prompt += "\n\nRECENT CONVERSATION:\n" + "\n".join(recent_turns)
    prompt += f"\n\nCURRENT QUESTION:\n{groq_discovery.sanitize_text_for_api(question)}"

    return llm_client.generate_text(
        provider=provider,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        temperature=0.1,
        api_key=api_key,
        max_output_tokens=1400,
    )