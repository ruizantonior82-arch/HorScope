# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Headless Cloud Scan Worker (GitHub Actions + Neon Postgres)
Executes queued scan_jobs using the full dual-embedding + Clinical BM25 + Cross-Encoder
retrieval stack, cloud LLM curation, optional reviews, and .xlsx/.docx/.pptx packaging.
"""

import argparse
import io
import os
import sys
import traceback

import hdbscan
import numpy as np
import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sentence_transformers import CrossEncoder, SentenceTransformer

import backend
import db_store
import groq_discovery
import llm_client
import report_packager
import retrieval_engine
import review_agent


def _build_excel_bytes(shortlist, borderline, excluded, unprocessed, plan_df, core_cols):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        shortlist.to_excel(writer, sheet_name="Curated_Shortlist", index=False)
        borderline.to_excel(writer, sheet_name="Borderline_Review", index=False)
        excluded.to_excel(writer, sheet_name="Excluded_Audit", index=False)
        if not unprocessed.empty:
            unprocessed.to_excel(writer, sheet_name="Unprocessed_Remaining", index=False)
        plan_df.to_excel(writer, sheet_name="Search_Plan", index=False)

    buf.seek(0)
    wb = load_workbook(buf)
    ws = wb["Curated_Shortlist"]
    if len(shortlist) > 0:
        if "AI Relevance Score" in shortlist.columns:
            col_idx = list(shortlist.columns).index("AI Relevance Score") + 1
            backend.apply_color_scale(ws, get_column_letter(col_idx), (0, 100))
        for sc in ("Score (Base Model)", "Score (Trained Model)"):
            if sc in shortlist.columns:
                col_idx = list(shortlist.columns).index(sc) + 1
                backend.apply_color_scale(ws, get_column_letter(col_idx), (0.3, 0.7))
        backend.highlight_missing_cells(ws, shortlist, core_cols)

    final_buf = io.BytesIO()
    wb.save(final_buf)
    return final_buf.getvalue()


def _load_worker_models(log):
    log("Loading base embedder (all-MiniLM-L6-v2) and Cross-Encoder (ms-marco-MiniLM-L-6-v2)...")
    base_model = SentenceTransformer("all-MiniLM-L6-v2", device="cpu")
    cross_model = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu")

    trained_repo = (os.environ.get("TRAINED_MODEL_REPO") or "").strip()
    if trained_repo:
        log(f"Loading fine-tuned model from Hugging Face Hub: {trained_repo}")
        hf_token = (os.environ.get("HF_TOKEN") or "").strip() or None
        trained_model = SentenceTransformer(trained_repo, device="cpu", token=hf_token)
    elif os.path.exists("trained_model"):
        log("Loading local trained_model directory.")
        trained_model = SentenceTransformer("trained_model", device="cpu")
    else:
        trained_model = base_model

    return base_model, trained_model, cross_model


def execute_job(job_id):
    llm_client.reset_session_token_usage()
    job = db_store.get_scan_job(job_id=job_id)
    if job is None:
        raise ValueError(f"Scan job '{job_id}' not found in Neon Postgres.")

    def progress(pct, msg):
        print(f"[{pct:3d}%] {msg}", flush=True)
        usage = llm_client.get_session_token_usage()
        db_store.update_scan_job_progress(
            job_id=job_id,
            progress_pct=pct,
            progress_message=msg,
            tokens_used=usage["total_tokens"],
        )

    def log(msg):
        print(msg, flush=True)

    db_store.update_scan_job_progress(
        job_id=job_id,
        status="running",
        progress_pct=2,
        progress_message="Worker booted on GitHub Actions",
        mark_started=True,
    )

    try:
        jcfg = dict(job.get("job_config") or {})
        defaults = llm_client.DEFAULT_LLM_CONFIG

        r_provider = jcfg.get("reasoning_provider", defaults["reasoning_provider"])
        r_model = jcfg.get("reasoning_model", defaults["reasoning_model"])
        f_provider = jcfg.get("fast_provider", defaults["fast_provider"])
        f_model = jcfg.get("fast_model", defaults["fast_model"])
        w_provider = jcfg.get("web_provider", defaults["web_provider"])
        w_model = jcfg.get("web_model", defaults["web_model"])

        engines_used = {
            "reasoning": f"{r_provider} / {r_model}",
            "fast": f"{f_provider} / {f_model}",
            "web": f"{w_provider} / {w_model}",
        }
        db_store.update_scan_job_progress(job_id=job_id, engines_used=engines_used)

        top_n = int(jcfg.get("top_n", 20))
        pool_size = int(jcfg.get("pool_size", 45))
        batch_size = int(jcfg.get("batch_size", 10))
        enable_web = bool(jcfg.get("enable_web_discovery", False))
        enable_pass2 = bool(jcfg.get("enable_pass2_expansion", False))
        enable_reviews = bool(jcfg.get("enable_reviews", False))
        enable_clustering = bool(jcfg.get("clustering", True))
        deduplicate = bool(jcfg.get("deduplicate", True))
        high_accuracy = bool(jcfg.get("high_accuracy", True))
        clarification_qs = list(jcfg.get("clarification_questions") or [])

        title = job["title"]
        brief = job["commissioning_brief"]
        exclusions = job.get("exclusion_rules") or ""
        metadata_filters = job.get("metadata_filters") or {}

        # 1. Load shared pool from Neon
        progress(8, "Exporting shared innovation pool from Neon Postgres...")
        df_pool = db_store.export_pool_dataframe(visibility="shared_pool")
        if df_pool.empty:
            raise ValueError("Shared innovation pool in Neon Postgres is empty. Upload or seed scans first.")

        base_model, trained_model, cross_model = _load_worker_models(log)

        progress(18, f"Encoding {len(df_pool):,} innovations (windowed dense + Clinical BM25)...")
        texts = df_pool["Combined Text"].fillna("").tolist()
        base_embs = retrieval_engine.encode_long_texts(base_model, texts)
        trained_embs = (
            base_embs.copy()
            if trained_model is base_model
            else retrieval_engine.encode_long_texts(trained_model, texts)
        )
        bm25_idx = retrieval_engine.build_bm25_index(texts)

        system_cache = {
            "df": df_pool,
            "base_model": base_model,
            "trained_model": trained_model,
            "cross_model": cross_model,
            "base_embeddings": base_embs,
            "trained_embeddings": trained_embs,
            "bm25_index": bm25_idx,
        }

        # 2. Multi-Query Decomposition
        progress(28, f"Stage 1/5: Decomposing brief into 6 axes ({r_provider} / {r_model})...")
        search_plan = groq_discovery.decompose_brief_to_queries(
            provider=r_provider,
            model=r_model,
            brief=brief,
            exclusion_rules=exclusions,
            log_callback=log,
        )
        db_store.update_scan_job_progress(job_id=job_id, search_plan=search_plan)

        # 3. Hybrid FAISS + BM25 RRF + Pre-Curation Cross-Encoder
        progress(38, f"Stage 2/5: Hybrid FAISS + BM25 RRF retrieval & reranking (pool={pool_size})...")
        candidates = retrieval_engine.hybrid_rrf_retrieve(
            system_cache=system_cache,
            brief=brief,
            search_queries=search_plan["search_queries"],
            pool_size=pool_size,
            metadata_filters=metadata_filters,
            deduplicate=deduplicate,
            high_accuracy=high_accuracy,
        )
        if candidates is None or candidates.empty:
            raise ValueError("Zero internal candidates matched the search and metadata filters.")

        # 4. Optional Live Web Discovery
        if enable_web:
            progress(48, f"Stage 3/5: Live web discovery ({w_provider} / {w_model})...")
            existing_names = candidates["Company name"].dropna().astype(str).tolist()
            web_df = groq_discovery.discover_external_innovations(
                web_provider=w_provider,
                web_model=w_model,
                extract_provider=r_provider,
                extract_model=r_model,
                brief=brief,
                search_plan=search_plan,
                existing_company_names=existing_names,
                log_callback=log,
            )
            if not web_df.empty:
                candidates = pd.concat([candidates, web_df], ignore_index=True)

        # 5. Batch AI Curation (with partial checkpoint support)
        progress(58, f"Stage 4/5: Curating {len(candidates)} candidates ({f_provider} / {f_model})...")
        curated, partial_err = groq_discovery.curate_candidates_batch(
            provider=f_provider,
            model=f_model,
            brief=brief,
            search_plan=search_plan,
            candidates_df=candidates,
            batch_size=batch_size,
            log_callback=log,
        )

        # Optional Pass 2 Expansion
        pass2_queries = []
        if enable_pass2 and partial_err is None:
            winners = curated[curated["AI Decision"] == "Include"]
            if len(winners) > 0:
                progress(70, f"Pass 2 expansion: mining {len(winners)} winners for missed angles...")
                try:
                    pass2_queries = groq_discovery.expand_queries_from_winners(
                        provider=r_provider,
                        model=r_model,
                        brief=brief,
                        included_df=winners,
                        existing_queries=search_plan["search_queries"],
                        log_callback=log,
                    )
                    p2_cands = retrieval_engine.hybrid_rrf_retrieve(
                        system_cache=system_cache,
                        brief=brief,
                        search_queries=pass2_queries,
                        pool_size=max(15, pool_size // 2),
                        metadata_filters=metadata_filters,
                        deduplicate=deduplicate,
                        high_accuracy=high_accuracy,
                    )
                    if p2_cands is not None and not p2_cands.empty:
                        seen = set(curated["Company name"].dropna().astype(str).str.strip().str.lower())
                        p2_new = p2_cands[
                            ~p2_cands["Company name"].fillna("").astype(str).str.strip().str.lower().isin(seen)
                        ].reset_index(drop=True)
                        if not p2_new.empty:
                            p2_new["Source Origin"] = "Internal Database (Pass 2)"
                            p2_cur, p2_err = groq_discovery.curate_candidates_batch(
                                provider=f_provider,
                                model=f_model,
                                brief=brief,
                                search_plan=search_plan,
                                candidates_df=p2_new,
                                batch_size=batch_size,
                                log_callback=log,
                            )
                            if p2_cur is not None:
                                curated = pd.concat([curated, p2_cur], ignore_index=True)
                            if p2_err is not None:
                                partial_err = p2_err
                except (
                    llm_client.TokenQuotaExhaustedError,
                    llm_client.ContextBudgetExceededError,
                    llm_client.OutputTruncatedError,
                ) as exc:
                    partial_err = exc

        curated = curated.sort_values(
            by=["AI Relevance Score", "Cross-Encoder Score", "RRF Score"],
            ascending=[False, False, False],
            na_position="last",
        ).reset_index(drop=True)

        shortlist = curated[curated["AI Decision"] == "Include"].head(top_n).copy().reset_index(drop=True)
        overflow = curated[curated["AI Decision"] == "Include"].iloc[top_n:].copy()
        borderline = pd.concat(
            [overflow, curated[curated["AI Decision"] == "Borderline"]],
            ignore_index=True,
        )
        excluded = curated[curated["AI Decision"] == "Exclude"].copy().reset_index(drop=True)
        unprocessed = curated[
            curated["AI Decision"].astype(str).str.startswith("Unprocessed")
        ].copy().reset_index(drop=True)

        if enable_clustering and len(shortlist) >= 2:
            cl_embs = retrieval_engine.encode_long_texts(
                trained_model, shortlist["Combined Text"].fillna("").tolist()
            )
            shortlist["Cluster ID"] = hdbscan.HDBSCAN(min_cluster_size=2, metric="euclidean").fit_predict(cl_embs)

        # 6. Optional Public User Reviews on Included Shortlist
        reviews_done = 0
        if enable_reviews and not shortlist.empty and partial_err is None:
            progress(78, f"Auditing public user & clinician reviews for {len(shortlist)} shortlisted rows...")
            for col in review_agent.REVIEW_OUTPUT_COLUMNS:
                shortlist[col] = ""
            rev_cfg = {
                "fast_provider": f_provider,
                "fast_model": f_model,
                "reasoning_provider": r_provider,
                "reasoning_model": r_model,
                "web_provider": w_provider,
                "web_model": w_model,
                "enable_apple_store": True,
                "enable_google_play": True,
                "enable_web_reviews": True,
                "max_store_reviews": 20,
            }
            for i in range(len(shortlist)):
                cname = str(shortlist.at[i, "Company name"] or "").strip()
                pname = str(shortlist.at[i, "Product Name"] or "").strip() if "Product Name" in shortlist.columns else ""
                desc = str(shortlist.at[i, "Description"] or "").strip() if "Description" in shortlist.columns else ""
                try:
                    audit = review_agent.run_single_company_review_audit(
                        company_name=cname,
                        product_name=pname,
                        description=desc,
                        config=rev_cfg,
                        log_callback=log,
                    )
                    for col, val in audit.items():
                        shortlist.at[i, col] = val
                    reviews_done += 1
                except (
                    llm_client.TokenQuotaExhaustedError,
                    llm_client.ContextBudgetExceededError,
                    llm_client.OutputTruncatedError,
                ) as exc:
                    partial_err = exc
                    log(f"Review audit halted at row {i + 1} due to token/quota limit: {exc}")
                    break

        # 7. Assemble Clean Export Frames & Deliverables
        core_cols = [c for c in db_store.CANONICAL_DB_FIELDS.values() if c in df_pool.columns]
        ai_cols = [
            "Source Origin",
            "AI Decision",
            "AI Relevance Score",
            "AI Curation Rationale",
            "AI Matched Axes",
            "Missing Critical Fields",
            "RRF Score",
            "BM25 Score",
            "Score (Base Model)",
            "Score (Trained Model)",
            "Cross-Encoder Score",
            "Source URL",
        ]
        if "Cluster ID" in shortlist.columns:
            ai_cols.append("Cluster ID")
        rev_cols = [c for c in review_agent.REVIEW_OUTPUT_COLUMNS if c in shortlist.columns]

        sl_cols = [c for c in (core_cols + ai_cols + rev_cols) if c in shortlist.columns]
        au_cols = [c for c in (core_cols + ai_cols) if c in borderline.columns]
        un_cols = [c for c in (core_cols + ai_cols) if c in unprocessed.columns]

        shortlist_export = shortlist[sl_cols].loc[:, ~shortlist[sl_cols].columns.duplicated()]
        borderline_export = borderline[au_cols].loc[:, ~borderline[au_cols].columns.duplicated()]
        excluded_export = excluded[au_cols].loc[:, ~excluded[au_cols].columns.duplicated()]
        unprocessed_export = unprocessed[un_cols].loc[:, ~unprocessed[un_cols].columns.duplicated()] if not unprocessed.empty else pd.DataFrame()

        plan_rows = [
            {"Category": "Scan Title", "Detail": title},
            {"Category": "Domain Summary", "Detail": search_plan["domain_summary"]},
            {"Category": "Reasoning Engine", "Detail": engines_used["reasoning"]},
            {"Category": "Curator Engine", "Detail": engines_used["fast"]},
            {"Category": "Run Status", "Detail": f"PARTIAL ({partial_err})" if partial_err else "COMPLETE"},
        ]
        for q in search_plan["search_queries"]:
            plan_rows.append({"Category": f"Pass 1 Query ({q['axis']})", "Detail": q["query"]})
        for q in pass2_queries:
            plan_rows.append({"Category": f"Pass 2 Query ({q['axis']})", "Detail": q["query"]})
        for inc in search_plan["inclusion_criteria"]:
            plan_rows.append({"Category": "Inclusion Criterion", "Detail": inc})
        for exc in search_plan["exclusion_criteria"]:
            plan_rows.append({"Category": "Exclusion Criterion", "Detail": exc})
        plan_df = pd.DataFrame(plan_rows)

        progress(88, "Stage 5/5: Packaging Excel workbook, Word briefing (.docx), and PowerPoint deck (.pptx)...")
        slug = job["slug"]
        xlsx_bytes = _build_excel_bytes(
            shortlist_export, borderline_export, excluded_export, unprocessed_export, plan_df, core_cols
        )
        db_store.save_scan_artifact(
            job_id=job_id,
            artifact_type="excel_workbook",
            filename=f"{slug}.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_bytes=xlsx_bytes,
        )

        pack = report_packager.package_scan_deliverables(
            title=title,
            brief=brief,
            shortlist_df=shortlist_export,
            borderline_df=borderline_export,
            excluded_df=excluded_export,
            search_plan=search_plan,
            clarification_questions=clarification_qs,
            use_llm_summary=(partial_err is None),
            provider=r_provider,
            model=r_model,
            log_callback=log,
        )
        db_store.save_scan_artifact(
            job_id=job_id,
            artifact_type="docx_briefing",
            filename=f"{slug}_Briefing.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            file_bytes=pack["docx_bytes"],
        )
        db_store.save_scan_artifact(
            job_id=job_id,
            artifact_type="pptx_deck",
            filename=f"{slug}_Deck.pptx",
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            file_bytes=pack["pptx_bytes"],
        )

        usage = llm_client.get_session_token_usage()
        counts_summary = {
            "included": int(len(shortlist_export)),
            "borderline": int(len(borderline_export)),
            "excluded": int(len(excluded_export)),
            "unprocessed": int(len(unprocessed_export)),
            "web_discovered": int(pack["metrics"]["web_found"]),
            "reviews_enriched": int(reviews_done),
        }

        final_status = "partial_checkpoint" if (partial_err is not None or not unprocessed_export.empty) else "completed"
        final_msg = (
            f"Partial checkpoint saved ({counts_summary['included']} included, {counts_summary['unprocessed']} unprocessed)"
            if final_status == "partial_checkpoint"
            else f"Completed: {counts_summary['included']} included | {counts_summary['borderline']} borderline"
        )

        db_store.update_scan_job_progress(
            job_id=job_id,
            status=final_status,
            progress_pct=100,
            progress_message=final_msg,
            tokens_used=usage["total_tokens"],
            counts_summary=counts_summary,
            error_message=str(partial_err) if partial_err else "",
            mark_completed=True,
        )
        print(f"DONE [{final_status}] {final_msg} | Tokens: {usage['total_tokens']:,}", flush=True)

    except Exception as exc:
        err_str = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        usage = llm_client.get_session_token_usage()
        db_store.update_scan_job_progress(
            job_id=job_id,
            status="failed",
            progress_message="Worker failed",
            tokens_used=usage["total_tokens"],
            error_message=err_str[:1200],
            mark_completed=True,
        )
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="HorScope Cloud Async Scan Worker")
    parser.add_argument("--job-id", required=True, help="UUID of scan_jobs row in Neon Postgres")
    args = parser.parse_args()
    execute_job(args.job_id)


if __name__ == "__main__":
    main()