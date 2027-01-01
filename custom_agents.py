# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Persistent Custom Agents (Sidebar-Pinned & Token-Optimised)
"""

import json
import os
import re
import time

import pandas as pd

import groq_discovery
import llm_client
import retrieval_engine

COMPACT_AGENT_COLUMNS = [
    ("Company name", 120),
    ("Product Name", 120),
    ("Description", 320),
    ("AI?", 30),
    ("Care setting", 90),
    ("Clinical Specialty?", 90),
    ("Regulatory", 120),
    ("Maturity", 80),
    ("Implementation sites", 180),
    ("Evidence", 220),
    ("AI Relevance Score", 20),
    ("AI Curation Rationale", 220),
    ("Review Sources & Rating", 140),
    ("End-User / Patient Themes", 200),
]


def get_custom_agents_file(data_folder):
    if not os.path.exists(data_folder):
        os.makedirs(data_folder)
    return os.path.join(data_folder, "custom_agents.json")


def _slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or f"agent_{int(time.time())}"


def load_custom_agents(data_folder):
    fpath = get_custom_agents_file(data_folder)
    if not os.path.exists(fpath):
        return []
    with open(fpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("data/custom_agents.json is corrupted (expected a JSON list).")
    return data


def _write_custom_agents(data_folder, agents_list):
    fpath = get_custom_agents_file(data_folder)
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(agents_list, f, indent=4)


def get_custom_agent(data_folder, agent_id):
    for ag in load_custom_agents(data_folder):
        if ag.get("id") == agent_id:
            return ag
    return None


def save_custom_agent(data_folder, agent_spec):
    name = (agent_spec.get("name") or "").strip()
    instructions = (agent_spec.get("instructions") or "").strip()
    if not name:
        raise ValueError("Agent name is required.")
    if not instructions:
        raise ValueError("Agent instructions are required.")

    agents = load_custom_agents(data_folder)
    existing_id = (agent_spec.get("id") or "").strip()

    if existing_id:
        agent_id = existing_id
    else:
        base_id = _slugify(name)
        existing_ids = {a["id"] for a in agents}
        agent_id = base_id
        suffix = 2
        while agent_id in existing_ids:
            agent_id = f"{base_id}_{suffix}"
            suffix += 1

    record = {
        "id": agent_id,
        "name": name,
        "description": (agent_spec.get("description") or "").strip() or "Custom analytical agent.",
        "instructions": instructions,
        "attached_files": sorted(list(agent_spec.get("attached_files") or [])),
        "model_role": agent_spec.get("model_role", "reasoning"),
        "output_style": agent_spec.get("output_style", "Structured Briefing (Headings & Tables)"),
        "top_k_chunks": max(1, min(int(agent_spec.get("top_k_chunks", 8)), 20)),
        "max_scan_rows": max(1, min(int(agent_spec.get("max_scan_rows", 25)), 100)),
        "require_curated_scan": bool(agent_spec.get("require_curated_scan", True)),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    replaced = False
    for idx, ag in enumerate(agents):
        if ag.get("id") == agent_id:
            agents[idx] = record
            replaced = True
            break
    if not replaced:
        agents.append(record)

    _write_custom_agents(data_folder, agents)
    return record


def delete_custom_agent(data_folder, agent_id):
    agents = load_custom_agents(data_folder)
    remaining = [a for a in agents if a.get("id") != agent_id]
    if len(remaining) == len(agents):
        raise ValueError(f"Custom agent '{agent_id}' not found.")
    _write_custom_agents(data_folder, remaining)


def load_curated_scan_slice(output_folder, scan_filename, sheet_name="", max_rows=25, require_curated=True):
    """
    Loads a completed scan workbook from output/, preferring the Curated_Shortlist sheet,
    verifies curation status when required, and returns a compact token-optimised text block.
    """
    if not scan_filename or not scan_filename.strip():
        raise ValueError(
            "Select a completed scan workbook from output/. Running custom agents directly on the "
            "uncurated master database is disabled to prevent excessive token consumption."
        )

    fpath = os.path.join(output_folder, scan_filename.strip())
    if not os.path.exists(fpath):
        raise FileNotFoundError(f"Scan workbook not found in output/: {scan_filename}")

    xl = pd.ExcelFile(fpath)
    chosen_sheet = (sheet_name or "").strip()
    if not chosen_sheet:
        chosen_sheet = "Curated_Shortlist" if "Curated_Shortlist" in xl.sheet_names else xl.sheet_names[0]
    if chosen_sheet not in xl.sheet_names:
        raise ValueError(f"Sheet '{chosen_sheet}' not found in '{scan_filename}'.")

    df = xl.parse(chosen_sheet)
    df.columns = [str(c).strip() for c in df.columns]

    is_curated = (
        chosen_sheet == "Curated_Shortlist"
        or "AI Decision" in df.columns
        or "Score" in df.columns
        or "Cross-Encoder Score" in df.columns
    )

    if require_curated and not is_curated:
        raise ValueError(
            f"Workbook '{scan_filename}' (sheet '{chosen_sheet}') does not appear to be a curated, "
            f"scored, or ranked scan. Run Company Finder curation or Company Rank first, or untick "
            f"'Require Curated Scan' in the agent settings."
        )

    working = df.copy()
    if "AI Decision" in working.columns and chosen_sheet != "Borderline_Review" and chosen_sheet != "Excluded_Audit":
        included_only = working[working["AI Decision"].astype(str).str.strip().str.lower() == "include"]
        if not included_only.empty:
            working = included_only

    total_rows = len(working)
    sliced = working.head(int(max_rows)).reset_index(drop=True)

    lines = []
    for idx, row in sliced.iterrows():
        parts = [f"Row {idx + 2}"]
        for col, cap in COMPACT_AGENT_COLUMNS:
            if col not in sliced.columns:
                continue
            val = row[col]
            if pd.isna(val):
                continue
            val_str = str(val).strip()
            if not val_str or val_str.lower() == "nan":
                continue
            val_clean = groq_discovery.sanitize_text_for_api(val_str)
            if len(val_clean) > cap:
                val_clean = val_clean[:cap] + "..."
            parts.append(f"{col}: {val_clean}")
        lines.append("- " + " | ".join(parts))

    compact_text = "\n".join(lines) if lines else "No rows present in selected sheet."
    return {
        "scan_filename": os.path.basename(fpath),
        "sheet_name": chosen_sheet,
        "is_curated": is_curated,
        "total_rows": total_rows,
        "rows_included": len(sliced),
        "compact_text": compact_text,
    }


def estimate_agent_run_tokens(
    agent_record,
    output_folder,
    scan_filename,
    sheet_name="",
    max_rows_override=None,
    attached_files_override=None,
    project_context="",
):
    max_rows = int(max_rows_override or agent_record.get("max_scan_rows", 25))
    scan_slice = load_curated_scan_slice(
        output_folder=output_folder,
        scan_filename=scan_filename,
        sheet_name=sheet_name,
        max_rows=max_rows,
        require_curated=bool(agent_record.get("require_curated_scan", True)),
    )

    files = (
        attached_files_override
        if attached_files_override is not None
        else agent_record.get("attached_files", [])
    )
    top_k = int(agent_record.get("top_k_chunks", 8))
    est_pdf_tokens = (top_k * 580) if files else 0

    est_tokens = (
        llm_client.estimate_tokens(agent_record.get("instructions", ""))
        + llm_client.estimate_tokens(project_context)
        + llm_client.estimate_tokens(scan_slice["compact_text"])
        + est_pdf_tokens
        + 350
    )

    return {
        "sheet_name": scan_slice["sheet_name"],
        "is_curated": scan_slice["is_curated"],
        "total_rows": scan_slice["total_rows"],
        "rows_included": scan_slice["rows_included"],
        "pdf_count": len(files),
        "estimated_input_tokens": est_tokens,
    }


def run_saved_custom_agent(
    agent_record,
    scan_filename,
    output_folder,
    context_docs_dir,
    embed_model,
    project_context="",
    sheet_name="",
    max_rows_override=None,
    attached_files_override=None,
    extra_focus="",
    log_callback=print,
    progress_callback=None,
    stop_event=None,
):
    role = agent_record.get("model_role", "reasoning")
    saved_llm = llm_client.load_llm_config()
    provider = saved_llm[f"{role}_provider"]
    model = saved_llm[f"{role}_model"]

    max_rows = int(max_rows_override or agent_record.get("max_scan_rows", 25))
    top_k = int(agent_record.get("top_k_chunks", 8))
    files = (
        sorted(attached_files_override)
        if attached_files_override is not None
        else sorted(agent_record.get("attached_files", []))
    )

    log_callback(f"📂 Loading curated scan '{scan_filename}' (cap={max_rows} rows)...")
    if progress_callback:
        progress_callback(0.15)

    scan_slice = load_curated_scan_slice(
        output_folder=output_folder,
        scan_filename=scan_filename,
        sheet_name=sheet_name,
        max_rows=max_rows,
        require_curated=bool(agent_record.get("require_curated_scan", True)),
    )

    doc_context = "No reference PDF/TXT documents attached."
    if files:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Stopped by user.")
        log_callback(f"📑 Retrieving top {top_k} page-tagged passages from {len(files)} document(s)...")
        if progress_callback:
            progress_callback(0.40)
        pdf_idx = retrieval_engine.PDFChunkIndex(embed_model)
        n_chunks = pdf_idx.build_from_files(context_docs_dir, files)
        rag_query = f"{agent_record['name']} {agent_record['instructions']} {extra_focus}".strip()
        doc_context = pdf_idx.format_retrieved_passages(rag_query, top_k=top_k)
        log_callback(f"   • Indexed {n_chunks} total chunks; injected top {top_k} relevant passages.")

    style = agent_record.get("output_style", "Structured Briefing (Headings & Tables)")
    if style.startswith("Narrative"):
        format_rule = (
            "Write strictly in formal British English using continuous narrative prose "
            "structured into paragraphs with zero bullet points."
        )
    else:
        format_rule = (
            "Write in formal British English using clear headings, concise bullet points, "
            "and compact Markdown tables where comparing innovations."
        )

    clean_project_ctx = groq_discovery.sanitize_text_for_api(project_context).strip()

    system_prompt = (
        f"You are custom horizon scanning agent '{agent_record['name']}'.\n"
        f"Purpose: {agent_record.get('description', '')}\n"
        f"Formatting mandate: {format_rule}\n"
        "Provenance mandate: Ground every claim strictly in the provided curated scan rows "
        "and retrieved reference passages. Cite scan entries as [Scan: Row X - Company Name] "
        "and documents as [File Name, Page X]. State data gaps explicitly without speculation."
    )

    prompt_parts = [
        f"AGENT INSTRUCTIONS:\n{agent_record['instructions']}",
    ]
    if extra_focus and extra_focus.strip():
        prompt_parts.append(
            f"ADDITIONAL RUN FOCUS:\n{groq_discovery.sanitize_text_for_api(extra_focus.strip())}"
        )
    if clean_project_ctx:
        prompt_parts.append(f"PROJECT CONTEXT:\n{clean_project_ctx}")

    prompt_parts.append(
        f"CURATED HORIZON SCAN ({scan_slice['scan_filename']} | Sheet: {scan_slice['sheet_name']} | "
        f"Showing {scan_slice['rows_included']} of {scan_slice['total_rows']} rows):\n"
        f"{scan_slice['compact_text']}"
    )
    prompt_parts.append(f"RETRIEVED REFERENCE DOCUMENT PASSAGES:\n{doc_context}")
    full_prompt = "\n\n".join(prompt_parts)

    est_tokens = llm_client.estimate_tokens(system_prompt) + llm_client.estimate_tokens(full_prompt)
    log_callback(
        f"🤖 Executing '{agent_record['name']}' via {provider} / {model} (~{est_tokens:,} input tokens)..."
    )
    if progress_callback:
        progress_callback(0.65)

    output_text = llm_client.generate_text(
        provider=provider,
        model=model,
        prompt=full_prompt,
        system_prompt=system_prompt,
        stop_event=stop_event,
        log_callback=log_callback,
    )

    if not os.path.exists(output_folder):
        os.makedirs(output_folder)

    safe_agent = _slugify(agent_record["name"])
    scan_stem = os.path.splitext(scan_slice["scan_filename"])[0]
    safe_stem = _slugify(scan_stem)[:40]
    out_path = os.path.join(output_folder, f"Agent_{safe_agent}_{safe_stem}_{int(time.time())}.txt")

    header = (
        f"AGENT: {agent_record['name']}\n"
        f"SOURCE SCAN: {scan_slice['scan_filename']} (Sheet: {scan_slice['sheet_name']}, "
        f"{scan_slice['rows_included']}/{scan_slice['total_rows']} rows)\n"
        f"REFERENCE DOCS: {', '.join(files) if files else 'None'}\n"
        f"ENGINE: {provider} / {model}\n"
        f"GENERATED: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        + ("=" * 72)
        + "\n\n"
    )
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(header + output_text)

    log_callback(f"✅ Saved agent output to {os.path.basename(out_path)}")
    if progress_callback:
        progress_callback(1.0)
    return {"output_path": out_path, "text": output_text}
