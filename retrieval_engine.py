# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Hybrid Retrieval, Embedding Cache & Chunked PDF RAG
"""

import hashlib
import os
import re

import faiss
import numpy as np
import pandas as pd
from rank_bm25 import BM25Okapi
from sklearn.preprocessing import normalize

SEMANTIC_CORE_COLUMNS = [
    "Company name",
    "Product Name",
    "Description",
    "Benefits",
    "Impact",
    "Case-studies",
    "Evidence",
    "Regulatory",
    "Interoperability",
    "Care setting",
    "Clinical Specialty?",
    "Maturity",
    "AI?",
]

EXCLUDED_EMBED_PREFIXES = (
    "website",
    "link",
    "contact",
    "source file",
    "organisation address",
    "email",
    "phone",
)

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "he", "in", "is", "it", "its", "of", "on", "or", "that", "the", "to",
    "was", "were", "will", "with", "this", "their", "they", "which", "can",
    "also", "into", "using", "used", "via", "across", "within", "between",
}

CLINICAL_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-/.][a-z0-9]+)*")


def tokenize_clinical(text):
    """Tokeniser preserving clinical, regulatory, and technical tokens (e.g., class-iia, hba1c, fhir)."""
    if not text:
        return []
    tokens = CLINICAL_TOKEN_RE.findall(str(text).lower())
    return [t for t in tokens if t not in STOPWORDS and len(t) > 1]


def build_semantic_core_text(row):
    """Builds clean semantic representation prioritising core capability and clinical columns."""
    parts = []
    seen_cols = set()

    for col in SEMANTIC_CORE_COLUMNS:
        if col in row.index:
            val = row[col]
            if pd.notna(val):
                val_str = str(val).strip()
                if val_str and val_str.lower() != "nan":
                    parts.append(f"{col}: {val_str}")
            seen_cols.add(col)

    for col in row.index:
        if col in seen_cols:
            continue
        col_lower = str(col).lower()
        if col_lower.startswith(EXCLUDED_EMBED_PREFIXES):
            continue
        val = row[col]
        if isinstance(val, str):
            val_str = val.strip()
            if val_str and val_str.lower() != "nan":
                parts.append(f"{col}: {val_str}")

    return " | ".join(parts)


def encode_long_texts(model, texts, window_words=180, overlap_words=35, batch_size=64, stop_event=None):
    """
    Encodes arbitrarily long texts without 256-token silent truncation by splitting
    long entries into overlapping windows and L2-normalising their mean vector.
    """
    flat_chunks = []
    chunk_spans = []

    for txt in texts:
        words = str(txt).split()
        if len(words) <= window_words:
            start_idx = len(flat_chunks)
            flat_chunks.append(" ".join(words) if words else "")
            chunk_spans.append((start_idx, start_idx + 1))
        else:
            start_idx = len(flat_chunks)
            step = max(window_words - overlap_words, 1)
            for pos in range(0, len(words), step):
                chunk = " ".join(words[pos : pos + window_words])
                flat_chunks.append(chunk)
                if pos + window_words >= len(words):
                    break
            chunk_spans.append((start_idx, len(flat_chunks)))

    if stop_event is not None and stop_event.is_set():
        return None

    chunk_embs = model.encode(
        flat_chunks,
        batch_size=batch_size,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    chunk_embs = np.asarray(chunk_embs, dtype=np.float32)

    dim = chunk_embs.shape[1]
    row_embs = np.zeros((len(texts), dim), dtype=np.float32)
    for row_i, (s, e) in enumerate(chunk_spans):
        if e - s == 1:
            row_embs[row_i] = chunk_embs[s]
        else:
            row_embs[row_i] = chunk_embs[s:e].mean(axis=0)

    return np.ascontiguousarray(normalize(row_embs), dtype=np.float32)


def compute_data_fingerprint(data_folder, base_model_id, trained_model_path):
    hasher = hashlib.sha256()
    hasher.update(f"base={base_model_id}|trained={trained_model_path}".encode("utf-8"))

    if os.path.exists(data_folder):
        files = sorted(
            f for f in os.listdir(data_folder) if f.endswith(".xlsx") and not f.startswith("~")
        )
        for fname in files:
            fpath = os.path.join(data_folder, fname)
            stat = os.stat(fpath)
            hasher.update(f"{fname}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8"))

    return hasher.hexdigest()[:16]


def load_or_build_embeddings(
    df,
    data_folder,
    base_model,
    trained_model,
    base_model_id="all-MiniLM-L6-v2",
    trained_model_path="",
    log_callback=print,
    stop_event=None,
):
    cache_dir = os.path.join(data_folder, "cache")
    if not os.path.exists(cache_dir):
        os.makedirs(cache_dir)

    fp = compute_data_fingerprint(data_folder, base_model_id, trained_model_path)
    cache_path = os.path.join(cache_dir, f"embeddings_{fp}.npz")

    if os.path.exists(cache_path):
        cached = np.load(cache_path)
        if (
            "base_embeddings" in cached
            and "trained_embeddings" in cached
            and len(cached["base_embeddings"]) == len(df)
        ):
            log_callback(f"⚡ Loaded disk-cached embeddings ({len(df):,} rows).")
            return (
                np.ascontiguousarray(cached["base_embeddings"], dtype=np.float32),
                np.ascontiguousarray(cached["trained_embeddings"], dtype=np.float32),
            )

    texts = df["Combined Text"].tolist()
    log_callback(f"⚡ Computing windowed embeddings for {len(texts):,} rows (first run or data changed)...")

    base_embs = encode_long_texts(base_model, texts, stop_event=stop_event)
    if base_embs is None:
        return None, None

    if trained_model is base_model:
        trained_embs = base_embs.copy()
    else:
        trained_embs = encode_long_texts(trained_model, texts, stop_event=stop_event)
        if trained_embs is None:
            return None, None

    np.savez_compressed(
        cache_path,
        base_embeddings=base_embs,
        trained_embeddings=trained_embs,
    )
    log_callback(f"💾 Saved embedding cache to data/cache/{os.path.basename(cache_path)}.")
    return base_embs, trained_embs


def build_bm25_index(texts):
    tokenized_corpus = [tokenize_clinical(t) for t in texts]
    return BM25Okapi(tokenized_corpus)


def apply_metadata_filters(df, filters):
    """Returns a boolean numpy array of eligible rows matching user metadata filters."""
    mask = np.ones(len(df), dtype=bool)
    if not filters:
        return mask

    if filters.get("ai_only") and "AI?" in df.columns:
        ai_vals = df["AI?"].fillna("").astype(str).str.strip().str.lower()
        mask &= ai_vals.isin({"yes", "y", "true", "1"}) | ai_vals.str.startswith("yes")

    care_filter = (filters.get("care_setting") or "").strip().lower()
    if care_filter and "Care setting" in df.columns:
        mask &= df["Care setting"].fillna("").astype(str).str.lower().str.contains(
            care_filter, regex=False
        )

    spec_filter = (filters.get("specialty") or "").strip().lower()
    if spec_filter and "Clinical Specialty?" in df.columns:
        mask &= df["Clinical Specialty?"].fillna("").astype(str).str.lower().str.contains(
            spec_filter, regex=False
        )

    if filters.get("regulatory_present") and "Regulatory" in df.columns:
        reg_vals = df["Regulatory"].fillna("").astype(str).str.strip().str.lower()
        mask &= (reg_vals != "") & (~reg_vals.isin({"none", "n/a", "na", "unknown", "no", "not verified"}))

    return mask


def hybrid_rrf_retrieve(
    system_cache,
    brief,
    search_queries,
    pool_size,
    metadata_filters=None,
    deduplicate=True,
    high_accuracy=True,
    rrf_k=60,
    stop_event=None,
):
    """
    Hybrid multi-query retrieval fusing Dense Base FAISS + Dense Trained FAISS + Sparse BM25 via RRF,
    followed by semantic/name deduplication and Cross-Encoder reranking BEFORE cutting to pool_size.
    """
    df_all = system_cache["df"]
    base_model = system_cache["base_model"]
    trained_model = system_cache["trained_model"]
    cross_model = system_cache["cross_model"]
    bm25_index = system_cache["bm25_index"]

    base_embs = np.ascontiguousarray(system_cache["base_embeddings"], dtype=np.float32)
    trained_embs = np.ascontiguousarray(system_cache["trained_embeddings"], dtype=np.float32)

    valid_mask = apply_metadata_filters(df_all, metadata_filters)
    valid_count = int(valid_mask.sum())
    if valid_count == 0:
        return pd.DataFrame()

    base_index = faiss.IndexFlatIP(base_embs.shape[1])
    base_index.add(base_embs)

    trained_index = faiss.IndexFlatIP(trained_embs.shape[1])
    trained_index.add(trained_embs)

    pre_rerank_cap = min(valid_count, max(pool_size * 3, 120))
    fetch_per_query = min(len(df_all), max(pre_rerank_cap * 2, 200))

    rrf_scores = {}
    matched_axes = {}
    best_base_sim = {}
    best_trained_sim = {}
    best_bm25 = {}

    for item in search_queries:
        if stop_event is not None and stop_event.is_set():
            return None

        q_text = item["query"]
        axis = item["axis"]

        q_base = np.ascontiguousarray(
            normalize(base_model.encode([q_text], convert_to_numpy=True)),
            dtype=np.float32,
        )
        q_trained = np.ascontiguousarray(
            normalize(trained_model.encode([q_text], convert_to_numpy=True)),
            dtype=np.float32,
        )

        b_scores, b_idxs = base_index.search(q_base, fetch_per_query)
        t_scores, t_idxs = trained_index.search(q_trained, fetch_per_query)

        rank = 0
        for row_pos, sim in zip(b_idxs[0], b_scores[0]):
            row_pos = int(row_pos)
            if row_pos < 0 or not valid_mask[row_pos]:
                continue
            rank += 1
            rrf_scores[row_pos] = rrf_scores.get(row_pos, 0.0) + (1.0 / (rrf_k + rank))
            matched_axes.setdefault(row_pos, set()).add(axis)
            best_base_sim[row_pos] = max(best_base_sim.get(row_pos, -1.0), float(sim))

        rank = 0
        for row_pos, sim in zip(t_idxs[0], t_scores[0]):
            row_pos = int(row_pos)
            if row_pos < 0 or not valid_mask[row_pos]:
                continue
            rank += 1
            rrf_scores[row_pos] = rrf_scores.get(row_pos, 0.0) + (1.0 / (rrf_k + rank))
            matched_axes.setdefault(row_pos, set()).add(axis)
            best_trained_sim[row_pos] = max(best_trained_sim.get(row_pos, -1.0), float(sim))

        q_tokens = tokenize_clinical(q_text)
        if q_tokens:
            bm_all = bm25_index.get_scores(q_tokens)
            bm_masked = np.where(valid_mask, bm_all, -1.0)
            top_bm_idxs = np.argsort(bm_masked)[::-1][:fetch_per_query]
            bm_rank = 0
            for row_pos in top_bm_idxs:
                row_pos = int(row_pos)
                score = float(bm_masked[row_pos])
                if score <= 0.0:
                    break
                bm_rank += 1
                rrf_scores[row_pos] = rrf_scores.get(row_pos, 0.0) + (1.0 / (rrf_k + bm_rank))
                matched_axes.setdefault(row_pos, set()).add(f"{axis} [BM25]")
                best_bm25[row_pos] = max(best_bm25.get(row_pos, 0.0), score)

    ranked_positions = sorted(rrf_scores.keys(), key=lambda i: rrf_scores[i], reverse=True)

    selected_positions = []
    if deduplicate:
        seen_embeddings = []
        seen_names = set()
        for pos in ranked_positions:
            if stop_event is not None and stop_event.is_set():
                return None

            row = df_all.iloc[pos]
            name = str(row.get("Company name", "")).strip().lower()
            if name and name in seen_names:
                continue

            row_emb = trained_embs[pos]
            if seen_embeddings:
                sims = np.dot(np.vstack(seen_embeddings), row_emb)
                if np.any(sims >= 0.90):
                    continue

            selected_positions.append(pos)
            seen_embeddings.append(row_emb)
            if name:
                seen_names.add(name)

            if len(selected_positions) >= pre_rerank_cap:
                break
    else:
        selected_positions = ranked_positions[:pre_rerank_cap]

    if not selected_positions:
        return pd.DataFrame()

    candidates = df_all.iloc[selected_positions].copy().reset_index(drop=True)
    candidates["RRF Score"] = [rrf_scores[p] for p in selected_positions]
    candidates["BM25 Score"] = [best_bm25.get(p, 0.0) for p in selected_positions]
    candidates["Score (Base Model)"] = [best_base_sim.get(p, 0.0) for p in selected_positions]
    candidates["Score (Trained Model)"] = [best_trained_sim.get(p, 0.0) for p in selected_positions]
    candidates["Matched Search Axes"] = [
        "; ".join(sorted(matched_axes.get(p, set()))) for p in selected_positions
    ]
    candidates["Source Origin"] = "Internal Database"
    candidates["Source URL"] = ""

    if high_accuracy:
        cand_texts = candidates["Combined Text"].tolist()
        pairs = list(zip([brief] * len(cand_texts), cand_texts))
        candidates["Cross-Encoder Score"] = cross_model.predict(pairs)
        candidates = (
            candidates.sort_values(
                by=["Cross-Encoder Score", "RRF Score"], ascending=[False, False]
            )
            .head(pool_size)
            .reset_index(drop=True)
        )
    else:
        candidates["Cross-Encoder Score"] = 0.0
        candidates = candidates.head(pool_size).reset_index(drop=True)

    return candidates


class PDFChunkIndex:
    """
    Hybrid FAISS + BM25 chunk index over PDF/TXT files in context_docs/,
    preserving exact [filename, Page X] metadata for grounded citations.
    """

    def __init__(self, embed_model, chunk_words=450, overlap_words=80):
        self.embed_model = embed_model
        self.chunk_words = chunk_words
        self.overlap_words = overlap_words
        self.chunks = []
        self.faiss_index = None
        self.bm25 = None

    def _split_words(self, text):
        words = text.split()
        if not words:
            return []
        if len(words) <= self.chunk_words:
            return [" ".join(words)]
        step = max(self.chunk_words - self.overlap_words, 1)
        out = []
        for pos in range(0, len(words), step):
            out.append(" ".join(words[pos : pos + self.chunk_words]))
            if pos + self.chunk_words >= len(words):
                break
        return out

    def build_from_files(self, ctx_dir, selected_filenames):
        import PyPDF2

        self.chunks = []
        for fname in selected_filenames:
            fpath = os.path.join(ctx_dir, fname)
            if not os.path.isfile(fpath):
                continue

            if fname.lower().endswith(".pdf"):
                with open(fpath, "rb") as f:
                    reader = PyPDF2.PdfReader(f)
                    for page_num, page in enumerate(reader.pages, start=1):
                        extracted = (page.extract_text() or "").strip()
                        if not extracted:
                            continue
                        for piece in self._split_words(extracted):
                            self.chunks.append(
                                {"source": fname, "page": page_num, "text": piece}
                            )
            else:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    raw = f.read().strip()
                for idx, piece in enumerate(self._split_words(raw), start=1):
                    self.chunks.append(
                        {"source": fname, "page": idx, "text": piece}
                    )

        if not self.chunks:
            self.faiss_index = None
            self.bm25 = None
            return 0

        texts = [c["text"] for c in self.chunks]
        embs = encode_long_texts(self.embed_model, texts)
        self.faiss_index = faiss.IndexFlatIP(embs.shape[1])
        self.faiss_index.add(embs)
        self.bm25 = build_bm25_index(texts)
        return len(self.chunks)

    def retrieve(self, query, top_k=10, rrf_k=60):
        if not self.chunks or self.faiss_index is None:
            return []

        k_fetch = min(len(self.chunks), max(top_k * 3, 25))
        q_emb = np.ascontiguousarray(
            normalize(self.embed_model.encode([query], convert_to_numpy=True)),
            dtype=np.float32,
        )
        _, d_idxs = self.faiss_index.search(q_emb, k_fetch)

        rrf = {}
        for rank, idx in enumerate(d_idxs[0], start=1):
            idx = int(idx)
            if idx >= 0:
                rrf[idx] = rrf.get(idx, 0.0) + (1.0 / (rrf_k + rank))

        q_tokens = tokenize_clinical(query)
        if q_tokens and self.bm25 is not None:
            bm_scores = self.bm25.get_scores(q_tokens)
            top_bm = np.argsort(bm_scores)[::-1][:k_fetch]
            for rank, idx in enumerate(top_bm, start=1):
                idx = int(idx)
                if bm_scores[idx] <= 0.0:
                    break
                rrf[idx] = rrf.get(idx, 0.0) + (1.0 / (rrf_k + rank))

        ranked = sorted(rrf.keys(), key=lambda i: rrf[i], reverse=True)[:top_k]
        return [self.chunks[i] for i in ranked]

    def format_retrieved_passages(self, query, top_k=10):
        hits = self.retrieve(query, top_k=top_k)
        if not hits:
            return "No matching passages retrieved from selected context documents."
        blocks = []
        for h in hits:
            blocks.append(f"[{h['source']}, Page {h['page']}]\n{h['text']}")
        return "\n\n".join(blocks)
