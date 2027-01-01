# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Interactive Scan Assistant (Hybrid Tool-Calling Chatbot)
"""

import json
import os
import time

import faiss
import numpy as np
import pandas as pd
import requests
from sklearn.preprocessing import normalize

import backend
import groq_discovery
import llm_client
import retrieval_engine
import review_agent

MAX_TOOL_ITERATIONS = 8
MAX_ROWS_PER_TOOL_RESPONSE = 20


def list_output_workbooks(output_folder):
    if not os.path.exists(output_folder):
        return []
    files = [
        f
        for f in os.listdir(output_folder)
        if f.endswith((".xlsx", ".xls")) and not f.startswith("~")
    ]
    files.sort(
        key=lambda fname: os.path.getmtime(os.path.join(output_folder, fname)),
        reverse=True,
    )
    return files


def _json_safe(val):
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    if isinstance(val, (np.integer,)):
        return int(val)
    if isinstance(val, (np.floating,)):
        return float(val)
    if isinstance(val, (pd.Timestamp,)):
        return val.isoformat()
    if pd.isna(val):
        return None
    return val


def _sanitize_row(row, sheet_name, df_index, columns=None, max_cell_chars=420):
    cols = columns if columns else list(row.index)
    record = {
        "excel_row": int(df_index) + 2,
        "sheet": sheet_name,
    }
    for col in cols:
        if col not in row.index:
            continue
        col_lower = str(col).lower()
        if any(term in col_lower for term in groq_discovery.SENSITIVE_COLUMN_TERMS):
            continue
        if col_lower in ("combined text", "source index"):
            continue
        val = _json_safe(row[col])
        if val is None:
            continue
        val_str = str(val).strip()
        if not val_str or val_str.lower() == "nan":
            continue
        cleaned = groq_discovery.sanitize_text_for_api(val_str)
        if len(cleaned) > max_cell_chars:
            cleaned = cleaned[:max_cell_chars] + "..."
        record[str(col)] = cleaned
    return record


TOOL_SPECS = [
    {
        "name": "get_scan_overview",
        "description": (
            "Return the loaded horizon scan workbook metadata: available sheets and row counts, "
            "safe column names, Search_Plan criteria (if present), and exact frequency counts "
            "for key categorical columns (AI?, AI Decision, Care setting, Maturity, Source Origin, Cluster ID)."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "query_scan_table",
        "description": (
            "Run deterministic Pandas filtering, exact counting, and sorting on a sheet in the "
            "loaded horizon scan workbook. Always use this tool for exact counts, filtering by "
            "regulatory/NHS/AI/maturity status, inspecting Borderline_Review or Excluded_Audit, "
            "or ranking top companies by score."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sheet": {
                    "type": "string",
                    "description": "Sheet name to query (leave empty for the primary sheet).",
                },
                "filters": {
                    "type": "array",
                    "description": "List of filter conditions combined with logical AND.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "op": {
                                "type": "string",
                                "enum": [
                                    "equals",
                                    "contains",
                                    "not_contains",
                                    "non_empty",
                                    "empty",
                                    "gte",
                                    "lte",
                                ],
                            },
                            "value": {
                                "type": "string",
                                "description": "Comparison value (unused for non_empty/empty).",
                            },
                        },
                        "required": ["column", "op"],
                        "additionalProperties": False,
                    },
                },
                "sort_by": {
                    "type": "string",
                    "description": "Optional column name to sort matching rows by.",
                },
                "descending": {
                    "type": "boolean",
                    "description": "Sort descending when true (default true).",
                },
                "columns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of columns to return for each matching row.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum rows to return (1 to 25; total_matching_rows always reports the full exact count).",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_scan_semantic",
        "description": (
            "Run Hybrid FAISS + BM25 semantic search across innovations in the loaded scan workbook. "
            "Use for conceptual questions, finding relevant case studies, clinical mechanisms, or "
            "matching innovations to strategic themes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Semantic and keyword search query.",
                },
                "sheet": {
                    "type": "string",
                    "description": "Optional sheet name (defaults to primary sheet).",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Number of matching rows to return (1 to 15).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_company_record",
        "description": (
            "Retrieve the full sanitised record(s) for a specific company or product from the "
            "loaded scan workbook, including descriptions, case studies, regulatory details, "
            "curation rationale, and any user review columns."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "company_name": {
                    "type": "string",
                    "description": "Company or product name (substring match, case-insensitive).",
                },
                "sheet": {
                    "type": "string",
                    "description": "Optional sheet name (empty searches across all sheets).",
                },
            },
            "required": ["company_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_policy_pdfs",
        "description": (
            "Search the indexed reference PDF/TXT documents attached to this session (e.g. NHS "
            "strategy or clinical guidance) using Hybrid FAISS + BM25 retrieval. Returns verbatim "
            "passages tagged with [File Name, Page X] for exact citation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Policy, strategic shift, or clinical requirement to search for.",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Number of page-tagged passages to retrieve (1 to 12).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_live_due_diligence",
        "description": (
            "Run on-demand live external verification for a single company across UKRI grants, "
            "ClinicalTrials.gov, PubMed, recent UK news (disambiguated against internal scan context), "
            "and optionally App Store / Google Play / grounded web user reviews. Use only when the "
            "user explicitly asks for external verification, trials, funding, news, or user reviews."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "company_name": {
                    "type": "string",
                    "description": "Exact company name to verify externally.",
                },
                "include_reviews": {
                    "type": "boolean",
                    "description": "When true, also runs the public user & clinician review audit.",
                },
            },
            "required": ["company_name"],
            "additionalProperties": False,
        },
    },
]


def _build_openai_tools():
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
        }
        for spec in TOOL_SPECS
    ]


def _build_gemini_tools():
    from google.genai import types

    declarations = [
        types.FunctionDeclaration(
            name=spec["name"],
            description=spec["description"],
            parameters_json_schema=spec["parameters"],
        )
        for spec in TOOL_SPECS
    ]
    return [types.Tool(function_declarations=declarations)]


class ScanChatSession:
    def __init__(self, output_folder, context_docs_dir):
        self.output_folder = output_folder
        self.context_docs_dir = context_docs_dir

        self.scan_filename = None
        self.primary_sheet = None
        self.sheets = {}
        self.sheet_indices = {}
        self.pdf_files = []
        self.pdf_index = None
        self.history = []

    def _trim_history_for_budget(self, system_prompt, user_message, provider, model, log_callback=None):
        cfg = llm_client.load_llm_config()
        model_limit = llm_client.get_model_context_limit(model)
        budget_cap = min(
            model_limit - 4096,
            int(cfg.get("max_input_tokens_per_call", 24000)),
        )
        history_budget = max(1500, int(budget_cap * 0.55))

        base_tokens = llm_client.estimate_tokens(system_prompt) + llm_client.estimate_tokens(user_message) + 800
        kept = []
        running = base_tokens
        for turn in reversed(self.history[-12:]):
            t_cost = llm_client.estimate_tokens(turn["content"])
            if running + t_cost > history_budget:
                break
            kept.append(turn)
            running += t_cost

        kept.reverse()
        dropped = len(self.history[-12:]) - len(kept)
        if dropped > 0 and log_callback:
            log_callback(f"✂️ [Scan Assistant] Trimmed {dropped} older turn(s) to stay within token budget.")
        return kept

    def _run_groq_turn(
        self, api_key, model, system_prompt, user_message, config, log_callback, stop_event
    ):
        client = llm_client._groq_client(api_key)
        tools = _build_openai_tools()
        trimmed_history = self._trim_history_for_budget(
            system_prompt, user_message, "Groq", model, log_callback
        )

        messages = [{"role": "system", "content": system_prompt}]
        for turn in trimmed_history:
            messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": user_message})

        tools_used = []
        for _ in range(MAX_TOOL_ITERATIONS):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Scan Assistant stopped by user.")

            est_in = llm_client.estimate_tokens(json.dumps(messages, ensure_ascii=False))
            llm_client.check_context_budget("Groq", model, json.dumps(messages, ensure_ascii=False))

            def _call():
                resp = client.chat.completions.create(
                    model=model,
                    temperature=0.1,
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                )
                choice = resp.choices[0]
                llm_client._record_openai_usage(
                    "Groq", model, getattr(resp, "usage", None), est_in, choice.message.content or ""
                )
                if choice.finish_reason == "length":
                    raise llm_client.OutputTruncatedError("Groq", model, choice.finish_reason)
                return choice.message

            msg = llm_client.execute_with_token_guard(
                "Groq", model, _call, stop_event=stop_event, log_callback=log_callback
            )

            if not msg.tool_calls:
                content = (msg.content or "").strip()
                if not content:
                    raise ValueError(f"Groq model '{model}' returned an empty response.")
                return content, tools_used

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments or "{}",
                            },
                        }
                        for tc in msg.tool_calls
                    ],
                }
            )

            for tc in msg.tool_calls:
                fn_name = tc.function.name
                fn_args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                tools_used.append(fn_name)
                result = self._dispatch_tool(fn_name, fn_args, config, log_callback)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": fn_name,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        raise RuntimeError(
            f"Scan Assistant exceeded maximum tool iterations ({MAX_TOOL_ITERATIONS}) without producing a final answer."
        )

    def _run_hf_turn(
        self, api_key, model, system_prompt, user_message, config, log_callback, stop_event
    ):
        tools = _build_openai_tools()
        trimmed_history = self._trim_history_for_budget(
            system_prompt, user_message, "HuggingFace", model, log_callback
        )

        messages = [{"role": "system", "content": system_prompt}]
        for turn in trimmed_history:
            messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": user_message})

        tools_used = []
        for _ in range(MAX_TOOL_ITERATIONS):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Scan Assistant stopped by user.")

            est_in = llm_client.estimate_tokens(json.dumps(messages, ensure_ascii=False))
            llm_client.check_context_budget("HuggingFace", model, json.dumps(messages, ensure_ascii=False))

            payload = {
                "model": model,
                "temperature": 0.1,
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
            }

            def _call():
                data = llm_client._hf_chat_request(api_key, payload)
                choice = data["choices"][0]
                msg_dict = choice["message"]
                llm_client._record_openai_usage(
                    "HuggingFace", model, data.get("usage"), est_in, msg_dict.get("content") or ""
                )
                if choice.get("finish_reason") == "length":
                    raise llm_client.OutputTruncatedError("HuggingFace", model, "length")
                return msg_dict

            msg = llm_client.execute_with_token_guard(
                "HuggingFace", model, _call, stop_event=stop_event, log_callback=log_callback
            )

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                content = (msg.get("content") or "").strip()
                if not content:
                    raise ValueError(f"HuggingFace model '{model}' returned an empty response.")
                return content, tools_used

            messages.append(msg)

            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                raw_args = tc["function"].get("arguments") or "{}"
                fn_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                tools_used.append(fn_name)
                result = self._dispatch_tool(fn_name, fn_args, config, log_callback)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": fn_name,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        raise RuntimeError(
            f"Scan Assistant exceeded maximum tool iterations ({MAX_TOOL_ITERATIONS}) without producing a final answer."
        )

    def _run_gemini_turn(
        self, api_key, model, system_prompt, user_message, config, log_callback, stop_event
    ):
        from google.genai import types

        client = llm_client._gemini_client(api_key)
        gemini_tools = _build_gemini_tools()
        trimmed_history = self._trim_history_for_budget(
            system_prompt, user_message, "Gemini", model, log_callback
        )

        contents = []
        for turn in trimmed_history:
            role = "user" if turn["role"] == "user" else "model"
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=turn["content"])]))
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_message)]))

        gen_config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=gemini_tools,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        tools_used = []
        for _ in range(MAX_TOOL_ITERATIONS):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Scan Assistant stopped by user.")

            est_in = llm_client.estimate_tokens(system_prompt) + llm_client.estimate_tokens(user_message)

            def _call():
                resp = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=gen_config,
                )
                llm_client._record_gemini_usage(model, resp, est_in, resp.text or "")
                llm_client._check_gemini_truncation(model, resp)
                return resp

            resp = llm_client.execute_with_token_guard(
                "Gemini", model, _call, stop_event=stop_event, log_callback=log_callback
            )

            function_calls = resp.function_calls or []
            if not function_calls:
                text = (resp.text or "").strip()
                if not text:
                    raise ValueError(f"Gemini model '{model}' returned an empty response.")
                return text, tools_used

            if resp.candidates and resp.candidates[0].content:
                contents.append(resp.candidates[0].content)

            response_parts = []
            for fc in function_calls:
                fn_name = fc.name
                fn_args = dict(fc.args) if fc.args else {}
                tools_used.append(fn_name)
                result = self._dispatch_tool(fn_name, fn_args, config, log_callback)
                response_parts.append(
                    types.Part(
                        function_response=types.FunctionResponse(
                            name=fn_name,
                            id=getattr(fc, "id", None),
                            response={"result": result},
                        )
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        raise RuntimeError(
            f"Scan Assistant exceeded maximum tool iterations ({MAX_TOOL_ITERATIONS}) without producing a final answer."
        )


    def is_loaded(self):
        return self.scan_filename is not None and self.primary_sheet in self.sheets

    def reset_history(self):
        self.history = []

    def load_context(self, scan_filename, selected_pdf_files=None, log_callback=print, stop_event=None):
        fpath = os.path.join(self.output_folder, scan_filename)
        if not os.path.exists(fpath):
            raise FileNotFoundError(f"Scan workbook not found in output/: {scan_filename}")

        if not backend.ensure_models_loaded(log_callback, None):
            raise RuntimeError("Failed to load local embedding model for Scan Assistant.")

        embed_model = backend.SYSTEM_CACHE["base_model"]
        log_callback(f"📂 Loading scan workbook '{scan_filename}'...")

        xl = pd.ExcelFile(fpath)
        loaded_sheets = {}
        for sname in xl.sheet_names:
            df = xl.parse(sname)
            df.columns = [str(c).strip() for c in df.columns]
            loaded_sheets[sname] = df

        if not loaded_sheets:
            raise ValueError(f"Workbook '{scan_filename}' contains no readable sheets.")

        primary = (
            "Curated_Shortlist"
            if "Curated_Shortlist" in loaded_sheets
            else xl.sheet_names[0]
        )

        sheet_indices = {}
        for sname, df in loaded_sheets.items():
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Scan loading stopped by user.")
            if sname == "Search_Plan" or df.empty:
                continue
            texts = [
                retrieval_engine.build_semantic_core_text(df.iloc[i])
                for i in range(len(df))
            ]
            embs = retrieval_engine.encode_long_texts(embed_model, texts, stop_event=stop_event)
            if embs is None:
                raise InterruptedError("Scan indexing stopped by user.")
            f_idx = faiss.IndexFlatIP(embs.shape[1])
            f_idx.add(embs)
            bm25 = retrieval_engine.build_bm25_index(texts)
            sheet_indices[sname] = {"faiss": f_idx, "bm25": bm25}

        pdf_files = sorted(selected_pdf_files or [])
        pdf_index = None
        pdf_chunks = 0
        if pdf_files:
            log_callback(f"📑 Indexing {len(pdf_files)} attached context document(s)...")
            pdf_index = retrieval_engine.PDFChunkIndex(embed_model)
            pdf_chunks = pdf_index.build_from_files(self.context_docs_dir, pdf_files)
            log_callback(f"   • Indexed {pdf_chunks} page-tagged chunks from context_docs/.")

        self.scan_filename = scan_filename
        self.primary_sheet = primary
        self.sheets = loaded_sheets
        self.sheet_indices = sheet_indices
        self.pdf_files = pdf_files
        self.pdf_index = pdf_index
        self.history = []

        log_callback(
            f"✅ Scan Assistant ready: '{scan_filename}' ({len(loaded_sheets[primary])} rows in "
            f"{primary}, {len(loaded_sheets)} sheet(s), {pdf_chunks} PDF chunks)."
        )
        return {
            "scan_file": scan_filename,
            "primary_sheet": primary,
            "sheets": {k: len(v) for k, v in loaded_sheets.items()},
            "pdf_files": pdf_files,
            "pdf_chunks": pdf_chunks,
        }

    # ==========================================
    # TOOL IMPLEMENTATIONS
    # ==========================================
    def _resolve_sheet(self, sheet_name=None):
        target = (sheet_name or "").strip() or self.primary_sheet
        if target not in self.sheets:
            raise ValueError(
                f"Sheet '{target}' does not exist. Available sheets: {', '.join(self.sheets.keys())}."
            )
        return target, self.sheets[target]

    def _tool_get_scan_overview(self):
        primary_df = self.sheets[self.primary_sheet]
        safe_cols = [
            c
            for c in primary_df.columns
            if not any(term in str(c).lower() for term in groq_discovery.SENSITIVE_COLUMN_TERMS)
            and str(c).lower() not in ("combined text", "source index")
        ]

        categorical_summary = {}
        for col in [
            "AI?",
            "AI Decision",
            "Source Origin",
            "Care setting",
            "Maturity",
            "Cluster ID",
            "Review Confidence Flag",
        ]:
            if col in primary_df.columns:
                vc = primary_df[col].fillna("(Blank)").astype(str).value_counts().head(12)
                categorical_summary[col] = {str(k): int(v) for k, v in vc.items()}

        search_plan_rows = []
        if "Search_Plan" in self.sheets:
            sp_df = self.sheets["Search_Plan"]
            for i in range(min(len(sp_df), 30)):
                search_plan_rows.append(_sanitize_row(sp_df.iloc[i], "Search_Plan", i))

        return {
            "workbook": self.scan_filename,
            "primary_sheet": self.primary_sheet,
            "sheets_row_counts": {k: int(len(v)) for k, v in self.sheets.items()},
            "primary_columns": safe_cols,
            "categorical_counts": categorical_summary,
            "search_plan": search_plan_rows,
            "attached_context_pdfs": self.pdf_files,
        }

    def _tool_query_scan_table(
        self,
        sheet="",
        filters=None,
        sort_by="",
        descending=True,
        columns=None,
        limit=15,
    ):
        sheet_name, df = self._resolve_sheet(sheet)
        mask = pd.Series(True, index=df.index)

        for flt in filters or []:
            col = flt["column"]
            op = flt["op"]
            val = flt.get("value", "")

            if col not in df.columns:
                return {
                    "error": f"Column '{col}' not found in sheet '{sheet_name}'.",
                    "available_columns": [
                        c
                        for c in df.columns
                        if not any(t in str(c).lower() for t in groq_discovery.SENSITIVE_COLUMN_TERMS)
                    ],
                }

            series = df[col]
            str_series = series.fillna("").astype(str).str.strip()

            if op == "non_empty":
                mask &= (str_series != "") & (~str_series.str.lower().isin({"nan", "none", "n/a", "na", "not verified"}))
            elif op == "empty":
                mask &= (str_series == "") | (str_series.str.lower().isin({"nan", "none", "n/a", "na", "not verified"}))
            elif op == "equals":
                mask &= str_series.str.lower() == str(val).strip().lower()
            elif op == "contains":
                mask &= str_series.str.lower().str.contains(str(val).strip().lower(), regex=False)
            elif op == "not_contains":
                mask &= ~str_series.str.lower().str.contains(str(val).strip().lower(), regex=False)
            elif op in ("gte", "lte"):
                num_series = pd.to_numeric(series, errors="coerce")
                threshold = float(val)
                mask &= (num_series >= threshold) if op == "gte" else (num_series <= threshold)

        matched = df[mask].copy()
        total_matching = int(len(matched))

        if sort_by and sort_by in matched.columns:
            numeric_try = pd.to_numeric(matched[sort_by], errors="coerce")
            if numeric_try.notna().sum() > 0:
                matched["_sort_key"] = numeric_try
                matched = matched.sort_values(
                    by="_sort_key", ascending=not bool(descending), na_position="last"
                ).drop(columns=["_sort_key"])
            else:
                matched = matched.sort_values(
                    by=sort_by, ascending=not bool(descending), na_position="last"
                )

        clamped_limit = max(1, min(int(limit or 15), MAX_ROWS_PER_TOOL_RESPONSE))
        rows_out = [
            _sanitize_row(matched.loc[idx], sheet_name, idx, columns=columns)
            for idx in matched.index[:clamped_limit]
        ]

        return {
            "sheet": sheet_name,
            "total_sheet_rows": int(len(df)),
            "total_matching_rows": total_matching,
            "returned_rows": len(rows_out),
            "rows": rows_out,
        }

    def _tool_search_scan_semantic(self, query, sheet="", top_k=8):
        sheet_name, df = self._resolve_sheet(sheet)
        if sheet_name not in self.sheet_indices:
            return {"error": f"Sheet '{sheet_name}' has no semantic index."}

        idx_bundle = self.sheet_indices[sheet_name]
        embed_model = backend.SYSTEM_CACHE["base_model"]
        k = max(1, min(int(top_k or 8), 15))
        k_fetch = min(len(df), max(k * 3, 25))
        rrf_k = 60

        q_emb = np.ascontiguousarray(
            normalize(embed_model.encode([query], convert_to_numpy=True)),
            dtype=np.float32,
        )
        _, d_idxs = idx_bundle["faiss"].search(q_emb, k_fetch)

        rrf = {}
        for rank, row_pos in enumerate(d_idxs[0], start=1):
            row_pos = int(row_pos)
            if row_pos >= 0:
                rrf[row_pos] = rrf.get(row_pos, 0.0) + (1.0 / (rrf_k + rank))

        q_tokens = retrieval_engine.tokenize_clinical(query)
        if q_tokens:
            bm_scores = idx_bundle["bm25"].get_scores(q_tokens)
            top_bm = np.argsort(bm_scores)[::-1][:k_fetch]
            for rank, row_pos in enumerate(top_bm, start=1):
                row_pos = int(row_pos)
                if bm_scores[row_pos] <= 0.0:
                    break
                rrf[row_pos] = rrf.get(row_pos, 0.0) + (1.0 / (rrf_k + rank))

        ranked_pos = sorted(rrf.keys(), key=lambda i: rrf[i], reverse=True)[:k]
        rows_out = [
            _sanitize_row(df.iloc[pos], sheet_name, df.index[pos])
            for pos in ranked_pos
        ]
        return {
            "sheet": sheet_name,
            "query": query,
            "returned_rows": len(rows_out),
            "rows": rows_out,
        }

    def _tool_get_company_record(self, company_name, sheet=""):
        target_q = company_name.strip().lower()
        sheets_to_check = [sheet] if sheet and sheet.strip() else list(self.sheets.keys())
        matches = []

        for sname in sheets_to_check:
            if sname not in self.sheets or sname == "Search_Plan":
                continue
            df = self.sheets[sname]
            name_cols = [c for c in ("Company name", "Product Name") if c in df.columns]
            if not name_cols:
                continue
            mask = pd.Series(False, index=df.index)
            for nc in name_cols:
                mask |= df[nc].fillna("").astype(str).str.lower().str.contains(target_q, regex=False)
            for idx in df[mask].index[:10]:
                matches.append(_sanitize_row(df.loc[idx], sname, idx, max_cell_chars=2000))

        return {
            "query": company_name,
            "match_count": len(matches),
            "records": matches,
        }

    def _tool_search_policy_pdfs(self, query, top_k=8):
        if self.pdf_index is None or not self.pdf_files:
            return {
                "status": "no_pdfs_loaded",
                "message": "No context PDFs or TXT files are attached to this chat session.",
            }
        k = max(1, min(int(top_k or 8), 12))
        hits = self.pdf_index.retrieve(query, top_k=k)
        return {
            "query": query,
            "attached_files": self.pdf_files,
            "passages": [
                {
                    "citation": f"[{h['source']}, Page {h['page']}]",
                    "text": h["text"],
                }
                for h in hits
            ],
        }

    def _tool_run_live_due_diligence(
        self,
        company_name,
        include_reviews=False,
        config=None,
        log_callback=print,
    ):
        cfg = config or {}
        f_provider, f_model, f_key = backend._resolve_role_llm(cfg, role="fast")

        internal_hits = self._tool_get_company_record(company_name)
        internal_summary = (
            json.dumps(internal_hits["records"][:3], ensure_ascii=False)
            if internal_hits["records"]
            else "No internal scan record found."
        )
        product_name = ""
        description = internal_summary
        if internal_hits["records"]:
            first = internal_hits["records"][0]
            product_name = str(first.get("Product Name", ""))
            description = str(first.get("Description", internal_summary))

        log_callback(f"🌐 [Live Tool] Querying UKRI, ClinicalTrials.gov, PubMed & News for '{company_name}'...")
        raw_sources = {
            "ukri": backend.fetch_ukri_data(company_name),
            "clinical_trials": backend.fetch_clinical_trials(company_name),
            "pubmed": backend.fetch_pubmed(company_name),
            "news": backend.fetch_news_data(company_name),
        }

        verified = groq_discovery.disambiguate_external_evidence(
            provider=f_provider,
            model=f_model,
            company_name=company_name,
            internal_context=internal_summary,
            raw_sources=raw_sources,
            api_key=f_key,
        )

        payload = {
            "company_name": company_name,
            "verified_external_records": verified,
        }

        if include_reviews:
            log_callback(f"💬 [Live Tool] Auditing public user reviews for '{company_name}'...")
            payload["public_user_reviews"] = review_agent.run_single_company_review_audit(
                company_name=company_name,
                product_name=product_name,
                description=description,
                config=cfg,
                log_callback=log_callback,
            )

        return payload

    def _dispatch_tool(self, fn_name, fn_args, config, log_callback):
        args = fn_args or {}
        log_callback(f"🔧 [Scan Assistant Tool] {fn_name}({json.dumps(args, ensure_ascii=False)})")

        if fn_name == "get_scan_overview":
            return self._tool_get_scan_overview()
        if fn_name == "query_scan_table":
            return self._tool_query_scan_table(
                sheet=args.get("sheet", ""),
                filters=args.get("filters"),
                sort_by=args.get("sort_by", ""),
                descending=args.get("descending", True),
                columns=args.get("columns"),
                limit=args.get("limit", 15),
            )
        if fn_name == "search_scan_semantic":
            return self._tool_search_scan_semantic(
                query=args["query"],
                sheet=args.get("sheet", ""),
                top_k=args.get("top_k", 8),
            )
        if fn_name == "get_company_record":
            return self._tool_get_company_record(
                company_name=args["company_name"],
                sheet=args.get("sheet", ""),
            )
        if fn_name == "search_policy_pdfs":
            return self._tool_search_policy_pdfs(
                query=args["query"],
                top_k=args.get("top_k", 8),
            )
        if fn_name == "run_live_due_diligence":
            return self._tool_run_live_due_diligence(
                company_name=args["company_name"],
                include_reviews=bool(args.get("include_reviews", False)),
                config=config,
                log_callback=log_callback,
            )
        raise ValueError(f"Unknown tool requested by model: '{fn_name}'.")

    # ==========================================
    # MULTI-PROVIDER CONVERSATION LOOP
    # ==========================================
    def _build_system_prompt(self):
        sheets_desc = ", ".join([f"{k} ({len(v)} rows)" for k, v in self.sheets.items()])
        pdfs_desc = ", ".join(self.pdf_files) if self.pdf_files else "None attached"
        project_ctx = groq_discovery.sanitize_text_for_api(backend.load_project_context()).strip()

        base = (
            "You are the Horizon Scanner Intelligence Assistant for NHS digital health analysts "
            "and commissioners. Answer questions strictly from the loaded horizon scan workbook, "
            "attached policy PDFs, and on-demand verification tools.\n\n"
            f"LOADED WORKBOOK: {self.scan_filename}\n"
            f"PRIMARY SHEET: {self.primary_sheet}\n"
            f"SHEETS: {sheets_desc}\n"
            f"ATTACHED CONTEXT DOCUMENTS: {pdfs_desc}\n"
        )
        if project_ctx:
            base += f"\nPROJECT CONTEXT:\n{project_ctx}\n"

        base += (
            "\nMANDATORY RULES:\n"
            "1. Never guess counts, vendor attributes, regulatory statuses, or PDF claims from memory. "
            "Always call the appropriate tool first.\n"
            "2. Use `query_scan_table` for any counting, filtering, sorting, or inspecting Borderline/Excluded rows.\n"
            "3. Use `search_scan_semantic` for conceptual matches, case studies, or thematic grouping.\n"
            "4. Use `search_policy_pdfs` whenever cross-referencing attached NHS strategy or policy PDFs.\n"
            "5. Cite every factual claim inline using exact provenance:\n"
            "   - Scan rows: [Scan: <Sheet> Row <excel_row> - <Company name>]\n"
            "   - Context PDFs: [<File Name>, Page <X>]\n"
            "   - Live external checks: [Live: UKRI / ClinicalTrials / PubMed / News / Reviews]\n"
            "6. Write in concise, analytical British English without marketing filler. If evidence is "
            "missing in the scan, state that gap explicitly."
        )
        return base

    def ask(self, user_message, config=None, log_callback=print, stop_event=None):
        if not self.is_loaded():
            raise ValueError("Load a completed scan workbook before starting a chat.")

        cfg = config or {}
        provider, model, explicit_key = backend._resolve_role_llm(cfg, role="reasoning")
        api_key = llm_client.resolve_api_key(provider, explicit_key)
        system_prompt = self._build_system_prompt()
        clean_user_msg = groq_discovery.sanitize_text_for_api(user_message.strip())

        log_callback(f"💬 [Scan Assistant] Processing query via {provider} / {model}...")

        if provider == "Groq":
            answer, tools_used = self._run_groq_turn(
                api_key=api_key,
                model=model,
                system_prompt=system_prompt,
                user_message=clean_user_msg,
                config=cfg,
                log_callback=log_callback,
                stop_event=stop_event,
            )
        elif provider == "Gemini":
            answer, tools_used = self._run_gemini_turn(
                api_key=api_key,
                model=model,
                system_prompt=system_prompt,
                user_message=clean_user_msg,
                config=cfg,
                log_callback=log_callback,
                stop_event=stop_event,
            )
        elif provider == "HuggingFace":
            answer, tools_used = self._run_hf_turn(
                api_key=api_key,
                model=model,
                system_prompt=system_prompt,
                user_message=clean_user_msg,
                config=cfg,
                log_callback=log_callback,
                stop_event=stop_event,
            )
        else:
            raise ValueError(f"Unsupported provider for Scan Assistant: '{provider}'.")

        self.history.append({"role": "user", "content": clean_user_msg})
        self.history.append({"role": "assistant", "content": answer, "tools_used": tools_used})
        return {"answer": answer, "tools_used": tools_used}

    # ==========================================
    # TRANSCRIPT & BRIEFING EXPORT
    # ==========================================
    def export_transcript(self, filename_prefix="Scan_Assistant_Briefing", fmt="md"):
        if not self.history:
            raise ValueError("No conversation history to export yet.")

        if not os.path.exists(self.output_folder):
            os.makedirs(self.output_folder)

        safe_prefix = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in filename_prefix)
        stamp = int(time.time())
        fmt_lower = fmt.lower().lstrip(".")

        if fmt_lower in ("md", "txt"):
            out_path = os.path.join(self.output_folder, f"{safe_prefix}_{stamp}.{fmt_lower}")
            lines = [
                f"# Horizon Scan Assistant Briefing",
                f"- **Scan Workbook:** {self.scan_filename} (`{self.primary_sheet}`)",
                f"- **Attached Context PDFs:** {', '.join(self.pdf_files) if self.pdf_files else 'None'}",
                "",
                "---",
                "",
            ]
            for entry in self.history:
                if entry["role"] == "user":
                    lines.append(f"## Analyst Question\n\n{entry['content']}\n")
                else:
                    tools = entry.get("tools_used") or []
                    if tools:
                        lines.append(f"*Tools invoked: {', '.join(tools)}*\n")
                    lines.append(f"## Intelligence Response\n\n{entry['content']}\n\n---\n")

            with open(out_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            return out_path

        if fmt_lower == "docx":
            try:
                from docx import Document
            except ImportError as exc:
                raise ImportError(
                    "Exporting to .docx requires 'python-docx'. Run: python -m pip install python-docx"
                ) from exc

            out_path = os.path.join(self.output_folder, f"{safe_prefix}_{stamp}.docx")
            doc = Document()
            doc.add_heading("Horizon Scan Assistant Briefing", level=1)
            doc.add_paragraph(f"Scan Workbook: {self.scan_filename} ({self.primary_sheet})")
            doc.add_paragraph(
                f"Attached Context PDFs: {', '.join(self.pdf_files) if self.pdf_files else 'None'}"
            )

            for entry in self.history:
                if entry["role"] == "user":
                    doc.add_heading("Analyst Question", level=2)
                    doc.add_paragraph(entry["content"])
                else:
                    doc.add_heading("Intelligence Response", level=2)
                    tools = entry.get("tools_used") or []
                    if tools:
                        doc.add_paragraph(f"Tools invoked: {', '.join(tools)}")
                    doc.add_paragraph(entry["content"])

            doc.save(out_path)
            return out_path

        raise ValueError(f"Unsupported export format: '{fmt}'. Use 'md', 'txt', or 'docx'.")
