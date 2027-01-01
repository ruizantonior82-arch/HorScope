# -*- coding: utf-8 -*-
"""
HorScope Cloud Portal - Core Scan & Analysis Tools
Restores Scorpio (Classic + AI Discovery), Cancer (Gap Filler / Inverse Search),
Libra (Company Ranking & Maturity Scoring), and Sagittarius (Theme Analysis & Clustering).
"""

import io

import pandas as pd
import streamlit as st

import db_store
import portal_helpers
import workspace_store

STANDARD_COLUMNS = (
    "Company name,Product Name,Description,Implementation sites,Case-studies,"
    "Benefits,Impact,AI?,Evidence,Regulatory,Maturity,Interoperability,"
    "Care setting,Clinical Specialty?,Costs"
)


def _llm_routing_from_session():
    return {
        "reasoning_provider": st.session_state.get("portal_reasoning_provider", "Groq"),
        "reasoning_model": st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b"),
        "fast_provider": st.session_state.get("portal_fast_provider", "Groq"),
        "fast_model": st.session_state.get("portal_fast_model", "openai/gpt-oss-20b"),
        "web_provider": st.session_state.get("portal_web_provider", "Groq"),
        "web_model": st.session_state.get("portal_web_model", "openai/gpt-oss-120b"),
    }


def _queue_and_optionally_dispatch(
    job_type,
    title,
    brief,
    job_config,
    is_admin,
    database_url,
    exclusion_rules="",
    metadata_filters=None,
    visibility="link_only",
    requested_by="analyst",
    dispatch_now=True,
    uploaded_inputs=None,
):
    initial_status = "queued" if is_admin else "awaiting_approval"
    created = db_store.create_scan_job(
        title=title,
        commissioning_brief=brief,
        exclusion_rules=exclusion_rules,
        metadata_filters=metadata_filters or {},
        job_config=job_config,
        requested_by=requested_by,
        visibility=visibility,
        initial_status=initial_status,
        job_type=job_type,
        database_url=database_url,
    )
    jid = str(created["id"])

    for fname, raw_bytes in (uploaded_inputs or []):
        workspace_store.upsert_asset(
            asset_group="job_input",
            filename=f"{jid}/{fname}",
            file_bytes=raw_bytes,
            updated_by=requested_by,
            database_url=database_url,
        )

    if is_admin and dispatch_now:
        gh_token = portal_helpers.get_secret("GITHUB_DISPATCH_TOKEN")
        db_store.trigger_github_worker(job_id=jid, github_token=gh_token)
        st.success(f"Queued and dispatched '{created['title']}' ({job_type}) to GitHub Actions.")
    else:
        st.success(f"Queued '{created['title']}' ({job_type}) with status: {initial_status}.")
    return created


def _select_input_workbook(key_prefix, database_url):
    """Lets user pick either a completed Registry scan workbook or upload an .xlsx file."""
    src_mode = st.radio(
        "Workbook Source",
        ["Completed Registry Scan", "Upload Excel Workbook (.xlsx)"],
        horizontal=True,
        key=f"{key_prefix}_src_mode",
    )
    if src_mode == "Completed Registry Scan":
        completed = db_store.list_scan_jobs(
            statuses=["completed", "partial_checkpoint"],
            limit=40,
            database_url=database_url,
        )
        if not completed:
            st.warning("No completed scans found in the Registry yet.")
            return None, None, []
        opts = {f"{j['title']} ({j['slug']}) [{j.get('job_type', 'scan')}]": j for j in completed}
        chosen_lbl = st.selectbox("Select Registry Scan", list(opts.keys()), key=f"{key_prefix}_reg_sel")
        chosen_job = opts[chosen_lbl]
        sheets, _ = portal_helpers.load_excel_sheets_from_artifacts(str(chosen_job["id"]), database_url=database_url)
        cols = []
        if sheets:
            first_sheet = "Curated_Shortlist" if "Curated_Shortlist" in sheets else next(iter(sheets.keys()))
            cols = list(sheets[first_sheet].columns)
        return str(chosen_job["id"]), None, cols

    up = st.file_uploader("Upload Target Excel Workbook", type=["xlsx"], key=f"{key_prefix}_up_xlsx")
    if up is None:
        return None, None, []
    raw = up.getvalue()
    xl = pd.ExcelFile(io.BytesIO(raw))
    first_sheet = "Curated_Shortlist" if "Curated_Shortlist" in xl.sheet_names else xl.sheet_names[0]
    df_head = xl.parse(first_sheet, nrows=5)
    return None, (up.name, raw), [str(c).strip() for c in df_head.columns]


