# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Client-Ready Report Packager (.docx Briefing + .pptx Deck)
"""

import io
import os
import time

import pandas as pd
from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor as DocxRGB
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGB
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches as PptxInches, Pt as PptxPt

import groq_discovery
import llm_client

NAVY_HEX = "0F172A"
ACCENT_HEX = "0284C7"
SLATE_HEX = "334155"
ALT_ROW_HEX = "F1F5F9"

PPT_BG_DARK = PptxRGB(11, 17, 32)
PPT_CARD = PptxRGB(30, 41, 59)
PPT_ACCENT = PptxRGB(2, 132, 199)
PPT_TEXT = PptxRGB(248, 250, 252)
PPT_MUTED = PptxRGB(148, 163, 184)
PPT_GREEN = PptxRGB(52, 211, 153)
PPT_AMBER = PptxRGB(251, 191, 36)


def _clean_val(val, max_len=240):
    if pd.isna(val):
        return ""
    s = groq_discovery.sanitize_text_for_api(str(val).strip())
    if not s or s.lower() in ("nan", "none"):
        return ""
    if len(s) > max_len:
        return s[: max_len - 3].rstrip() + "..."
    return s


def _set_cell_shading(cell, hex_color):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), hex_color)
    tc_pr.append(shd)


def _set_cell_margins(cell, top=80, bottom=80, left=110, right=110):
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _compute_scan_metrics(shortlist_df, borderline_df, excluded_df):
    n_inc = len(shortlist_df) if shortlist_df is not None else 0
    n_bord = len(borderline_df) if borderline_df is not None else 0
    n_exc = len(excluded_df) if excluded_df is not None else 0

    ai_yes = 0
    reg_present = 0
    web_found = 0
    reviews_present = 0
    missing_counts = {col: 0 for col in groq_discovery.CRITICAL_EVIDENCE_COLUMNS}

    if shortlist_df is not None and not shortlist_df.empty:
        if "AI?" in shortlist_df.columns:
            ai_vals = shortlist_df["AI?"].fillna("").astype(str).str.strip().str.lower()
            ai_yes = int(ai_vals.str.startswith("yes").sum())

        if "Regulatory" in shortlist_df.columns:
            reg_vals = shortlist_df["Regulatory"].fillna("").astype(str).str.strip().str.lower()
            reg_present = int((~reg_vals.isin(groq_discovery.EMPTY_MARKERS)).sum())

        if "Source Origin" in shortlist_df.columns:
            orig = shortlist_df["Source Origin"].fillna("").astype(str).str.lower()
            web_found = int(orig.str.contains("web", regex=False).sum())

        if "Review Sample Size (N)" in shortlist_df.columns:
            rev_n = pd.to_numeric(shortlist_df["Review Sample Size (N)"], errors="coerce").fillna(0)
            reviews_present = int((rev_n > 0).sum())

        for _, row in shortlist_df.iterrows():
            for col in groq_discovery.compute_missing_critical_fields(row):
                missing_counts[col] = missing_counts.get(col, 0) + 1

    return {
        "included": n_inc,
        "borderline": n_bord,
        "excluded": n_exc,
        "ai_yes": ai_yes,
        "reg_present": reg_present,
        "web_found": web_found,
        "reviews_present": reviews_present,
        "missing_counts": missing_counts,
    }


def _generate_llm_executive_summary(
    title,
    brief,
    shortlist_df,
    metrics,
    provider,
    model,
    api_key=None,
    stop_event=None,
    log_callback=None,
):
    rows_digest = []
    for idx, row in shortlist_df.head(15).iterrows():
        parts = [
            f"{idx + 1}. {_clean_val(row.get('Company name'), 80)}",
            f"Product: {_clean_val(row.get('Product Name'), 80)}",
            f"Score: {_clean_val(row.get('AI Relevance Score'), 10)}",
            f"Rationale: {_clean_val(row.get('AI Curation Rationale'), 200)}",
            f"Regulatory: {_clean_val(row.get('Regulatory'), 100) or 'Not reported'}",
            f"Sites: {_clean_val(row.get('Implementation sites'), 120) or 'Not reported'}",
        ]
        rev = _clean_val(row.get("Review Sources & Rating"), 100)
        if rev:
            parts.append(f"Reviews: {rev}")
        rows_digest.append(" | ".join(parts))

    prompt = (
        f"Write a concise 2-paragraph Executive Summary (max 220 words) in formal British English "
        f"for an NHS healthcare horizon scan briefing.\n\n"
        f"SCAN TITLE: {title}\n"
        f"COMMISSIONING BRIEF: {groq_discovery.sanitize_text_for_api(brief)}\n"
        f"METRICS: {metrics['included']} Included, {metrics['borderline']} Borderline, "
        f"{metrics['excluded']} Excluded, {metrics['ai_yes']} AI-enabled, "
        f"{metrics['reg_present']} with reported regulatory status, "
        f"{metrics['web_found']} newly discovered via live web search.\n\n"
        f"TOP SHORTLISTED INNOVATIONS:\n" + "\n".join(rows_digest) + "\n\n"
        f"Rules: Continuous prose paragraphs only, zero bullet points, zero marketing fluff. "
        f"Highlight market maturity, standout solutions, and key evidence or regulatory gaps."
    )

    return llm_client.generate_text(
        provider=provider,
        model=model,
        prompt=prompt,
        system_prompt="You are a senior NHS market intelligence analyst writing a client-ready executive briefing.",
        temperature=0.2,
        api_key=api_key,
        max_output_tokens=600,
        stop_event=stop_event,
        log_callback=log_callback,
    )


def _build_deterministic_summary(title, metrics):
    return (
        f"This horizon scan evaluated candidate healthcare innovations against the commissioning "
        f"brief for '{title}'. Across the screened pool, {metrics['included']} innovation(s) met "
        f"core inclusion criteria, {metrics['borderline']} were flagged for borderline review, and "
        f"{metrics['excluded']} were excluded. Within the curated shortlist, {metrics['ai_yes']} "
        f"solution(s) incorporate AI capabilities, {metrics['reg_present']} report explicit regulatory "
        f"information, and {metrics['web_found']} were identified via live web discovery."
    )


# ==========================================
# 1. WORD EXECUTIVE BRIEFING (.DOCX)
# ==========================================
def build_docx_briefing_bytes(
    title,
    brief,
    shortlist_df,
    borderline_df=None,
    excluded_df=None,
    search_plan=None,
    executive_summary="",
    clarification_questions=None,
    scan_date=None,
):
    metrics = _compute_scan_metrics(shortlist_df, borderline_df, excluded_df)
    date_label = scan_date or time.strftime("%d %B %Y")
    summary_text = executive_summary.strip() or _build_deterministic_summary(title, metrics)

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)
    normal_style.font.color.rgb = DocxRGB(30, 41, 59)

    # Banner Header
    banner = doc.add_table(rows=1, cols=1)
    banner.alignment = WD_TABLE_ALIGNMENT.CENTER
    b_cell = banner.cell(0, 0)
    _set_cell_shading(b_cell, NAVY_HEX)
    _set_cell_margins(b_cell, top=180, bottom=180, left=220, right=220)
    bp = b_cell.paragraphs[0]
    bp.paragraph_format.space_after = Pt(4)
    r_kicker = bp.add_run("HORIZON SCANNER INTELLIGENCE BRIEFING\n")
    r_kicker.font.size = Pt(9)
    r_kicker.font.bold = True
    r_kicker.font.color.rgb = DocxRGB(56, 189, 248)

    r_title = bp.add_run(title)
    r_title.font.size = Pt(18)
    r_title.font.bold = True
    r_title.font.color.rgb = DocxRGB(248, 250, 252)

    bp2 = b_cell.add_paragraph()
    bp2.paragraph_format.space_before = Pt(4)
    bp2.paragraph_format.space_after = Pt(0)
    r_sub = bp2.add_run(
        f"Prepared: {date_label}   |   Included: {metrics['included']}   |   "
        f"Borderline: {metrics['borderline']}   |   Excluded: {metrics['excluded']}"
    )
    r_sub.font.size = Pt(9.5)
    r_sub.font.color.rgb = DocxRGB(203, 213, 225)

    doc.add_paragraph()

    # 1. Executive Summary
    h1 = doc.add_heading("1. Executive Summary", level=1)
    h1.runs[0].font.color.rgb = DocxRGB(2, 132, 199)
    for para in [p.strip() for p in summary_text.split("\n\n") if p.strip()]:
        p = doc.add_paragraph(para)
        p.paragraph_format.space_after = Pt(6)

    # 2. Commissioning Scope & Criteria
    h2 = doc.add_heading("2. Commissioning Scope & Search Plan", level=1)
    h2.runs[0].font.color.rgb = DocxRGB(2, 132, 199)
    p_brief = doc.add_paragraph()
    rb = p_brief.add_run("Commissioning Brief: ")
    rb.bold = True
    p_brief.add_run(groq_discovery.sanitize_text_for_api(brief))

    if search_plan:
        inc_list = search_plan.get("inclusion_criteria") or []
        exc_list = search_plan.get("exclusion_criteria") or []
        if inc_list:
            p_i = doc.add_paragraph()
            p_i.add_run("Inclusion Criteria: ").bold = True
            p_i.add_run("; ".join(inc_list))
        if exc_list:
            p_e = doc.add_paragraph()
            p_e.add_run("Exclusion Criteria: ").bold = True
            p_e.add_run("; ".join(exc_list))

    # 3. Shortlisted Innovations Table
    h3 = doc.add_heading(f"3. Curated Innovation Shortlist ({metrics['included']})", level=1)
    h3.runs[0].font.color.rgb = DocxRGB(2, 132, 199)

    if shortlist_df is None or shortlist_df.empty:
        doc.add_paragraph("No innovations met the inclusion threshold for this scan.")
    else:
        has_reviews = "Review Sources & Rating" in shortlist_df.columns
        headers = ["Company & Product", "Score", "Summary & Rationale", "Regulatory & Sites"]
        if has_reviews:
            headers.append("User Reviews")

        tbl = doc.add_table(rows=1, cols=len(headers))
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        tbl.style = "Table Grid"

        hdr_cells = tbl.rows[0].cells
        for i, htext in enumerate(headers):
            _set_cell_shading(hdr_cells[i], NAVY_HEX)
            _set_cell_margins(hdr_cells[i], top=80, bottom=80, left=90, right=90)
            p = hdr_cells[i].paragraphs[0]
            run = p.add_run(htext)
            run.bold = True
            run.font.size = Pt(9)
            run.font.color.rgb = DocxRGB(248, 250, 252)

        for r_idx, (_, row) in enumerate(shortlist_df.iterrows()):
            cells = tbl.add_row().cells
            if r_idx % 2 == 1:
                for c in cells:
                    _set_cell_shading(c, ALT_ROW_HEX)
            for c in cells:
                _set_cell_margins(c, top=60, bottom=60, left=90, right=90)

            cname = _clean_val(row.get("Company name"), 80) or "Unnamed"
            pname = _clean_val(row.get("Product Name"), 80)
            name_txt = f"{cname}\n({pname})" if pname and pname.lower() != cname.lower() else cname

            score_txt = _clean_val(row.get("AI Relevance Score"), 10)
            if not score_txt:
                score_txt = _clean_val(row.get("Cross-Encoder Score"), 10) or "-"

            rat = _clean_val(row.get("AI Curation Rationale"), 220)
            desc = _clean_val(row.get("Description"), 220)
            summary_cell = rat if rat else desc

            reg = _clean_val(row.get("Regulatory"), 110) or "Not reported"
            sites = _clean_val(row.get("Implementation sites"), 120) or "Not reported"
            reg_sites = f"Reg: {reg}\nSites: {sites}"

            vals = [name_txt, score_txt, summary_cell, reg_sites]
            if has_reviews:
                rev_sum = _clean_val(row.get("Review Sources & Rating"), 140) or "Not audited"
                conf = _clean_val(row.get("Review Confidence Flag"), 60)
                vals.append(f"{rev_sum}\n[{conf}]" if conf else rev_sum)

            for i, v in enumerate(vals):
                p = cells[i].paragraphs[0]
                run = p.add_run(v)
                run.font.size = Pt(8.5)
                if i == 0:
                    run.bold = True

    doc.add_paragraph()

    # 4. Evidence & Regulatory Gap Matrix
    h4 = doc.add_heading("4. Evidence & Procurement Readiness Gaps", level=1)
    h4.runs[0].font.color.rgb = DocxRGB(2, 132, 199)

    if metrics["included"] > 0:
        gap_tbl = doc.add_table(rows=1, cols=3)
        gap_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        gap_tbl.style = "Table Grid"
        for i, htext in enumerate(("Critical Due-Diligence Field", "Shortlisted Rows Missing Data", "Coverage Rate")):
            _set_cell_shading(gap_tbl.rows[0].cells[i], SLATE_HEX)
            _set_cell_margins(gap_tbl.rows[0].cells[i], top=70, bottom=70, left=90, right=90)
            run = gap_tbl.rows[0].cells[i].paragraphs[0].add_run(htext)
            run.bold = True
            run.font.size = Pt(9)
            run.font.color.rgb = DocxRGB(248, 250, 252)

        for field, miss_n in metrics["missing_counts"].items():
            cov = max(0.0, (metrics["included"] - miss_n) / metrics["included"] * 100.0)
            row_cells = gap_tbl.add_row().cells
            for c in row_cells:
                _set_cell_margins(c, top=55, bottom=55, left=90, right=90)
            row_cells[0].paragraphs[0].add_run(field).font.size = Pt(9)
            row_cells[1].paragraphs[0].add_run(f"{miss_n} of {metrics['included']}").font.size = Pt(9)
            row_cells[2].paragraphs[0].add_run(f"{cov:.0f}%").font.size = Pt(9)

    # 5. Recommended Next Steps & Clarification Questions
    h5 = doc.add_heading("5. Recommended Next Steps & Scoping Questions", level=1)
    h5.runs[0].font.color.rgb = DocxRGB(2, 132, 199)

    next_items = list(clarification_questions or [])
    if not next_items:
        next_items = [
            "Validate DTAC, DCB0129/DCB0160 clinical safety documentation, and UKCA/CE marking directly with top shortlisted vendors.",
            "Confirm EPR and clinical system integration requirements (e.g., EMIS, SystmOne, Epic, FHIR APIs) before formal market engagement.",
            "Review Borderline_Review entries in the accompanying Excel workbook to confirm whether adjacent pathway solutions warrant inclusion.",
        ]
    for q in next_items:
        p = doc.add_paragraph(style="List Bullet")
        p.add_run(str(q)).font.size = Pt(10)

    out_buf = io.BytesIO()
    doc.save(out_buf)
    return out_buf.getvalue()


# ==========================================
# 2. POWERPOINT PLAYBACK DECK (.PPTX)
# ==========================================
def _style_dark_slide(slide):
    bg = slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = PPT_BG_DARK


def _add_slide_header(slide, title_text, subtitle_text=""):
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(0.12))
    bar.fill.solid()
    bar.fill.fore_color.rgb = PPT_ACCENT
    bar.line.fill.background()

    tb = slide.shapes.add_textbox(PptxInches(0.6), PptxInches(0.35), PptxInches(12.1), PptxInches(0.95))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = title_text
    p.font.name = "Calibri"
    p.font.size = PptxPt(24)
    p.font.bold = True
    p.font.color.rgb = PPT_TEXT

    if subtitle_text:
        p2 = tf.add_paragraph()
        p2.text = subtitle_text
        p2.font.name = "Calibri"
        p2.font.size = PptxPt(12)
        p2.font.color.rgb = PPT_MUTED


def _add_kpi_card(slide, left, top, width, height, value_str, label_str, accent_rgb):
    card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, left, top, width, height)
    card.fill.solid()
    card.fill.fore_color.rgb = PPT_CARD
    card.line.color.rgb = accent_rgb
    card.line.width = PptxPt(1.5)

    tf = card.text_frame
    tf.word_wrap = True
    p1 = tf.paragraphs[0]
    p1.alignment = PP_ALIGN.CENTER
    p1.text = str(value_str)
    p1.font.name = "Calibri"
    p1.font.size = PptxPt(32)
    p1.font.bold = True
    p1.font.color.rgb = accent_rgb

    p2 = tf.add_paragraph()
    p2.alignment = PP_ALIGN.CENTER
    p2.text = label_str
    p2.font.name = "Calibri"
    p2.font.size = PptxPt(12)
    p2.font.color.rgb = PPT_MUTED


def build_pptx_deck_bytes(
    title,
    brief,
    shortlist_df,
    borderline_df=None,
    excluded_df=None,
    search_plan=None,
    executive_summary="",
    clarification_questions=None,
    scan_date=None,
):
    metrics = _compute_scan_metrics(shortlist_df, borderline_df, excluded_df)
    date_label = scan_date or time.strftime("%d %B %Y")
    summary_text = executive_summary.strip() or _build_deterministic_summary(title, metrics)

    prs = Presentation()
    prs.slide_width = PptxInches(13.333)
    prs.slide_height = PptxInches(7.5)
    blank = prs.slide_layouts[6]

    # Slide 1: Cover
    s1 = prs.slides.add_slide(blank)
    _style_dark_slide(s1)
    stripe = s1.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(0.35), PptxInches(7.5))
    stripe.fill.solid()
    stripe.fill.fore_color.rgb = PPT_ACCENT
    stripe.line.fill.background()

    tb = s1.shapes.add_textbox(PptxInches(1.0), PptxInches(1.8), PptxInches(11.3), PptxInches(3.8))
    tf = tb.text_frame
    tf.word_wrap = True
    pk = tf.paragraphs[0]
    pk.text = "HORIZON SCANNER MARKET INTELLIGENCE"
    pk.font.name = "Calibri"
    pk.font.size = PptxPt(14)
    pk.font.bold = True
    pk.font.color.rgb = PPT_ACCENT

    pt = tf.add_paragraph()
    pt.text = title
    pt.font.name = "Calibri"
    pt.font.size = PptxPt(38)
    pt.font.bold = True
    pt.font.color.rgb = PPT_TEXT
    pt.space_before = PptxPt(12)

    ps = tf.add_paragraph()
    ps.text = f"Prepared {date_label}   |   {metrics['included']} Shortlisted Innovations   |   {metrics['borderline']} Borderline"
    ps.font.name = "Calibri"
    ps.font.size = PptxPt(15)
    ps.font.color.rgb = PPT_MUTED
    ps.space_before = PptxPt(18)

    # Slide 2: Executive Summary & KPI Cards
    s2 = prs.slides.add_slide(blank)
    _style_dark_slide(s2)
    _add_slide_header(s2, "Executive Overview & Market Snapshot", "Curated screening metrics and synthesis")

    _add_kpi_card(s2, PptxInches(0.6), PptxInches(1.5), PptxInches(2.85), PptxInches(1.45), metrics["included"], "Included Shortlist", PPT_GREEN)
    _add_kpi_card(s2, PptxInches(3.7), PptxInches(1.5), PptxInches(2.85), PptxInches(1.45), metrics["borderline"], "Borderline Review", PPT_AMBER)
    _add_kpi_card(s2, PptxInches(6.8), PptxInches(1.5), PptxInches(2.85), PptxInches(1.45), metrics["ai_yes"], "AI-Enabled Solutions", PPT_ACCENT)
    _add_kpi_card(s2, PptxInches(9.9), PptxInches(1.5), PptxInches(2.85), PptxInches(1.45), metrics["reg_present"], "Regulatory Data Reported", PPT_TEXT)

    sum_box = s2.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(0.6), PptxInches(3.25), PptxInches(12.15), PptxInches(3.7))
    sum_box.fill.solid()
    sum_box.fill.fore_color.rgb = PPT_CARD
    sum_box.line.color.rgb = PptxRGB(51, 65, 85)
    stf = sum_box.text_frame
    stf.word_wrap = True
    stf.margin_left = PptxInches(0.3)
    stf.margin_right = PptxInches(0.3)
    stf.margin_top = PptxInches(0.25)

    p_sh = stf.paragraphs[0]
    p_sh.text = "Key Findings"
    p_sh.font.name = "Calibri"
    p_sh.font.size = PptxPt(15)
    p_sh.font.bold = True
    p_sh.font.color.rgb = PPT_ACCENT

    p_sb = stf.add_paragraph()
    p_sb.text = summary_text[:1350]
    p_sb.font.name = "Calibri"
    p_sb.font.size = PptxPt(13)
    p_sb.font.color.rgb = PPT_TEXT
    p_sb.space_before = PptxPt(8)

    # Slide 3: Commissioning Scope & Search Axes
    s3 = prs.slides.add_slide(blank)
    _style_dark_slide(s3)
    _add_slide_header(s3, "Commissioning Scope & Screening Criteria", "Multi-axis hybrid retrieval and curation rules")

    scope_box = s3.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(0.6), PptxInches(1.5), PptxInches(12.15), PptxInches(1.65))
    scope_box.fill.solid()
    scope_box.fill.fore_color.rgb = PPT_CARD
    scope_box.line.color.rgb = PPT_ACCENT
    tf_sc = scope_box.text_frame
    tf_sc.word_wrap = True
    p_sc1 = tf_sc.paragraphs[0]
    p_sc1.text = "Commissioning Brief"
    p_sc1.font.bold = True
    p_sc1.font.size = PptxPt(13)
    p_sc1.font.color.rgb = PPT_ACCENT
    p_sc2 = tf_sc.add_paragraph()
    p_sc2.text = groq_discovery.sanitize_text_for_api(brief)[:550]
    p_sc2.font.size = PptxPt(12)
    p_sc2.font.color.rgb = PPT_TEXT
    p_sc2.space_before = PptxPt(4)

    inc_box = s3.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(0.6), PptxInches(3.45), PptxInches(5.9), PptxInches(3.45))
    inc_box.fill.solid()
    inc_box.fill.fore_color.rgb = PPT_CARD
    inc_box.line.color.rgb = PPT_GREEN
    tfi = inc_box.text_frame
    tfi.word_wrap = True
    tfi.paragraphs[0].text = "Inclusion Criteria"
    tfi.paragraphs[0].font.bold = True
    tfi.paragraphs[0].font.size = PptxPt(14)
    tfi.paragraphs[0].font.color.rgb = PPT_GREEN
    for item in (search_plan or {}).get("inclusion_criteria", ["Matched commissioning scope"])[:6]:
        p = tfi.add_paragraph()
        p.text = f"• {item}"
        p.font.size = PptxPt(11.5)
        p.font.color.rgb = PPT_TEXT
        p.space_before = PptxPt(5)

    exc_box = s3.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(6.85), PptxInches(3.45), PptxInches(5.9), PptxInches(3.45))
    exc_box.fill.solid()
    exc_box.fill.fore_color.rgb = PPT_CARD
    exc_box.line.color.rgb = PPT_AMBER
    tfe = exc_box.text_frame
    tfe.word_wrap = True
    tfe.paragraphs[0].text = "Exclusion Criteria"
    tfe.paragraphs[0].font.bold = True
    tfe.paragraphs[0].font.size = PptxPt(14)
    tfe.paragraphs[0].font.color.rgb = PPT_AMBER
    for item in (search_plan or {}).get("exclusion_criteria", ["Out-of-scope clinical pathways"])[:6]:
        p = tfe.add_paragraph()
        p.text = f"• {item}"
        p.font.size = PptxPt(11.5)
        p.font.color.rgb = PPT_TEXT
        p.space_before = PptxPt(5)

    # Slides 4+: Paginated Shortlist Tables (6 rows per slide, max 3 pages = 18 rows)
    if shortlist_df is not None and not shortlist_df.empty:
        rows_per_slide = 6
        capped_df = shortlist_df.head(18)
        total_pages = (len(capped_df) + rows_per_slide - 1) // rows_per_slide

        for page_i in range(total_pages):
            chunk = capped_df.iloc[page_i * rows_per_slide : (page_i + 1) * rows_per_slide]
            sp = prs.slides.add_slide(blank)
            _style_dark_slide(sp)
            _add_slide_header(
                sp,
                f"Shortlisted Innovations ({page_i + 1}/{total_pages})",
                "Ranked by AI relevance and hybrid cross-encoder score",
            )

            tbl_shape = sp.shapes.add_table(
                rows=len(chunk) + 1,
                cols=4,
                left=PptxInches(0.55),
                top=PptxInches(1.45),
                width=PptxInches(12.23),
                height=PptxInches(5.4),
            )
            tbl = tbl_shape.table
            col_widths = [PptxInches(2.6), PptxInches(0.95), PptxInches(5.48), PptxInches(3.2)]
            for ci, w in enumerate(col_widths):
                tbl.columns[ci].width = w

            for ci, htext in enumerate(("Company / Product", "Score", "Curation Rationale / Overview", "Regulatory & NHS Sites")):
                cell = tbl.cell(0, ci)
                cell.fill.solid()
                cell.fill.fore_color.rgb = PPT_ACCENT
                p = cell.text_frame.paragraphs[0]
                p.text = htext
                p.font.name = "Calibri"
                p.font.size = PptxPt(11)
                p.font.bold = True
                p.font.color.rgb = PPT_TEXT

            for ri, (_, row) in enumerate(chunk.iterrows(), start=1):
                bg_rgb = PPT_CARD if ri % 2 == 1 else PptxRGB(22, 32, 50)
                cname = _clean_val(row.get("Company name"), 60) or "Unnamed"
                pname = _clean_val(row.get("Product Name"), 60)
                name_str = f"{cname} — {pname}" if pname and pname.lower() != cname.lower() else cname
                score_str = _clean_val(row.get("AI Relevance Score"), 8) or "-"
                rat_str = _clean_val(row.get("AI Curation Rationale"), 185) or _clean_val(row.get("Description"), 185)
                reg_str = f"Reg: {_clean_val(row.get('Regulatory'), 75) or 'N/A'}\nSites: {_clean_val(row.get('Implementation sites'), 85) or 'N/A'}"

                for ci, val_str in enumerate((name_str, score_str, rat_str, reg_str)):
                    cell = tbl.cell(ri, ci)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = bg_rgb
                    p = cell.text_frame.paragraphs[0]
                    p.text = val_str
                    p.font.name = "Calibri"
                    p.font.size = PptxPt(10)
                    p.font.bold = ci == 0
                    p.font.color.rgb = PPT_TEXT

    # Final Slide: Evidence Gaps & Recommended Next Steps
    s_end = prs.slides.add_slide(blank)
    _style_dark_slide(s_end)
    _add_slide_header(s_end, "Evidence Gaps & Recommended Next Steps", "Due diligence priorities prior to procurement")

    gap_box = s_end.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(0.6), PptxInches(1.5), PptxInches(5.8), PptxInches(5.3))
    gap_box.fill.solid()
    gap_box.fill.fore_color.rgb = PPT_CARD
    gap_box.line.color.rgb = PPT_AMBER
    tfg = gap_box.text_frame
    tfg.word_wrap = True
    tfg.paragraphs[0].text = "Critical Field Coverage in Shortlist"
    tfg.paragraphs[0].font.bold = True
    tfg.paragraphs[0].font.size = PptxPt(15)
    tfg.paragraphs[0].font.color.rgb = PPT_AMBER
    for field, miss_n in metrics["missing_counts"].items():
        cov = (
            max(0.0, (metrics["included"] - miss_n) / metrics["included"] * 100.0)
            if metrics["included"] > 0
            else 0.0
        )
        p = tfg.add_paragraph()
        p.text = f"• {field}: {cov:.0f}% populated ({miss_n} missing)"
        p.font.size = PptxPt(12.5)
        p.font.color.rgb = PPT_TEXT
        p.space_before = PptxPt(10)

    next_box = s_end.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(6.75), PptxInches(1.5), PptxInches(6.0), PptxInches(5.3))
    next_box.fill.solid()
    next_box.fill.fore_color.rgb = PPT_CARD
    next_box.line.color.rgb = PPT_GREEN
    tfn = next_box.text_frame
    tfn.word_wrap = True
    tfn.paragraphs[0].text = "Recommended Actions & Scoping Questions"
    tfn.paragraphs[0].font.bold = True
    tfn.paragraphs[0].font.size = PptxPt(15)
    tfn.paragraphs[0].font.color.rgb = PPT_GREEN

    next_items = list(clarification_questions or [])
    if not next_items:
        next_items = [
            "Request DTAC, DCB0129, and UKCA/CE certificates from top shortlisted vendors.",
            "Confirm target EPR interoperability and data-hosting locations.",
            "Audit public user/clinician reviews for patient-facing shortlisted tools.",
            "Review Borderline_Review sheet for adjacent or emerging capabilities.",
        ]
    for item in next_items[:6]:
        p = tfn.add_paragraph()
        p.text = f"• {item}"
        p.font.size = PptxPt(12)
        p.font.color.rgb = PPT_TEXT
        p.space_before = PptxPt(10)

    out_buf = io.BytesIO()
    prs.save(out_buf)
    return out_buf.getvalue()


def package_scan_deliverables(
    title,
    brief,
    shortlist_df,
    borderline_df=None,
    excluded_df=None,
    search_plan=None,
    clarification_questions=None,
    use_llm_summary=True,
    provider="Groq",
    model="openai/gpt-oss-120b",
    api_key=None,
    output_dir=None,
    filename_stem=None,
    stop_event=None,
    log_callback=print,
):
    metrics = _compute_scan_metrics(shortlist_df, borderline_df, excluded_df)
    exec_summary = ""
    if use_llm_summary and shortlist_df is not None and not shortlist_df.empty:
        log_callback(f"📝 Drafting client executive summary via {provider} / {model}...")
        exec_summary = _generate_llm_executive_summary(
            title=title,
            brief=brief,
            shortlist_df=shortlist_df,
            metrics=metrics,
            provider=provider,
            model=model,
            api_key=api_key,
            stop_event=stop_event,
            log_callback=log_callback,
        )

    docx_bytes = build_docx_briefing_bytes(
        title=title,
        brief=brief,
        shortlist_df=shortlist_df,
        borderline_df=borderline_df,
        excluded_df=excluded_df,
        search_plan=search_plan,
        executive_summary=exec_summary,
        clarification_questions=clarification_questions,
    )
    pptx_bytes = build_pptx_deck_bytes(
        title=title,
        brief=brief,
        shortlist_df=shortlist_df,
        borderline_df=borderline_df,
        excluded_df=excluded_df,
        search_plan=search_plan,
        executive_summary=exec_summary,
        clarification_questions=clarification_questions,
    )

    saved_paths = {}
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        stem = filename_stem or f"HorScope_Pack_{int(time.time())}"
        docx_path = os.path.join(output_dir, f"{stem}_Briefing.docx")
        pptx_path = os.path.join(output_dir, f"{stem}_Deck.pptx")
        with open(docx_path, "wb") as f:
            f.write(docx_bytes)
        with open(pptx_path, "wb") as f:
            f.write(pptx_bytes)
        saved_paths = {"docx_path": docx_path, "pptx_path": pptx_path}

    return {
        "executive_summary": exec_summary,
        "docx_bytes": docx_bytes,
        "pptx_bytes": pptx_bytes,
        "metrics": metrics,
        "saved_paths": saved_paths,
    }