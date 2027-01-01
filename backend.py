# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Backend Engine (Cloud LLM + Hybrid Retrieval)
"""
import custom_agents
import review_agent
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.parse
import xml.etree.ElementTree as ET

import nltk
import numpy as np
import pandas as pd
import requests
from fuzzywuzzy import process
from openpyxl import load_workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from sklearn.cluster import KMeans
from sklearn.decomposition import NMF
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

import groq_discovery
import llm_client
import retrieval_engine


# ==========================================
# GLOBAL STATE & PATH UTILITIES
# ==========================================
SYSTEM_CACHE = {
    "df": None,
    "base_model": None,
    "trained_model": None,
    "cross_model": None,
    "base_embeddings": None,
    "trained_embeddings": None,
    "bm25_index": None,
}

STOP_EVENT = threading.Event()


def stop_current_process():
    STOP_EVENT.set()


def reset_process_state():
    STOP_EVENT.clear()


def get_paths():
    if getattr(sys, "frozen", False):
        exec_dir = os.path.dirname(sys.executable)
    else:
        exec_dir = os.path.dirname(os.path.abspath(__file__))
    return exec_dir, os.path.join(exec_dir, "data"), os.path.join(exec_dir, "output")


def get_resource_path(relative_path):
    if getattr(sys, "frozen", False):
        base_path = sys._MEIPASS
    else:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)


def get_data_columns(log_callback=print):
    _, DATA_FOLDER, _ = get_paths()
    if not os.path.exists(DATA_FOLDER):
        return []
    files = [f for f in os.listdir(DATA_FOLDER) if f.endswith(".xlsx") and not f.startswith("~")]
    if not files:
        return []
    unique_columns = set()
    for f in files:
        try:
            df = pd.read_excel(os.path.join(DATA_FOLDER, f), nrows=0)
            unique_columns.update(df.columns.tolist())
        except Exception:
            pass
    return sorted(list(unique_columns))


def get_output_columns(filename, log_callback=print):
    _, _, OUTPUT_FOLDER = get_paths()
    filepath = os.path.join(OUTPUT_FOLDER, filename)
    if not os.path.exists(filepath):
        return []
    try:
        df = pd.read_excel(filepath, nrows=0)
        return df.columns.tolist()
    except Exception:
        return []


def _resolve_role_llm(config, role="reasoning"):
    """
    Resolves (provider, model, explicit_api_key) from saved llm_config.json
    with optional per-run overrides from config.
    """
    saved = llm_client.load_llm_config()
    provider_key = f"{role}_provider"
    model_key = f"{role}_model"

    provider = (config.get(provider_key) or config.get("provider") or saved[provider_key]).strip()
    model = (config.get(model_key) or config.get("model") or saved[model_key]).strip()

    key_field_map = {
        "Groq": "groq_api_key",
        "Gemini": "gemini_api_key",
        "HuggingFace": "hf_api_key",
    }
    key_field = key_field_map.get(provider)
    explicit_key = (config.get(key_field) or "").strip() if key_field else ""
    return provider, model, (explicit_key or None)


def _load_scan_dataframe(scan_file=None, require_curated=True, max_rows=None):
    """
    Loads a completed scan workbook from output/ (preferring Curated_Shortlist and
    AI Decision == 'Include'). Rejects uncurated raw databases when require_curated=True
    so cloud LLM tokens are only spent on curated scans.
    """
    if scan_file and str(scan_file).strip():
        _, _, OUTPUT_FOLDER = get_paths()
        fpath = os.path.join(OUTPUT_FOLDER, str(scan_file).strip())
        if not os.path.exists(fpath):
            raise FileNotFoundError(f"Scan workbook not found in output/: {scan_file}")
        xl = pd.ExcelFile(fpath)
        sheet = "Curated_Shortlist" if "Curated_Shortlist" in xl.sheet_names else xl.sheet_names[0]
        df = xl.parse(sheet)
        df.columns = [str(c).strip() for c in df.columns]

        is_curated = (
            sheet == "Curated_Shortlist"
            or "AI Decision" in df.columns
            or "Score" in df.columns
            or "Cross-Encoder Score" in df.columns
        )
        if require_curated and not is_curated:
            raise ValueError(
                f"'{scan_file}' (sheet '{sheet}') does not appear to be a curated or ranked scan. "
                f"Run Company Finder curation or Company Rank first, or enable 'Allow Uncurated Input'."
            )

        if "AI Decision" in df.columns and sheet not in ("Borderline_Review", "Excluded_Audit"):
            inc = df[df["AI Decision"].astype(str).str.strip().str.lower() == "include"]
            if not inc.empty:
                df = inc.reset_index(drop=True)

        if max_rows is not None and len(df) > int(max_rows):
            df = df.head(int(max_rows)).reset_index(drop=True)

        if "Combined Text" not in df.columns:
            df["Combined Text"] = df.apply(retrieval_engine.build_semantic_core_text, axis=1)
        return df, f"{os.path.basename(fpath)} [{sheet}]"

    if require_curated:
        raise ValueError(
            "Select a curated scan workbook from output/ to optimise token usage. "
            "Running multi-agent synthesis directly on the entire uncurated master database is disabled by default."
        )

    if SYSTEM_CACHE["df"] is None:
        raise ValueError("No scan file selected and internal database is not preloaded.")

    df = SYSTEM_CACHE["df"].copy()
    if max_rows is not None and len(df) > int(max_rows):
        df = df.head(int(max_rows)).reset_index(drop=True)
    return df, "Preloaded Internal Database"



def _build_rich_cluster_dossier(df, embeddings, max_clusters=5, max_companies_per_cluster=8):
    """Builds grounded, PII-sanitised cluster dossiers including descriptions, sites, and evidence."""
    n_rows = len(df)
    if n_rows == 0:
        return "No innovation records present."

    num_clusters = min(max_clusters, n_rows)
    kmeans = KMeans(n_clusters=num_clusters, random_state=42, n_init="auto")
    labels = kmeans.fit_predict(embeddings)
    working = df.copy()
    working["_Cluster"] = labels

    vectorizer = TfidfVectorizer(stop_words="english", max_features=12)
    cluster_blocks = []

    for cid in range(num_clusters):
        cdata = working[working["_Cluster"] == cid]
        text_series = (
            cdata["Description"].dropna().astype(str).tolist()
            if "Description" in cdata.columns
            else cdata["Combined Text"].dropna().astype(str).tolist()
        )
        keywords = "Various"
        if text_series:
            try:
                vectorizer.fit_transform(text_series)
                keywords = ", ".join(vectorizer.get_feature_names_out())
            except Exception:
                pass

        company_lines = []
        for _, row in cdata.head(max_companies_per_cluster).iterrows():
            cname = str(row.get("Company name", "Unnamed")).strip()
            pname = str(row.get("Product Name", "")).strip()
            desc = str(row.get("Description", "")).strip()[:280]
            reg = str(row.get("Regulatory", "")).strip()[:100]
            sites = str(row.get("Implementation sites", "")).strip()[:160]
            evid = str(row.get("Evidence", "")).strip()[:180]

            parts = [f"Company: {cname}"]
            if pname and pname.lower() != "nan":
                parts.append(f"Product: {pname}")
            if desc and desc.lower() != "nan":
                parts.append(f"Description: {desc}")
            if reg and reg.lower() != "nan":
                parts.append(f"Regulatory: {reg}")
            if sites and sites.lower() != "nan":
                parts.append(f"Sites: {sites}")
            if evid and evid.lower() != "nan":
                parts.append(f"Evidence: {evid}")
            company_lines.append("  - " + groq_discovery.sanitize_text_for_api(" | ".join(parts)))

        block = (
            f"CLUSTER {cid + 1} (Total innovations: {len(cdata)} | Keywords: {keywords}):\n"
            + "\n".join(company_lines)
        )
        cluster_blocks.append(block)

    return "\n\n".join(cluster_blocks)


# ==========================================
# 0. PRELOAD ENGINE (CACHED + HYBRID BM25)
# ==========================================
def ensure_data_loaded(log_callback, progress_callback):
    if SYSTEM_CACHE["df"] is not None:
        return True
    _, DATA_FOLDER, _ = get_paths()
    if not os.path.exists(DATA_FOLDER):
        log_callback("❌ Error: 'data' folder missing.")
        return False
    files = [f for f in os.listdir(DATA_FOLDER) if f.endswith(".xlsx") and not f.startswith("~")]
    if not files:
        log_callback("❌ No Excel files in 'data'.")
        return False

    log_callback(f"📂 Reading {len(files)} source files...")
    all_data = []
    for i, f in enumerate(files):
        if STOP_EVENT.is_set():
            return False
        if progress_callback and i % 10 == 0:
            progress_callback(i / len(files) * 0.4)
        try:
            df = pd.read_excel(os.path.join(DATA_FOLDER, f))
            df.columns = [str(c).strip() for c in df.columns]
            df["Source File"] = f
            all_data.append(df)
        except Exception as e:
            log_callback(f"⚠️ Skipped {f}: {e}")

    if not all_data:
        return False
    df_all = pd.concat(all_data, ignore_index=True)

    df_all["Combined Text"] = df_all.apply(retrieval_engine.build_semantic_core_text, axis=1)
    df_all = df_all[df_all["Combined Text"].str.len() > 5].reset_index(drop=True)

    SYSTEM_CACHE["df"] = df_all
    log_callback(f"✅ Loaded {len(df_all):,} rows.")
    return True


def ensure_models_loaded(log_callback, progress_callback):
    from sentence_transformers import CrossEncoder, SentenceTransformer

    if SYSTEM_CACHE["base_model"]:
        return True
    if STOP_EVENT.is_set():
        return False

    log_callback("🧠 Loading local embedding & reranker models (CPU)...")
    try:
        SYSTEM_CACHE["base_model"] = SentenceTransformer("all-MiniLM-L6-v2", device="cpu")
        SYSTEM_CACHE["cross_model"] = CrossEncoder(
            "cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu"
        )
        tp = get_resource_path("trained_model")
        if os.path.exists(tp):
            SYSTEM_CACHE["trained_model"] = SentenceTransformer(tp, device="cpu")
        else:
            SYSTEM_CACHE["trained_model"] = SYSTEM_CACHE["base_model"]
        return True
    except Exception as e:
        log_callback(f"❌ Embedding model load failed: {e}")
        return False


def preload_data(log_callback=print, progress_callback=None):
    try:
        _, DATA_FOLDER, _ = get_paths()

        if not ensure_data_loaded(log_callback, progress_callback):
            return
        if STOP_EVENT.is_set():
            return
        if progress_callback:
            progress_callback(0.45)

        if not ensure_models_loaded(log_callback, progress_callback):
            return
        if STOP_EVENT.is_set():
            return
        if progress_callback:
            progress_callback(0.65)

        if SYSTEM_CACHE["base_embeddings"] is None:
            tp = get_resource_path("trained_model")
            trained_path = tp if os.path.exists(tp) else ""
            base_embs, trained_embs = retrieval_engine.load_or_build_embeddings(
                df=SYSTEM_CACHE["df"],
                data_folder=DATA_FOLDER,
                base_model=SYSTEM_CACHE["base_model"],
                trained_model=SYSTEM_CACHE["trained_model"],
                base_model_id="all-MiniLM-L6-v2",
                trained_model_path=trained_path,
                log_callback=log_callback,
                stop_event=STOP_EVENT,
            )
            if base_embs is None:
                return
            SYSTEM_CACHE["base_embeddings"] = base_embs
            SYSTEM_CACHE["trained_embeddings"] = trained_embs

        if SYSTEM_CACHE["bm25_index"] is None:
            if progress_callback:
                progress_callback(0.88)
            log_callback("🔎 Building clinical BM25 lexical index...")
            SYSTEM_CACHE["bm25_index"] = retrieval_engine.build_bm25_index(
                SYSTEM_CACHE["df"]["Combined Text"].tolist()
            )

        log_callback("✅ System Ready (Dense FAISS + BM25 Hybrid Index active).")
        if progress_callback:
            progress_callback(1.0)
    except Exception as e:
        log_callback(f"❌ Crash during Preload: {e}")
        traceback.print_exc()


# ==========================================
# 1. SCORPIO (Deterministic & Cloud AI Discovery)
# ==========================================
def apply_color_scale(ws, col_letter, score_range=(0.0, 1.0)):
    rule = ColorScaleRule(
        start_type="num",
        start_value=score_range[0],
        start_color="FFAA0000",
        mid_type="num",
        mid_value=(score_range[0] + score_range[1]) / 2,
        mid_color="FFFFFF00",
        end_type="num",
        end_value=score_range[1],
        end_color="FF00AA00",
    )
    ws.conditional_formatting.add(f"{col_letter}2:{col_letter}{ws.max_row}", rule)


def highlight_missing_cells(ws, df, columns):
    red_fill = PatternFill(start_color="FFFF9999", end_color="FFFF9999", fill_type="solid")
    valid_cols = [c for c in columns if c in df.columns]

    for col in valid_cols:
        try:
            col_idx = df.columns.get_loc(col) + 1
            col_letter = get_column_letter(col_idx)
            for row_idx in range(len(df)):
                val = df.iat[row_idx, df.columns.get_loc(col)]
                if pd.isna(val) or str(val).strip() == "":
                    ws[f"{col_letter}{row_idx + 2}"].fill = red_fill
        except Exception:
            continue


def run_scorpio(config, log_callback=print, progress_callback=None):
    try:
        import faiss
        import hdbscan

        _, _, OUTPUT_FOLDER = get_paths()

        if SYSTEM_CACHE["base_embeddings"] is None:
            log_callback("⚙️ Initialising System...")
            preload_data(log_callback, progress_callback)
            if SYSTEM_CACHE["base_embeddings"] is None:
                return

        df_all = SYSTEM_CACHE["df"]
        valid_mask = retrieval_engine.apply_metadata_filters(
            df_all, config.get("metadata_filters")
        )
        if not np.any(valid_mask):
            return log_callback("❌ No rows match the active metadata filters.")

        if progress_callback:
            progress_callback(0.3)
        log_callback("Searching...")

        base_embs = np.ascontiguousarray(SYSTEM_CACHE["base_embeddings"], dtype=np.float32)
        base_index = faiss.IndexFlatIP(base_embs.shape[1])
        base_index.add(base_embs)

        q_emb = np.ascontiguousarray(
            normalize(SYSTEM_CACHE["base_model"].encode([config["query"]], convert_to_numpy=True)),
            dtype=np.float32,
        )
        top_n = int(config["top_n"])
        fetch_size = min(len(df_all), max(top_n * 15, 200))
        scores, indices = base_index.search(q_emb, fetch_size)

        filtered_pairs = [
            (int(idx), float(sc))
            for idx, sc in zip(indices[0], scores[0])
            if idx >= 0 and valid_mask[int(idx)]
        ]
        if not filtered_pairs:
            return log_callback("❌ No results found.")

        candidate_indices = [p[0] for p in filtered_pairs]
        candidate_scores = [p[1] for p in filtered_pairs]

        temp = df_all.iloc[candidate_indices].copy()
        temp["Score (Base Model)"] = candidate_scores
        temp["Source Index"] = candidate_indices

        cand_emb_trained = SYSTEM_CACHE["trained_embeddings"][candidate_indices]
        q_trained = normalize(
            SYSTEM_CACHE["trained_model"].encode([config["query"]], convert_to_numpy=True)
        )
        temp["Score (Trained Model)"] = (cand_emb_trained @ q_trained.T).flatten()

        if STOP_EVENT.is_set():
            return log_callback("🛑 Stopped.")

        if config["deduplicate"]:
            log_callback("Deduplicating...")
            seen_embeddings = []
            seen_names = set()
            unique_indices = []

            for i in range(len(temp)):
                if STOP_EVENT.is_set():
                    return log_callback("🛑 Stopped.")
                row = temp.iloc[i]
                row_emb = cand_emb_trained[i]

                name = str(row.get("Company name", "")).strip().lower()
                if name and name in seen_names:
                    continue

                is_semantic_dup = False
                if len(seen_embeddings) > 0:
                    sims = np.dot(seen_embeddings, row_emb)
                    if np.any(sims >= 0.9):
                        is_semantic_dup = True

                if not is_semantic_dup:
                    unique_indices.append(temp.index[i])
                    seen_embeddings.append(row_emb)
                    if name:
                        seen_names.add(name)

                if len(unique_indices) >= top_n * 3:
                    break

            data = temp.loc[unique_indices].copy()
        else:
            log_callback("Skipping deduplication...")
            data = temp.head(top_n * 3).copy()

        if data.empty:
            return log_callback("❌ No results found.")

        if config.get("high_accuracy", True):
            log_callback("Refining with Cross-Encoder...")
            candidates_to_rerank = data.head(int(top_n * 1.5))
            cand_texts = candidates_to_rerank["Combined Text"].tolist()
            pairs = list(zip([config["query"]] * len(cand_texts), cand_texts))

            if len(pairs) > 0:
                rerank_scores = SYSTEM_CACHE["cross_model"].predict(pairs)
                candidates_to_rerank = candidates_to_rerank.copy()
                candidates_to_rerank["Cross-Encoder Score"] = rerank_scores
                data = candidates_to_rerank.sort_values(by="Cross-Encoder Score", ascending=False)
            else:
                data["Cross-Encoder Score"] = 0
        else:
            log_callback("Skipping Cross-Encoder (Fast Mode)...")
            data["Cross-Encoder Score"] = 0

        data = data.head(top_n).copy()

        if config["clustering"] and len(data) >= 2:
            log_callback("Clustering...")
            final_indices = [df_all.index.get_loc(idx) for idx in data.index]
            cl_embs = SYSTEM_CACHE["trained_embeddings"][final_indices]
            clusterer = hdbscan.HDBSCAN(min_cluster_size=2, metric="euclidean")
            data["Cluster ID"] = clusterer.fit_predict(cl_embs)

        if config.get("columns", "").strip():
            cols_to_export = [c.strip() for c in config["columns"].split(",") if c.strip()]
            for c in cols_to_export:
                if c not in data.columns:
                    data[c] = np.nan
        else:
            cols_to_export = df_all.columns.tolist()

        if config["fill_gaps"]:
            for col in cols_to_export:
                data[f"{col} (Copilot Prompt)"] = data[col].apply(
                    lambda v: f"Fill in missing {col.lower()} based on context."
                    if pd.isna(v) or v == ""
                    else ""
                )

        sys_cols = ["Score (Base Model)", "Score (Trained Model)", "Cross-Encoder Score"]
        if "Cluster ID" in data.columns:
            sys_cols.append("Cluster ID")
        final_cols = cols_to_export + sys_cols
        if config["fill_gaps"]:
            final_cols += [f"{c} (Copilot Prompt)" for c in cols_to_export]

        data = data.loc[:, ~data.columns.duplicated()]
        final_cols = [c for c in final_cols if c in data.columns]

        if not os.path.exists(OUTPUT_FOLDER):
            os.makedirs(OUTPUT_FOLDER)
        outfile = os.path.join(OUTPUT_FOLDER, config["filename"])
        if not outfile.endswith(".xlsx"):
            outfile += ".xlsx"

        try:
            data[final_cols].to_excel(outfile, index=False)
        except PermissionError:
            return log_callback(f"❌ Error: Close '{config['filename']}' and try again.")

        log_callback("🎨 Applying formatting...")
        wb = load_workbook(outfile)
        ws = wb.active
        export_df = data[final_cols]
        for sc in sys_cols:
            if sc in export_df.columns:
                col_idx = list(export_df.columns).index(sc) + 1
                apply_color_scale(ws, get_column_letter(col_idx), (0.3, 0.7))
        if config["highlight_missing"]:
            highlight_missing_cells(ws, export_df, cols_to_export)
        wb.save(outfile)

        log_callback(f"✅ Success! Saved to {outfile}")
        if progress_callback:
            progress_callback(1.0)

    except Exception as e:
        log_callback(f"❌ CRITICAL ERROR: {e}")
        traceback.print_exc()


def run_ai_discovery_scan(config, log_callback=print, progress_callback=None):
    try:
        import hdbscan

        _, _, OUTPUT_FOLDER = get_paths()

        if SYSTEM_CACHE["base_embeddings"] is None or SYSTEM_CACHE["bm25_index"] is None:
            log_callback("⚙️ Initialising Hybrid Retrieval System...")
            preload_data(log_callback, progress_callback)
            if SYSTEM_CACHE["base_embeddings"] is None:
                return

        brief = config["query"].strip()
        exclusion_rules = config.get("exclusion_rules", "").strip()
        top_n = int(config["top_n"])
        pool_size = int(config["pool_size"])
        batch_size = int(config.get("batch_size", 10))
        enable_web = bool(config.get("enable_web_discovery", False))
        enable_pass2 = bool(config.get("enable_pass2_expansion", False))
        metadata_filters = config.get("metadata_filters")

        r_provider, r_model, r_key = _resolve_role_llm(config, role="reasoning")
        f_provider, f_model, f_key = _resolve_role_llm(config, role="fast")
        w_provider, w_model, w_key = _resolve_role_llm(config, role="web")

        # Stage 1: Multi-Query Brief Decomposition
        log_callback(
            f"🧠 [Stage 1/4] Decomposing brief into 6 search axes ({r_provider} / {r_model})..."
        )
        if progress_callback:
            progress_callback(0.10)
        search_plan = groq_discovery.decompose_brief_to_queries(
            provider=r_provider,
            model=r_model,
            brief=brief,
            exclusion_rules=exclusion_rules,
            api_key=r_key,
            stop_event=STOP_EVENT,
            log_callback=log_callback,
        )
        for q in search_plan["search_queries"]:
            log_callback(f"   • [{q['axis']}] {q['query']}")

        if STOP_EVENT.is_set():
            return log_callback("🛑 Stopped.")

        # Stage 2: Hybrid Dense FAISS + BM25 RRF + Pre-Curation Cross-Encoder Rerank
        log_callback(
            f"🔍 [Stage 2/4] Hybrid FAISS + BM25 RRF retrieval & Cross-Encoder reranking (pool={pool_size})..."
        )
        if progress_callback:
            progress_callback(0.28)
        candidates = retrieval_engine.hybrid_rrf_retrieve(
            system_cache=SYSTEM_CACHE,
            brief=brief,
            search_queries=search_plan["search_queries"],
            pool_size=pool_size,
            metadata_filters=metadata_filters,
            deduplicate=bool(config["deduplicate"]),
            high_accuracy=bool(config.get("high_accuracy", True)),
            stop_event=STOP_EVENT,
        )
        if candidates is None:
            return log_callback("🛑 Stopped.")
        if candidates.empty:
            return log_callback("❌ No internal candidates matched the search and filters.")

        log_callback(f"✅ Retrieved {len(candidates)} reranked internal candidates.")

        # Stage 3: Optional Live Web Discovery
        if enable_web:
            log_callback(
                f"🌐 [Stage 3/4] Running live web discovery ({w_provider} / {w_model})..."
            )
            if progress_callback:
                progress_callback(0.45)
            existing_names = candidates["Company name"].dropna().astype(str).tolist()
            web_df = groq_discovery.discover_external_innovations(
                web_provider=w_provider,
                web_model=w_model,
                extract_provider=r_provider,
                extract_model=r_model,
                brief=brief,
                search_plan=search_plan,
                existing_company_names=existing_names,
                web_api_key=w_key,
                extract_api_key=r_key,
                stop_event=STOP_EVENT,
                log_callback=log_callback,
            )
            if not web_df.empty:
                log_callback(f"✅ Discovered {len(web_df)} additional external innovations.")
                candidates = pd.concat([candidates, web_df], ignore_index=True)
            else:
                log_callback("ℹ️ Live web discovery returned no new unique companies.")
        else:
            log_callback("⏭️ [Stage 3/4] Live web discovery disabled (internal database only).")

        if STOP_EVENT.is_set():
            return log_callback("🛑 Stopped.")

        # Stage 4: Batch AI Curation Gate (Token-Optimised + Partial Checkpoint)
        log_callback(
            f"🧪 [Stage 4/4] Curating {len(candidates)} candidates ({f_provider} / {f_model})..."
        )
        if progress_callback:
            progress_callback(0.60)
        curated, partial_err = groq_discovery.curate_candidates_batch(
            provider=f_provider,
            model=f_model,
            brief=brief,
            search_plan=search_plan,
            candidates_df=candidates,
            batch_size=batch_size,
            log_callback=log_callback,
            stop_event=STOP_EVENT,
            api_key=f_key,
        )
        if curated is None:
            return log_callback("🛑 Stopped.")

        # Optional Pass 2 Recall Expansion (only if Pass 1 completed without quota halt)
        pass2_queries = []
        if enable_pass2 and partial_err is None and not STOP_EVENT.is_set():
            pass1_winners = curated[curated["AI Decision"] == "Include"]
            if len(pass1_winners) > 0:
                log_callback(
                    f"🔁 [Pass 2 Expansion] Mining {len(pass1_winners)} winners for missed technical angles..."
                )
                if progress_callback:
                    progress_callback(0.75)
                try:
                    pass2_queries = groq_discovery.expand_queries_from_winners(
                        provider=r_provider,
                        model=r_model,
                        brief=brief,
                        included_df=pass1_winners,
                        existing_queries=search_plan["search_queries"],
                        api_key=r_key,
                        stop_event=STOP_EVENT,
                        log_callback=log_callback,
                    )
                    for q in pass2_queries:
                        log_callback(f"   • [Pass 2: {q['axis']}] {q['query']}")

                    p2_candidates = retrieval_engine.hybrid_rrf_retrieve(
                        system_cache=SYSTEM_CACHE,
                        brief=brief,
                        search_queries=pass2_queries,
                        pool_size=max(15, pool_size // 2),
                        metadata_filters=metadata_filters,
                        deduplicate=bool(config["deduplicate"]),
                        high_accuracy=bool(config.get("high_accuracy", True)),
                        stop_event=STOP_EVENT,
                    )
                    if p2_candidates is not None and not p2_candidates.empty:
                        seen_names = set(
                            curated["Company name"].dropna().astype(str).str.strip().str.lower()
                        )
                        p2_new = p2_candidates[
                            ~p2_candidates["Company name"]
                            .fillna("")
                            .astype(str)
                            .str.strip()
                            .str.lower()
                            .isin(seen_names)
                        ].reset_index(drop=True)

                        if not p2_new.empty:
                            p2_new["Source Origin"] = "Internal Database (Pass 2)"
                            log_callback(f"🧪 Curating {len(p2_new)} newly surfaced Pass 2 candidates...")
                            p2_curated, p2_err = groq_discovery.curate_candidates_batch(
                                provider=f_provider,
                                model=f_model,
                                brief=brief,
                                search_plan=search_plan,
                                candidates_df=p2_new,
                                batch_size=batch_size,
                                log_callback=log_callback,
                                stop_event=STOP_EVENT,
                                api_key=f_key,
                            )
                            if p2_curated is not None:
                                curated = pd.concat([curated, p2_curated], ignore_index=True)
                            if p2_err is not None:
                                partial_err = p2_err
                        else:
                            log_callback("ℹ️ Pass 2 expansion surfaced no additional unseen companies.")
                except (
                    llm_client.TokenQuotaExhaustedError,
                    llm_client.ContextBudgetExceededError,
                    llm_client.OutputTruncatedError,
                ) as exc:
                    partial_err = exc
                    log_callback(f"⚠️ Pass 2 halted due to token/quota limit. Saving completed Pass 1 results.")

        # Sort and split into auditable sheets
        curated = curated.sort_values(
            by=["AI Relevance Score", "Cross-Encoder Score", "RRF Score"],
            ascending=[False, False, False],
            na_position="last",
        ).reset_index(drop=True)

        shortlist = (
            curated[curated["AI Decision"] == "Include"].head(top_n).copy().reset_index(drop=True)
        )
        overflow_include = curated[curated["AI Decision"] == "Include"].iloc[top_n:].copy()
        borderline = pd.concat(
            [overflow_include, curated[curated["AI Decision"] == "Borderline"]],
            ignore_index=True,
        )
        excluded = curated[curated["AI Decision"] == "Exclude"].copy().reset_index(drop=True)
        unprocessed = curated[
            curated["AI Decision"].astype(str).str.startswith("Unprocessed")
        ].copy().reset_index(drop=True)

        if config["clustering"] and len(shortlist) >= 2:
            log_callback("🗂️ Clustering curated shortlist...")
            cl_embs = retrieval_engine.encode_long_texts(
                SYSTEM_CACHE["trained_model"],
                shortlist["Combined Text"].fillna("").tolist(),
            )
            clusterer = hdbscan.HDBSCAN(min_cluster_size=2, metric="euclidean")
            shortlist["Cluster ID"] = clusterer.fit_predict(cl_embs)

        if config.get("columns", "").strip():
            cols_to_export = [c.strip() for c in config["columns"].split(",") if c.strip()]
            for frame in (shortlist, borderline, excluded, unprocessed):
                for c in cols_to_export:
                    if c not in frame.columns:
                        frame[c] = np.nan
        else:
            cols_to_export = SYSTEM_CACHE["df"].columns.tolist()

        if config["fill_gaps"]:
            for col in cols_to_export:
                shortlist[f"{col} (Copilot Prompt)"] = shortlist[col].apply(
                    lambda v: f"Fill in missing {col.lower()} based on context."
                    if pd.isna(v) or str(v).strip() == ""
                    else ""
                )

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
        shortlist_sys_cols = list(ai_cols)
        if "Cluster ID" in shortlist.columns:
            shortlist_sys_cols.append("Cluster ID")

        shortlist_cols = cols_to_export + shortlist_sys_cols
        if config["fill_gaps"]:
            shortlist_cols += [f"{c} (Copilot Prompt)" for c in cols_to_export]
        audit_cols = cols_to_export + ai_cols

        shortlist = shortlist.loc[:, ~shortlist.columns.duplicated()]
        borderline = borderline.loc[:, ~borderline.columns.duplicated()]
        excluded = excluded.loc[:, ~excluded.columns.duplicated()]
        unprocessed = unprocessed.loc[:, ~unprocessed.columns.duplicated()]

        shortlist_cols = [c for c in shortlist_cols if c in shortlist.columns]
        audit_cols = [c for c in audit_cols if c in borderline.columns]

        plan_rows = [
            {"Category": "Domain Summary", "Detail": search_plan["domain_summary"]},
            {"Category": "Reasoning Engine", "Detail": f"{r_provider} / {r_model}"},
            {"Category": "Curator Engine", "Detail": f"{f_provider} / {f_model}"},
            {
                "Category": "Run Status",
                "Detail": f"PARTIAL CHECKPOINT ({partial_err})" if partial_err else "COMPLETE",
            },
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

        if not os.path.exists(OUTPUT_FOLDER):
            os.makedirs(OUTPUT_FOLDER)
        base_fname = config["filename"]
        if not base_fname.endswith(".xlsx"):
            base_fname += ".xlsx"
        if partial_err is not None or not unprocessed.empty:
            stem, ext = os.path.splitext(base_fname)
            base_fname = f"{stem}_partial{ext}"
        outfile = os.path.join(OUTPUT_FOLDER, base_fname)

        try:
            with pd.ExcelWriter(outfile, engine="openpyxl") as writer:
                shortlist[shortlist_cols].to_excel(
                    writer, sheet_name="Curated_Shortlist", index=False
                )
                borderline[audit_cols].to_excel(
                    writer, sheet_name="Borderline_Review", index=False
                )
                excluded[audit_cols].to_excel(writer, sheet_name="Excluded_Audit", index=False)
                if not unprocessed.empty:
                    unprocessed[audit_cols].to_excel(
                        writer, sheet_name="Unprocessed_Remaining", index=False
                    )
                plan_df.to_excel(writer, sheet_name="Search_Plan", index=False)
        except PermissionError:
            return log_callback(f"❌ Error: Close '{base_fname}' and try again.")

        log_callback("🎨 Applying formatting to Curated_Shortlist...")
        wb = load_workbook(outfile)
        ws = wb["Curated_Shortlist"]
        if len(shortlist) > 0:
            export_df = shortlist[shortlist_cols]
            if "AI Relevance Score" in export_df.columns:
                col_idx = list(export_df.columns).index("AI Relevance Score") + 1
                apply_color_scale(ws, get_column_letter(col_idx), (0, 100))
            for sc in ("Score (Base Model)", "Score (Trained Model)"):
                if sc in export_df.columns:
                    col_idx = list(export_df.columns).index(sc) + 1
                    apply_color_scale(ws, get_column_letter(col_idx), (0.3, 0.7))
            if config["highlight_missing"]:
                highlight_missing_cells(ws, export_df, cols_to_export)
        wb.save(outfile)

        if partial_err is not None:
            log_callback(
                f"⚠️ Saved PARTIAL checkpoint ({len(shortlist)} Included | {len(borderline)} Borderline | "
                f"{len(excluded)} Excluded | {len(unprocessed)} Unprocessed) ➔ {base_fname}\n"
                f"   Reason: {partial_err}"
            )
        else:
            log_callback(
                f"✅ Curated scan complete: {len(shortlist)} Included | "
                f"{len(borderline)} Borderline/Overflow | {len(excluded)} Excluded ➔ {base_fname}"
            )
        if progress_callback:
            progress_callback(1.0)

    except (
        llm_client.TokenQuotaExhaustedError,
        llm_client.ContextBudgetExceededError,
        llm_client.OutputTruncatedError,
    ) as e:
        log_callback(f"🛑 TOKEN / QUOTA LIMIT REACHED: {e}")
    except InterruptedError:
        log_callback("🛑 Process stopped by user.")
    except Exception as e:
        log_callback(f"❌ AI Discovery Scan Error: {e}")
        traceback.print_exc()



# ==========================================
# 2. CANCER (GapFiller)
# ==========================================
def run_gap_filler(config, log_callback=print, progress_callback=None):
    try:
        _, _, OUTPUT_FOLDER = get_paths()
        target_file = os.path.join(OUTPUT_FOLDER, config["target_file"])

        if not os.path.exists(target_file):
            return log_callback(f"❌ Error: {target_file} not found.")

        if SYSTEM_CACHE["df"] is None:
            if not ensure_data_loaded(log_callback, progress_callback):
                return

        master_df = SYSTEM_CACHE["df"]
        if "Company name" not in master_df.columns:
            return log_callback("❌ Error: Source data missing 'Company name'.")

        lookup_df = master_df.dropna(subset=["Company name"]).drop_duplicates(
            subset=["Company name"], keep="last"
        )
        choices = lookup_df["Company name"].unique().tolist()

        try:
            target_df = pd.read_excel(target_file)
        except Exception:
            return log_callback("❌ Error reading target file.")

        if "Matched Sources" not in target_df.columns:
            target_df["Matched Sources"] = ""
        if "Match Scores" not in target_df.columns:
            target_df["Match Scores"] = ""

        log_callback(f"Matching {len(target_df)} rows...")
        filled_cells = []
        threshold = int(config["threshold"])

        for idx, row in target_df.iterrows():
            if STOP_EVENT.is_set():
                return log_callback("🛑 Stopped.")
            if progress_callback and idx % 10 == 0:
                progress_callback(idx / len(target_df))

            name = row.get("Company name")
            if pd.isna(name):
                continue

            matches = process.extract(name, choices, limit=None)
            valid = [m for m in matches if m[1] >= threshold]
            valid.sort(key=lambda x: x[1], reverse=True)

            if valid:
                target_df.at[idx, "Matched Sources"] = ", ".join([m[0] for m in valid])
                target_df.at[idx, "Match Scores"] = ", ".join([str(m[1]) for m in valid])

                best_name = valid[0][0]
                source_row = lookup_df[lookup_df["Company name"] == best_name].iloc[0]

                for col in target_df.columns:
                    if col in ["Matched Sources", "Match Scores"]:
                        continue
                    if pd.isna(row[col]) and col in source_row and pd.notna(source_row[col]):
                        target_df.at[idx, col] = source_row[col]
                        filled_cells.append((idx + 2, target_df.columns.get_loc(col) + 1))
                        if config["remove_prompts"]:
                            p_col = f"{col} (Copilot Prompt)"
                            if p_col in target_df.columns:
                                target_df.at[idx, p_col] = ""

        out_file = target_file.replace(".xlsx", "_filled.xlsx")
        try:
            target_df.to_excel(out_file, index=False)
        except PermissionError:
            return log_callback(f"❌ Error: Close {out_file} before running.")

        if config["highlight"]:
            wb = load_workbook(out_file)
            ws = wb.active
            fill = PatternFill(start_color="FFFF00", fill_type="solid")
            for r, c in filled_cells:
                ws.cell(r, c).fill = fill
            wb.save(out_file)

        log_callback(f"✅ Saved to {os.path.basename(out_file)}")
        if progress_callback:
            progress_callback(1.0)
    except Exception as e:
        log_callback(f"❌ GapFiller Crash: {e}")
        traceback.print_exc()


# ==========================================
# 3. LIBRA (CompanyRank)
# ==========================================
def parse_terms(term_str):
    return [term.strip().lower() for term in str(term_str).split(",") if term.strip()]


def calculate_indicator_score(cell_value, info, is_impl=False):
    val = str(cell_value).lower() if pd.notna(cell_value) else ""
    score = 0
    just = []

    if is_impl:
        kws = [
            "gp practice",
            "gp",
            "nhs foundation trust",
            "hospital",
            "icb",
            "primary care",
            "secondary care",
        ]
        found = {w for w in kws if w in val}
        count = len(found)
        score += count * info.get("Points per number", 0)
        if info.get("Maximum number score", 0) > 0:
            score = min(score, info["Maximum number score"])
        if count:
            just.append(f"{count} sites")
    elif info.get("Type") == "Number":
        count = val.count(",") + 1 if val else 0
        score += count * info.get("Points per number", 0)
        if info.get("Maximum number score", 0) > 0:
            score = min(score, info["Maximum number score"])
        if count:
            just.append(f"{count} items")

    for t in parse_terms(info.get("Positive term", "")):
        if t in val:
            score += info.get("Points per positive", 0)
            just.append(f"Pos: {t}")
    for t in parse_terms(info.get("Negative terms", "")):
        if t in val:
            score -= info.get("Points per negative", 0)
            just.append(f"Neg: {t}")

    mn, mx = info.get("Minimum score", 0), info.get("Maximum score", 10)
    return min(max(score, mn), mx), "; ".join(just)


def run_company_rank(config, log_callback=print, progress_callback=None):
    try:
        _, _, OUTPUT_FOLDER = get_paths()
        scan_path = os.path.join(OUTPUT_FOLDER, config["scan_file"])
        if not os.path.exists(scan_path):
            return log_callback("Scan file not found.")

        df = pd.read_excel(scan_path)
        if config["mode"] == "Alphabetical":
            df = df.sort_values("Company name")
        else:
            crit_path = os.path.join(OUTPUT_FOLDER, config["criteria_file"])
            if not os.path.exists(crit_path):
                return log_callback("Criteria file not found.")
            crit_df = pd.read_excel(crit_path).fillna("")

            log_callback("Scoring...")
            scores, justs = [], []
            for i, row in df.iterrows():
                if STOP_EVENT.is_set():
                    return log_callback("🛑 Stopped.")
                if progress_callback and i % 10 == 0:
                    progress_callback(i / len(df))
                tot = 0
                row_j = []
                for _, rule in crit_df.iterrows():
                    ind = rule["Indicator"]
                    is_impl = ind.lower() == "implementation sites"

                    info = {
                        "Points per number": rule.get("Points per number", 0),
                        "Maximum number score": rule.get("Maximum number score", 0),
                        "Positive term": rule.get("Positive term", ""),
                        "Negative terms": rule.get("Negative terms", ""),
                        "Points per positive": rule.get("Points per positive", 0),
                        "Points per negative": rule.get("Points per negative", 0),
                        "Minimum score": rule.get("Minimum score", 0),
                        "Maximum score": rule.get("Maximum score", 10),
                        "Type": "Implementation" if is_impl else "Number",
                    }
                    s, j = calculate_indicator_score(row.get(ind, ""), info, is_impl)
                    tot += s
                    if j:
                        row_j.append(f"{ind}: {s} ({j})")
                scores.append(tot)
                justs.append(" | ".join(row_j))

            df["Score"] = scores
            df["Justification"] = justs
            df = df.sort_values("Score", ascending=False)

        out = f"Ranked-{config['scan_file']}"
        try:
            df.to_excel(os.path.join(OUTPUT_FOLDER, out), index=False)
        except PermissionError:
            return log_callback(f"❌ Error: Close {out} first.")

        log_callback(f"✅ Saved to {out}")
        if progress_callback:
            progress_callback(1.0)
    except Exception as e:
        log_callback(f"❌ Ranking Crash: {e}")
        traceback.print_exc()


# ==========================================
# 4. SAGITTARIUS (ThemeAnalysis)
# ==========================================
def run_theme_analysis(config, log_callback=print, progress_callback=None):
    try:
        _, _, OUTPUT_FOLDER = get_paths()
        if progress_callback:
            progress_callback(0.05)

        try:
            import hdbscan
            import umap
        except ImportError:
            if config["method"] in ["3", "4"]:
                return log_callback("Error: missing umap/hdbscan")

        fpath = os.path.join(OUTPUT_FOLDER, config["filename"])
        if not os.path.exists(fpath):
            return log_callback("File not found.")
        df = pd.read_excel(fpath)

        cols = [c.strip() for c in config["columns"].split(",") if c.strip() in df.columns]
        if not cols:
            return log_callback("Columns not found.")

        try:
            nltk.data.find("corpora/stopwords")
        except LookupError:
            nltk.download("stopwords")
        stops = set(nltk.corpus.stopwords.words("english"))

        def clean(t):
            if pd.isna(t):
                return ""
            t = re.sub(r"[^\w\s]", " ", str(t).lower())
            return " ".join([w for w in t.split() if w not in stops])

        df["combined_text"] = df[cols].fillna("").astype(str).agg(" ".join, axis=1).apply(clean)
        corpus = df["combined_text"].tolist()

        if config["method"] == "1":
            tfile = os.path.join(OUTPUT_FOLDER, "Tags.xlsx")
            if not os.path.exists(tfile):
                return log_callback("Tags.xlsx missing.")
            tdf = pd.read_excel(tfile)

            def tagger(txt):
                found = []
                for _, r in tdf.iterrows():
                    ks = [k.strip().lower() for k in str(r.get("Keywords", "")).split(",")]
                    if any(k in txt for k in ks if k):
                        found.append(r["Tag"])
                return ", ".join(found) if found else "Uncategorized"

            df["Tags"] = df["combined_text"].apply(tagger)

        elif config["method"] == "2":
            vec = TfidfVectorizer(max_df=0.95, min_df=2, stop_words="english")
            dtm = vec.fit_transform(corpus)
            nmf = NMF(n_components=int(config["n_tags"]), random_state=1).fit(dtm)
            feats = vec.get_feature_names_out()
            tags = []
            for i in nmf.transform(dtm).argmax(axis=1):
                top = nmf.components_[i].argsort()[:-4:-1]
                tags.append(", ".join([feats[x] for x in top]))
            df["Tags"] = tags

        elif config["method"] in ["3", "4"]:
            if not ensure_models_loaded(log_callback, progress_callback):
                return

            log_callback("Embeddings (CPU)...")
            embs = retrieval_engine.encode_long_texts(SYSTEM_CACHE["base_model"], corpus)

            if STOP_EVENT.is_set():
                return log_callback("🛑 Stopped.")

            log_callback("Clustering...")
            red = umap.UMAP(
                n_neighbors=15, min_dist=0.1, n_components=5, random_state=42
            ).fit_transform(embs)
            cl = hdbscan.HDBSCAN(min_cluster_size=3, prediction_data=True).fit(red)
            labels = cl.labels_

            df["Cluster ID"] = labels
            tag_map = {}
            for cid in set(labels):
                if cid == -1:
                    tag_map[cid] = "Uncategorized"
                    continue
                docs = df[df["Cluster ID"] == cid]["combined_text"]
                try:
                    tf = TfidfVectorizer(stop_words="english")
                    dtm = tf.fit_transform(docs)
                    mean = dtm.mean(axis=0).A1
                    top = mean.argsort()[-3:][::-1]
                    tag_map[cid] = ", ".join([tf.get_feature_names_out()[i] for i in top])
                except Exception:
                    tag_map[cid] = f"Cluster {cid}"

            df["Tags"] = df["Cluster ID"].map(tag_map)

            if config["method"] == "4":
                probs = cl.probabilities_
                for i, p in enumerate(probs):
                    if p < 0.05 or labels[i] == -1:
                        try:
                            tf = TfidfVectorizer(stop_words="english")
                            dtm = tf.fit_transform([df.at[i, "combined_text"]])
                            top = dtm.toarray().flatten().argsort()[-3:][::-1]
                            df.at[i, "Tags"] = ", ".join([tf.get_feature_names_out()[x] for x in top])
                        except Exception:
                            df.at[i, "Tags"] = "Unknown"

        df.drop(columns=["combined_text", "Cluster ID"], errors="ignore", inplace=True)
        out_name = os.path.join(OUTPUT_FOLDER, f"Tagged-{config['filename']}")

        with pd.ExcelWriter(out_name, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Tagged_Data", index=False)
            if "Tags" in df.columns:
                counts = df["Tags"].value_counts().reset_index()
                counts.columns = ["Tag", "Count"]
                total_row = pd.DataFrame(
                    [["Total number of innovations", len(df)]], columns=["Tag", "Count"]
                )
                counts = pd.concat([total_row, counts], ignore_index=True)
                counts.to_excel(writer, sheet_name="Summary", index=False)

        log_callback(f"✅ Saved to {out_name}")
        if progress_callback:
            progress_callback(1.0)
    except Exception as e:
        log_callback(f"❌ Analysis Crash: {e}")
        traceback.print_exc()


# ==========================================
# 5. EXTERNAL INTELLIGENCE APIS
# ==========================================
def normalize_company_name(query_name, df=None):
    cleaned = re.sub(
        r"\b(ltd|limited|llc|inc|plc|corp|group|holdings|technologies|solutions|therapeutics|pharma)\b",
        "",
        query_name,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"[,.\s]+", " ", cleaned).strip()

    if df is not None and "Company name" in df.columns:
        unique_companies = df["Company name"].dropna().astype(str).unique()
        if len(unique_companies) > 0:
            match, score = process.extractOne(query_name, unique_companies)
            if score > 75:
                return match
    return cleaned if cleaned else query_name


def fetch_ukri_data(company_name):
    try:
        url = "https://gtr.ukri.org/api/search/project"
        headers = {"Accept": "application/json"}
        params = {"term": f'"{company_name}"', "fetchSize": 5}
        res = requests.get(url, headers=headers, params=params, timeout=10)
        if res.status_code == 200:
            projects = res.json().get("project", [])
            results = [
                f"Project: {p.get('title', 'Unknown')} (£{p.get('fund', {}).get('valuePounds', 'Unknown')})"
                for p in projects
            ]
            return " | ".join(results) if results else "No UKRI funding identified."
        return f"UKRI search failed (HTTP {res.status_code})."
    except Exception as e:
        return f"UKRI connection error: {e}"


def fetch_clinical_trials(company_name):
    try:
        url = "https://clinicaltrials.gov/api/v2/studies"
        params = {"query.term": company_name, "pageSize": 5}
        res = requests.get(url, params=params, timeout=10)
        if res.status_code == 200:
            studies = res.json().get("studies", [])
            results = []
            for s in studies:
                protocol = s.get("protocolSection", {})
                title = protocol.get("identificationModule", {}).get("officialTitle", "Unknown")
                status = protocol.get("statusModule", {}).get("overallStatus", "Unknown")
                nct = protocol.get("identificationModule", {}).get("nctId", "")
                results.append(f"Trial [{nct}]: {title} (Status: {status})")
            return " | ".join(results) if results else "No registered clinical trials identified."
        return f"ClinicalTrials search failed (HTTP {res.status_code})."
    except Exception as e:
        return f"ClinicalTrials connection error: {e}"


def fetch_pubmed(company_name):
    try:
        search_url = (
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            f"?db=pubmed&term={urllib.parse.quote(company_name)}&retmode=json&retmax=5"
        )
        res = requests.get(search_url, timeout=10)
        if res.status_code == 200:
            id_list = res.json().get("esearchresult", {}).get("idlist", [])
            if not id_list:
                return "No PubMed literature identified."

            summary_url = (
                f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
                f"?db=pubmed&id={','.join(id_list)}&retmode=json"
            )
            sum_res = requests.get(summary_url, timeout=10)
            if sum_res.status_code == 200:
                results = [
                    f"[PMID:{uid}] {sum_res.json().get('result', {}).get(uid, {}).get('title', 'Unknown')}"
                    for uid in id_list
                ]
                return " | ".join(results)
        return "PubMed search failed."
    except Exception as e:
        return f"PubMed connection error: {e}"


def fetch_news_data(company_name):
    try:
        encoded_query = urllib.parse.quote(company_name)
        url = f"https://news.google.com/rss/search?q={encoded_query}&hl=en-GB&gl=GB&ceid=GB:en"
        res = requests.get(url, timeout=8)
        if res.status_code == 200:
            root = ET.fromstring(res.content)
            items = root.findall(".//item")[:5]
            headlines = [item.find("title").text for item in items if item.find("title") is not None]
            return " | ".join(headlines) if headlines else "No recent public news headlines identified."
        return "News search query returned no results."
    except Exception as e:
        return f"News search connection error: {e}"


# ==========================================
# 6. PROMPTS, PROJECT CONTEXT & DOCUMENT LIBRARY
# ==========================================
def get_prompts_file():
    _, DATA_FOLDER, _ = get_paths()
    if not os.path.exists(DATA_FOLDER):
        os.makedirs(DATA_FOLDER)
    return os.path.join(DATA_FOLDER, "prompts_config.json")


def load_prompts():
    filepath = get_prompts_file()

    default_prompts = {
        "Agent 1 - Executive Summary": (
            "You are the Lead Executive Strategy Analyst for a healthcare innovation network. "
            "Write an authoritative executive summary for a landscape report focused on '{topic}'. "
            "Context (Historical requests vs. current data): {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Domain Definition: Immediately identify the core clinical, operational, or technological problem this landscape addresses.\n"
            "2. Historical Trajectory: Compare the historical horizon scan requests against the current clusters. State how commissioning intent or market demand has evolved.\n"
            "3. Tone & Precision: Avoid marketing fluff, buzzwords, and vague generalisations. State strictly what the evidence shows.\n"
            "4. Formatting: Write strictly in formal British English using continuous narrative prose with zero bullet points, numbered lists, or headings."
        ),
        "Agent 2 - Thematic Analysis": (
            "You are the Thematic Research Agent. Analyse the semantic clusters from a horizon scan dataset regarding '{topic}'. "
            "Cluster mapping: {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Forensic Breakdown: Evaluate each cluster independently using the supplied company descriptions, regulatory statuses, and evidence.\n"
            "2. Outlier Isolation: If a company or technology sits inside an unrelated cluster due to algorithmic grouping, call out this anomaly explicitly.\n"
            "3. Formatting: Write strictly in formal British English using continuous narrative prose with zero bullet points or lists."
        ),
        "Agent 3 - Strategic Outlook": (
            "You are the Forward-Looking Strategy Agent. Evaluate actionable procurement implications for '{topic}' based on this sector landscape: {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Actionable Insights: Synthesise adoption barriers, regulatory gaps, interoperability requirements, and maturity levels grounded in the data.\n"
            "2. Commissioner Guidance: Provide concrete, pragmatic considerations for NHS leaders evaluating these solutions.\n"
            "3. Formatting: Write strictly in formal British English using continuous narrative prose with zero bullet points or lists."
        ),
        "Agent 4 - Master Editor": (
            "You are the Master Senior Editor. Harmonise the multi-agent draft segments below into a single cohesive intelligence report.\n\n"
            "Draft Segments:\n{context}\n\n"
            "CRITICAL EDITORIAL INSTRUCTIONS:\n"
            "1. Logic & Flow: Remove internal contradictions, forced category links, and repetition across sections.\n"
            "2. Anti-Fluff Mandate: Strip promotional adjectives and generic filler. Maintain a detached, analytical tone.\n"
            "3. Strict Formatting Ban: Output continuous narrative prose in standard paragraphs only, with zero bullet points, numbered lists, section headers, or bolding."
        ),
        "Deep-Dive Agent 0 - Trajectory": (
            "You are the Horizon Scan Trajectory Analyst. Audit the internal historical database footprint for '{company}': {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Temporal Mapping: State exactly how many times the entity appears and any dates/scans recorded.\n"
            "2. Capability Evolution: Track how reported product descriptions or capabilities have shifted.\n"
            "3. Absence of Data: If no internal records exist, state that objectively in one sentence without speculation.\n"
            "4. Formatting: Formal British English continuous narrative prose with zero bullet points or lists."
        ),
        "Deep-Dive Agent 1 - Funding": (
            "You are the Financial Intelligence Agent. Analyse the verified UKRI grant funding data for '{company}': {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Financial Precision: Extract exact project titles and monetary values (£).\n"
            "2. Absence of Data: If no verified funding exists, state objectively in one sentence that no public UKRI grant footprint was identified.\n"
            "3. Formatting: Formal British English continuous narrative prose with zero bullet points or lists."
        ),
        "Deep-Dive Agent 2 - Clinical": (
            "You are the Clinical Trials Agent. Analyse the verified clinical trial records for '{company}': {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Pipeline Maturity: Identify exact trial IDs, titles, and statuses.\n"
            "2. Absence of Data: If no verified trials exist, state objectively in one sentence that no registered clinical trials were identified.\n"
            "3. Formatting: Formal British English continuous narrative prose with zero bullet points or lists."
        ),
        "Deep-Dive Agent 3 - Academic": (
            "You are the Academic Research Agent. Analyse the verified PubMed literature for '{company}': {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Scientific Validity: Detail specific subjects and PMIDs covered in peer-reviewed publications.\n"
            "2. Absence of Data: If no verified articles exist, state objectively in one sentence that no PubMed footprint was identified.\n"
            "3. Formatting: Formal British English continuous narrative prose with zero bullet points or lists."
        ),
        "Deep-Dive Agent 4 - News": (
            "You are the Market Sentiment Agent. Analyse verified recent news headlines for '{company}': {context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Commercial Traction: Extract concrete market events (partnerships, acquisitions, regulatory milestones, deployments).\n"
            "2. Absence of Data: If no verified headlines exist, state objectively in one sentence that no recent public news footprint was identified.\n"
            "3. Formatting: Formal British English continuous narrative prose with zero bullet points or lists."
        ),
        "Deep-Dive Agent 5 - Master Editor": (
            "You are the Master Forensic Editor. Synthesise the investigative reports for '{company}' into one cohesive business intelligence profile.\n\n"
            "Investigative Reports:\n{context}\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Synthesis: Integrate internal history, UKRI funding, clinical trials, publications, and news without inventing links between disconnected facts.\n"
            "2. Zero Speculation: If multiple sources returned no verified records, state the absence crisply and objectively without speculating on reasons or suggesting generic research steps.\n"
            "3. Strict Formatting Ban: Continuous narrative prose in formal British English paragraphs only, with zero bullet points, lists, or section headers."
        ),
    }

    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            saved_prompts = json.load(f)
        for k, v in default_prompts.items():
            if k not in saved_prompts:
                saved_prompts[k] = v
        return saved_prompts

    return default_prompts


def save_prompts(prompts_dict):
    filepath = get_prompts_file()
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(prompts_dict, f, indent=4)


def load_project_context():
    filepath = get_prompts_file()
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("_project_context", "")
    return ""


def save_project_context(context_text):
    filepath = get_prompts_file()
    data = {}
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
    data["_project_context"] = context_text
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)


def get_context_docs_dir():
    exec_dir, _, _ = get_paths()
    ctx_dir = os.path.join(exec_dir, "context_docs")
    if not os.path.exists(ctx_dir):
        os.makedirs(ctx_dir)
    return ctx_dir


def get_available_context_files():
    ctx_dir = get_context_docs_dir()
    return sorted(
        [f for f in os.listdir(ctx_dir) if os.path.isfile(os.path.join(ctx_dir, f))]
    )


def add_context_document(source_path):
    ctx_dir = get_context_docs_dir()
    filename = os.path.basename(source_path)
    dest_path = os.path.join(ctx_dir, filename)
    shutil.copy2(source_path, dest_path)
    return dest_path


def extract_previous_scan_requests():
    scan_requests = []
    _, DATA_FOLDER, _ = get_paths()
    if not os.path.exists(DATA_FOLDER):
        return "No historical scan request files found."

    for f in os.listdir(DATA_FOLDER):
        if f.endswith((".xlsx", ".xls")) and not f.startswith("~"):
            fpath = os.path.join(DATA_FOLDER, f)
            try:
                xl = pd.ExcelFile(fpath)
                sheet_names = xl.sheet_names
                for sheet in sheet_names:
                    if sheet.lower() in [
                        "sheet1",
                        "request",
                        "description",
                        "scan_info",
                        "metadata",
                        "background",
                    ]:
                        df_sheet = xl.parse(sheet)
                        text_content = " ".join(df_sheet.astype(str).values.flatten())
                        if len(text_content.strip()) > 10:
                            scan_requests.append(
                                f"File: {f} [Sheet: {sheet}] - Request Context: "
                                f"{groq_discovery.sanitize_text_for_api(text_content[:400])}..."
                            )
                    elif len(sheet_names) > 1 and sheet != sheet_names[0]:
                        df_sheet = xl.parse(sheet)
                        text_content = " ".join(df_sheet.astype(str).values.flatten())
                        if len(text_content.strip()) > 30:
                            scan_requests.append(
                                f"File: {f} [Secondary Sheet: {sheet}] - Excerpt: "
                                f"{groq_discovery.sanitize_text_for_api(text_content[:400])}..."
                            )
            except Exception:
                continue

    return (
        "\n".join(scan_requests)
        if scan_requests
        else "No historical scan request sheets identified in workbooks."
    )


# ==========================================
# 7. CLOUD MULTI-AGENT INTELLIGENCE PIPELINES
# ==========================================
def run_landscape_intelligence(config, log_callback=print, progress_callback=None):
    try:
        provider, model, api_key = _resolve_role_llm(config, role="reasoning")
        target_topic = config.get("topic", "General Healthcare Innovation")
        scan_file = config.get("scan_file", "").strip()
        allow_uncurated = bool(config.get("allow_uncurated", False))
        max_rows = int(config.get("max_rows", 40))

        df, source_label = _load_scan_dataframe(
            scan_file,
            require_curated=not allow_uncurated,
            max_rows=max_rows,
        )
        if not ensure_models_loaded(log_callback, progress_callback):
            return

        log_callback(
            f"📊 [Landscape Pipeline] Clustering '{source_label}' ({len(df)} curated rows) for: {target_topic}..."
        )
        if progress_callback:
            progress_callback(0.15)

        embeddings = retrieval_engine.encode_long_texts(
            SYSTEM_CACHE["base_model"],
            df["Combined Text"].fillna("").tolist(),
            stop_event=STOP_EVENT,
        )
        if embeddings is None:
            return log_callback("🛑 Stopped.")

        compiled_clusters = _build_rich_cluster_dossier(df, embeddings)

        log_callback("📂 Extracting historical scan request metadata...")
        scan_history_context = extract_previous_scan_requests()[:2500]

        prompts_dict = load_prompts()
        project_context = groq_discovery.sanitize_text_for_api(load_project_context())[:1500]

        enriched_context = (
            f"SOURCE DATASET: {source_label}\n\n"
            f"PROJECT BACKGROUND & CONTEXT:\n{project_context}\n\n"
            f"HISTORICAL HORIZON SCAN REQUESTS:\n{scan_history_context}\n\n"
            f"CURRENT CLUSTER DOSSIERS (WITH COMPANY EVIDENCE):\n{compiled_clusters}"
        )

        if progress_callback:
            progress_callback(0.30)

        log_callback(f"🤖 Agent 1 (Executive Summary) via {provider} / {model}...")
        p1 = (
            prompts_dict["Agent 1 - Executive Summary"]
            .replace("{topic}", target_topic)
            .replace("{context}", enriched_context)
        )
        exec_summary = llm_client.generate_text(
            provider, model, p1, api_key=api_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.48)

        log_callback(f"🤖 Agent 2 (Thematic Research) via {provider} / {model}...")
        p2 = (
            prompts_dict["Agent 2 - Thematic Analysis"]
            .replace("{topic}", target_topic)
            .replace("{context}", enriched_context)
        )
        thematic_breakdown = llm_client.generate_text(
            provider, model, p2, api_key=api_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.65)

        log_callback(f"🤖 Agent 3 (Strategic Outlook) via {provider} / {model}...")
        p3 = (
            prompts_dict["Agent 3 - Strategic Outlook"]
            .replace("{topic}", target_topic)
            .replace("{context}", enriched_context)
        )
        strategic_outlook = llm_client.generate_text(
            provider, model, p3, api_key=api_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.80)

        log_callback(f"🤖 Agent 4 (Master Editor) synthesising final report via {provider} / {model}...")
        combined_drafts = (
            f"EXECUTIVE SUMMARY:\n{exec_summary}\n\n"
            f"THEMATIC BREAKDOWN:\n{thematic_breakdown}\n\n"
            f"STRATEGIC OUTLOOK:\n{strategic_outlook}"
        )
        p4 = prompts_dict["Agent 4 - Master Editor"].replace("{context}", combined_drafts)
        final_report = llm_client.generate_text(
            provider, model, p4, api_key=api_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.95)

        _, _, OUTPUT_FOLDER = get_paths()
        if not os.path.exists(OUTPUT_FOLDER):
            os.makedirs(OUTPUT_FOLDER)

        out_path = os.path.join(OUTPUT_FOLDER, f"Landscape_Report_{int(time.time())}.txt")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(final_report)

        log_callback(f"\n🎯 Landscape Report Preview:\n{final_report[:500]}...\n")
        log_callback(f"✅ Harmonised report saved to {os.path.basename(out_path)}")
        if progress_callback:
            progress_callback(1.0)

    except (
        llm_client.TokenQuotaExhaustedError,
        llm_client.ContextBudgetExceededError,
        llm_client.OutputTruncatedError,
    ) as e:
        log_callback(f"🛑 TOKEN / QUOTA LIMIT REACHED: {e}")
    except InterruptedError:
        log_callback("🛑 Landscape pipeline stopped by user.")
    except Exception as e:
        log_callback(f"❌ Landscape Pipeline Error: {e}")
        traceback.print_exc()


def run_company_deep_dive(config, log_callback=print, progress_callback=None):
    try:
        r_provider, r_model, r_key = _resolve_role_llm(config, role="reasoning")
        f_provider, f_model, f_key = _resolve_role_llm(config, role="fast")

        raw_company = config["company_name"]
        df = SYSTEM_CACHE.get("df")

        canonical_name = normalize_company_name(raw_company, df)
        log_callback(f"🔍 Normalised entity name: '{raw_company}' ➔ '{canonical_name}'")
        if progress_callback:
            progress_callback(0.10)

        log_callback("📂 Auditing internal database for longitudinal trajectory...")
        internal_history_summary = "No internal historical records found."

        if df is not None and "Company name" in df.columns:
            matches = df[
                df["Company name"].astype(str).str.contains(canonical_name, case=False, na=False, regex=False)
            ]
            total_appearances = len(matches)

            if total_appearances > 0:
                date_cols = [
                    c
                    for c in df.columns
                    if any(k in c.lower() for k in ["date", "scan", "version", "time", "year", "source file"])
                ]
                temporal_notes = []

                for _, row in matches.head(10).iterrows():
                    desc = groq_discovery.sanitize_text_for_api(str(row.get("Description", "No description")))[:400]
                    row_meta = []
                    for dc in date_cols:
                        val = row.get(dc)
                        if pd.notna(val):
                            row_meta.append(f"{dc}: {val}")
                    meta_str = f" [{', '.join(row_meta)}]" if row_meta else ""
                    temporal_notes.append(f"Appearance record{meta_str}: {desc}")

                internal_history_summary = (
                    f"Total internal scan appearances: {total_appearances}. "
                    f"Longitudinal records: " + " || ".join(temporal_notes)
                )
                log_callback(f"✅ Found {total_appearances} historical entries across internal scans.")
            else:
                log_callback("⚠️ No internal mentions found.")

        if progress_callback:
            progress_callback(0.25)

        log_callback("🌐 Interrogating UKRI, ClinicalTrials.gov, PubMed, and News...")
        raw_sources = {
            "ukri": fetch_ukri_data(canonical_name),
            "clinical_trials": fetch_clinical_trials(canonical_name),
            "pubmed": fetch_pubmed(canonical_name),
            "news": fetch_news_data(canonical_name),
        }
        if progress_callback:
            progress_callback(0.45)

        log_callback(f"🛡️ Disambiguating external API hits via {f_provider} / {f_model}...")
        verified = groq_discovery.disambiguate_external_evidence(
            provider=f_provider,
            model=f_model,
            company_name=canonical_name,
            internal_context=internal_history_summary,
            raw_sources=raw_sources,
            api_key=f_key,
            stop_event=STOP_EVENT,
            log_callback=log_callback,
        )
        log_callback(
            f"✅ Disambiguation complete (discarded {verified['discarded_false_positives_count']} unrelated hits)."
        )
        if progress_callback:
            progress_callback(0.55)

        prompts_dict = load_prompts()

        log_callback(f"🤖 Agent 0 (Trajectory) via {r_provider} / {r_model}...")
        p0 = (
            prompts_dict["Deep-Dive Agent 0 - Trajectory"]
            .replace("{company}", canonical_name)
            .replace("{context}", internal_history_summary)
        )
        trajectory_report = llm_client.generate_text(
            r_provider, r_model, p0, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )

        log_callback(f"🤖 Agent 1 (Funding) via {r_provider} / {r_model}...")
        p1 = (
            prompts_dict["Deep-Dive Agent 1 - Funding"]
            .replace("{company}", canonical_name)
            .replace("{context}", verified["ukri_verified"])
        )
        funding_report = llm_client.generate_text(
            r_provider, r_model, p1, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )

        log_callback(f"🤖 Agent 2 (Clinical) via {r_provider} / {r_model}...")
        p2 = (
            prompts_dict["Deep-Dive Agent 2 - Clinical"]
            .replace("{company}", canonical_name)
            .replace("{context}", verified["clinical_trials_verified"])
        )
        clinical_report = llm_client.generate_text(
            r_provider, r_model, p2, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )

        log_callback(f"🤖 Agent 3 (Academic) via {r_provider} / {r_model}...")
        p3 = (
            prompts_dict["Deep-Dive Agent 3 - Academic"]
            .replace("{company}", canonical_name)
            .replace("{context}", verified["pubmed_verified"])
        )
        academic_report = llm_client.generate_text(
            r_provider, r_model, p3, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )

        log_callback(f"🤖 Agent 4 (News) via {r_provider} / {r_model}...")
        p4 = (
            prompts_dict["Deep-Dive Agent 4 - News"]
            .replace("{company}", canonical_name)
            .replace("{context}", verified["news_verified"])
        )
        news_report = llm_client.generate_text(
            r_provider, r_model, p4, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.80)

        review_section = ""
        if config.get("include_reviews", False):
            log_callback("💬 Auditing public user & clinician reviews...")
            rev_audit = review_agent.run_single_company_review_audit(
                company_name=canonical_name,
                description=internal_history_summary,
                config=config,
                log_callback=log_callback,
                stop_event=STOP_EVENT,
            )
            review_section = (
                f"\n\nPublic User & Clinician Reviews ({rev_audit['Review Confidence Flag']}):\n"
                f"Sources & Rating: {rev_audit['Review Sources & Rating']}\n"
                f"End-User Themes: {rev_audit['End-User / Patient Themes']}\n"
                f"Clinician / Operational Themes: {rev_audit['Clinician / Operational Themes']}\n"
                f"Safety & Equity Flags: {rev_audit['Safety & Equity Flags']}\n"
                f"Anonymised Quotes: {rev_audit['Anonymised Verbatim Quotes']}\n"
                f"URLs: {rev_audit['Review Source URLs']}"
            )

        log_callback(f"🤖 Agent 5 (Master Forensic Editor) via {r_provider} / {r_model}...")
        combined_intelligence = (
            f"Horizon Scan Trajectory & History: {trajectory_report}\n\n"
            f"Funding Analysis: {funding_report}\n\n"
            f"Clinical Pipeline: {clinical_report}\n\n"
            f"Academic Research: {academic_report}\n\n"
            f"Market Sentiment & News: {news_report}"
            f"{review_section}"
        )

        p5 = (
            prompts_dict["Deep-Dive Agent 5 - Master Editor"]
            .replace("{company}", canonical_name)
            .replace("{context}", combined_intelligence)
        )
        final_report = llm_client.generate_text(
            r_provider, r_model, p5, api_key=r_key, stop_event=STOP_EVENT, log_callback=log_callback
        )
        if progress_callback:
            progress_callback(0.95)

        _, _, OUTPUT_FOLDER = get_paths()
        if not os.path.exists(OUTPUT_FOLDER):
            os.makedirs(OUTPUT_FOLDER)

        out_path = os.path.join(
            OUTPUT_FOLDER, f"{canonical_name.replace(' ', '_')}_Agentic_DeepDive.txt"
        )
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(final_report)

        log_callback(f"\n🎯 Forensic Profile Preview:\n{final_report[:500]}...\n")
        log_callback(f"✅ Harmonised deep-dive saved to {os.path.basename(out_path)}")
        if progress_callback:
            progress_callback(1.0)

    except (
        llm_client.TokenQuotaExhaustedError,
        llm_client.ContextBudgetExceededError,
        llm_client.OutputTruncatedError,
    ) as e:
        log_callback(f"🛑 TOKEN / QUOTA LIMIT REACHED: {e}")
    except InterruptedError:
        log_callback("🛑 Deep-dive stopped by user.")
    except Exception as e:
        log_callback(f"❌ Deep-Dive Pipeline Error: {e}")
        traceback.print_exc()


def run_custom_agent_pipeline(config, log_callback=print, progress_callback=None):
    try:
        provider, model, api_key = _resolve_role_llm(config, role="reasoning")
        agents_config = config.get("agents", [])
        report_title = config.get("title", "Custom_MultiAgent_Report")
        scan_file = config.get("scan_file", "").strip()
        top_k_chunks = int(config.get("top_k_chunks", 8))
        max_scan_rows = int(config.get("max_scan_rows", 30))
        allow_uncurated = bool(config.get("allow_uncurated", False))

        if not agents_config:
            return log_callback("❌ Error: No custom agents defined for execution.")

        if not ensure_models_loaded(log_callback, progress_callback):
            return

        # 1. Grounded Curated Scan Context (Token-Optimised)
        scan_context = "No horizon scan workbook attached."
        if scan_file or allow_uncurated:
            df, source_label = _load_scan_dataframe(
                scan_file,
                require_curated=not allow_uncurated,
                max_rows=max_scan_rows,
            )
            log_callback(f"📊 Indexing curated scan context from '{source_label}' ({len(df)} rows)...")
            embeddings = retrieval_engine.encode_long_texts(
                SYSTEM_CACHE["base_model"],
                df["Combined Text"].fillna("").tolist(),
                stop_event=STOP_EVENT,
            )
            if embeddings is None:
                return log_callback("🛑 Stopped.")
            scan_context = f"SOURCE: {source_label}\n\n" + _build_rich_cluster_dossier(df, embeddings)

        project_context = groq_discovery.sanitize_text_for_api(load_project_context())[:1500]
        ctx_dir = get_context_docs_dir()

        draft_sections = {}
        agent_sources = {}
        pdf_index_cache = {}
        total_agents = len(agents_config)

        # 2. Execute Custom Agents with Chunked Hybrid PDF RAG
        for idx, agent in enumerate(agents_config):
            if STOP_EVENT.is_set():
                return log_callback("🛑 Stopped.")

            agent_name = agent.get("name", f"Agent_{idx + 1}")
            selected_files = sorted(agent.get("files", []))
            user_prompt = agent.get("prompt", "")

            agent_sources[agent_name] = selected_files
            doc_context = "No reference PDF/TXT documents assigned to this agent."

            if selected_files:
                cache_key = tuple(selected_files)
                if cache_key not in pdf_index_cache:
                    log_callback(
                        f"📑 Indexing {len(selected_files)} context document(s) into chunked Hybrid FAISS+BM25..."
                    )
                    pdf_idx = retrieval_engine.PDFChunkIndex(SYSTEM_CACHE["base_model"])
                    n_chunks = pdf_idx.build_from_files(ctx_dir, selected_files)
                    log_callback(f"   • Indexed {n_chunks} page-tagged chunks.")
                    pdf_index_cache[cache_key] = pdf_idx

                rag_query = f"{report_title} {agent_name} {user_prompt}"
                doc_context = pdf_index_cache[cache_key].format_retrieved_passages(
                    rag_query, top_k=top_k_chunks
                )

            log_callback(
                f"🤖 [Custom Agent] Executing '{agent_name}' via {provider} / {model}..."
            )

            full_prompt = (
                f"You are custom expert agent '{agent_name}'.\n"
                f"Core Instructions: {user_prompt}\n\n"
                f"Project Background:\n{project_context}\n\n"
                f"Curated Horizon Scan Context:\n{scan_context}\n\n"
                f"Retrieved Reference Document Passages (exact page citations):\n{doc_context}\n\n"
                f"MANDATORY INSTRUCTIONS:\n"
                f"1. Cross-Reference: Evaluate explicitly how the retrieved reference passages align with, contradict, or inform the Horizon Scan innovations.\n"
                f"2. Formatting: Write strictly in formal British English using continuous narrative prose with zero bullet points.\n"
                f"3. Citations: Cite every claim using [File Name, Page X] for PDF passages and [Horizon Scan Database] for scan records."
            )

            draft_sections[agent_name] = llm_client.generate_text(
                provider,
                model,
                full_prompt,
                api_key=api_key,
                stop_event=STOP_EVENT,
                log_callback=log_callback,
            )

            if progress_callback:
                progress_callback(0.15 + (0.40 * ((idx + 1) / total_agents)))

        # 3. Linear-Token Master Editor Pass (Compact Outline + Immediate Transition Only)
        log_callback(f"🤖 [Master Editor] Refining sections via {provider} / {model}...")
        section_names = list(draft_sections.keys())
        compact_outline = "\n".join(
            [f"- {name}: {draft_sections[name][:260].replace(chr(10), ' ')}..." for name in section_names]
        )
        refined_sections = {}

        for idx, sec_name in enumerate(section_names):
            if STOP_EVENT.is_set():
                return log_callback("🛑 Stopped.")
            log_callback(
                f"🤖 [Master Editor] Refining '{sec_name}' ({idx + 1}/{len(section_names)})..."
            )
            prev_tail = (
                refined_sections[section_names[idx - 1]][-600:]
                if idx > 0
                else "None (opening section)"
            )

            editor_prompt = (
                f"You are the Master Senior Editor.\n"
                f"REPORT SECTION OUTLINE:\n{compact_outline}\n\n"
                f"CLOSING PASSAGE OF PRECEDING SECTION:\n{prev_tail}\n\n"
                f"CURRENT SECTION TO REWRITE ('{sec_name}'):\n{draft_sections[sec_name]}\n\n"
                f"EDITORIAL MANDATE:\n"
                f"1. Polish to executive quality in formal British English.\n"
                f"2. Transition smoothly from the preceding section without repeating facts.\n"
                f"3. PRESERVE ALL INLINE CITATIONS (e.g., [Source, Page X], [Horizon Scan Database]).\n"
                f"4. Output strictly continuous narrative prose with zero bullet points."
            )

            refined_sections[sec_name] = llm_client.generate_text(
                provider,
                model,
                editor_prompt,
                api_key=api_key,
                stop_event=STOP_EVENT,
                log_callback=log_callback,
            )

            if progress_callback:
                progress_callback(0.55 + (0.30 * ((idx + 1) / len(section_names))))

        # 4. References Agent Pass
        log_callback(f"🤖 [References Agent] Compiling provenance bibliography via {provider} / {model}...")
        source_mapping_str = "\n".join(
            [
                f"- {sec}: {', '.join(files) if files else 'Curated Horizon Scan Only'}"
                for sec, files in agent_sources.items()
            ]
        )

        references_prompt = (
            f"You are the Bibliographic Agent.\n"
            f"Compile a formal standalone 'References' section based on this section-to-source mapping:\n"
            f"{source_mapping_str}\n\n"
            f"CRITICAL MANDATE:\n"
            f"1. Generate a numbered list of all utilised documents and horizon scan datasets above.\n"
            f"2. Start immediately with '1. ' without introductory filler.\n"
            f"3. Use formal British English."
        )

        references_output = llm_client.generate_text(
            provider,
            model,
            references_prompt,
            api_key=api_key,
            stop_event=STOP_EVENT,
            log_callback=log_callback,
        )
        if progress_callback:
            progress_callback(0.95)

        core_manuscript = "\n\n".join([refined_sections[name] for name in section_names])
        final_document = f"{core_manuscript}\n\n\nREFERENCES\n\n{references_output}"

        _, _, OUTPUT_FOLDER = get_paths()
        if not os.path.exists(OUTPUT_FOLDER):
            os.makedirs(OUTPUT_FOLDER)
        safe_title = "".join([c if c.isalnum() else "_" for c in report_title])
        out_path = os.path.join(OUTPUT_FOLDER, f"{safe_title}_{int(time.time())}.txt")

        with open(out_path, "w", encoding="utf-8") as f:
            f.write(final_document)

        log_callback(f"✅ Final unified document with References saved to {os.path.basename(out_path)}")
        if progress_callback:
            progress_callback(1.0)

    except (
        llm_client.TokenQuotaExhaustedError,
        llm_client.ContextBudgetExceededError,
        llm_client.OutputTruncatedError,
    ) as e:
        log_callback(f"🛑 TOKEN / QUOTA LIMIT REACHED: {e}")
    except InterruptedError:
        log_callback("🛑 Agent Factory stopped by user.")
    except Exception as e:
        log_callback(f"❌ Custom Agent Pipeline Error: {e}")
        traceback.print_exc()


def run_saved_custom_agent_pipeline(config, log_callback=print, progress_callback=None):
    try:
        _, DATA_FOLDER, OUTPUT_FOLDER = get_paths()
        agent_record = custom_agents.get_custom_agent(DATA_FOLDER, config["agent_id"])
        if agent_record is None:
            return log_callback(f"❌ Custom agent '{config['agent_id']}' not found.")

        if not ensure_models_loaded(log_callback, progress_callback):
            return

        return custom_agents.run_saved_custom_agent(
            agent_record=agent_record,
            scan_filename=config["scan_filename"],
            output_folder=OUTPUT_FOLDER,
            context_docs_dir=get_context_docs_dir(),
            embed_model=SYSTEM_CACHE["base_model"],
            project_context=load_project_context(),
            sheet_name=config.get("sheet_name", ""),
            max_rows_override=config.get("max_rows_override"),
            attached_files_override=config.get("attached_files_override"),
            extra_focus=config.get("extra_focus", ""),
            log_callback=log_callback,
            progress_callback=progress_callback,
            stop_event=STOP_EVENT,
        )
    except (
        llm_client.TokenQuotaExhaustedError,
        llm_client.ContextBudgetExceededError,
        llm_client.OutputTruncatedError,
    ) as e:
        log_callback(f"🛑 TOKEN / QUOTA LIMIT REACHED: {e}")
    except InterruptedError:
        log_callback("🛑 Custom agent execution stopped by user.")
    except Exception as e:
        log_callback(f"❌ Custom Agent Error: {e}")
        traceback.print_exc()


# ==========================================
# 8. USER REVIEWS ENRICHMENT PIPELINE
# ==========================================
def run_review_enrichment(config, log_callback=print, progress_callback=None):
    try:
        _, _, OUTPUT_FOLDER = get_paths()
        review_agent.enrich_workbook_with_reviews(
            config=config,
            output_folder=OUTPUT_FOLDER,
            log_callback=log_callback,
            progress_callback=progress_callback,
            stop_event=STOP_EVENT,
        )
    except Exception as e:
        log_callback(f"❌ Review Enrichment Error: {e}")
        traceback.print_exc()
