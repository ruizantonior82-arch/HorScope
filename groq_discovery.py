# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Cloud Multi-Query Discovery, Token-Optimised Curation & Disambiguation
"""

import json
import re

import numpy as np
import pandas as pd

import llm_client

SENSITIVE_COLUMN_TERMS = (
    "contact",
    "email",
    "phone",
    "mobile",
    "telephone",
    "address",
    "personal",
)

CRITICAL_EVIDENCE_COLUMNS = [
    "Regulatory",
    "Implementation sites",
    "Evidence",
    "Interoperability",
    "Maturity",
    "Costs",
]

CURATION_COLUMN_CAPS = [
    ("Company name", 100),
    ("Product Name", 100),
    ("Description", 380),
    ("AI?", 30),
    ("Care setting", 90),
    ("Clinical Specialty?", 90),
    ("Regulatory", 120),
    ("Maturity", 80),
    ("Implementation sites", 160),
    ("Evidence", 180),
    ("Benefits", 160),
    ("Impact", 150),
    ("Interoperability", 100),
    ("Case-studies", 160),
    ("Costs", 90),
    ("Source Origin", 40),
]

EMPTY_MARKERS = {"", "nan", "none", "n/a", "na", "unknown", "not verified", "tbc", "-"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-()]{7,}\d)")


def sanitize_text_for_api(text):
    cleaned = EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    return cleaned


def compute_missing_critical_fields(row):
    missing = []
    for col in CRITICAL_EVIDENCE_COLUMNS:
        if col not in row.index:
            missing.append(col)
            continue
        val = row[col]
        if pd.isna(val):
            missing.append(col)
            continue
        val_str = str(val).strip().lower()
        if val_str in EMPTY_MARKERS:
            missing.append(col)
    return missing


def build_sanitized_record(row, candidate_id, compact=True):
    record = {"candidate_id": int(candidate_id)}

    if compact:
        for col, cap in CURATION_COLUMN_CAPS:
            if col not in row.index:
                continue
            val = row[col]
            if pd.isna(val):
                continue
            val_str = str(val).strip()
            if not val_str or val_str.lower() == "nan":
                continue
            cleaned = sanitize_text_for_api(val_str)
            if len(cleaned) > cap:
                cleaned = cleaned[:cap] + "..."
            record[col] = cleaned
        return record

    for col in row.index:
        col_lower = str(col).lower()
        if any(term in col_lower for term in SENSITIVE_COLUMN_TERMS):
            continue
        if col_lower in ("combined text", "source index"):
            continue
        val = row[col]
        if pd.isna(val):
            continue
        val_str = str(val).strip()
        if not val_str or val_str.lower() == "nan":
            continue
        record[str(col)] = sanitize_text_for_api(val_str)
    return record


def decompose_brief_to_queries(
    provider,
    model,
    brief,
    exclusion_rules="",
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    schema = {
        "type": "object",
        "properties": {
            "domain_summary": {"type": "string"},
            "search_queries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "axis": {"type": "string"},
                        "query": {"type": "string"},
                    },
                    "required": ["axis", "query"],
                    "additionalProperties": False,
                },
            },
            "inclusion_criteria": {
                "type": "array",
                "items": {"type": "string"},
            },
            "exclusion_criteria": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": [
            "domain_summary",
            "search_queries",
            "inclusion_criteria",
            "exclusion_criteria",
        ],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a senior NHS healthcare horizon scanning strategist. "
        "Decompose a commissioning brief into 6 concise orthogonal search queries "
        "covering: (1) clinical pathway and condition terminology, (2) underlying "
        "technical modalities, (3) care setting and operational workflow synonyms, "
        "(4) non-NHS commercial vendor phrasing, (5) diagnostic or monitoring "
        "mechanisms, and (6) adjacent emerging modalities. "
        "Define sharp, testable inclusion and exclusion criteria in concise British English."
    )

    user_msg = f"Commissioning Brief:\n{sanitize_text_for_api(brief)}"
    if exclusion_rules.strip():
        user_msg += f"\n\nMandatory User Exclusion Rules:\n{sanitize_text_for_api(exclusion_rules.strip())}"

    plan = llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=user_msg,
        schema=schema,
        schema_name="horizon_scan_search_plan",
        system_prompt=system_msg,
        temperature=0.1,
        api_key=api_key,
        max_output_tokens=1400,
        stop_event=stop_event,
        log_callback=log_callback,
    )

    if not plan["search_queries"]:
        raise ValueError("Query decomposition returned zero search queries.")
    return plan


def expand_queries_from_winners(
    provider,
    model,
    brief,
    included_df,
    existing_queries,
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    schema = {
        "type": "object",
        "properties": {
            "expansion_queries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "axis": {"type": "string"},
                        "query": {"type": "string"},
                    },
                    "required": ["axis", "query"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["expansion_queries"],
        "additionalProperties": False,
    }

    sample_winners = [
        build_sanitized_record(included_df.iloc[i], candidate_id=i, compact=True)
        for i in range(min(len(included_df), 10))
    ]
    prior_q = [q["query"] for q in existing_queries]

    system_msg = (
        "You are a senior NHS horizon scanning strategist performing Pass 2 recall expansion. "
        "Inspect the high-relevance companies from Pass 1 and produce 3 concise complementary search "
        "queries capturing technical mechanisms, workflows, or vendor terms present in winners but "
        "absent from the original queries. Do not repeat existing queries."
    )

    user_payload = {
        "commissioning_brief": sanitize_text_for_api(brief),
        "existing_queries": prior_q,
        "pass1_included_companies": sample_winners,
    }

    result = llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=json.dumps(user_payload, ensure_ascii=False),
        schema=schema,
        schema_name="pass2_query_expansion",
        system_prompt=system_msg,
        temperature=0.1,
        api_key=api_key,
        max_output_tokens=800,
        stop_event=stop_event,
        log_callback=log_callback,
    )
    return result["expansion_queries"]


def discover_external_innovations(
    web_provider,
    web_model,
    extract_provider,
    extract_model,
    brief,
    search_plan,
    existing_company_names,
    max_web_companies=15,
    web_api_key=None,
    extract_api_key=None,
    stop_event=None,
    log_callback=None,
):
    queries_text = "\n".join(
        [f"- [{q['axis']}] {q['query']}" for q in search_plan["search_queries"]]
    )
    existing_list = ", ".join(sorted(existing_company_names))

    browse_prompt = (
        f"Conduct targeted web research to identify up to {max_web_companies} real healthcare "
        f"innovations or technology vendors matching this commissioning brief.\n\n"
        f"Brief:\n{sanitize_text_for_api(brief)}\n\n"
        f"Search Angles:\n{queries_text}\n\n"
        f"Inclusion Criteria:\n{'; '.join(search_plan['inclusion_criteria'])}\n"
        f"Exclusion Criteria:\n{'; '.join(search_plan['exclusion_criteria'])}\n\n"
        f"Exclude companies already captured internally: {existing_list}\n\n"
        f"Prioritise companies with verifiable UK/NHS deployment, UKCA/CE/FDA regulatory status, "
        f"or peer-reviewed clinical evidence. For every company found, report concisely: Company name, "
        f"Product Name, Description, Implementation sites, Evidence, Regulatory status, AI usage, "
        f"Care setting, Clinical Specialty, Maturity, and the exact verified Source URL. "
        f"State 'Not verified' for any field not confirmed on a live source page."
    )

    web_res = llm_client.web_search(
        provider=web_provider,
        model=web_model,
        prompt=browse_prompt,
        system_prompt=(
            "You are a forensic healthcare market intelligence researcher. "
            "Only report real companies and facts directly verified through live web search. "
            "Never invent URLs, trials, or NHS trust names."
        ),
        temperature=0.1,
        api_key=web_api_key,
        stop_event=stop_event,
        log_callback=log_callback,
    )

    raw_research = web_res["text"]
    if web_res["sources"]:
        src_lines = "\n".join(
            [f"- {s['title']}: {s['url']}" for s in web_res["sources"] if s.get("url")]
        )
        raw_research += f"\n\nGROUNDED SOURCE URLS:\n{src_lines}"

    extract_schema = {
        "type": "object",
        "properties": {
            "innovations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "Company name": {"type": "string"},
                        "Product Name": {"type": "string"},
                        "Description": {"type": "string"},
                        "Implementation sites": {"type": "string"},
                        "Evidence": {"type": "string"},
                        "Regulatory": {"type": "string"},
                        "AI?": {"type": "string"},
                        "Care setting": {"type": "string"},
                        "Clinical Specialty?": {"type": "string"},
                        "Maturity": {"type": "string"},
                        "Source URL": {"type": "string"},
                    },
                    "required": [
                        "Company name",
                        "Product Name",
                        "Description",
                        "Implementation sites",
                        "Evidence",
                        "Regulatory",
                        "AI?",
                        "Care setting",
                        "Clinical Specialty?",
                        "Maturity",
                        "Source URL",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["innovations"],
        "additionalProperties": False,
    }

    extracted_obj = llm_client.generate_json(
        provider=extract_provider,
        model=extract_model,
        prompt=raw_research,
        schema=extract_schema,
        schema_name="web_discovered_innovations",
        system_prompt=(
            "Extract only the companies explicitly verified in the provided research text "
            "into the required JSON schema. Preserve URLs verbatim. Do not fabricate missing fields."
        ),
        temperature=0.0,
        api_key=extract_api_key,
        max_output_tokens=3500,
        stop_event=stop_event,
        log_callback=log_callback,
    )

    extracted = extracted_obj["innovations"]
    existing_lower = {n.strip().lower() for n in existing_company_names if n}

    rows = []
    for item in extracted:
        cname = item["Company name"].strip()
        if not cname or cname.lower() in existing_lower:
            continue
        existing_lower.add(cname.lower())

        row = dict(item)
        row["Source Origin"] = f"Live Web Discovery ({web_provider})"
        row["RRF Score"] = np.nan
        row["BM25 Score"] = np.nan
        row["Score (Base Model)"] = np.nan
        row["Score (Trained Model)"] = np.nan
        row["Cross-Encoder Score"] = np.nan
        row["Matched Search Axes"] = "Web Discovery"
        row["Combined Text"] = (
            f"Company name: {row['Company name']} | Product Name: {row['Product Name']} | "
            f"Description: {row['Description']} | Care setting: {row['Care setting']} | "
            f"Clinical Specialty?: {row['Clinical Specialty?']}"
        )
        rows.append(row)

    return pd.DataFrame(rows)


def curate_candidates_batch(
    provider,
    model,
    brief,
    search_plan,
    candidates_df,
    batch_size=10,
    log_callback=print,
    stop_event=None,
    api_key=None,
):
    """
    Token-optimised batch curation.
    Returns (curated_df, partial_error):
    - On full completion: (curated_df, None)
    - On quota/budget exhaustion after >=1 batch: (partial_curated_df, exc) so caller saves *_partial.xlsx
    - On user stop before any batch completes: (None, None)
    """
    curation_schema = {
        "type": "object",
        "properties": {
            "evaluations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "candidate_id": {"type": "integer"},
                        "decision": {
                            "type": "string",
                            "enum": ["Include", "Borderline", "Exclude"],
                        },
                        "relevance_score": {"type": "integer"},
                        "matched_axes": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "curation_rationale": {"type": "string"},
                    },
                    "required": [
                        "candidate_id",
                        "decision",
                        "relevance_score",
                        "matched_axes",
                        "curation_rationale",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["evaluations"],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a forensic NHS healthcare horizon scanning curator. "
        "Evaluate each candidate strictly against the brief, inclusion criteria, and exclusion criteria "
        "using ONLY the supplied record fields.\n"
        "Rules:\n"
        "1. Include: directly addresses the target clinical or operational need and satisfies inclusion criteria.\n"
        "2. Borderline: partial fit, adjacent pathway, or insufficient description to confirm.\n"
        "3. Exclude: wrong domain, violates exclusion criteria, or superficial keyword overlap only.\n"
        "4. relevance_score: integer 0–100.\n"
        "5. curation_rationale: one crisp factual sentence (max 25 words) in British English.\n"
        "6. Return an evaluation for every candidate_id supplied."
    )

    all_verdicts = {}
    total_rows = len(candidates_df)
    partial_error = None
    stopped_midway = False

    for start in range(0, total_rows, batch_size):
        if stop_event is not None and stop_event.is_set():
            if not all_verdicts:
                return None, None
            stopped_midway = True
            break

        end = min(start + batch_size, total_rows)
        batch_records = [
            build_sanitized_record(candidates_df.iloc[i], candidate_id=i, compact=True)
            for i in range(start, end)
        ]
        expected_ids = set(range(start, end))

        log_callback(
            f"🤖 [{provider} Curator] Evaluating candidates {start + 1}–{end} of {total_rows}..."
        )

        user_payload = {
            "commissioning_brief": sanitize_text_for_api(brief),
            "inclusion_criteria": search_plan["inclusion_criteria"],
            "exclusion_criteria": search_plan["exclusion_criteria"],
            "candidates": batch_records,
        }

        try:
            result = llm_client.generate_json(
                provider=provider,
                model=model,
                prompt=json.dumps(user_payload, ensure_ascii=False),
                schema=curation_schema,
                schema_name="candidate_curation_batch",
                system_prompt=system_msg,
                temperature=0.0,
                api_key=api_key,
                max_output_tokens=min(4096, 170 * len(batch_records) + 256),
                stop_event=stop_event,
                log_callback=log_callback,
            )
        except (
            llm_client.TokenQuotaExhaustedError,
            llm_client.ContextBudgetExceededError,
            llm_client.OutputTruncatedError,
        ) as exc:
            if not all_verdicts:
                raise
            partial_error = exc
            log_callback(
                f"⚠️ Token/quota limit reached after curating {len(all_verdicts)}/{total_rows} candidates. "
                f"Preserving completed verdicts as partial checkpoint."
            )
            break
        except InterruptedError:
            if not all_verdicts:
                return None, None
            stopped_midway = True
            break

        evaluations = result["evaluations"]
        returned_ids = set()

        for ev in evaluations:
            cid = int(ev["candidate_id"])
            if cid not in expected_ids:
                raise ValueError(
                    f"Curator returned unexpected candidate_id {cid} for batch {start}–{end - 1}."
                )
            returned_ids.add(cid)
            all_verdicts[cid] = ev

        missing_ids = expected_ids - returned_ids
        if missing_ids:
            raise ValueError(
                f"Curator omitted candidate_ids {sorted(missing_ids)} in batch {start}–{end - 1}."
            )

    unprocessed_label = (
        "Unprocessed (Stopped)" if stopped_midway else "Unprocessed (Token Limit)"
    )

    curated = candidates_df.copy()
    decisions = []
    scores = []
    rationales = []
    matched_axes_list = []
    missing_fields_list = []

    for i in range(total_rows):
        missing_fields_list.append(", ".join(compute_missing_critical_fields(candidates_df.iloc[i])))
        if i in all_verdicts:
            ev = all_verdicts[i]
            decisions.append(ev["decision"])
            scores.append(ev["relevance_score"])
            rationales.append(ev["curation_rationale"])
            matched_axes_list.append("; ".join(ev["matched_axes"]))
        else:
            decisions.append(unprocessed_label)
            scores.append(np.nan)
            rationales.append(
                f"Not evaluated because curation halted early ({partial_error if partial_error else 'stopped by user'})."
            )
            matched_axes_list.append("")

    curated["AI Decision"] = decisions
    curated["AI Relevance Score"] = scores
    curated["AI Curation Rationale"] = rationales
    curated["AI Matched Axes"] = matched_axes_list
    curated["Missing Critical Fields"] = missing_fields_list

    return curated, partial_error


def disambiguate_external_evidence(
    provider,
    model,
    company_name,
    internal_context,
    raw_sources,
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    schema = {
        "type": "object",
        "properties": {
            "ukri_verified": {"type": "string"},
            "clinical_trials_verified": {"type": "string"},
            "pubmed_verified": {"type": "string"},
            "news_verified": {"type": "string"},
            "discarded_false_positives_count": {"type": "integer"},
        },
        "required": [
            "ukri_verified",
            "clinical_trials_verified",
            "pubmed_verified",
            "news_verified",
            "discarded_false_positives_count",
        ],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a forensic entity disambiguation verifier. Compare raw public API hits "
        "(UKRI grants, ClinicalTrials.gov, PubMed, and News) against the target healthcare "
        "company's identity and internal description. Retain ONLY items plausibly belonging "
        "to the target company. Discard homonyms, unrelated academic groups, or different "
        "industries. If no valid items remain for a source, state explicitly that no verified "
        "records were identified for that source."
    )

    payload = {
        "target_company": company_name,
        "internal_profile": sanitize_text_for_api(internal_context)[:1500],
        "raw_api_hits": {k: sanitize_text_for_api(v)[:1800] for k, v in raw_sources.items()},
    }

    return llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=json.dumps(payload, ensure_ascii=False),
        schema=schema,
        schema_name="entity_disambiguation",
        system_prompt=system_msg,
        temperature=0.0,
        api_key=api_key,
        max_output_tokens=1600,
        stop_event=stop_event,
        log_callback=log_callback,
    )