# ==========================================
# 1. SCORPIO (CLASSIC & AI DISCOVERY SCAN)
# ==========================================
def render_scorpio_page(database_url, is_admin):
    st.header("Scorpio — Company Finder & AI Discovery Scan")
    st.caption(
        "Runs your exact dual-embedding (`all-MiniLM-L6-v2` + `trained_model`), Clinical BM25, "
        "Cross-Encoder reranking, and optional AI Curation + Live Web Discovery + Pass 2 Expansion on GitHub Actions."
    )

    with st.container(border=True):
        mode_ai = st.toggle("Enable AI Discovery & Multi-Query Curation (`run_ai_discovery_scan`)", value=True)
        title = st.text_input("Scan Title", key="sc_title")
        query = st.text_area("Commissioning Brief / Query Description", height=115, key="sc_query")
        exclusions = st.text_input("Mandatory Exclusion Rules (AI Discovery)", key="sc_excl", disabled=not mode_ai)

        if st.button("Check Registry for Similar Scans", key="sc_dup_btn"):
            if not query.strip():
                st.warning("Enter a commissioning brief first.")
            else:
                matches = db_store.find_similar_scans(f"{title}. {query}", threshold=0.80, limit=3, database_url=database_url)
                if matches:
                    st.warning("Similar completed scan(s) already exist in the Registry:")
                    for m in matches:
                        st.markdown(f"- **{m['title']}** ({float(m['similarity'])*100:.0f}% match | `{m['slug']}`)")
                else:
                    st.success("No overlapping scan found.")

        c1, c2, c3, c4 = st.columns(4)
        top_n = c1.number_input("Top N Shortlist", min_value=5, max_value=200, value=20, key="sc_topn")
        pool_size = c2.number_input("Candidate Pool Size", min_value=15, max_value=200, value=45, disabled=not mode_ai, key="sc_pool")
        batch_size = c3.number_input("Curation Batch Size", min_value=3, max_value=25, value=10, disabled=not mode_ai, key="sc_batch")
        filename = c4.text_input("Output Filename (.xlsx)", placeholder="auto-generated if blank", key="sc_fname")

        st.markdown("**Metadata Pre-Filters**")
        m1, m2, m3, m4 = st.columns(4)
        f_ai = m1.checkbox("AI? = Yes Only", key="sc_fai")
        f_reg = m2.checkbox("Regulatory Present", key="sc_freg")
        f_care = m3.text_input("Care Setting Filter", key="sc_fcare")
        f_spec = m4.text_input("Clinical Specialty Filter", key="sc_fspec")

        st.markdown("**Pipeline Options**")
        o1, o2, o3, o4, o5 = st.columns(5)
        opt_cluster = o1.checkbox("HDBSCAN Clustering", value=True, key="sc_cluster")
        opt_dedup = o2.checkbox("Deduplicate", value=True, key="sc_dedup")
        opt_hiacc = o3.checkbox("High Accuracy (Cross-Encoder)", value=True, key="sc_hiacc")
        opt_gaps = o4.checkbox("Add Copilot Gap Prompts", value=False, key="sc_gaps")
        opt_miss = o5.checkbox("Highlight Missing Cells", value=True, key="sc_miss")

        w1, w2 = st.columns(2)
        opt_web = w1.checkbox("Live Web Discovery", value=False, disabled=not mode_ai, key="sc_web")
        opt_pass2 = w2.checkbox("Pass 2 Winner Expansion", value=False, disabled=not mode_ai, key="sc_pass2")

        cols_str = st.text_input("Output Columns (comma-separated)", value=STANDARD_COLUMNS, key="sc_cols")

        v1, v2, v3 = st.columns([1.5, 1.5, 1.5])
        vis = v1.selectbox("Visibility", ["link_only", "public_registry", "private"], key="sc_vis")
        req_by = v2.text_input("Requested By", value="analyst", key="sc_reqby")
        dispatch_now = v3.checkbox("Dispatch to Worker Immediately", value=True, disabled=not is_admin, key="sc_disp")

        if st.button("Launch Scorpio Scan", type="primary", key="sc_run_btn"):
            if not title.strip() or not query.strip():
                st.error("Both Scan Title and Commissioning Brief are required.")
                return
            job_type = "ai_discovery" if mode_ai else "scorpio"
            cfg = _llm_routing_from_session()
            cfg.update(
                {
                    "query": query.strip(),
                    "top_n": str(int(top_n)),
                    "clustering": bool(opt_cluster),
                    "deduplicate": bool(opt_dedup),
                    "high_accuracy": bool(opt_hiacc),
                    "fill_gaps": bool(opt_gaps),
                    "highlight_missing": bool(opt_miss),
                    "filename": filename.strip() if filename.strip() else "",
                    "columns": cols_str.strip(),
                    "pool_size": str(int(pool_size)),
                    "batch_size": str(int(batch_size)),
                    "exclusion_rules": exclusions.strip(),
                    "enable_web_discovery": bool(opt_web),
                    "enable_pass2_expansion": bool(opt_pass2),
                    "metadata_filters": {
                        "ai_only": bool(f_ai),
                        "regulatory_present": bool(f_reg),
                        "care_setting": f_care.strip(),
                        "specialty": f_spec.strip(),
                    },
                }
            )
            try:
                _queue_and_optionally_dispatch(
                    job_type=job_type,
                    title=title.strip(),
                    brief=query.strip(),
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    exclusion_rules=exclusions.strip(),
                    metadata_filters=cfg["metadata_filters"],
                    visibility=vis,
                    requested_by=req_by,
                    dispatch_now=dispatch_now,
                )
            except Exception as exc:
                st.error(str(exc))


