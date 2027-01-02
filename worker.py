# -*- coding: utf-8 -*-
"""
HorScope - Unified Headless Cloud Worker (GitHub Actions + Neon Postgres)
Hydrates the Neon shared innovation pool and workspace assets onto the runner,
executes the exact desktop backend.py pipeline for all 10 job types, and writes
all produced artifacts (.xlsx, .docx, .pptx, charts) back to Neon scan_artifacts.
"""

import argparse
import json
import mimetypes
import os
import shutil
import sys
import traceback

import numpy as np
import pandas as pd

import backend
import db_store
import llm_client
import report_packager
import retrieval_engine
import workspace_store


def _configure_worker_llm(jcfg, data_dir):
    """Writes runner-local data/llm_config.json combining job role routing with GitHub Actions secrets."""
    os.makedirs(data_dir, exist_ok=True)
    cfg = dict(llm_client.DEFAULT_LLM_CONFIG)

    for key in (
        "reasoning_provider",
        "reasoning_model",
        "fast_provider",
        "fast_model",
        "web_provider",
        "web_model",
    ):
        if jcfg.get(key):
            cfg[key] = jcfg[key]

    if os.environ.get("GROQ_API_KEY"):
        cfg["groq_api_key"] = os.environ["GROQ_API_KEY"].strip()
    if os.environ.get("GEMINI_API_KEY"):
        cfg["gemini_api_key"] = os.environ["GEMINI_API_KEY"].strip()
    elif os.environ.get("GOOGLE_API_KEY"):
        cfg["gemini_api_key"] = os.environ["GOOGLE_API_KEY"].strip()
    if os.environ.get("HF_TOKEN"):
        cfg["hf_api_key"] = os.environ["HF_TOKEN"].strip()

    with open(os.path.join(data_dir, "llm_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    return cfg


def _hydrate_trained_model_if_configured(exec_dir, log):
    repo_id = (os.environ.get("TRAINED_MODEL_REPO") or "").strip()
    target_dir = os.path.join(exec_dir, "trained_model")
    if not repo_id or os.path.isdir(target_dir):
        return
    from huggingface_hub import snapshot_download

    log(f"Downloading fine-tuned trained_model from Hugging Face Hub: {repo_id}")
    hf_token = (os.environ.get("HF_TOKEN") or "").strip() or None
    snapshot_download(repo_id=repo_id, local_dir=target_dir, token=hf_token)


def _hydrate_job_inputs(job_id, jcfg, data_dir, output_dir, log):
    """
    Hydrates any job-scoped uploaded inputs (workspace_assets group='job_input')
    and any referenced completed scan artifact (source_job_id) into output/.
    Also copies reference criteria workbooks into output/ where Libra expects them.
    """
    os.makedirs(output_dir, exist_ok=True)

    # Copy Maturity Scoring Criteria.xlsx into output/ if present in data/
    crit_src = os.path.join(data_dir, "Maturity Scoring Criteria.xlsx")
    if os.path.isfile(crit_src):
        shutil.copy2(crit_src, os.path.join(output_dir, "Maturity Scoring Criteria.xlsx"))

    # Hydrate Excel workbook from a referenced completed Registry job
    source_job_id = (jcfg.get("source_job_id") or "").strip()
    hydrated_source_file = ""
    if source_job_id:
        arts = db_store.list_scan_artifacts(source_job_id)
        xl_art = next((a for a in arts if a["artifact_type"] == "excel_workbook"), None)
        if xl_art is None:
            raise ValueError(f"Referenced source scan '{source_job_id}' has no Excel workbook artifact.")
        blob = db_store.get_scan_artifact_bytes(xl_art["id"])
        safe_name = os.path.basename(blob["filename"])
        out_path = os.path.join(output_dir, safe_name)
        with open(out_path, "wb") as f:
            f.write(blob["file_bytes"])
        hydrated_source_file = safe_name
        log(f"Hydrated source scan artifact into output/{safe_name}")

    # Hydrate any ad-hoc uploaded files scoped to this job_id
    prefix = f"{job_id}/"
    job_assets = workspace_store.list_assets(asset_group="job_input", prefix=prefix)
    for row in job_assets:
        blob = workspace_store.get_asset_bytes("job_input", row["filename"])
        if not blob:
            continue
        bare_name = row["filename"][len(prefix) :]
        safe_name = os.path.basename(bare_name)
        out_path = os.path.join(output_dir, safe_name)
        with open(out_path, "wb") as f:
            f.write(blob["file_bytes"])
        log(f"Hydrated uploaded job input into output/{safe_name}")

    return hydrated_source_file


def _hydrate_pool_into_backend_cache(log, load_vectors=False, progress_callback=None):
    if not load_vectors:
        df_pool = db_store.export_pool_dataframe(visibility="shared_pool")
        if df_pool.empty:
            raise ValueError("Shared innovation pool in Neon Postgres is empty. Seed or upload scans first.")
        df_pool["Combined Text"] = df_pool.apply(retrieval_engine.build_semantic_core_text, axis=1)
        df_pool = df_pool[df_pool["Combined Text"].str.len() > 5].reset_index(drop=True)
        backend.SYSTEM_CACHE["df"] = df_pool
        log(f"Loaded {len(df_pool):,} shared innovations from Neon into backend.SYSTEM_CACHE.")
        return df_pool

    df_pool, base_vecs, trained_vecs, trained_tags = db_store.export_pool_dataframe(
        visibility="shared_pool", include_worker_vectors=True
    )
    if df_pool.empty:
        raise ValueError("Shared innovation pool in Neon Postgres is empty. Seed or upload scans first.")

    df_pool["Combined Text"] = df_pool.apply(retrieval_engine.build_semantic_core_text, axis=1)
    keep_mask = (df_pool["Combined Text"].str.len() > 5).tolist()
    df_pool = df_pool[keep_mask].reset_index(drop=True)
    base_vecs = [v for v, keep in zip(base_vecs, keep_mask) if keep]
    trained_vecs = [v for v, keep in zip(trained_vecs, keep_mask) if keep]
    trained_tags = [t for t, keep in zip(trained_tags, keep_mask) if keep]

    backend.SYSTEM_CACHE["df"] = df_pool
    if not backend.ensure_models_loaded(log, progress_callback):
        raise RuntimeError("Failed to load SentenceTransformer / CrossEncoder models on worker.")

    base_model = backend.SYSTEM_CACHE["base_model"]
    trained_model = backend.SYSTEM_CACHE["trained_model"]
    active_trained_tag = (os.environ.get("TRAINED_MODEL_REPO") or "").strip() or "all-MiniLM-L6-v2"

    missing_base_idx = [i for i, v in enumerate(base_vecs) if v is None]
    missing_trained_idx = [
        i for i, (v, tag) in enumerate(zip(trained_vecs, trained_tags))
        if v is None or tag != active_trained_tag
    ]

    texts = df_pool["Combined Text"].tolist()
    updates_by_idx = {}

    if missing_base_idx:
        log(f"Encoding {len(missing_base_idx):,} missing base_embedding row(s)...")
        new_base = retrieval_engine.encode_long_texts(base_model, [texts[i] for i in missing_base_idx])
        for pos, row_i in enumerate(missing_base_idx):
            base_vecs[row_i] = new_base[pos]
            updates_by_idx.setdefault(row_i, [int(df_pool.at[row_i, "Neon ID"]), None, None, None])[1] = new_base[pos]

    if missing_trained_idx:
        if trained_model is base_model:
            for row_i in missing_trained_idx:
                trained_vecs[row_i] = base_vecs[row_i]
                rec = updates_by_idx.setdefault(row_i, [int(df_pool.at[row_i, "Neon ID"]), None, None, None])
                rec[2] = base_vecs[row_i]
                rec[3] = active_trained_tag
        else:
            log(f"Encoding {len(missing_trained_idx):,} missing/stale trained_embedding row(s) ({active_trained_tag})...")
            new_trained = retrieval_engine.encode_long_texts(trained_model, [texts[i] for i in missing_trained_idx])
            for pos, row_i in enumerate(missing_trained_idx):
                trained_vecs[row_i] = new_trained[pos]
                rec = updates_by_idx.setdefault(row_i, [int(df_pool.at[row_i, "Neon ID"]), None, None, None])
                rec[2] = new_trained[pos]
                rec[3] = active_trained_tag

    if updates_by_idx:
        written = db_store.update_worker_embeddings([tuple(v) for v in updates_by_idx.values()])
        log(f"Persisted {written:,} precomputed worker embedding(s) back to Neon.")
    else:
        log(f"Loaded all {len(df_pool):,} precomputed dual embeddings directly from Neon (0 rows encoded).")

    backend.SYSTEM_CACHE["base_embeddings"] = np.ascontiguousarray(np.vstack(base_vecs), dtype=np.float32)
    backend.SYSTEM_CACHE["trained_embeddings"] = np.ascontiguousarray(np.vstack(trained_vecs), dtype=np.float32)
    backend.SYSTEM_CACHE["bm25_index"] = retrieval_engine.build_bm25_index(texts)
    return df_pool


def _snapshot_output_dir(output_dir):
    snap = {}
    if not os.path.isdir(output_dir):
        return snap
    for fname in os.listdir(output_dir):
        fpath = os.path.join(output_dir, fname)
        if os.path.isfile(fpath):
            st_res = os.stat(fpath)
            snap[fname] = (st_res.st_mtime_ns, st_res.st_size)
    return snap


def _collect_and_save_artifacts(job_id, output_dir, before_snap, log):
    saved = []
    primary_xl_path = None
    has_docx = False
    has_pptx = False

    if not os.path.isdir(output_dir):
        return saved, primary_xl_path, has_docx, has_pptx

    changed_files = []
    for fname in sorted(os.listdir(output_dir)):
        fpath = os.path.join(output_dir, fname)
        if not os.path.isfile(fpath) or fname.startswith("~"):
            continue
        st_res = os.stat(fpath)
        sig = (st_res.st_mtime_ns, st_res.st_size)
        if before_snap.get(fname) != sig:
            changed_files.append((fname, fpath))

    xl_claimed = False
    docx_claimed = False
    pptx_claimed = False

    for fname, fpath in changed_files:
        ext = os.path.splitext(fname)[1].lower()
        with open(fpath, "rb") as f:
            raw = f.read()

        if ext == ".xlsx" and not xl_claimed:
            art_type = "excel_workbook"
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            xl_claimed = True
            primary_xl_path = fpath
        elif ext == ".docx" and not docx_claimed:
            art_type = "docx_briefing"
            mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            docx_claimed = True
            has_docx = True
        elif ext == ".pptx" and not pptx_claimed:
            art_type = "pptx_deck"
            mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            pptx_claimed = True
            has_pptx = True
        else:
            art_type = f"file:{fname}"
            mime = mimetypes.guess_type(fname)[0] or "application/octet-stream"

        res = db_store.save_scan_artifact(
            job_id=job_id,
            artifact_type=art_type,
            filename=fname,
            mime_type=mime,
            file_bytes=raw,
        )
        saved.append(res)
        log(f"Saved artifact [{art_type}] {fname} ({len(raw):,} bytes) to Neon.")

    return saved, primary_xl_path, has_docx, has_pptx


def _extract_counts_and_package_reports(job, primary_xl_path, has_docx, has_pptx, llm_cfg, log):
    counts = {}
    if not primary_xl_path or not os.path.isfile(primary_xl_path):
        return counts

    xl = pd.ExcelFile(primary_xl_path)
    sheets = {s: xl.parse(s) for s in xl.sheet_names}

    shortlist = sheets.get("Curated_Shortlist")
    if shortlist is None and sheets:
        shortlist = sheets[next(iter(sheets.keys()))]
    borderline = sheets.get("Borderline_Review")
    excluded = sheets.get("Excluded_Audit")
    unprocessed = sheets.get("Unprocessed_Remaining")

    counts = {
        "included": int(len(shortlist)) if shortlist is not None else 0,
        "borderline": int(len(borderline)) if borderline is not None else 0,
        "excluded": int(len(excluded)) if excluded is not None else 0,
        "unprocessed": int(len(unprocessed)) if unprocessed is not None else 0,
    }

    job_type = job.get("job_type") or "ai_discovery"
    if job_type in ("ai_discovery", "scorpio") and shortlist is not None and not shortlist.empty:
        if not has_docx or not has_pptx:
            jcfg = job.get("job_config") or {}
            pack = report_packager.package_scan_deliverables(
                title=job["title"],
                brief=job["commissioning_brief"],
                shortlist_df=shortlist,
                borderline_df=borderline,
                excluded_df=excluded,
                clarification_questions=jcfg.get("clarification_questions"),
                use_llm_summary=(job_type == "ai_discovery" and counts["unprocessed"] == 0),
                provider=llm_cfg["reasoning_provider"],
                model=llm_cfg["reasoning_model"],
                log_callback=log,
            )
            slug = job["slug"]
            if not has_docx:
                db_store.save_scan_artifact(
                    job_id=str(job["id"]),
                    artifact_type="docx_briefing",
                    filename=f"{slug}_Briefing.docx",
                    mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    file_bytes=pack["docx_bytes"],
                )
            if not has_pptx:
                db_store.save_scan_artifact(
                    job_id=str(job["id"]),
                    artifact_type="pptx_deck",
                    filename=f"{slug}_Deck.pptx",
                    mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    file_bytes=pack["pptx_bytes"],
                )
            counts["web_discovered"] = int(pack["metrics"]["web_found"])
            counts["reviews_enriched"] = int(pack["metrics"]["reviews_present"])

    return counts


def execute_job(job_id):
    llm_client.reset_session_token_usage()
    backend.reset_process_state()

    job = db_store.get_scan_job(job_id=job_id)
    if job is None:
        raise ValueError(f"Scan job '{job_id}' not found in Neon Postgres.")

    job_type = (job.get("job_type") or "ai_discovery").strip()
    jcfg = dict(job.get("job_config") or {})
    last_pct = {"val": 0}

    def log(msg):
        print(msg, flush=True)

    def progress(frac):
        pct = max(5, min(95, int(float(frac) * 100)))
        if pct != last_pct["val"]:
            last_pct["val"] = pct
            usage = llm_client.get_session_token_usage()
            db_store.update_scan_job_progress(
                job_id=job_id,
                progress_pct=pct,
                tokens_used=usage["total_tokens"],
            )

    db_store.update_scan_job_progress(
        job_id=job_id,
        status="running",
        progress_pct=3,
        progress_message=f"Booting worker for job_type='{job_type}'...",
        mark_started=True,
    )

    try:
        exec_dir, data_dir, output_dir = backend.get_paths()
        ctx_dir = backend.get_context_docs_dir()

        llm_cfg = _configure_worker_llm(jcfg, data_dir)
        engines_used = {
            "reasoning": f"{llm_cfg['reasoning_provider']} / {llm_cfg['reasoning_model']}",
            "fast": f"{llm_cfg['fast_provider']} / {llm_cfg['fast_model']}",
            "web": f"{llm_cfg['web_provider']} / {llm_cfg['web_model']}",
        }
        db_store.update_scan_job_progress(
            job_id=job_id,
            progress_pct=8,
            progress_message="Hydrating Neon workspace assets & shared innovation pool...",
            engines_used=engines_used,
        )

        workspace_store.hydrate_workspace_to_disk(data_dir=data_dir, context_docs_dir=ctx_dir)
        _hydrate_trained_model_if_configured(exec_dir, log)
        hydrated_source_file = _hydrate_job_inputs(job_id, jcfg, data_dir, output_dir, log)

        # Hydrate Neon innovation pool (plus precomputed dual embeddings for retrieval jobs)
        if job_type in ("ai_discovery", "scorpio"):
            _hydrate_pool_into_backend_cache(log, load_vectors=True, progress_callback=progress)
        elif job_type in ("cancer", "micro_report"):
            _hydrate_pool_into_backend_cache(log, load_vectors=False)

        before_snap = _snapshot_output_dir(output_dir)

        # Resolve target/scan filename from job_config or hydrated source artifact
        slug = job["slug"]
        resolved_cfg = dict(jcfg)

        db_store.update_scan_job_progress(
            job_id=job_id,
            progress_pct=15,
            progress_message=f"Executing backend pipeline: {job_type}...",
        )

        if job_type == "ai_discovery":
            resolved_cfg.setdefault("query", job["commissioning_brief"])
            resolved_cfg.setdefault("exclusion_rules", job.get("exclusion_rules") or "")
            resolved_cfg.setdefault("metadata_filters", job.get("metadata_filters") or {})
            resolved_cfg.setdefault("filename", f"{slug}.xlsx")
            resolved_cfg.setdefault("top_n", "20")
            resolved_cfg.setdefault("pool_size", "45")
            resolved_cfg.setdefault("batch_size", "10")
            resolved_cfg.setdefault("clustering", True)
            resolved_cfg.setdefault("deduplicate", True)
            resolved_cfg.setdefault("high_accuracy", True)
            resolved_cfg.setdefault("fill_gaps", False)
            resolved_cfg.setdefault("highlight_missing", True)
            resolved_cfg.setdefault("columns", "")
            backend.run_ai_discovery_scan(resolved_cfg, log, progress)

        elif job_type == "scorpio":
            resolved_cfg.setdefault("query", job["commissioning_brief"])
            resolved_cfg.setdefault("metadata_filters", job.get("metadata_filters") or {})
            resolved_cfg.setdefault("filename", f"{slug}.xlsx")
            resolved_cfg.setdefault("top_n", "20")
            resolved_cfg.setdefault("clustering", True)
            resolved_cfg.setdefault("deduplicate", True)
            resolved_cfg.setdefault("high_accuracy", True)
            resolved_cfg.setdefault("fill_gaps", False)
            resolved_cfg.setdefault("highlight_missing", True)
            resolved_cfg.setdefault("columns", "")
            backend.run_scorpio(resolved_cfg, log, progress)

        elif job_type == "cancer":
            if hydrated_source_file and not resolved_cfg.get("target_file"):
                resolved_cfg["target_file"] = hydrated_source_file
            backend.run_gap_filler(resolved_cfg, log, progress)

        elif job_type == "libra":
            if hydrated_source_file and not resolved_cfg.get("scan_file"):
                resolved_cfg["scan_file"] = hydrated_source_file
            resolved_cfg.setdefault("criteria_file", "Maturity Scoring Criteria.xlsx")
            resolved_cfg.setdefault("mode", "Score Companies")
            backend.run_company_rank(resolved_cfg, log, progress)

        elif job_type == "sagittarius":
            if hydrated_source_file and not resolved_cfg.get("filename"):
                resolved_cfg["filename"] = hydrated_source_file
            backend.run_theme_analysis(resolved_cfg, log, progress)

        elif job_type == "user_reviews":
            if hydrated_source_file and not resolved_cfg.get("target_file"):
                resolved_cfg["target_file"] = hydrated_source_file
            backend.run_review_enrichment(resolved_cfg, log, progress)

        elif job_type == "macro_report":
            if hydrated_source_file and not resolved_cfg.get("scan_file"):
                resolved_cfg["scan_file"] = hydrated_source_file
            backend.run_landscape_intelligence(resolved_cfg, log, progress)

        elif job_type == "micro_report":
            backend.run_company_deep_dive(resolved_cfg, log, progress)

        elif job_type == "custom_agent_pipeline":
            if hydrated_source_file and not resolved_cfg.get("scan_file"):
                resolved_cfg["scan_file"] = hydrated_source_file
            backend.run_custom_agent_pipeline(resolved_cfg, log, progress)

        elif job_type == "saved_custom_agent":
            if hydrated_source_file and not resolved_cfg.get("scan_filename"):
                resolved_cfg["scan_filename"] = hydrated_source_file
            backend.run_saved_custom_agent_pipeline(resolved_cfg, log, progress)

        else:
            raise ValueError(f"Unsupported job_type: '{job_type}'")

        db_store.update_scan_job_progress(
            job_id=job_id,
            progress_pct=92,
            progress_message="Saving output deliverables to Neon Postgres...",
        )
        saved_arts, primary_xl_path, has_docx, has_pptx = _collect_and_save_artifacts(
            job_id=job_id,
            output_dir=output_dir,
            before_snap=before_snap,
            log=log,
        )
        if not saved_arts:
            raise RuntimeError(
                f"Backend job '{job_type}' finished without writing any output files to output/."
            )

        counts = _extract_counts_and_package_reports(
            job=job,
            primary_xl_path=primary_xl_path,
            has_docx=has_docx,
            has_pptx=has_pptx,
            llm_cfg=llm_cfg,
            log=log,
        )

        usage = llm_client.get_session_token_usage()
        is_partial = bool(counts.get("unprocessed", 0) > 0) or any(
            "_partial" in a["filename"].lower() for a in saved_arts
        )
        final_status = "partial_checkpoint" if is_partial else "completed"
        final_msg = f"Completed [{job_type}]: {len(saved_arts)} artifact(s) saved"

        db_store.update_scan_job_progress(
            job_id=job_id,
            status=final_status,
            progress_pct=100,
            progress_message=final_msg,
            tokens_used=usage["total_tokens"],
            counts_summary=counts,
            error_message="",
            mark_completed=True,
        )
        if final_status == "completed":
            removed = workspace_store.delete_assets_by_prefix("job_input", f"{job_id}/")
            if removed:
                print(f"Pruned {removed} temporary job_input asset(s) for job {job_id}.", flush=True)
        print(f"DONE [{final_status}] {final_msg} | Tokens: {usage['total_tokens']:,}", flush=True)

    except Exception as exc:
        err_str = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        usage = llm_client.get_session_token_usage()
        db_store.update_scan_job_progress(
            job_id=job_id,
            status="failed",
            progress_message=f"Worker failed ({job_type})",
            tokens_used=usage["total_tokens"],
            error_message=err_str[:1200],
            mark_completed=True,
        )
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="HorScope Unified Cloud Worker")
    parser.add_argument("--job-id", required=True, help="UUID of scan_jobs row in Neon Postgres")
    args = parser.parse_args()
    execute_job(args.job_id)


if __name__ == "__main__":
    main()