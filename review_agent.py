# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Compliant Multi-Source User Reviews Intelligence Agent
"""

import json
import os
import re

import pandas as pd
import requests

import groq_discovery
import llm_client

REVIEW_OUTPUT_COLUMNS = [
    "Review Sources & Rating",
    "Review Sample Size (N)",
    "Review Confidence Flag",
    "End-User / Patient Themes",
    "Clinician / Operational Themes",
    "Safety & Equity Flags",
    "Anonymised Verbatim Quotes",
    "Review Source URLs",
]

NO_REVIEWS_STATEMENT = "No verified public user reviews identified."


def _compute_confidence_flag(sample_size_n):
    n = int(sample_size_n)
    if n <= 0:
        return "No verified public reviews"
    if n < 20:
        return f"Low sample confidence (N = {n} < 20)"
    if n < 100:
        return f"Moderate sample confidence (N = {n})"
    return f"High sample confidence (N = {n})"


def _resolve_llm(config, role):
    saved = llm_client.load_llm_config()
    cfg = config or {}
    provider = (cfg.get(f"{role}_provider") or cfg.get("provider") or saved[f"{role}_provider"]).strip()
    model = (cfg.get(f"{role}_model") or cfg.get("model") or saved[f"{role}_model"]).strip()
    key_field_map = {
        "Groq": "groq_api_key",
        "Gemini": "gemini_api_key",
        "HuggingFace": "hf_api_key",
    }
    key_field = key_field_map.get(provider)
    explicit_key = (cfg.get(key_field) or "").strip() if key_field else ""
    return provider, model, (explicit_key or None)


# ==========================================
# 1. APPLE APP STORE (PUBLIC ITUNES + RSS)
# ==========================================
def search_apple_app_candidates(query, country="gb", limit=5):
    url = "https://itunes.apple.com/search"
    params = {
        "term": query,
        "country": country,
        "entity": "software",
        "limit": limit,
    }
    resp = requests.get(url, params=params, timeout=12)
    if resp.status_code != 200:
        raise RuntimeError(f"Apple iTunes Search HTTP {resp.status_code}")

    candidates = []
    for item in resp.json().get("results", []):
        candidates.append(
            {
                "store": "Apple App Store",
                "app_id": str(item.get("trackId", "")),
                "app_name": str(item.get("trackName", "")),
                "developer": str(item.get("sellerName") or item.get("artistName") or ""),
                "genre": str(item.get("primaryGenreName", "")),
                "rating": item.get("averageUserRating"),
                "rating_count": int(item.get("userRatingCount") or 0),
                "url": str(item.get("trackViewUrl", "")),
                "description": str(item.get("description", ""))[:500],
            }
        )
    return candidates


def fetch_apple_app_reviews(track_id, country="gb", max_pages=2):
    """Fetches recent UK App Store reviews via public RSS JSON feed (reviewer names dropped)."""
    collected = []
    for page in range(1, max_pages + 1):
        url = (
            f"https://itunes.apple.com/{country}/rss/customerreviews/"
            f"page={page}/id={track_id}/sortby=mostrecent/json"
        )
        resp = requests.get(url, timeout=12)
        if resp.status_code == 404:
            break
        if resp.status_code != 200:
            raise RuntimeError(f"Apple RSS Reviews HTTP {resp.status_code} (trackId={track_id})")

        feed = resp.json().get("feed", {})
        entries = feed.get("entry")
        if not entries:
            break
        if isinstance(entries, dict):
            entries = [entries]

        page_hits = 0
        for entry in entries:
            if not isinstance(entry, dict) or "im:rating" not in entry:
                continue
            rating = entry.get("im:rating", {}).get("label", "")
            version = entry.get("im:version", {}).get("label", "")
            title = groq_discovery.sanitize_text_for_api(entry.get("title", {}).get("label", ""))
            body = groq_discovery.sanitize_text_for_api(entry.get("content", {}).get("label", ""))
            updated = str(entry.get("updated", {}).get("label", ""))[:10]

            collected.append(
                {
                    "platform": "Apple App Store",
                    "rating": rating,
                    "version": version,
                    "date": updated,
                    "title": title[:120],
                    "text": body[:320],
                }
            )
            page_hits += 1

        if page_hits == 0:
            break

    return collected


def fetch_google_play_reviews(app_id, country="gb", count=20):
    try:
        from google_play_scraper import Sort, app as gp_app, reviews as gp_reviews
    except ImportError as exc:
        raise ImportError(
            "Google Play lookup is enabled but 'google-play-scraper' is not installed. "
            "Run: python -m pip install google-play-scraper"
        ) from exc

    meta = gp_app(app_id, lang="en", country=country)
    raw_reviews, _ = gp_reviews(
        app_id,
        lang="en",
        country=country,
        sort=Sort.NEWEST,
        count=count,
    )

    cleaned_reviews = []
    for item in raw_reviews or []:
        dt = item.get("at")
        date_str = dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") else str(dt or "")[:10]
        body = groq_discovery.sanitize_text_for_api(item.get("content") or "")
        cleaned_reviews.append(
            {
                "platform": "Google Play",
                "rating": str(item.get("score", "")),
                "version": str(item.get("reviewCreatedVersion") or ""),
                "date": date_str,
                "title": "",
                "text": body[:320],
            }
        )

    app_summary = {
        "store": "Google Play",
        "app_id": app_id,
        "app_name": str(meta.get("title", "")),
        "developer": str(meta.get("developer", "")),
        "rating": meta.get("score"),
        "rating_count": int(meta.get("ratings") or 0),
        "review_count": int(meta.get("reviews") or 0),
        "url": str(meta.get("url") or f"https://play.google.com/store/apps/details?id={app_id}"),
    }
    return app_summary, cleaned_reviews


def verify_app_matches(
    provider,
    model,
    company_name,
    product_name,
    description,
    candidates,
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    if not candidates:
        return {"apple_app_id": "", "google_play_app_id": "", "verification_notes": "No candidates."}

    schema = {
        "type": "object",
        "properties": {
            "apple_app_id": {"type": "string"},
            "google_play_app_id": {"type": "string"},
            "verification_notes": {"type": "string"},
        },
        "required": ["apple_app_id", "google_play_app_id", "verification_notes"],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a forensic entity verification specialist for NHS healthcare horizon scanning. "
        "Determine which (if any) candidate mobile apps strictly belong to the target healthcare "
        "company and product based on company name, product name, developer name, and description. "
        "Return exact 'app_id' ONLY for unambiguous matches; return '' otherwise."
    )

    payload = {
        "target_company": company_name,
        "target_product": product_name,
        "target_description": groq_discovery.sanitize_text_for_api(description[:500]),
        "app_candidates": candidates,
    }

    return llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=json.dumps(payload, ensure_ascii=False),
        schema=schema,
        schema_name="app_store_entity_verification",
        system_prompt=system_msg,
        temperature=0.0,
        api_key=api_key,
        max_output_tokens=300,
        stop_event=stop_event,
        log_callback=log_callback,
    )


def search_grounded_web_reviews(
    web_provider,
    web_model,
    company_name,
    product_name,
    description,
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    entity_label = (
        f"{company_name} ({product_name})"
        if product_name and product_name.lower() != company_name.lower()
        else company_name
    )
    desc_short = groq_discovery.sanitize_text_for_api(description[:350])

    prompt = (
        f"Search publicly indexed user reviews, clinician feedback, and independent assessments "
        f"for the healthcare innovation: {entity_label}.\n"
        f"Known context: {desc_short}\n\n"
        f"Check public review platforms and practitioner discussions including Trustpilot public "
        f"summary pages, G2, Capterra, ORCHA / digital health library reviews, and UK healthcare "
        f"practitioner forums (such as r/doctorsUK or NHS digital feedback summaries).\n\n"
        f"MANDATORY RULES:\n"
        f"1. Disambiguate strictly: discard reviews belonging to any other company with a similar name.\n"
        f"2. Report exact aggregate scores, total review counts (N), date range, recurring positive "
        f"themes, recurring complaints, clinical safety/accessibility/privacy concerns, and up to "
        f"3 brief anonymised verbatim excerpts (strictly omit all reviewer names and usernames).\n"
        f"3. Include exact source URLs for every platform cited.\n"
        f"4. If no verified public user or clinician reviews exist, state explicitly: "
        f"'{NO_REVIEWS_STATEMENT}'"
    )

    return llm_client.web_search(
        provider=web_provider,
        model=web_model,
        prompt=prompt,
        system_prompt=(
            "You are a forensic healthcare product evaluation analyst. Report only publicly "
            "verifiable review evidence returned by live search. Never invent star ratings, "
            "review counts, quotes, or URLs. Strip all personal names and usernames for UK GDPR."
        ),
        temperature=0.1,
        api_key=api_key,
        stop_event=stop_event,
        log_callback=log_callback,
    )


def run_single_company_review_audit(
    company_name,
    product_name="",
    description="",
    config=None,
    log_callback=print,
    stop_event=None,
):
    cfg = config or {}
    enable_apple = bool(cfg.get("enable_apple_store", True))
    enable_google = bool(cfg.get("enable_google_play", True))
    enable_web = bool(cfg.get("enable_web_reviews", True))
    max_store_reviews = int(cfg.get("max_store_reviews", 20))

    f_provider, f_model, f_key = _resolve_llm(cfg, role="fast")
    r_provider, r_model, r_key = _resolve_llm(cfg, role="reasoning")
    w_provider, w_model, w_key = _resolve_llm(cfg, role="web")

    search_term = f"{company_name} {product_name}".strip() if product_name else company_name
    candidates = []

    if enable_apple:
        log_callback(f"🍎 Searching Apple App Store (UK) for '{search_term}'...")
        candidates.extend(search_apple_app_candidates(search_term))
        if product_name and product_name.lower() != company_name.lower():
            existing_ids = {c["app_id"] for c in candidates if c["store"] == "Apple App Store"}
            for item in search_apple_app_candidates(product_name):
                if item["app_id"] not in existing_ids:
                    candidates.append(item)

    if enable_google:
        log_callback(f"🤖 Searching Google Play Store (UK) for '{search_term}'...")
        candidates.extend(search_google_play_candidates(search_term))
        if product_name and product_name.lower() != company_name.lower():
            existing_ids = {c["app_id"] for c in candidates if c["store"] == "Google Play"}
            for item in search_google_play_candidates(product_name):
                if item["app_id"] not in existing_ids:
                    candidates.append(item)

    verified_ids = {"apple_app_id": "", "google_play_app_id": "", "verification_notes": ""}
    if candidates:
        log_callback(f"🛡️ Verifying {len(candidates)} app candidate(s) via {f_provider} / {f_model}...")
        verified_ids = verify_app_matches(
            provider=f_provider,
            model=f_model,
            company_name=company_name,
            product_name=product_name,
            description=description,
            candidates=candidates,
            api_key=f_key,
            stop_event=stop_event,
            log_callback=log_callback,
        )

    store_summaries = []
    store_reviews = []
    verified_urls = []
    known_store_n = 0

    apple_id = (verified_ids.get("apple_app_id") or "").strip()
    if enable_apple and apple_id:
        matched_apple = next(
            (c for c in candidates if c["store"] == "Apple App Store" and c["app_id"] == apple_id),
            None,
        )
        if matched_apple:
            log_callback(f"   • Verified Apple App Store match: {matched_apple['app_name']} (ID {apple_id})")
            apple_revs = fetch_apple_app_reviews(apple_id, max_pages=2)[:max_store_reviews]
            store_reviews.extend(apple_revs)
            n_apple = max(int(matched_apple.get("rating_count") or 0), len(apple_revs))
            known_store_n += n_apple
            store_summaries.append(
                {
                    "store": "Apple App Store (UK)",
                    "app_name": matched_apple["app_name"],
                    "developer": matched_apple["developer"],
                    "rating": matched_apple["rating"],
                    "total_ratings_count": n_apple,
                    "fetched_recent_reviews": len(apple_revs),
                    "url": matched_apple["url"],
                }
            )
            if matched_apple.get("url"):
                verified_urls.append(matched_apple["url"])

    google_id = (verified_ids.get("google_play_app_id") or "").strip()
    if enable_google and google_id:
        log_callback(f"   • Verified Google Play match: {google_id}")
        gp_meta, gp_revs = fetch_google_play_reviews(google_id, count=max_store_reviews)
        store_reviews.extend(gp_revs)
        n_gp = max(int(gp_meta.get("rating_count") or 0), len(gp_revs))
        known_store_n += n_gp
        store_summaries.append(
            {
                "store": "Google Play (UK)",
                "app_name": gp_meta["app_name"],
                "developer": gp_meta["developer"],
                "rating": gp_meta["rating"],
                "total_ratings_count": n_gp,
                "fetched_recent_reviews": len(gp_revs),
                "url": gp_meta["url"],
            }
        )
        if gp_meta.get("url"):
            verified_urls.append(gp_meta["url"])

    web_evidence = {"text": "", "sources": []}
    if enable_web:
        log_callback(f"🌐 Searching grounded web & B2B reviews via {w_provider} / {w_model}...")
        web_evidence = search_grounded_web_reviews(
            web_provider=w_provider,
            web_model=w_model,
            company_name=company_name,
            product_name=product_name,
            description=description,
            api_key=w_key,
            stop_event=stop_event,
            log_callback=log_callback,
        )
        for s in web_evidence.get("sources", []):
            if s.get("url") and s["url"] not in verified_urls:
                verified_urls.append(s["url"])

    if not store_summaries and not store_reviews and not web_evidence.get("text", "").strip():
        return {
            "Review Sources & Rating": NO_REVIEWS_STATEMENT,
            "Review Sample Size (N)": 0,
            "Review Confidence Flag": _compute_confidence_flag(0),
            "End-User / Patient Themes": NO_REVIEWS_STATEMENT,
            "Clinician / Operational Themes": NO_REVIEWS_STATEMENT,
            "Safety & Equity Flags": "None identified.",
            "Anonymised Verbatim Quotes": "",
            "Review Source URLs": "",
        }

    synthesis_schema = {
        "type": "object",
        "properties": {
            "review_sources_summary": {"type": "string"},
            "total_verified_sample_size_n": {"type": "integer"},
            "end_user_patient_themes": {"type": "string"},
            "clinician_operational_themes": {"type": "string"},
            "safety_equity_flags": {"type": "string"},
            "anonymised_verbatim_quotes": {
                "type": "array",
                "items": {"type": "string"},
            },
            "source_urls": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": [
            "review_sources_summary",
            "total_verified_sample_size_n",
            "end_user_patient_themes",
            "clinician_operational_themes",
            "safety_equity_flags",
            "anonymised_verbatim_quotes",
            "source_urls",
        ],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a forensic healthcare product evaluation analyst for the NHS. "
        "Synthesise ONLY the supplied verified App Store, Google Play, and grounded web review "
        "evidence into the required JSON schema using concise British English.\n"
        "MANDATORY RULES:\n"
        "1. review_sources_summary: Exact platforms, aggregate ratings, review counts (N), and date spans. "
        f"Output '{NO_REVIEWS_STATEMENT}' if none verified.\n"
        "2. total_verified_sample_size_n: Sum of verified review/rating counts (0 if none).\n"
        "3. end_user_patient_themes: Recurring praise vs friction. State 'No verified end-user reviews identified.' if absent.\n"
        "4. clinician_operational_themes: Workflow fit, EPR integration, support. State 'No verified clinician or B2B reviews identified.' if absent.\n"
        "5. safety_equity_flags: Any clinical safety, accessibility, or privacy issues raised; else 'None identified in verified reviews.'\n"
        "6. anonymised_verbatim_quotes: Up to 3 brief excerpts as '[Platform | Rating | Date] \"Excerpt\"'. NEVER include reviewer names or handles.\n"
        "7. source_urls: Only verified URLs present in the supplied evidence."
    )

    synth_payload = {
        "company_name": company_name,
        "product_name": product_name,
        "verified_app_stores": store_summaries,
        "recent_app_store_reviews": store_reviews,
        "grounded_web_review_research": web_evidence.get("text", "")[:4500],
        "grounded_web_urls": web_evidence.get("sources", []),
    }

    log_callback(f"🧪 Synthesising review intelligence via {r_provider} / {r_model}...")
    result = llm_client.generate_json(
        provider=r_provider,
        model=r_model,
        prompt=json.dumps(synth_payload, ensure_ascii=False),
        schema=synthesis_schema,
        schema_name="user_review_intelligence",
        system_prompt=system_msg,
        temperature=0.0,
        api_key=r_key,
        max_output_tokens=1400,
        stop_event=stop_event,
        log_callback=log_callback,
    )

    total_n = max(int(result["total_verified_sample_size_n"]), known_store_n)
    confidence_flag = _compute_confidence_flag(total_n)

    merged_urls = []
    for u in list(result.get("source_urls", [])) + verified_urls:
        u_clean = str(u).strip()
        if u_clean and u_clean not in merged_urls:
            merged_urls.append(u_clean)

    quotes_clean = [
        groq_discovery.sanitize_text_for_api(q).strip()
        for q in result.get("anonymised_verbatim_quotes", [])
        if str(q).strip()
    ]

    return {
        "Review Sources & Rating": result["review_sources_summary"],
        "Review Sample Size (N)": total_n,
        "Review Confidence Flag": confidence_flag,
        "End-User / Patient Themes": result["end_user_patient_themes"],
        "Clinician / Operational Themes": result["clinician_operational_themes"],
        "Safety & Equity Flags": result["safety_equity_flags"],
        "Anonymised Verbatim Quotes": " || ".join(quotes_clean),
        "Review Source URLs": "; ".join(merged_urls),
    }


def enrich_workbook_with_reviews(
    config,
    output_folder,
    log_callback=print,
    progress_callback=None,
    stop_event=None,
):
    target_filename = (config.get("target_file") or "").strip()
    if not target_filename:
        raise ValueError("Specify a target Excel workbook from output/.")

    fpath = os.path.join(output_folder, target_filename)
    if not os.path.exists(fpath):
        raise FileNotFoundError(f"Workbook not found in output/: {target_filename}")

    xl = pd.ExcelFile(fpath)
    all_sheets = {name: xl.parse(name) for name in xl.sheet_names}

    target_sheet = (config.get("sheet_name") or "").strip()
    if not target_sheet:
        target_sheet = "Curated_Shortlist" if "Curated_Shortlist" in all_sheets else xl.sheet_names[0]
    if target_sheet not in all_sheets:
        raise ValueError(f"Sheet '{target_sheet}' not found in {target_filename}.")

    df = all_sheets[target_sheet].copy()
    df.columns = [str(c).strip() for c in df.columns]

    if "Company name" not in df.columns:
        raise ValueError(f"Sheet '{target_sheet}' does not contain a 'Company name' column.")

    for col in REVIEW_OUTPUT_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    max_rows_raw = str(config.get("max_rows", "")).strip()
    n_to_process = min(len(df), int(max_rows_raw)) if max_rows_raw else len(df)
    include_excluded = bool(config.get("include_excluded", False))
    skip_already_enriched = bool(config.get("skip_already_enriched", True))

    log_callback(
        f"💬 Starting User Review Enrichment on '{target_filename}' [{target_sheet}] "
        f"(scanning up to {n_to_process} of {len(df)} row(s))..."
    )

    partial_halt_reason = None
    processed_count = 0
    skipped_count = 0

    for idx in range(n_to_process):
        if stop_event is not None and stop_event.is_set():
            partial_halt_reason = "Stopped by user"
            log_callback("🛑 Review enrichment stopped by user. Saving partial checkpoint...")
            break

        row = df.iloc[idx]
        company_name = str(row.get("Company name", "")).strip()
        if not company_name or company_name.lower() == "nan":
            continue

        # Token optimisation 1: skip Exclude rows unless explicitly requested
        if not include_excluded and "AI Decision" in df.columns:
            decision_val = str(row.get("AI Decision", "")).strip().lower()
            if decision_val.startswith("exclude") or decision_val.startswith("unprocessed"):
                skipped_count += 1
                continue

        # Token optimisation 2: skip rows already populated (enables zero-waste resume from *_partial.xlsx)
        if skip_already_enriched:
            existing_rev = str(row.get("Review Sources & Rating", "")).strip()
            if existing_rev and existing_rev.lower() != "nan":
                skipped_count += 1
                continue

        product_name = str(row.get("Product Name", "")).strip()
        if product_name.lower() == "nan":
            product_name = ""
        description = str(row.get("Description", "")).strip()
        if description.lower() == "nan":
            description = ""

        log_callback(f"🔎 [{idx + 1}/{n_to_process}] Auditing public user reviews for: {company_name}")
        try:
            audit = run_single_company_review_audit(
                company_name=company_name,
                product_name=product_name,
                description=description,
                config=config,
                log_callback=log_callback,
                stop_event=stop_event,
            )
        except (
            llm_client.TokenQuotaExhaustedError,
            llm_client.ContextBudgetExceededError,
            llm_client.OutputTruncatedError,
        ) as exc:
            partial_halt_reason = str(exc)
            log_callback(
                f"🛑 TOKEN / QUOTA LIMIT REACHED at row {idx + 1} ({company_name}): {exc}\n"
                f"   Saving completed rows so you can resume without re-auditing finished companies."
            )
            break
        except InterruptedError:
            partial_halt_reason = "Stopped by user"
            break

        for col, val in audit.items():
            df.at[idx, col] = val
        processed_count += 1

        if progress_callback:
            progress_callback((idx + 1) / max(n_to_process, 1))

    all_sheets[target_sheet] = df

    stem, ext = os.path.splitext(target_filename)
    suffix = "_reviews_partial" if partial_halt_reason else "_reviews"
    if stem.endswith("_reviews_partial"):
        stem = stem[: -len("_reviews_partial")]
    out_filename = f"{stem}{suffix}{ext or '.xlsx'}"
    out_path = os.path.join(output_folder, out_filename)

    try:
        with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
            for sname, sdf in all_sheets.items():
                sdf.to_excel(writer, sheet_name=sname, index=False)
    except PermissionError as exc:
        raise PermissionError(f"Close '{out_filename}' before running review enrichment.") from exc

    if partial_halt_reason:
        log_callback(
            f"⚠️ Saved PARTIAL review checkpoint ({processed_count} audited, {skipped_count} skipped) ➔ {out_filename}. "
            f"Select this file to resume remaining rows cleanly."
        )
    else:
        log_callback(
            f"✅ Review-enriched workbook saved ({processed_count} audited, {skipped_count} skipped) ➔ {out_filename}"
        )
    if progress_callback:
        progress_callback(1.0)
    return out_path

