# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Proactive Market Radar
Combines Find a Tender OCDS procurement notices, NICE guidance updates,
internal Neon pool gap checks, and LLM opportunity scoring to generate
proactive "Market Pulse" scan briefs for prospective clients.
"""

import json
import xml.etree.ElementTree as ET

import requests

import db_store
import groq_discovery
import llm_client


def fetch_find_a_tender_signals(keywords="digital health NHS", limit=8):
    """Queries the UK Find a Tender public OCDS search endpoint for upcoming procurement signals."""
    url = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
    params = {"keyword": keywords, "limit": int(limit)}
    try:
        resp = requests.get(url, params=params, timeout=12)
        if resp.status_code != 200:
            return [{"source": "Find a Tender OCDS", "title": f"HTTP {resp.status_code}", "detail": "Feed unavailable", "url": ""}]
        data = resp.json()
        releases = data.get("releases") or []
        signals = []
        for rel in releases[: int(limit)]:
            tender = rel.get("tender") or {}
            title = tender.get("title") or rel.get("ocid") or "Tender Notice"
            buyer = (rel.get("buyer") or {}).get("name") or "Public Buyer"
            tags = ", ".join(rel.get("tag") or [])
            signals.append(
                {
                    "source": "Find a Tender OCDS",
                    "title": f"{buyer}: {title}"[:180],
                    "detail": f"Tags: {tags or 'notice'} | Status: {tender.get('status', 'unknown')}",
                    "url": rel.get("uri") or "",
                }
            )
        return signals
    except Exception as exc:
        return [{"source": "Find a Tender OCDS", "title": "Fetch error", "detail": str(exc)[:180], "url": ""}]


def fetch_nice_guidance_signals(limit=8):
    """Fetches recent NICE RSS/Atom guidance items when publicly reachable."""
    feed_urls = [
        "https://www.nice.org.uk/feeds/guidance.xml",
        "https://www.nice.org.uk/guidance/published/rss",
    ]
    for url in feed_urls:
        try:
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200:
                continue
            root = ET.fromstring(resp.content)
            items = root.findall(".//item")[: int(limit)]
            if not items:
                items = root.findall(".//{http://www.w3.org/2005/Atom}entry")[: int(limit)]
            signals = []
            for it in items:
                title_el = it.find("title")
                if title_el is None:
                    title_el = it.find("{http://www.w3.org/2005/Atom}title")
                link_el = it.find("link")
                if link_el is None:
                    link_el = it.find("{http://www.w3.org/2005/Atom}link")
                title = (title_el.text or "").strip() if title_el is not None else "NICE Update"
                link = (link_el.text or link_el.attrib.get("href", "")).strip() if link_el is not None else ""
                signals.append(
                    {
                        "source": "NICE Guidance",
                        "title": title[:180],
                        "detail": "Published pathway/technology guidance signal",
                        "url": link,
                    }
                )
            if signals:
                return signals
        except Exception:
            continue
    return []


def compute_pool_gap_snapshot(database_url=None):
    """Summarises low-coverage clinical/regulatory areas in the Neon shared pool (zero LLM cost)."""
    stats = db_store.get_pool_stats(database_url=database_url)
    with db_store.get_connection(database_url, register_vec=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    COUNT(*) FILTER (WHERE TRIM(regulatory) = '' OR LOWER(TRIM(regulatory)) IN ('none','n/a','na','unknown','no','not verified')) AS missing_reg,
                    COUNT(*) FILTER (WHERE TRIM(evidence) = '' OR LOWER(TRIM(evidence)) IN ('none','n/a','na','unknown','no','not verified')) AS missing_evid,
                    COUNT(*) FILTER (WHERE TRIM(implementation_sites) = '') AS missing_sites
                FROM innovations
                WHERE visibility = 'shared_pool';
                """
            )
            cov = dict(cur.fetchone() or {})
            cur.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(clinical_specialty), ''), 'Unspecified') AS spec, COUNT(*) AS n
                FROM innovations
                WHERE visibility = 'shared_pool'
                GROUP BY 1
                ORDER BY n DESC
                LIMIT 10;
                """
            )
            top_specs = [dict(r) for r in cur.fetchall()]
    return {"stats": stats, "coverage": cov, "top_specialties": top_specs}


def generate_proactive_opportunities(
    focus_sector="NHS digital health, outpatient pathways, AI diagnostics, and community care",
    provider="Groq",
    model="openai/gpt-oss-120b",
    api_key=None,
    include_web_pulse=False,
    web_provider="Groq",
    web_model="openai/gpt-oss-120b",
    database_url=None,
    stop_event=None,
    log_callback=None,
):
    fts_signals = fetch_find_a_tender_signals(keywords=focus_sector, limit=6)
    nice_signals = fetch_nice_guidance_signals(limit=6)
    pool_gap = compute_pool_gap_snapshot(database_url=database_url)

    web_pulse_text = ""
    if include_web_pulse:
        try:
            res = llm_client.web_search(
                provider=web_provider,
                model=web_model,
                prompt=(
                    f"Identify 4 recent UK NHS commissioning priorities, procurement tenders, "
                    f"or NICE EVA/HTG announcements relevant to: {focus_sector}. Include URLs."
                ),
                system_prompt="Report only verifiable UK healthcare commissioning signals.",
                stop_event=stop_event,
                log_callback=log_callback,
            )
            web_pulse_text = (res.get("text") or "")[:2200]
        except Exception as exc:
            web_pulse_text = f"Web pulse skipped: {exc}"

    schema = {
        "type": "object",
        "properties": {
            "radar_summary": {"type": "string"},
            "opportunities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "urgency_score": {"type": "integer"},
                        "target_buyer": {"type": "string"},
                        "why_now": {"type": "string"},
                        "commissioning_brief": {"type": "string"},
                        "exclusion_rules": {"type": "string"},
                        "outreach_hook": {"type": "string"},
                    },
                    "required": [
                        "title",
                        "urgency_score",
                        "target_buyer",
                        "why_now",
                        "commissioning_brief",
                        "exclusion_rules",
                        "outreach_hook",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["radar_summary", "opportunities"],
        "additionalProperties": False,
    }

    payload = {
        "focus_sector": groq_discovery.sanitize_text_for_api(focus_sector),
        "pool_gap_snapshot": pool_gap,
        "find_a_tender_signals": fts_signals,
        "nice_guidance_signals": nice_signals,
        "web_pulse": groq_discovery.sanitize_text_for_api(web_pulse_text),
    }

    system_msg = (
        "You are a healthcare market intelligence strategist generating 5–6 timely, "
        "non-generic proactive horizon scan opportunities for prospective NHS/ICB/provider clients. "
        "Ground each opportunity in the supplied procurement/NICE/pool-gap signals and write "
        "concise British English."
    )

    result = llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=json.dumps(payload, ensure_ascii=False),
        schema=schema,
        schema_name="proactive_market_radar",
        system_prompt=system_msg,
        temperature=0.2,
        api_key=api_key,
        max_output_tokens=2000,
        stop_event=stop_event,
        log_callback=log_callback,
    )
    result["signals_used"] = {
        "find_a_tender_count": len(fts_signals),
        "nice_count": len(nice_signals),
        "pool_total": pool_gap["coverage"].get("total_rows", 0),
    }
    return result