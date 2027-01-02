# -*- coding: utf-8 -*-
"""
HorScope Cloud Portal - Agent Factory, Saved Custom Agents, Prompt Manager & Context Docs
Persists prompts, project context, custom_agents.json, and context_docs/ in Neon Postgres
so Streamlit Cloud and GitHub Actions worker.py share the exact same workspace configuration.
"""

import json

import streamlit as st

import portal_helpers
import workspace_store
from portal_pages import core_tools


def _load_json_asset(asset_group, filename, default_val, database_url):
    blob = workspace_store.get_asset_bytes(asset_group, filename, database_url=database_url)
    if not blob:
        return default_val
    try:
        return json.loads(blob["file_bytes"].decode("utf-8"))
    except Exception:
        return default_val


def _save_json_asset(asset_group, filename, payload, updated_by, database_url):
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    return workspace_store.upsert_asset(
        asset_group=asset_group,
        filename=filename,
        file_bytes=raw,
        mime_type="application/json",
        updated_by=updated_by,
        database_url=database_url,
    )


def render_agent_factory_page(database_url, is_admin):
    st.header("Agent Factory & Saved Custom Agents")
    st.caption(
        "Run ad-hoc multi-agent report pipelines (`backend.run_custom_agent_pipeline`) or "
        "execute saved custom agents stored in Neon (`backend.run_saved_custom_agent_pipeline`)."
    )

    tab_pipeline, tab_saved = st.tabs(["Ad-Hoc Agent Pipeline", "Saved Custom Agents"])

    ctx_rows = workspace_store.list_assets(asset_group="context_doc", database_url=database_url)
    ctx_filenames = [r["filename"] for r in ctx_rows]

    with tab_pipeline:
        with st.container(border=True):
            source_job_id, uploaded_scan, _ = core_tools._select_input_workbook("af", database_url)

            c1, c2, c3 = st.columns(3)
            report_title = c1.text_input("Report Title", value="Custom_Report", key="af_title")
            top_k = c2.number_input("Top K PDF Chunks", min_value=1, max_value=50, value=10, key="af_topk")
            max_rows = c3.number_input("Max Scan Rows", min_value=5, max_value=200, value=30, key="af_max_rows")
            allow_uncurated = st.checkbox("Allow Uncurated Workbook", value=False, key="af_allow_uncurated")

            agent_count = st.number_input("Number of Agents / Sections", min_value=1, max_value=8, value=1, key="af_count")
            agents_data = []
            for i in range(int(agent_count)):
                with st.expander(f"Agent {i + 1}", expanded=(i == 0)):
                    a_name = st.text_input("Section / Agent Name", value=f"Section_{i + 1}", key=f"af_name_{i}")
                    a_files = st.multiselect("Attached Context Docs", ctx_filenames, key=f"af_files_{i}")
                    a_prompt = st.text_area("Agent Prompt", height=110, key=f"af_prompt_{i}")
                    agents_data.append({"name": a_name.strip() or f"Section_{i + 1}", "files": a_files, "prompt": a_prompt.strip()})

            v1, v2, v3 = st.columns([2, 1.5, 1.5])
            job_title = v1.text_input("Job Title", value="Custom Agent Pipeline", key="af_job_title")
            vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="af_vis")
            dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="af_disp")

            if st.button("Run Custom Agent Pipeline", type="primary", key="af_run_btn"):
                if not any(a["prompt"] for a in agents_data):
                    st.error("Enter a prompt for at least one agent.")
                    return
                cfg = core_tools._llm_routing_from_session()
                cfg.update(
                    {
                        "title": report_title.strip() or "Custom_Report",
                        "source_job_id": source_job_id or "",
                        "scan_file": uploaded_scan[0] if uploaded_scan else "",
                        "top_k_chunks": int(top_k),
                        "agents": agents_data,
                        "max_scan_rows": int(max_rows),
                        "allow_uncurated": bool(allow_uncurated),
                    }
                )
                try:
                    core_tools._queue_and_optionally_dispatch(
                        job_type="custom_agent_pipeline",
                        title=job_title.strip() or report_title.strip(),
                        brief=f"Custom multi-agent pipeline ({len(agents_data)} agent(s))",
                        job_config=cfg,
                        is_admin=is_admin,
                        database_url=database_url,
                        visibility=vis,
                        dispatch_now=dispatch_now,
                        uploaded_inputs=[uploaded_scan] if uploaded_scan else None,
                    )
                except Exception as exc:
                    st.error(str(exc))

    with tab_saved:
        saved_agents = _load_json_asset("data_ref", "custom_agents.json", [], database_url)
        if not isinstance(saved_agents, list) or not saved_agents:
            st.info("No saved custom agents found in Neon (`custom_agents.json`). Run `sync_workspace_to_neon.py` locally after creating agents in the desktop app, or add one below.")
        else:
            agent_map = {f"{a.get('name', a.get('id', 'Agent'))} ({a.get('id', '')})": a for a in saved_agents}
            chosen_lbl = st.selectbox("Select Saved Custom Agent", list(agent_map.keys()), key="sca_sel")
            chosen = agent_map[chosen_lbl]
            st.caption(f"ID: `{chosen.get('id', '')}`")
            with st.expander("View Agent Definition", expanded=False):
                st.json(chosen)

            source_job_id, uploaded_scan, _ = core_tools._select_input_workbook("sca", database_url)
            c1, c2 = st.columns(2)
            sheet_name = c1.text_input("Sheet Name Override (optional)", key="sca_sheet")
            max_rows_ov = c2.text_input("Max Rows Override (optional)", key="sca_max_rows")
            files_ov = st.multiselect("Attached Context Docs Override (optional)", ctx_filenames, key="sca_files_ov")
            extra_focus = st.text_area("Extra Focus / Instructions (optional)", height=90, key="sca_focus")

            v1, v2, v3 = st.columns([2, 1.5, 1.5])
            job_title = v1.text_input("Job Title", value=f"Agent: {chosen.get('name', 'Custom')}", key="sca_title")
            vis = v2.selectbox("Visibility", ["link_only", "public_registry", "private"], key="sca_vis")
            dispatch_now = v3.checkbox("Dispatch Immediately", value=True, disabled=not is_admin, key="sca_disp")

            if st.button("Run Saved Custom Agent", type="primary", key="sca_run_btn"):
                cfg = core_tools._llm_routing_from_session()
                cfg.update(
                    {
                        "agent_id": chosen.get("id", ""),
                        "source_job_id": source_job_id or "",
                        "scan_filename": uploaded_scan[0] if uploaded_scan else "",
                        "sheet_name": sheet_name.strip(),
                        "max_rows_override": max_rows_ov.strip(),
                        "attached_files_override": files_ov if files_ov else None,
                        "extra_focus": extra_focus.strip(),
                    }
                )
                try:
                    core_tools._queue_and_optionally_dispatch(
                        job_type="saved_custom_agent",
                        title=job_title.strip() or f"Agent: {chosen.get('name', 'Custom')}",
                        brief=f"Saved custom agent execution ({chosen.get('id', '')})",
                        job_config=cfg,
                        is_admin=is_admin,
                        database_url=database_url,
                        visibility=vis,
                        dispatch_now=dispatch_now,
                        uploaded_inputs=[uploaded_scan] if uploaded_scan else None,
                    )
                except Exception as exc:
                    st.error(str(exc))