# ==========================================
# 2. CANCER (GAP FILLER / INVERSE SEARCH)
# ==========================================
def render_cancer_page(database_url, is_admin):
    st.header("Cancer — Gap Filler / Inverse Search")
    st.caption(
        "Backfills blank cells in a target scan workbook using fuzzy company matching against the Neon shared pool (`backend.run_gap_filler`)."
    )

    with st.container(border=True):
        source_job_id, uploaded_file, _ = _select_input_workbook("ca", database_url)

        c1, c2, c3 = st.columns(3)
        thresh = c1.number_input("Fuzzy Match Threshold", min_value=50, max_value=100, value=90, key="ca_thresh")
        highlight = c2.checkbox("Highlight Filled Cells", value=True, key="ca_high")
        remove_prompts = c3.checkbox("Clear Copilot Prompts on Fill", value=False, key="ca_rem")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="Gap Filler Run", key="ca_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="ca_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="ca_disp")

        if st.button("Run Cancer Gap Filler", type="primary", key="ca_run_btn"):
            if not source_job_id and not uploaded_file:
                st.error("Select a Registry scan or upload an Excel workbook first.")
                return
            cfg = {
                "source_job_id": source_job_id or "",
                "target_file": uploaded_file[0] if uploaded_file else "",
                "threshold": str(int(thresh)),
                "highlight": bool(highlight),
                "remove_prompts": bool(remove_prompts),
            }
            try:
                _queue_and_optionally_dispatch(
                    job_type="cancer",
                    title=title.strip() or "Gap Filler Run",
                    brief=f"Gap filler inverse search (threshold={thresh}) on {uploaded_file[0] if uploaded_file else source_job_id}",
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                    uploaded_inputs=[uploaded_file] if uploaded_file else None,
                )
            except Exception as exc:
                st.error(str(exc))


