# -*- coding: utf-8 -*-
"""
HorScope Cloud Portal - Reports & Reviews Pages
Restores Macro Report (Landscape Intelligence), Micro Report (Company Deep-Dive),
and Batch User & Clinician Review Enrichment.
"""

import streamlit as st

import portal_helpers
from portal_pages import core_tools


def render_macro_report_page(database_url, is_admin):
    st.header("Macro Report — Landscape Intelligence")
    st.caption(
        "Synthesises market structure, maturity distribution, regulatory coverage, and strategic gaps "
        "from a completed scan workbook (`backend.run_landscape_intelligence`)."
    )

    with st.container(border=True):
        topic = st.text_input("Strategic Topic", placeholder="e.g., NHS Outpatient Digital Transformation")
        source_job_id, uploaded_scan, _ = core_tools._select_input_workbook("mr", database_url)

        c1, c2 = st.columns(2)
        max_rows = c1.number_input("Max Rows to Analyse", min_value=10, max_value=200, value=40, key="mr_max_rows")
        allow_uncurated = c2.checkbox("Allow Uncurated Workbook", value=False, key="mr_allow_uncurated")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="Macro Landscape Report", key="mr_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="mr_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="mr_disp")

        if st.button("Generate Macro Report", type="primary", key="mr_run_btn"):
            if not topic.strip():
                st.error("Enter a strategic topic for the report.")
                return
            if not source_job_id and not uploaded_scan:
                st.error("Select a Registry scan or upload a scan workbook first.")
                return

            cfg = core_tools._llm_routing_from_session()
            cfg.update(
                {
                    "topic": topic.strip(),
                    "source_job_id": source_job_id or "",
                    "scan_file": uploaded_scan[0] if uploaded_scan else "",
                    "max_rows": int(max_rows),
                    "allow_uncurated": bool(allow_uncurated),
                }
            )
            try:
                core_tools._queue_and_optionally_dispatch(
                    job_type="macro_report",
                    title=title.strip() or f"Macro Report: {topic.strip()[:60]}",
                    brief=topic.strip(),
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                    uploaded_inputs=[uploaded_scan] if uploaded_scan else None,
                )
            except Exception as exc:
                st.error(str(exc))


def render_micro_report_page(database_url, is_admin):
    st.header("Micro Report — Company Deep-Dive")
    st.caption(
        "Runs live UKRI, ClinicalTrials.gov, PubMed, and News triangulation plus optional review signals "
        "for a target company (`backend.run_company_deep_dive`)."
    )

    with st.container(border=True):
        company = st.text_input("Target Company Name", placeholder="e.g., Babylon or specific vendor")
        include_reviews = st.checkbox("Include Public App & Web Review Signals", value=True, key="dd_rev")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="Company Deep-Dive", key="dd_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="dd_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="dd_disp")

        if st.button("Generate Micro Report", type="primary", key="dd_run_btn"):
            if not company.strip():
                st.error("Enter a target company name.")
                return

            cfg = core_tools._llm_routing_from_session()
            cfg.update(
                {
                    "company_name": company.strip(),
                    "include_reviews": bool(include_reviews),
                }
            )
            try:
                core_tools._queue_and_optionally_dispatch(
                    job_type="micro_report",
                    title=title.strip() or f"Deep-Dive: {company.strip()[:60]}",
                    brief=f"Company deep-dive dossier for {company.strip()}",
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                )
            except Exception as exc:
                st.error(str(exc))


def render_user_reviews_page(database_url, is_admin):
    st.header("User Reviews — Batch User & Clinician Review Enrichment")
    st.caption(
        "Audits Apple App Store (UK RSS), Google Play Store (UK), and grounded web/B2B reviews "
        "and appends ratings, themes, safety flags, and anonymised quotes (`backend.run_review_enrichment`)."
    )

    with st.container(border=True):
        source_job_id, uploaded_scan, _ = core_tools._select_input_workbook("rev", database_url)

        c1, c2, c3 = st.columns(3)
        sheet_name = c1.text_input("Sheet Name", placeholder="Blank = Curated_Shortlist / first sheet", key="rev_sheet")
        max_rows = c2.text_input("Max Rows", placeholder="All", key="rev_max_rows")
        max_store = c3.number_input("Store Reviews / App", min_value=5, max_value=100, value=20, key="rev_max_store")

        o1, o2 = st.columns(2)
        skip_done = o1.checkbox("Skip Already Enriched Rows", value=True, key="rev_skip_done")
        inc_excluded = o2.checkbox("Include Excluded Rows", value=False, key="rev_inc_excl")

        s1, s2, s3 = st.columns(3)
        en_apple = s1.checkbox("Apple App Store (UK RSS)", value=True, key="rev_apple")
        en_google = s2.checkbox("Google Play Store (UK)", value=True, key="rev_google")
        en_web = s3.checkbox("Grounded Web & B2B Reviews", value=True, key="rev_web")

        v1, v2, v3 = st.columns([2, 1.5, 1.5])
        title = v1.text_input("Job Title", value="User Review Enrichment", key="rev_title")
        vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="rev_vis")
        dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="rev_disp")

        if st.button("Run Review Enrichment", type="primary", key="rev_run_btn"):
            if not source_job_id and not uploaded_scan:
                st.error("Select a Registry scan or upload a workbook first.")
                return

            cfg = core_tools._llm_routing_from_session()
            cfg.update(
                {
                    "source_job_id": source_job_id or "",
                    "target_file": uploaded_scan[0] if uploaded_scan else "",
                    "sheet_name": sheet_name.strip(),
                    "max_rows": max_rows.strip(),
                    "max_store_reviews": int(max_store),
                    "enable_apple_store": bool(en_apple),
                    "enable_google_play": bool(en_google),
                    "enable_web_reviews": bool(en_web),
                    "skip_already_enriched": bool(skip_done),
                    "include_excluded": bool(inc_excluded),
                }
            )
            try:
                core_tools._queue_and_optionally_dispatch(
                    job_type="user_reviews",
                    title=title.strip() or "User Review Enrichment",
                    brief=f"Batch review enrichment (sheet={sheet_name.strip() or 'default'})",
                    job_config=cfg,
                    is_admin=is_admin,
                    database_url=database_url,
                    visibility=vis,
                    dispatch_now=dispatch_now,
                    uploaded_inputs=[uploaded_scan] if uploaded_scan else None,
                )
            except Exception as exc:
                st.error(str(exc))