def render_prompts_and_docs_page(database_url, is_admin):
    st.header("Prompt Manager & Context Documents")
    st.caption(
        "Manage shared project context, reusable prompts (`prompts_config.json`), and policy/reference documents "
        "(`context_docs/`) stored in Neon Postgres for both cloud and worker runs."
    )

    tab_prompts, tab_docs = st.tabs(["Prompts & Project Context", "Context Documents (PDF/DOCX/TXT)"])

    with tab_prompts:
        prompts_data = _load_json_asset("data_ref", "prompts_config.json", {}, database_url)
        if not isinstance(prompts_data, dict):
            prompts_data = {}

        st.subheader("Global Project Context")
        proj_ctx = st.text_area(
            "Shared Project Context (`_project_context`)",
            value=str(prompts_data.get("_project_context", "")),
            height=130,
            key="pm_proj_ctx",
        )
        if st.button("Save Project Context", type="primary", disabled=not is_admin, key="pm_save_ctx"):
            prompts_data["_project_context"] = proj_ctx
            _save_json_asset("data_ref", "prompts_config.json", prompts_data, "admin", database_url)
            workspace_store.upsert_asset(
                asset_group="workspace_meta",
                filename="project_context.txt",
                file_bytes=proj_ctx.encode("utf-8"),
                mime_type="text/plain",
                updated_by="admin",
                database_url=database_url,
            )
            st.success("Project context saved to Neon.")
            st.rerun()

        st.divider()
        st.subheader("Prompt Library")
        prompt_keys = sorted(k for k in prompts_data.keys() if k != "_project_context")
        if prompt_keys:
            sel_key = st.selectbox("Select Prompt", prompt_keys, key="pm_sel_key")
            edited_val = st.text_area("Prompt Content", value=str(prompts_data.get(sel_key, "")), height=180, key="pm_edit_val")
            if st.button("Save Selected Prompt", disabled=not is_admin, key="pm_save_sel"):
                prompts_data[sel_key] = edited_val
                _save_json_asset("data_ref", "prompts_config.json", prompts_data, "admin", database_url)
                st.success(f"Saved prompt '{sel_key}'.")
                st.rerun()

        with st.expander("Add New Prompt"):
            new_name = st.text_input("Prompt Name", key="pm_new_name")
            new_body = st.text_area("Prompt Body", height=120, key="pm_new_body")
            if st.button("Add Prompt", disabled=not is_admin, key="pm_add_btn"):
                if not new_name.strip():
                    st.error("Enter a prompt name.")
                else:
                    prompts_data[new_name.strip()] = new_body
                    _save_json_asset("data_ref", "prompts_config.json", prompts_data, "admin", database_url)
                    st.success(f"Added prompt '{new_name.strip()}'.")
                    st.rerun()

    with tab_docs:
        st.subheader("Uploaded Context Documents")
        up_doc = st.file_uploader("Upload Context Document", type=["pdf", "docx", "txt"], key="ctx_doc_up")
        if up_doc is not None and st.button("Upload to Neon Context Docs", type="primary", disabled=not is_admin):
            res = workspace_store.upsert_asset(
                asset_group="context_doc",
                filename=up_doc.name,
                file_bytes=up_doc.getvalue(),
                updated_by="admin",
                database_url=database_url,
            )
            st.success(f"Uploaded '{res['filename']}' ({res['size_bytes']:,} bytes).")
            st.rerun()

        docs = workspace_store.list_assets(asset_group="context_doc", database_url=database_url)
        if not docs:
            st.info("No context documents stored in Neon yet.")
        else:
            for d in docs:
                c1, c2, c3 = st.columns([3, 1.5, 1])
                c1.markdown(f"**{d['filename']}**")
                c2.caption(f"{d['size_bytes']:,} bytes  |  {portal_helpers.format_ts(d['updated_at'])}")
                if is_admin and c3.button("Delete", key=f"del_ctx_{d['filename']}"):
                    workspace_store.delete_asset("context_doc", d["filename"], database_url=database_url)
                    st.rerun()