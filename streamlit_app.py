# -*- coding: utf-8 -*-
"""
HorScope - $0/Month Cloud Intelligence Portal (Streamlit Community Cloud + Neon + GitHub Actions)
"""

import io
import json
import os

import pandas as pd
import streamlit as st

import db_store
import llm_client
import portal_helpers
import proactive_radar
import transcript_scanner
from portal_pages import core_tools, reports_and_reviews, agents_and_prompts

st.set_page_config(
    page_title="HorScope | Market Intelligence Portal",
    page_icon="🔭",
    layout="wide",
    initial_sidebar_state="expanded",
)

# --- CUSTOM STYLING (DARK SLATE/SKY + FLOATING CHAT POPOVER) ---
st.markdown(
    """
    <style>
    .stApp { background-color: #0B1120; color: #F8FAFC; }
    section[data-testid="stSidebar"] { background-color: #111827; border-right: 1px solid #334155; }
    div[data-testid="stMetric"] {
        background-color: #1E293B; border: 1px solid #334155;
        border-radius: 10px; padding: 12px 16px;
    }
    .status-badge {
        display: inline-block; padding: 3px 10px; border-radius: 12px;
        font-size: 0.78rem; font-weight: 600;
    }
    .badge-completed { background: #064E3B; color: #34D399; border: 1px solid #059669; }
    .badge-running { background: #0C4A6E; color: #38BDF8; border: 1px solid #0284C7; }
    .badge-queued { background: #451A03; color: #FBBF24; border: 1px solid #D97706; }
    .badge-partial { background: #4C1D95; color: #C4B5FD; border: 1px solid #7C3AED; }
    .badge-failed { background: #7F1D1D; color: #FCA5A5; border: 1px solid #DC2626; }
    .st-key-floating_chat_fab {
        position: fixed; bottom: 24px; right: 24px; z-index: 9999; width: auto !important;
    }
    .st-key-floating_chat_fab button {
        background-color: #0284C7 !important; color: #F8FAFC !important;
        border: 2px solid #38BDF8 !important; border-radius: 24px !important;
        padding: 0.55rem 1.25rem !important; font-weight: 700 !important;
        box-shadow: 0 8px 24px rgba(2, 132, 199, 0.45) !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _badge_html(status):
    cls_map = {
        "completed": "badge-completed",
        "running": "badge-running",
        "queued": "badge-queued",
        "awaiting_approval": "badge-queued",
        "partial_checkpoint": "badge-partial",
        "failed": "badge-failed",
    }
    css_cls = cls_map.get(status, "badge-queued")
    label = str(status).replace("_", " ").upper()
    return f'<span class="status-badge {css_cls}">{label}</span>'


def _render_download_buttons(artifacts, key_prefix, database_url):
    if not artifacts:
        st.info("No downloadable artifacts saved for this scan yet.")
        return
    label_map = {
        "excel_workbook": "Download Excel Workbook (.xlsx)",
        "docx_briefing": "Download Executive Briefing (.docx)",
        "pptx_deck": "Download Playback Deck (.pptx)",
    }
    cols = st.columns(len(artifacts))
    for idx, art in enumerate(artifacts):
        blob = db_store.get_scan_artifact_bytes(art["id"], database_url=database_url)
        if not blob:
            continue
        size_kb = max(1, int(art["size_bytes"] / 1024))
        btn_label = f"{label_map.get(art['artifact_type'], art['filename'])} ({size_kb} KB)"
        with cols[idx]:
            st.download_button(
                label=btn_label,
                data=blob["file_bytes"],
                file_name=blob["filename"],
                mime=blob["mime_type"],
                use_container_width=True,
                key=f"{key_prefix}_dl_{art['id']}",
            )


# ==========================================
# SHAREABLE CLIENT DELIVERY VIEW (?scan=...)
# ==========================================
def render_client_delivery_page(slug, supplied_key, database_url):
    job = db_store.get_scan_job(slug=slug, database_url=database_url)
    if not job or not portal_helpers.verify_share_access(job, supplied_key):
        st.error("This scan link is invalid, private, or missing its required access key.")
        if st.button("Open HorScope Portal"):
            st.query_params.clear()
            st.rerun()
        return

    st.markdown("##### HORIZON SCANNER INTELLIGENCE DELIVERY")
    st.title(job["title"])
    st.markdown(
        f"{_badge_html(job['status'])} &nbsp;&nbsp; **Completed:** {portal_helpers.format_ts(job.get('completed_at'))} "
        f"&nbsp;&nbsp;|&nbsp;&nbsp; **Scan ID:** `{job['slug']}`",
        unsafe_allow_html=True,
    )
    st.divider()

    counts = job.get("counts_summary") or {}
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Included Shortlist", counts.get("included", 0))
    c2.metric("Borderline Review", counts.get("borderline", 0))
    c3.metric("Live Web Discovered", counts.get("web_discovered", 0))
    c4.metric("Reviews Audited", counts.get("reviews_enriched", 0))

    st.subheader("Commissioning Brief")
    st.write(job["commissioning_brief"])

    plan = job.get("search_plan") or {}
    if plan.get("inclusion_criteria") or plan.get("exclusion_criteria"):
        pc1, pc2 = st.columns(2)
        with pc1:
            st.markdown("**Inclusion Criteria**")
            for item in plan.get("inclusion_criteria", []):
                st.markdown(f"- {item}")
        with pc2:
            st.markdown("**Exclusion Criteria**")
            for item in plan.get("exclusion_criteria", []):
                st.markdown(f"- {item}")

    st.subheader("Download Deliverable Pack")
    sheets, artifacts = portal_helpers.load_excel_sheets_from_artifacts(
        str(job["id"]), database_url=database_url
    )
    _render_download_buttons(artifacts, key_prefix="client_view", database_url=database_url)

    st.subheader("Curated Innovation Shortlist")
    if sheets:
        tab_names = [s for s in ("Curated_Shortlist", "Borderline_Review", "Search_Plan") if s in sheets]
        if not tab_names:
            tab_names = list(sheets.keys())
        ui_tabs = st.tabs(tab_names)
        for t_idx, sname in enumerate(tab_names):
            with ui_tabs[t_idx]:
                df_view = sheets[sname]
                search_q = st.text_input(
                    f"Filter {sname}",
                    key=f"client_filter_{sname}",
                    placeholder="Filter by company, keyword, regulatory status, or NHS site...",
                )
                if search_q.strip():
                    mask = df_view.astype(str).apply(
                        lambda col: col.str.contains(search_q.strip(), case=False, na=False, regex=False)
                    ).any(axis=1)
                    df_view = df_view[mask]
                st.dataframe(df_view, use_container_width=True, hide_index=True)
    else:
        st.info("Scan workbook preview will appear once the scan completes.")

    st.divider()
    if st.button("Open Full HorScope Portal"):
        st.query_params.clear()
        st.rerun()


# ==========================================
# FLOATING WEB CHAT POPOVER
# ==========================================
def render_floating_chat_bubble(database_url):
    with st.container(key="floating_chat_fab"):
        with st.popover("💬  Ask AI", use_container_width=False):
            st.markdown("#### 💬 Quick Scan Assistant")
            completed = db_store.list_scan_jobs(
                statuses=["completed", "partial_checkpoint"],
                limit=25,
                database_url=database_url,
            )
            if not completed:
                st.info("No completed scans in the Registry yet. Queue a scan first.")
                return

            options = {f"{j['title']} ({j['slug']})": j for j in completed}
            selected_lbl = st.selectbox(
                "Active Scan",
                options=list(options.keys()),
                key="fab_scan_select",
            )
            active_job = options[selected_lbl]
            job_id_str = str(active_job["id"])

            if st.session_state.get("fab_loaded_job_id") != job_id_str:
                sheets, _ = portal_helpers.load_excel_sheets_from_artifacts(
                    job_id_str, database_url=database_url
                )
                st.session_state["fab_loaded_job_id"] = job_id_str
                st.session_state["fab_loaded_sheets"] = sheets
                st.session_state["fab_history"] = []

            sheets = st.session_state.get("fab_loaded_sheets") or {}
            history = st.session_state.setdefault("fab_history", [])

            chat_box = st.container(height=280)
            with chat_box:
                if not history:
                    st.caption(
                        "Ask about shortlisted counts, regulatory gaps, NHS sites, or vendor comparisons "
                        "for the selected scan."
                    )
                for turn in history:
                    with st.chat_message(turn["role"]):
                        st.markdown(turn["content"])

            q_col, b_col = st.columns([4, 1])
            user_q = q_col.text_input(
                "Question",
                label_visibility="collapsed",
                placeholder="Ask about this scan...",
                key="fab_question_input",
            )
            ask_clicked = b_col.button("Send", type="primary", key="fab_send_btn", use_container_width=True)

            if ask_clicked and user_q.strip():
                provider = st.session_state.get("portal_reasoning_provider", "Groq")
                model = st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b")
                try:
                    api_key = portal_helpers.resolve_session_api_key(provider)
                    with st.spinner(f"Querying {provider} / {model}..."):
                        ans = portal_helpers.answer_portal_scan_question(
                            job=active_job,
                            sheets=sheets,
                            history=history,
                            question=user_q.strip(),
                            provider=provider,
                            model=model,
                            api_key=api_key,
                        )
                    history.append({"role": "user", "content": user_q.strip()})
                    history.append({"role": "assistant", "content": ans})
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

            if history and st.button("Clear Chat", key="fab_clear_btn"):
                st.session_state["fab_history"] = []
                st.rerun()


# ==========================================
# PORTAL PAGES
# ==========================================
def page_registry(database_url, is_admin):
    st.header("Scan Registry & Download Centre")
    st.caption("Browse completed horizon scans, preview shortlisted innovations, download full client packs, or copy direct delivery links.")

    f1, f2, f3 = st.columns([3, 1.5, 1])
    search_q = f1.text_input("Search Registry", placeholder="Search by title, pathway, or keyword...")
    vis_filter = f2.selectbox(
        "Visibility",
        ["All Accessible", "public_registry", "link_only", "private"],
        disabled=not is_admin,
        help="Non-admin visitors see Public Registry scans only. Unlock Admin in the sidebar to view link-only and private scans.",
    )
    if f3.button("Refresh", use_container_width=True):
        st.rerun()

    target_vis = None if (is_admin and vis_filter == "All Accessible") else (
        vis_filter if is_admin else "public_registry"
    )
    jobs = db_store.list_scan_jobs(
        statuses=["completed", "partial_checkpoint"],
        visibility=target_vis,
        search_text=search_q,
        limit=50,
        database_url=database_url,
    )

    if not jobs:
        st.info("No completed scans match your filter yet. Submit a scan in the **Scan Queue** tab.")
        return

    for job in jobs:
        counts = job.get("counts_summary") or {}
        job_id_str = str(job["id"])
        header_line = (
            f"**{job['title']}** — {counts.get('included', 0)} Included | "
            f"{counts.get('borderline', 0)} Borderline | {portal_helpers.format_ts(job.get('completed_at'))}"
        )
        with st.expander(header_line, expanded=False):
            st.markdown(
                f"{_badge_html(job['status'])} &nbsp; **Visibility:** `{job['visibility']}` "
                f"&nbsp;|&nbsp; **Tokens:** {int(job.get('tokens_used') or 0):,} "
                f"&nbsp;|&nbsp; **Requested by:** {job.get('requested_by', 'analyst')}",
                unsafe_allow_html=True,
            )
            st.write(job["commissioning_brief"])

            share_url = portal_helpers.build_share_url(
                job["slug"], job["share_token"], job["visibility"]
            )
            st.markdown("**Direct Shareable Delivery Link:**")
            st.code(share_url, language="text")

            meta_artifacts = db_store.list_scan_artifacts(job_id=job_id_str, database_url=database_url)
            if meta_artifacts:
                art_summary = " | ".join(
                    f"`{a['filename']}` ({max(1, int(a['size_bytes'] / 1024))} KB)" for a in meta_artifacts
                )
                st.caption(f"Stored deliverables: {art_summary}")

            is_loaded = st.session_state.get("active_registry_job_id") == job_id_str
            if not is_loaded:
                if st.button("Load Downloads & Workbook Preview", key=f"load_reg_{job_id_str}", type="primary"):
                    sheets, artifacts = portal_helpers.load_excel_sheets_from_artifacts(
                        job_id_str, database_url=database_url
                    )
                    st.session_state["active_registry_job_id"] = job_id_str
                    st.session_state["active_registry_sheets"] = sheets
                    st.session_state["active_registry_artifacts"] = artifacts
                    st.rerun()
            else:
                sheets = st.session_state.get("active_registry_sheets") or {}
                artifacts = st.session_state.get("active_registry_artifacts") or meta_artifacts
                _render_download_buttons(artifacts, key_prefix=f"reg_{job_id_str}", database_url=database_url)

                if sheets:
                    sheet_names = list(sheets.keys())
                    default_s_idx = sheet_names.index("Curated_Shortlist") if "Curated_Shortlist" in sheet_names else 0
                    chosen_sheet = st.selectbox(
                        "Preview Sheet",
                        sheet_names,
                        index=default_s_idx,
                        key=f"reg_sheet_sel_{job_id_str}",
                    )
                    df_preview = sheets[chosen_sheet]
                    st.dataframe(df_preview, use_container_width=True, hide_index=True)

                    if is_admin and not df_preview.empty:
                        if st.button(
                            f"Commit '{chosen_sheet}' Findings to Shared Neon Pool (PII-Scrubbed)",
                            key=f"commit_pool_{job_id_str}",
                        ):
                            try:
                                res = db_store.ingest_dataframe_to_pool(
                                    df=df_preview,
                                    filename=f"registry_commit_{job['slug']}_{chosen_sheet}.xlsx",
                                    uploaded_by="registry_commit",
                                    visibility="shared_pool",
                                    database_url=database_url,
                                )
                                pii_txt = ", ".join(res["pii_columns_dropped"]) if res["pii_columns_dropped"] else "None"
                                st.success(
                                    f"Committed to Neon pool: +{res['rows_inserted']} new | "
                                    f"{res['rows_merged']} merged | {res['rows_skipped']} skipped | PII dropped: {pii_txt}"
                                )
                            except Exception as exc:
                                st.error(str(exc))

            if is_admin:
                st.divider()
                ac1, ac2 = st.columns([2, 1])
                new_vis = ac1.selectbox(
                    "Change Visibility",
                    ["public_registry", "link_only", "private"],
                    index=["public_registry", "link_only", "private"].index(job["visibility"]),
                    key=f"vis_sel_{job_id_str}",
                )
                if ac2.button("Update Visibility", key=f"vis_btn_{job_id_str}", use_container_width=True):
                    with db_store.get_connection(database_url, register_vec=False) as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE scan_jobs SET visibility = %s WHERE id = %s;",
                                (new_vis, job_id_str),
                            )
                        conn.commit()
                    st.success(f"Visibility updated to {new_vis}.")
                    st.rerun()


def page_queue(database_url, is_admin):
    st.header("Scan Queue & Async Request Dispatcher")
    st.caption(
        "Queued scans run asynchronously on GitHub Actions (7 GB RAM) using your full dual-embedding + "
        "Clinical BM25 + Cross-Encoder pipeline, then save downloadable .xlsx/.docx/.pptx packs back to Neon."
    )

    with st.container(border=True):
        st.subheader("Submit New Horizon Scan Request")
        q_title = st.text_input("Scan Title", placeholder="Concise scan title (e.g., T1D Clinical Risk Stratification)")
        q_brief = st.text_area(
            "Commissioning Brief",
            height=110,
            placeholder="Describe the clinical pathway, target users, operational bottleneck, and desired capabilities...",
        )

        # Semantic Duplicate Check before spending queue tokens
        if st.button("Check Registry for Similar Scans First"):
            if not q_brief.strip():
                st.warning("Enter a commissioning brief above first.")
            else:
                matches = db_store.find_similar_scans(
                    f"{q_title}. {q_brief}", threshold=0.80, limit=3, database_url=database_url
                )
                if matches:
                    st.warning("Closely related scan(s) already exist in the Registry:")
                    for m in matches:
                        sim_pct = float(m["similarity"]) * 100.0
                        st.markdown(
                            f"- **{m['title']}** ({sim_pct:.0f}% match | `{m['slug']}` | "
                            f"Completed {portal_helpers.format_ts(m.get('completed_at'))})"
                        )
                else:
                    st.success("No overlapping scan found in the Registry. Safe to queue.")

        c1, c2, c3, c4 = st.columns(4)
        q_top_n = c1.number_input("Top N Shortlist", min_value=5, max_value=50, value=20)
        q_pool = c2.number_input("Candidate Pool", min_value=15, max_value=100, value=45)
        q_care = c3.text_input("Care Setting Filter (Optional)")
        q_spec = c4.text_input("Specialty Filter (Optional)")

        q_excl = st.text_input("Mandatory Exclusion Rules (Optional)")
        q_req_by = st.text_input("Requested By", value=st.session_state.get("user_display_name", "analyst"))

        o1, o2, o3, o4, o5 = st.columns(5)
        q_ai_only = o1.checkbox("AI? = Yes Only", value=False)
        q_reg_only = o2.checkbox("Regulatory Present", value=False)
        q_web = o3.checkbox("Live Web Discovery", value=False)
        q_pass2 = o4.checkbox("Pass 2 Expansion", value=False)
        q_reviews = o5.checkbox("Audit User Reviews", value=False)

        v_col, s_col = st.columns([1.5, 2])
        q_vis = v_col.selectbox("Delivery Visibility", ["link_only", "public_registry", "private"])
        dispatch_now = False
        if is_admin:
            dispatch_now = s_col.checkbox("Dispatch to GitHub Actions Worker immediately", value=True)

        if st.button("Add Scan to Queue", type="primary"):
            if not q_title.strip() or not q_brief.strip():
                st.error("Both Scan Title and Commissioning Brief are required.")
            else:
                initial_status = "queued" if is_admin else "awaiting_approval"
                job_cfg = {
                    "top_n": int(q_top_n),
                    "pool_size": int(q_pool),
                    "batch_size": 10,
                    "enable_web_discovery": bool(q_web),
                    "enable_pass2_expansion": bool(q_pass2),
                    "enable_reviews": bool(q_reviews),
                    "clustering": True,
                    "deduplicate": True,
                    "high_accuracy": True,
                    "reasoning_provider": st.session_state.get("portal_reasoning_provider", "Groq"),
                    "reasoning_model": st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b"),
                    "fast_provider": st.session_state.get("portal_fast_provider", "Groq"),
                    "fast_model": st.session_state.get("portal_fast_model", "openai/gpt-oss-20b"),
                    "web_provider": st.session_state.get("portal_web_provider", "Groq"),
                    "web_model": st.session_state.get("portal_web_model", "openai/gpt-oss-120b"),
                }
                meta_filters = {
                    "ai_only": bool(q_ai_only),
                    "regulatory_present": bool(q_reg_only),
                    "care_setting": q_care.strip(),
                    "specialty": q_spec.strip(),
                }
                try:
                    created = db_store.create_scan_job(
                        title=q_title,
                        commissioning_brief=q_brief,
                        exclusion_rules=q_excl,
                        metadata_filters=meta_filters,
                        job_config=job_cfg,
                        requested_by=q_req_by,
                        visibility=q_vis,
                        initial_status=initial_status,
                        database_url=database_url,
                    )
                    if is_admin and dispatch_now:
                        gh_token = portal_helpers.get_secret("GITHUB_DISPATCH_TOKEN")
                        db_store.trigger_github_worker(
                            job_id=str(created["id"]),
                            github_token=gh_token,
                        )
                        st.success(f"Queued and dispatched '{created['title']}' to GitHub Actions.")
                    else:
                        st.success(f"Added '{created['title']}' to queue (status: {initial_status}).")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

    st.divider()
    q_hdr1, q_hdr2 = st.columns([4, 1])
    q_hdr1.subheader("Live Scan Queue & Recent Runs")
    if q_hdr2.button("Refresh Queue", use_container_width=True):
        st.rerun()

    queue_jobs = db_store.list_scan_jobs(
        statuses=["awaiting_approval", "queued", "running", "failed", "partial_checkpoint"],
        limit=30,
        database_url=database_url,
    )
    if not queue_jobs:
        st.info("No active, pending, or failed jobs in the queue.")
        return

    for job in queue_jobs:
        jid = str(job["id"])
        with st.container(border=True):
            top_l, top_r = st.columns([3, 1.5])
            top_l.markdown(f"**{job['title']}** (`{job['slug']}`)")
            top_r.markdown(_badge_html(job["status"]), unsafe_allow_html=True)
            st.progress(min(100, max(0, int(job.get("progress_pct") or 0))) / 100.0)
            st.caption(
                f"{job.get('progress_message', '')}  |  Requested by: {job.get('requested_by', 'analyst')}  |  "
                f"Tokens: {int(job.get('tokens_used') or 0):,}"
            )
            if job.get("error_message"):
                st.error(job["error_message"])

            if is_admin and job["status"] in ("awaiting_approval", "queued", "failed", "partial_checkpoint"):
                b1, b2 = st.columns([1.5, 4])
                if b1.button("Approve & Dispatch Worker", key=f"disp_{jid}", type="primary"):
                    try:
                        gh_token = portal_helpers.get_secret("GITHUB_DISPATCH_TOKEN")
                        db_store.update_scan_job_progress(
                            job_id=jid,
                            status="queued",
                            progress_pct=0,
                            progress_message="Dispatched to GitHub Actions worker",
                            error_message="",
                            database_url=database_url,
                        )
                        db_store.trigger_github_worker(job_id=jid, github_token=gh_token)
                        st.success("Dispatched to GitHub Actions.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))


def page_search_and_upload(database_url, is_admin):
    st.header("Search & Grow the Innovation Pool")
    tab_search, tab_upload = st.tabs(["Instant Hybrid Search ($0 / Zero LLM)", "Upload Scans to Grow Pool"])

    with tab_search:
        s_query = st.text_input("Search Shared Pool", placeholder="Enter clinical pathway, technology, or regulatory term (e.g., FHIR, Class IIa, remote monitoring)...")
        fc1, fc2, fc3, fc4 = st.columns(4)
        f_ai = fc1.checkbox("AI? = Yes", key="pool_f_ai")
        f_reg = fc2.checkbox("Regulatory Present", key="pool_f_reg")
        f_care = fc3.text_input("Care Setting", key="pool_f_care")
        f_spec = fc4.text_input("Specialty", key="pool_f_spec")

        if st.button("Search Pool", type="primary") and s_query.strip():
            with st.spinner("Running Neon pgvector + Full-Text RRF hybrid search..."):
                hits = db_store.hybrid_search_pool(
                    query=s_query.strip(),
                    top_k=30,
                    metadata_filters={
                        "ai_only": f_ai,
                        "regulatory_present": f_reg,
                        "care_setting": f_care,
                        "specialty": f_spec,
                    },
                    database_url=database_url,
                )
            if not hits:
                st.info("No matching innovations found.")
            else:
                df_hits = pd.DataFrame(hits)
                st.success(f"Returned {len(df_hits)} ranked innovations (0 LLM tokens used).")
                st.dataframe(df_hits, use_container_width=True, hide_index=True)

    with tab_upload:
        st.caption(
            "Upload completed Excel (.xlsx) or CSV scans. Personal contact columns (Contact, Email, Phone, Address) "
            "are automatically stripped prior to database ingestion, and duplicates merge cleanly into longitudinal observations."
        )
        uploaded = st.file_uploader("Upload Scan Spreadsheet", type=["xlsx", "xls", "csv"])
        if uploaded is not None:
            raw_bytes = uploaded.getvalue()
            sheet_chosen = None
            if uploaded.name.lower().endswith(".csv"):
                df_up = pd.read_csv(io.BytesIO(raw_bytes))
            else:
                xl = pd.ExcelFile(io.BytesIO(raw_bytes))
                default_idx = xl.sheet_names.index("Curated_Shortlist") if "Curated_Shortlist" in xl.sheet_names else 0
                sheet_chosen = st.selectbox("Select Sheet to Ingest", xl.sheet_names, index=default_idx)
                df_up = xl.parse(sheet_chosen)

            df_up.columns = [str(c).strip() for c in df_up.columns]
            auto_map, pii_cols = db_store.suggest_column_mapping(df_up.columns.tolist())

            if pii_cols:
                st.warning(f"Mandatory PII Scrubber will drop these column(s): {', '.join(pii_cols)}")
            st.write(f"Detected **{len(df_up):,} rows**. Auto-mapped fields:")
            st.json(auto_map)

            u1, u2 = st.columns(2)
            uploader_name = u1.text_input("Uploader Name / Team", value=st.session_state.get("user_display_name", "analyst"))
            vis_choice = u2.selectbox("Pool Visibility", ["shared_pool", "private_only"])

            if st.button("Ingest Into Neon Cloud Pool", type="primary"):
                with st.spinner("Scrubbing PII, embedding via FastEmbed, and deduplicating into Neon..."):
                    try:
                        res = db_store.ingest_dataframe_to_pool(
                            df=df_up,
                            filename=uploaded.name,
                            uploaded_by=uploader_name,
                            visibility=vis_choice,
                            owner_id="shared" if vis_choice == "shared_pool" else uploader_name,
                            column_mapping=auto_map,
                            database_url=database_url,
                        )
                        st.success(
                            f"Ingested '{res['filename']}': +{res['rows_inserted']} new | "
                            f"{res['rows_merged']} merged | {res['rows_skipped']} skipped."
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

        st.divider()
        st.subheader("Recent Upload Batches")
        batches = db_store.list_upload_batches(limit=15, database_url=database_url)
        if batches:
            st.dataframe(pd.DataFrame(batches), use_container_width=True, hide_index=True)
            if is_admin:
                rb_id = st.selectbox(
                    "Rollback Batch (Admin)",
                    options=[str(b["id"]) for b in batches],
                    format_func=lambda bid: next(
                        f"{b['filename']} (+{b['rows_inserted']} new, {portal_helpers.format_ts(b['created_at'])})"
                        for b in batches
                        if str(b["id"]) == bid
                    ),
                )
                if st.button("Rollback Selected Batch"):
                    out = db_store.rollback_upload_batch(rb_id, database_url=database_url)
                    st.success(f"Rolled back batch; removed {out['deleted_innovations']} newly inserted innovation(s).")
                    st.rerun()


def page_transcript_to_scan(database_url, is_admin):
    st.header("Transcript-to-Scan Automation")
    st.caption(
        "Upload an MS Teams (.vtt), Word (.docx), .srt, or .txt client call transcript. "
        "Speaker names, emails, phones, and NHS numbers are redacted locally before extracting approval-ready scan topics."
    )

    t_file = st.file_uploader("Upload Client Call Transcript", type=["vtt", "docx", "srt", "txt"])
    client_ctx = st.text_input("Optional Client / Pathway Context (non-PII)")

    if t_file is not None and st.button("Redact Locally & Extract Scan Topics", type="primary"):
        provider = st.session_state.get("portal_reasoning_provider", "Groq")
        model = st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b")
        try:
            api_key = portal_helpers.resolve_session_api_key(provider)
            raw_text = transcript_scanner.parse_transcript_bytes(t_file.getvalue(), t_file.name)
            redacted = transcript_scanner.clean_and_redact_transcript(raw_text)
            with st.spinner(
                f"Anonymised {redacted['speakers_anonymised']} speaker(s). Extracting briefs via {provider} / {model}..."
            ):
                manifest = transcript_scanner.extract_scan_topics_from_transcript(
                    cleaned_text=redacted["cleaned_text"],
                    client_context=client_ctx,
                    provider=provider,
                    model=model,
                    api_key=api_key,
                )
            st.session_state["transcript_manifest"] = manifest
            st.session_state["transcript_redaction_stats"] = {
                "speakers": redacted["speakers_anonymised"],
                "chars": redacted["char_count"],
                "truncated": redacted["truncated"],
            }
            st.success("Extraction complete. Raw transcript discarded from memory; review and approve topics below.")
        except Exception as exc:
            st.error(str(exc))

    manifest = st.session_state.get("transcript_manifest")
    if manifest:
        stats = st.session_state.get("transcript_redaction_stats") or {}
        st.info(
            f"Redacted {stats.get('speakers', 0)} speaker identifier(s) ({stats.get('chars', 0):,} chars processed). "
            f"**Client Summary:** {manifest.get('client_summary', '')}"
        )

        st.subheader("Approve & Queue Extracted Topics")
        for idx, topic in enumerate(manifest.get("topics", [])):
            with st.container(border=True):
                st.markdown(f"#### {idx + 1}. {topic['title']}  (`{topic['priority']}`)")
                ed_title = st.text_input("Topic Title", value=topic["title"], key=f"tt_title_{idx}")
                ed_brief = st.text_area("Commissioning Brief", value=topic["commissioning_brief"], key=f"tt_brief_{idx}")
                ec1, ec2, ec3 = st.columns(3)
                ed_care = ec1.text_input("Care Setting", value=topic.get("care_setting", ""), key=f"tt_care_{idx}")
                ed_spec = ec2.text_input("Specialty", value=topic.get("specialty", ""), key=f"tt_spec_{idx}")
                ed_excl = ec3.text_input("Exclusions", value=topic.get("exclusion_rules", ""), key=f"tt_excl_{idx}")

                if topic.get("anonymised_quotes"):
                    with st.expander("Anonymised Call Quotes"):
                        for q in topic["anonymised_quotes"]:
                            st.markdown(f"> {q}")

                if st.button("Queue Approved Topic", key=f"tt_qbtn_{idx}", type="primary"):
                    initial_status = "queued" if is_admin else "awaiting_approval"
                    job_cfg = {
                        "top_n": 20,
                        "pool_size": 45,
                        "batch_size": 10,
                        "enable_web_discovery": False,
                        "enable_pass2_expansion": False,
                        "enable_reviews": False,
                        "clustering": True,
                        "deduplicate": True,
                        "high_accuracy": True,
                        "clarification_questions": manifest.get("clarification_questions", []),
                        "reasoning_provider": st.session_state.get("portal_reasoning_provider", "Groq"),
                        "reasoning_model": st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b"),
                        "fast_provider": st.session_state.get("portal_fast_provider", "Groq"),
                        "fast_model": st.session_state.get("portal_fast_model", "openai/gpt-oss-20b"),
                        "web_provider": st.session_state.get("portal_web_provider", "Groq"),
                        "web_model": st.session_state.get("portal_web_model", "openai/gpt-oss-120b"),
                    }
                    try:
                        created = db_store.create_scan_job(
                            title=ed_title,
                            commissioning_brief=ed_brief,
                            exclusion_rules=ed_excl,
                            metadata_filters={"care_setting": ed_care, "specialty": ed_spec},
                            job_config=job_cfg,
                            requested_by="transcript_automation",
                            visibility="link_only",
                            initial_status=initial_status,
                            database_url=database_url,
                        )
                        if is_admin:
                            gh_token = portal_helpers.get_secret("GITHUB_DISPATCH_TOKEN")
                            db_store.trigger_github_worker(str(created["id"]), github_token=gh_token)
                            st.success(f"Queued & dispatched '{ed_title}' to GitHub Actions.")
                        else:
                            st.success(f"Queued '{ed_title}' for admin approval.")
                    except Exception as exc:
                        st.error(str(exc))

        with st.expander("Clarification Questions & Draft Follow-Up Email", expanded=True):
            for cq in manifest.get("clarification_questions", []):
                st.markdown(f"- {cq}")
            st.text_area(
                "Copy-Paste Follow-Up Email Draft",
                value=manifest.get("followup_email_draft", ""),
                height=180,
            )


def page_proactive_radar(database_url, is_admin):
    st.header("Proactive Market Radar (Generative Teaser Scans)")
    st.caption(
        "Triangulates Find a Tender OCDS notices, NICE guidance signals, and Neon pool gaps to surface "
        "timely pitchable topics—then queues lean 'Market Pulse' teaser scans (pool=25, top 8) on approval."
    )

    rc1, rc2 = st.columns([3, 1])
    focus = rc1.text_input(
        "Target Healthcare Sector / Focus",
        value="NHS digital health, outpatient pathways, AI diagnostics, and community care",
    )
    inc_web = rc2.checkbox("Include Live Web Pulse", value=False)

    if st.button("Run Signal Sweep", type="primary"):
        provider = st.session_state.get("portal_reasoning_provider", "Groq")
        model = st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b")
        w_prov = st.session_state.get("portal_web_provider", "Groq")
        w_mod = st.session_state.get("portal_web_model", "openai/gpt-oss-120b")
        try:
            api_key = portal_helpers.resolve_session_api_key(provider)
            with st.spinner(f"Sweeping procurement, NICE, and Neon pool signals via {provider} / {model}..."):
                radar = proactive_radar.generate_proactive_opportunities(
                    focus_sector=focus,
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    include_web_pulse=inc_web,
                    web_provider=w_prov,
                    web_model=w_mod,
                    database_url=database_url,
                )
            st.session_state["proactive_radar_result"] = radar
        except Exception as exc:
            st.error(str(exc))

    radar = st.session_state.get("proactive_radar_result")
    if radar:
        sig = radar.get("signals_used") or {}
        st.info(
            f"**Radar Summary:** {radar.get('radar_summary', '')}\n\n"
            f"*(Signals evaluated: {sig.get('find_a_tender_count', 0)} Find a Tender notices, "
            f"{sig.get('nice_count', 0)} NICE updates, {sig.get('pool_total', 0):,} pooled innovations)*"
        )
        for idx, opp in enumerate(radar.get("opportunities", [])):
            with st.container(border=True):
                st.markdown(
                    f"#### {opp['title']}  —  Urgency: `{opp['urgency_score']}/100`  |  Buyer: `{opp['target_buyer']}`"
                )
                st.write(f"**Why Now:** {opp['why_now']}")
                st.write(f"**Brief:** {opp['commissioning_brief']}")
                st.caption(f"Outreach Hook: {opp['outreach_hook']}")
                if st.button("Queue Compact 'Market Pulse' Teaser Scan", key=f"radar_q_{idx}", type="primary"):
                    initial_status = "queued" if is_admin else "awaiting_approval"
                    job_cfg = {
                        "top_n": 8,
                        "pool_size": 25,
                        "batch_size": 10,
                        "enable_web_discovery": False,
                        "enable_pass2_expansion": False,
                        "enable_reviews": False,
                        "clustering": True,
                        "deduplicate": True,
                        "high_accuracy": True,
                        "reasoning_provider": st.session_state.get("portal_reasoning_provider", "Groq"),
                        "reasoning_model": st.session_state.get("portal_reasoning_model", "openai/gpt-oss-120b"),
                        "fast_provider": st.session_state.get("portal_fast_provider", "Groq"),
                        "fast_model": st.session_state.get("portal_fast_model", "openai/gpt-oss-20b"),
                        "web_provider": st.session_state.get("portal_web_provider", "Groq"),
                        "web_model": st.session_state.get("portal_web_model", "openai/gpt-oss-120b"),
                    }
                    try:
                        created = db_store.create_scan_job(
                            title=f"Market Pulse: {opp['title']}",
                            commissioning_brief=opp["commissioning_brief"],
                            exclusion_rules=opp.get("exclusion_rules", ""),
                            job_config=job_cfg,
                            requested_by="proactive_radar",
                            visibility="link_only",
                            initial_status=initial_status,
                            database_url=database_url,
                        )
                        if is_admin:
                            gh_token = portal_helpers.get_secret("GITHUB_DISPATCH_TOKEN")
                            db_store.trigger_github_worker(str(created["id"]), github_token=gh_token)
                            st.success(f"Queued & dispatched teaser scan '{created['title']}'.")
                        else:
                            st.success(f"Queued teaser scan '{created['title']}' for admin approval.")
                    except Exception as exc:
                        st.error(str(exc))


# ==========================================
# MAIN APP ENTRYPOINT
# ==========================================
def main():
    database_url = portal_helpers.get_secret("DATABASE_URL")
    if not database_url:
        st.title("HorScope Cloud Portal — Setup Required")
        st.error("`DATABASE_URL` is not configured in Streamlit Secrets or environment variables.")
        st.code(
            'DATABASE_URL = "postgresql://..."\n'
            'GITHUB_DISPATCH_TOKEN = "github_pat_..."\n'
            'ADMIN_PASSCODE = "your-team-admin-passcode"\n'
            'PORTAL_BASE_URL = "https://your-app.streamlit.app"\n'
            'GROQ_API_KEY = "gsk_..."',
            language="toml",
        )
        return

    # Route direct shareable client links (?scan=<slug>&key=<token>)
    qp_scan = st.query_params.get("scan")
    if qp_scan:
        qp_key = st.query_params.get("key", "")
        render_client_delivery_page(qp_scan, qp_key, database_url)
        return

    # Sidebar Navigation, Pool KPIs, BYOK & Admin Unlock
    with st.sidebar:
        st.markdown("## 🔭 HorScope")
        st.caption("Cloud Market Intelligence Portal")

        nav = st.radio(
            "Workspace",
            [
                "Scan Registry & Downloads",
                "Scan Queue & Requests",
                "Scorpio (Company Finder)",
                "Cancer (Gap Filler)",
                "Libra (Company Ranking)",
                "Sagittarius (Theme Clustering)",
                "Macro Report",
                "Micro Report (Deep-Dive)",
                "User Reviews",
                "Agent Factory & Custom Agents",
                "Prompt Manager & Context Docs",
                "Search & Grow Pool",
                "Transcript-to-Scan",
                "Proactive Market Radar",
            ],
            label_visibility="collapsed",
        )

        st.divider()
        try:
            stats = db_store.get_pool_stats(database_url=database_url)
            st.caption(
                f"**Pool:** {stats['shared_innovations']:,} innovations ({stats['observations']:,} obs)  \n"
                f"**Registry:** {stats['completed_scans']} completed | **Queue:** {stats['active_queue']} active"
            )
        except Exception as exc:
            st.error(f"Neon connection error: {exc}")
            return

        usage = llm_client.get_session_token_usage()
        st.caption(f"**Session Tokens:** {usage['total_tokens']:,} ({usage['calls']} calls)")

        with st.expander("Cloud AI & BYOK Keys", expanded=False):
            st.caption("Keys entered here stay in browser session memory only and are never saved to Neon.")
            st.text_input("Groq API Key (BYOK)", type="password", key="byok_groq_key")
            st.text_input("Gemini API Key (BYOK)", type="password", key="byok_gemini_key")
            st.text_input("HuggingFace Token (BYOK)", type="password", key="byok_hf_key")

            provs = list(llm_client.PROVIDER_MODELS.keys())
            r_p = st.selectbox("Reasoning Provider", provs, index=0, key="portal_reasoning_provider")
            st.selectbox("Reasoning Model", llm_client.PROVIDER_MODELS[r_p], index=0, key="portal_reasoning_model")
            f_p = st.selectbox("Fast Curator Provider", provs, index=0, key="portal_fast_provider")
            f_mods = llm_client.PROVIDER_MODELS[f_p]
            st.selectbox("Fast Curator Model", f_mods, index=min(1, len(f_mods) - 1), key="portal_fast_model")
            w_p = st.selectbox("Web Search Provider", ["Groq", "Gemini"], index=0, key="portal_web_provider")
            w_mods = sorted(list(llm_client.GROQ_WEB_SEARCH_MODELS)) if w_p == "Groq" else llm_client.PROVIDER_MODELS["Gemini"]
            st.selectbox("Web Search Model", w_mods, index=0, key="portal_web_model")

        with st.expander("Admin Unlock", expanded=False):
            if not portal_helpers.get_secret("ADMIN_PASSCODE"):
                st.warning("Set `ADMIN_PASSCODE` in Streamlit Secrets to enable admin dispatch & rollbacks.")
                st.session_state["is_admin"] = False
            elif st.session_state.get("is_admin"):
                st.success("Admin unlocked")
                if st.button("Lock Admin"):
                    st.session_state["is_admin"] = False
                    st.rerun()
            else:
                pw = st.text_input("Admin Passcode", type="password", key="admin_pw_in")
                if st.button("Unlock"):
                    if portal_helpers.verify_admin_passcode(pw):
                        st.session_state["is_admin"] = True
                        st.rerun()
                    else:
                        st.error("Incorrect passcode.")

    is_admin = bool(st.session_state.get("is_admin", False))

    if nav == "Scan Registry & Downloads":
        page_registry(database_url, is_admin)
    elif nav == "Scan Queue & Requests":
        page_queue(database_url, is_admin)
    elif nav == "Scorpio (Company Finder)":
        core_tools.render_scorpio_page(database_url, is_admin)
    elif nav == "Cancer (Gap Filler)":
        core_tools.render_cancer_page(database_url, is_admin)
    elif nav == "Libra (Company Ranking)":
        core_tools.render_libra_page(database_url, is_admin)
    elif nav == "Sagittarius (Theme Clustering)":
        core_tools.render_sagittarius_page(database_url, is_admin)
    elif nav == "Macro Report":
        reports_and_reviews.render_macro_report_page(database_url, is_admin)
    elif nav == "Micro Report (Deep-Dive)":
        reports_and_reviews.render_micro_report_page(database_url, is_admin)
    elif nav == "User Reviews":
        reports_and_reviews.render_user_reviews_page(database_url, is_admin)
    elif nav == "Agent Factory & Custom Agents":
        agents_and_prompts.render_agent_factory_page(database_url, is_admin)
    elif nav == "Prompt Manager & Context Docs":
        agents_and_prompts.render_prompts_and_docs_page(database_url, is_admin)
    elif nav == "Search & Grow Pool":
        page_search_and_upload(database_url, is_admin)
    elif nav == "Transcript-to-Scan":
        page_transcript_to_scan(database_url, is_admin)
    elif nav == "Proactive Market Radar":
        page_proactive_radar(database_url, is_admin)

    render_floating_chat_bubble(database_url)


if __name__ == "__main__":
    main()