# ==========================================
# 3. LIBRA (COMPANY RANKING & MATURITY SCORING)
# ==========================================
def render_libra_page(database_url, is_admin):
    st.header("Libra — Company Ranking & Maturity Scoring")
    st.caption(
        "Scores and ranks companies in a scan workbook against Maturity Scoring Criteria (`backend.run_company_rank`)."
    )

    with st.container(border=True):
        source_job_id, uploaded_scan, _ = _select_input_workbook("li", database_url)

        ref_assets = workspace_store.list_assets(asset_group="data_ref", database_url=database_url)
        ref_xlsx = [a["filename"] for a in ref_assets if a["filename"].lower().endswith(".xlsx")]
        default_crit = "Maturity Scoring Criteria.xlsx"

        c1, c2 = st.columns(2)
        crit_mode = c1.radio(
            "Criteria File Source",
            ["Synced Workspace Criteria", "Upload Custom Criteria (.xlsx)"],
            horizontal=True,
            key="li_crit_mode",
        )
        uploaded_crit = None
        if crit_mode == "Synced Workspace Criteria":
            choices = ref_xlsx if ref_xlsx else [default_crit]
            idx = choices.index(default_crit) if default_crit in choices else 0
            criteria_file = c1.selectbox("Criteria Workbook", choices, index=idx, key="li_crit_sel")
        else:
            up_c = c1.file_uploader("Upload Criteria (.xlsx)", type=["xlsx"], key="li_crit_up")
            if up_c is not None:
                uploaded_crit = (up_c.name, up_c.getvalue())
                criteria_file = up_c.name
            else:
                criteria_file = ""

        rank_mode = c2.selectbox("Ranking Mode", ["Score Companies", "Alphabetical"], key="li_mode")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="Libra Maturity Ranking", key="li_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="li_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="li_disp")

        if st.button("Run Libra Ranking", type="primary", key="li_run_btn"):
            if not source_job_id and not uploaded_scan:
                st.error("Select a Registry scan or upload a scan workbook first.")
                return
            if rank_mode == "Score Companies" and not criteria_file:
                st.error("Select or upload a Maturity Scoring Criteria workbook.")
                return
            cfg = {
                "source_job_id": source_job_id or "",
                "scan_file": uploaded_scan[0] if uploaded_scan else "",
                "criteria_file": criteria_file,
                "mode": rank_mode,
            }
            uploads = []
            if uploaded_scan:
                uploads.append(uploaded_scan)
            if uploaded_crit:
                uploads.append(uploaded_crit)
            try:
                _queue_and_optionally_dispatch(
                    job_type="libra",
                    title=title.strip() or "Libra Maturity Ranking",
                    brief=f"Libra ranking ({rank_mode}) using {criteria_file}",
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                    uploaded_inputs=uploads,
                )
            except Exception as exc:
                st.error(str(exc))


# ==========================================
# 4. SAGITTARIUS (THEME ANALYSIS & CLUSTERING)
# ==========================================
def render_sagittarius_page(database_url, is_admin):
    st.header("Sagittarius — Thematic Tagging & Clustering")
    st.caption(
        "Runs Custom Tagging, Fixed NMF, Smart Clustering, or Smart Advanced UMAP/HDBSCAN clustering (`backend.run_theme_analysis`)."
    )

    with st.container(border=True):
        source_job_id, uploaded_scan, detected_cols = _select_input_workbook("sa", database_url)

        c1, c2 = st.columns([2, 1])
        method_lbl = c1.selectbox(
            "Method",
            [
                "1. Custom Tagging",
                "2. Fixed NMF",
                "3. Smart Clustering",
                "4. Smart Advanced",
            ],
            index=2,
            key="sa_method",
        )
        n_tags = c2.number_input("N Tags (Method 2)", min_value=2, max_value=30, value=5, key="sa_ntags")

        if detected_cols:
            default_sel = [c for c in ("Description", "Benefits", "Impact", "Product Name") if c in detected_cols]
            selected_cols = st.multiselect("Text Columns to Analyse", detected_cols, default=default_sel, key="sa_cols_ms")
            cols_str = ",".join(selected_cols)
        else:
            cols_str = st.text_input("Text Columns (comma-separated)", value="Description,Benefits", key="sa_cols_txt")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="Sagittarius Theme Clustering", key="sa_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="sa_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="sa_disp")

        if st.button("Run Sagittarius Theme Analysis", type="primary", key="sa_run_btn"):
            if not source_job_id and not uploaded_scan:
                st.error("Select a Registry scan or upload a workbook first.")
                return
            if not cols_str.strip():
                st.error("Select at least one text column to analyse.")
                return
            cfg = {
                "source_job_id": source_job_id or "",
                "filename": uploaded_scan[0] if uploaded_scan else "",
                "columns": cols_str.strip(),
                "n_tags": str(int(n_tags)),
                "method": method_lbl.split(".")[0],
            }
            try:
                _queue_and_optionally_dispatch(
                    job_type="sagittarius",
                    title=title.strip() or "Sagittarius Theme Clustering",
                    brief=f"Sagittarius {method_lbl} on columns [{cols_str}]",
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                    uploaded_inputs=[uploaded_scan] if uploaded_scan else None,
                )
            except Exception as exc:
                st.error(str(exc))