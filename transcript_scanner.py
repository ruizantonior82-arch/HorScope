# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Client Transcript Cleaner, Local Redactor & Brief Extractor
Converts MS Teams .vtt, .docx, .srt, or .txt call transcripts into approved scan briefs.
"""

import io
import json
import re
import xml.etree.ElementTree as ET

import groq_discovery
import llm_client

TIMESTAMP_LINE_RE = re.compile(
    r"^\s*(?:\d+\s*$|(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{3})?\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{3})?.*$)",
    re.MULTILINE,
)
SPEAKER_TAG_RE = re.compile(r"<v\s+([^>]+)>|\[([^\]]{1,60})\]:|^([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}):\s*", re.MULTILINE)
NHS_NUMBER_RE = re.compile(r"\b\d{3}[\s-]?\d{3}[\s-]?\d{4}\b")
FILLER_RE = re.compile(r"\b(?:um+|uh+|er+|you know|kind of|sort of|i mean)\b", re.IGNORECASE)


def parse_transcript_bytes(file_bytes, filename):
    name = (filename or "").lower()
    if name.endswith(".docx"):
        from docx import Document

        doc = Document(io.BytesIO(file_bytes))
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        return "\n".join(paragraphs)

    raw_text = file_bytes.decode("utf-8", errors="replace")
    if name.endswith(".vtt"):
        lines = []
        for line in raw_text.splitlines():
            s = line.strip()
            if not s or s.startswith("WEBVTT") or s.startswith("NOTE"):
                continue
            if TIMESTAMP_LINE_RE.match(s):
                continue
            s = re.sub(r"</?c[^>]*>", "", s)
            s = re.sub(r"<v\s+([^>]+)>", r"\1: ", s).replace("</v>", "")
            lines.append(s)
        return "\n".join(lines)

    if name.endswith(".srt"):
        lines = []
        for line in raw_text.splitlines():
            s = line.strip()
            if not s or s.isdigit() or "-->" in s:
                continue
            lines.append(s)
        return "\n".join(lines)

    return raw_text


def clean_and_redact_transcript(raw_text, strip_filler=True, max_chars=24000):
    """
    Locally compresses timestamps/duplicates and strips emails, phones, NHS numbers,
    and speaker names before any cloud LLM call.
    """
    text = TIMESTAMP_LINE_RE.sub("", raw_text or "")
    speaker_map = {}

    def _anon_speaker(match):
        raw_sp = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if not raw_sp:
            return ""
        key = raw_sp.lower()
        if key not in speaker_map:
            speaker_map[key] = f"Speaker_{len(speaker_map) + 1}"
        return f"{speaker_map[key]}: "

    text = SPEAKER_TAG_RE.sub(_anon_speaker, text)
    text = groq_discovery.sanitize_text_for_api(text)
    text = NHS_NUMBER_RE.sub("[REDACTED_ID]", text)

    if strip_filler:
        text = FILLER_RE.sub("", text)

    # Collapse consecutive duplicate lines and whitespace
    cleaned_lines = []
    prev_line = None
    for line in text.splitlines():
        norm_line = re.sub(r"\s+", " ", line).strip()
        if not norm_line or norm_line == prev_line:
            continue
        cleaned_lines.append(norm_line)
        prev_line = norm_line

    compressed = "\n".join(cleaned_lines)
    truncated = False
    if len(compressed) > max_chars:
        compressed = compressed[:max_chars] + "\n[TRUNCATED FOR TOKEN BUDGET]"
        truncated = True

    return {
        "cleaned_text": compressed,
        "speakers_anonymised": len(speaker_map),
        "char_count": len(compressed),
        "truncated": truncated,
    }


def extract_scan_topics_from_transcript(
    cleaned_text,
    client_context="",
    provider="Groq",
    model="openai/gpt-oss-120b",
    api_key=None,
    max_topics=4,
    stop_event=None,
    log_callback=None,
):
    schema = {
        "type": "object",
        "properties": {
            "client_summary": {"type": "string"},
            "topics": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "priority": {"type": "string", "enum": ["Primary", "Secondary", "Latent"]},
                        "commissioning_brief": {"type": "string"},
                        "care_setting": {"type": "string"},
                        "specialty": {"type": "string"},
                        "exclusion_rules": {"type": "string"},
                        "anonymised_quotes": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": [
                        "title",
                        "priority",
                        "commissioning_brief",
                        "care_setting",
                        "specialty",
                        "exclusion_rules",
                        "anonymised_quotes",
                    ],
                    "additionalProperties": False,
                },
            },
            "clarification_questions": {
                "type": "array",
                "items": {"type": "string"},
            },
            "followup_email_draft": {"type": "string"},
        },
        "required": [
            "client_summary",
            "topics",
            "clarification_questions",
            "followup_email_draft",
        ],
        "additionalProperties": False,
    }

    system_msg = (
        "You are a senior NHS horizon scanning lead analysing an anonymised client discovery transcript. "
        f"Extract up to {int(max_topics)} actionable horizon scan topics (explicit requests plus latent "
        "operational or pathway bottlenecks). Keep quotes anonymised (no names, emails, or patient details). "
        "Identify unanswered scoping ambiguities as clarification_questions, and draft a concise, "
        "professional British English follow-up email."
    )

    payload = {
        "client_context": groq_discovery.sanitize_text_for_api(client_context)[:1000],
        "transcript": cleaned_text,
    }

    return llm_client.generate_json(
        provider=provider,
        model=model,
        prompt=json.dumps(payload, ensure_ascii=False),
        schema=schema,
        schema_name="transcript_scan_manifest",
        system_prompt=system_msg,
        temperature=0.1,
        api_key=api_key,
        max_output_tokens=2200,
        stop_event=stop_event,
        log_callback=log_callback,
    )