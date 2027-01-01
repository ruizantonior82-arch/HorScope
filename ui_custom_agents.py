# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Custom Agent Guide, Builder & Sidebar Runner Views
"""

import os
import threading
import traceback
from tkinter import messagebox

import customtkinter as ctk

import backend
import custom_agents
import llm_client
import scan_chat

FONT_FAMILY = "Segoe UI"
FONT_MONO = "Consolas"


class AgentGuideCard(ctk.CTkFrame):
    """Clear reference panel explaining what agents are and how to create and run them."""

    def __init__(self, parent, colors, section_card_cls):
        super().__init__(parent, fg_color="transparent")

        card = section_card_cls(
            self,
            title="Guide: What Agents Are & How to Create Them",
            subtitle="Read this before creating an agent so token usage stays focused on curated scan data.",
            border_color=colors["accent"],
        )
        card.pack(fill="x", pady=(0, 12))

        guide_text = (
            "WHAT IS AN AGENT?\n"
            "An agent is a reusable specialist prompt paired with optional reference PDFs/TXTs from "
            "context_docs/ and a strict token budget. Rather than scanning the entire raw database, "
            "an agent reads a curated scan workbook from output/ (defaulting to the Curated_Shortlist "
            "sheet and Include rows only) alongside the top relevant page-cited PDF passages.\n\n"
            "TWO WAYS TO USE AGENTS:\n"
            "1. Sidebar Agents (Section 1 below): Single reusable specialists you save once. As soon as "
            "you save one, it appears under 'MY CUSTOM AGENTS' in the left sidebar with its own screen, "
            "token estimator, and output preview.\n"
            "2. Multi-Agent Synthesis Pipeline (Section 2 below): Combines multiple specialist slots "
            "into one edited narrative report with a Master Editor pass and compiled References section.\n\n"
            "HOW TO CREATE A SIDEBAR AGENT (4 STEPS):\n"
            "Step 1 — Name & Purpose: Give the agent a concise sidebar name and a one-line purpose.\n"
            "Step 2 — Instructions: Specify the exact analytical lens, evaluation criteria, and what "
            "gaps to flag.\n"
            "Step 3 — Context & Token Controls: Tick any PDFs/TXTs to retrieve via Hybrid RAG, choose "
            "the Cloud role (Reasoning vs. Fast), set Max Scan Rows and Top-K PDF Chunks, and keep "
            "'Require Curated Scan' ticked so tokens are never spent on uncurated raw spreadsheets.\n"
            "Step 4 — Save & Run: Click 'Save & Pin to Left Sidebar'. Click the new agent on the left, "
            "pick a curated workbook from output/, click 'Estimate Tokens' to verify budget fit, and run."
        )

        body = ctk.CTkLabel(
            card,
            text=guide_text,
            justify="left",
            anchor="w",
            wraplength=920,
            font=(FONT_FAMILY, 11.5),
            text_color=colors["text_main"],
        )
        body.pack(fill="x", padx=16, pady=(6, 14))


class CustomAgentBuilderFrame(ctk.CTkFrame):
    """Create or edit persistent custom agents that pin directly into the left sidebar."""

    def __init__(self, parent, app, colors, section_card_cls):
        super().__init__(parent, fg_color="transparent")
        self.app = app
        self.colors = colors
        self.editing_agent_id = None
        self.file_vars = {}

        card = section_card_cls(
            self,
            title="1. Create or Edit a Sidebar Agent",
            subtitle="Saved agents persist in data/custom_agents.json and appear immediately under MY CUSTOM AGENTS on the left.",
            border_color=colors["purple"],
        )
        card.pack(fill="x", pady=(0, 14))

        # Status + Reset row
        r_mode = ctk.CTkFrame(card, fg_color="transparent")
        r_mode.pack(fill="x", padx=16, pady=(4, 6))

        self.mode_label = ctk.CTkLabel(
            r_mode,
            text="Mode: Creating New Agent",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=colors["tag_user"],
            anchor="w",
        )
        self.mode_label.pack(side="left")

        ctk.CTkButton(
            r_mode,
            text="New / Clear Form",
            width=130,
            height=26,
            fg_color=colors["neutral"],
            hover_color=colors["neutral_hover"],
            font=(FONT_FAMILY, 11),
            command=self.reset_form,
        ).pack(side="right")

        # Row 1: Name & Short Description
        r_id = ctk.CTkFrame(card, fg_color="transparent")
        r_id.pack(fill="x", padx=16, pady=5)

        ctk.CTkLabel(r_id, text="Agent Name:", width=115, anchor="w").pack(side="left")
        self.name_entry = ctk.CTkEntry(
            r_id,
            width=240,
            placeholder_text="Label shown in left sidebar",
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.name_entry.pack(side="left", padx=(0, 16))

        ctk.CTkLabel(r_id, text="Short Purpose:", width=95, anchor="w").pack(side="left")
        self.desc_entry = ctk.CTkEntry(
            r_id,
            placeholder_text="One-line description of what this agent evaluates",
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.desc_entry.pack(side="left", fill="x", expand=True)

        # Row 2: Instructions
        r_inst = ctk.CTkFrame(card, fg_color="transparent")
        r_inst.pack(fill="x", padx=16, pady=5)
        ctk.CTkLabel(r_inst, text="Instructions:", width=115, anchor="w").pack(
            side="left", anchor="n", pady=4
        )
        self.inst_box = ctk.CTkTextbox(
            r_inst,
            height=105,
            wrap="word",
            font=(FONT_MONO, 11),
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
        )
        self.inst_box.pack(side="left", fill="x", expand=True)

        # Row 3: Reference Documents
        r_docs = ctk.CTkFrame(card, fg_color="transparent")
        r_docs.pack(fill="x", padx=16, pady=5)
        ctk.CTkLabel(r_docs, text="Default PDFs:", width=115, anchor="w").pack(
            side="left", anchor="n", pady=4
        )
        self.docs_scroll = ctk.CTkScrollableFrame(
            r_docs,
            height=76,
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
            corner_radius=6,
        )
        self.docs_scroll.pack(side="left", fill="x", expand=True)

        # Row 4: Model Role, Output Style & Token Caps
        r_cfg = ctk.CTkFrame(card, fg_color="transparent")
        r_cfg.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(r_cfg, text="Cloud Role:", width=115, anchor="w").pack(side="left")
        self.role_combo = ctk.CTkComboBox(
            r_cfg,
            values=["reasoning", "fast"],
            width=115,
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.role_combo.set("reasoning")
        self.role_combo.pack(side="left", padx=(0, 14))

        ctk.CTkLabel(r_cfg, text="Output Style:").pack(side="left")
        self.style_combo = ctk.CTkComboBox(
            r_cfg,
            values=[
                "Structured Briefing (Headings & Tables)",
                "Narrative Prose (No Bullet Points)",
            ],
            width=265,
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.style_combo.set("Structured Briefing (Headings & Tables)")
        self.style_combo.pack(side="left", padx=(6, 14))

        ctk.CTkLabel(r_cfg, text="Max Rows:").pack(side="left")
        self.max_rows_entry = ctk.CTkEntry(
            r_cfg, width=52, fg_color=colors["bg_input"], border_color=colors["border"]
        )
        self.max_rows_entry.insert(0, "25")
        self.max_rows_entry.pack(side="left", padx=(6, 12))

        ctk.CTkLabel(r_cfg, text="PDF Top-K:").pack(side="left")
        self.topk_entry = ctk.CTkEntry(
            r_cfg, width=48, fg_color=colors["bg_input"], border_color=colors["border"]
        )
        self.topk_entry.insert(0, "8")
        self.topk_entry.pack(side="left", padx=(6, 0))

        # Row 5: Curated Scan Enforcement + Save Buttons
        r_actions = ctk.CTkFrame(card, fg_color="transparent")
        r_actions.pack(fill="x", padx=16, pady=(6, 14))

        self.require_curated_chk = ctk.CTkCheckBox(
            r_actions,
            text="Require Curated / Ranked Scan (recommended for token optimisation)",
            font=(FONT_FAMILY, 12),
        )
        self.require_curated_chk.select()
        self.require_curated_chk.pack(side="left")

        self.btn_open_saved = ctk.CTkButton(
            r_actions,
            text="Open Agent Screen",
            width=145,
            height=36,
            fg_color=colors["accent"],
            hover_color=colors["accent_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            state="disabled",
            command=self._open_current_agent,
        )
        self.btn_open_saved.pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            r_actions,
            text="Save & Pin to Left Sidebar",
            width=210,
            height=36,
            fg_color=colors["success"],
            hover_color=colors["success_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.save_agent,
        ).pack(side="right")

        self.refresh_files()

    def refresh_files(self, selected_files=None):
        if selected_files is None:
            prev = {fname: var.get() for fname, var in self.file_vars.items()}
        else:
            prev = {fname: True for fname in selected_files}
        self.file_vars = self.app._populate_docs_checklist(self.docs_scroll, prev)

    def reset_form(self):
        self.editing_agent_id = None
        self.mode_label.configure(text="Mode: Creating New Agent", text_color=self.colors["tag_user"])
        self.name_entry.delete(0, "end")
        self.desc_entry.delete(0, "end")
        self.inst_box.delete("1.0", "end")
        self.role_combo.set("reasoning")
        self.style_combo.set("Structured Briefing (Headings & Tables)")
        self.max_rows_entry.delete(0, "end")
        self.max_rows_entry.insert(0, "25")
        self.topk_entry.delete(0, "end")
        self.topk_entry.insert(0, "8")
        self.require_curated_chk.select()
        self.refresh_files(selected_files=[])
        self.btn_open_saved.configure(state="disabled")

    def load_agent_for_edit(self, record):
        self.editing_agent_id = record["id"]
        self.mode_label.configure(
            text=f"Mode: Editing '{record['name']}'", text_color=self.colors["tag_tool"]
        )
        self.name_entry.delete(0, "end")
        self.name_entry.insert(0, record.get("name", ""))
        self.desc_entry.delete(0, "end")
        self.desc_entry.insert(0, record.get("description", ""))
        self.inst_box.delete("1.0", "end")
        self.inst_box.insert("1.0", record.get("instructions", ""))
        self.role_combo.set(record.get("model_role", "reasoning"))
        self.style_combo.set(
            record.get("output_style", "Structured Briefing (Headings & Tables)")
        )
        self.max_rows_entry.delete(0, "end")
        self.max_rows_entry.insert(0, str(record.get("max_scan_rows", 25)))
        self.topk_entry.delete(0, "end")
        self.topk_entry.insert(0, str(record.get("top_k_chunks", 8)))
        if record.get("require_curated_scan", True):
            self.require_curated_chk.select()
        else:
            self.require_curated_chk.deselect()
        self.refresh_files(selected_files=record.get("attached_files", []))
        self.btn_open_saved.configure(state="normal")

    def _open_current_agent(self):
        if self.editing_agent_id:
            self.app.select_view(f"custom_agent:{self.editing_agent_id}")

    def save_agent(self):
        name = self.name_entry.get().strip()
        instructions = self.inst_box.get("1.0", "end").strip()
        if not name:
            return self.app.error("Enter an Agent Name before saving.")
        if not instructions:
            return self.app.error("Enter Agent Instructions before saving.")

        try:
            max_rows = int(self.max_rows_entry.get().strip() or "25")
            top_k = int(self.topk_entry.get().strip() or "8")
        except ValueError:
            return self.app.error("Max Rows and PDF Top-K must be whole numbers.")

        attached = [fname for fname, var in self.file_vars.items() if var.get()]
        _, data_folder, _ = backend.get_paths()

        spec = {
            "id": self.editing_agent_id or "",
            "name": name,
            "description": self.desc_entry.get().strip(),
            "instructions": instructions,
            "attached_files": attached,
            "model_role": self.role_combo.get().strip(),
            "output_style": self.style_combo.get().strip(),
            "max_scan_rows": max_rows,
            "top_k_chunks": top_k,
            "require_curated_scan": bool(self.require_curated_chk.get()),
        }

        try:
            saved = custom_agents.save_custom_agent(data_folder, spec)
            self.editing_agent_id = saved["id"]
            self.mode_label.configure(
                text=f"Mode: Editing '{saved['name']}' (Pinned on Left Sidebar)",
                text_color=self.colors["tag_assistant"],
            )
            self.btn_open_saved.configure(state="normal")
            self.app.on_custom_agent_saved(saved)
        except Exception as e:
            self.app.error(str(e))


class CustomAgentRunnerFrame(ctk.CTkFrame):
    """Dedicated execution workspace opened when clicking any saved agent in the left sidebar."""

    def __init__(self, parent, app, colors, section_card_cls):
        super().__init__(parent, fg_color="transparent")
        self.app = app
        self.colors = colors
        self.current_agent_id = None
        self.current_record = None
        self.file_vars = {}
        self.running = False

        scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Card 1: Agent Profile Summary
        c_profile = section_card_cls(
            scroll,
            title="Agent Profile & Configuration",
            subtitle="Review this agent's saved instructions, edit it in the builder, or remove it from the sidebar.",
        )
        c_profile.pack(fill="x", pady=(0, 12))

        r_meta = ctk.CTkFrame(c_profile, fg_color="transparent")
        r_meta.pack(fill="x", padx=16, pady=(4, 6))

        self.meta_badge = ctk.CTkLabel(
            r_meta,
            text="",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=colors["tag_user"],
            anchor="w",
        )
        self.meta_badge.pack(side="left", fill="x", expand=True)

        ctk.CTkButton(
            r_meta,
            text="Delete Agent",
            width=105,
            height=28,
            fg_color=colors["danger"],
            hover_color=colors["danger_hover"],
            font=(FONT_FAMILY, 11, "bold"),
            command=self.delete_agent_ui,
        ).pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            r_meta,
            text="Edit in Builder",
            width=115,
            height=28,
            fg_color=colors["neutral"],
            hover_color=colors["neutral_hover"],
            font=(FONT_FAMILY, 11),
            command=self.edit_agent_ui,
        ).pack(side="right")

        self.inst_preview = ctk.CTkTextbox(
            c_profile,
            height=78,
            wrap="word",
            font=(FONT_MONO, 11),
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
            text_color=colors["text_muted"],
        )
        self.inst_preview.pack(fill="x", padx=16, pady=(2, 12))
        self.inst_preview.configure(state="disabled")

        # Card 2: Curated Scan Input & Token Estimator
        c_run = section_card_cls(
            scroll,
            title="Run Against Curated Scan",
            subtitle="Choose a completed workbook from output/. Click 'Estimate Tokens' before running to confirm context fit.",
            border_color=colors["accent"],
        )
        c_run.pack(fill="x", pady=(0, 12))

        r_scan = ctk.CTkFrame(c_run, fg_color="transparent")
        r_scan.pack(fill="x", padx=16, pady=(6, 6))

        ctk.CTkLabel(r_scan, text="Scan Workbook:", width=115, anchor="w").pack(side="left")
        self.scan_combo = ctk.CTkComboBox(
            r_scan,
            values=["No output workbooks found"],
            width=330,
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.scan_combo.pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            r_scan,
            text="Refresh",
            width=80,
            fg_color=colors["neutral"],
            hover_color=colors["neutral_hover"],
            command=self.refresh_sources,
        ).pack(side="left", padx=(0, 14))

        ctk.CTkLabel(r_scan, text="Sheet:").pack(side="left")
        self.sheet_entry = ctk.CTkEntry(
            r_scan,
            width=140,
            placeholder_text="Blank = Curated_Shortlist",
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.sheet_entry.pack(side="left", padx=(6, 12))

        ctk.CTkLabel(r_scan, text="Max Rows:").pack(side="left")
        self.max_rows_entry = ctk.CTkEntry(
            r_scan, width=52, fg_color=colors["bg_input"], border_color=colors["border"]
        )
        self.max_rows_entry.insert(0, "25")
        self.max_rows_entry.pack(side="left", padx=(6, 0))

        # Reference PDFs override
        r_pdfs = ctk.CTkFrame(c_run, fg_color="transparent")
        r_pdfs.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_pdfs, text="Reference PDFs:", width=115, anchor="w").pack(
            side="left", anchor="n", pady=4
        )
        self.docs_scroll = ctk.CTkScrollableFrame(
            r_pdfs,
            height=72,
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
            corner_radius=6,
        )
        self.docs_scroll.pack(side="left", fill="x", expand=True)

        # Optional per-run focus
        r_focus = ctk.CTkFrame(c_run, fg_color="transparent")
        r_focus.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_focus, text="Run Focus:", width=115, anchor="w").pack(side="left")
        self.focus_entry = ctk.CTkEntry(
            r_focus,
            placeholder_text="Optional extra question or focus for this specific run",
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.focus_entry.pack(side="left", fill="x", expand=True)

        # Estimate + Run Row
        r_exec = ctk.CTkFrame(c_run, fg_color="transparent")
        r_exec.pack(fill="x", padx=16, pady=(6, 14))

        self.estimate_label = ctk.CTkLabel(
            r_exec,
            text="Token estimate: click 'Estimate Tokens' to inspect selected scan",
            font=(FONT_FAMILY, 11),
            text_color=colors["text_muted"],
            anchor="w",
        )
        self.estimate_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.btn_run = ctk.CTkButton(
            r_exec,
            text="Run Agent",
            width=155,
            height=38,
            fg_color=colors["success"],
            hover_color=colors["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_agent_ui,
        )
        self.btn_run.pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            r_exec,
            text="Estimate Tokens",
            width=140,
            height=38,
            fg_color=colors["neutral"],
            hover_color=colors["neutral_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.estimate_tokens_ui,
        ).pack(side="right")

        # Card 3: Output Preview
        c_out = section_card_cls(
            scroll,
            title="Latest Agent Output",
            subtitle="Full timestamped output is also saved automatically inside output/.",
        )
        c_out.pack(fill="x", pady=(0, 12))

        self.output_preview = ctk.CTkTextbox(
            c_out,
            height=260,
            wrap="word",
            font=(FONT_FAMILY, 12),
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
            text_color=colors["text_main"],
        )
        self.output_preview.pack(fill="x", padx=16, pady=(6, 14))
        self.output_preview.configure(state="disabled")

    def load_agent(self, agent_id):
        _, data_folder, _ = backend.get_paths()
        record = custom_agents.get_custom_agent(data_folder, agent_id)
        if record is None:
            self.app.error(f"Saved agent '{agent_id}' no longer exists.")
            return False

        self.current_agent_id = agent_id
        self.current_record = record

        role = record.get("model_role", "reasoning")
        llm_cfg = llm_client.load_llm_config()
        prov = llm_cfg[f"{role}_provider"]
        mod = llm_cfg[f"{role}_model"]
        curated_txt = "Curated Scan Required" if record.get("require_curated_scan", True) else "Any Scan Allowed"

        self.meta_badge.configure(
            text=(
                f"Engine: {prov} / {mod} ({role})   •   Style: {record.get('output_style', '')}   •   "
                f"{curated_txt}   •   PDF Top-K: {record.get('top_k_chunks', 8)}"
            )
        )

        self.inst_preview.configure(state="normal")
        self.inst_preview.delete("1.0", "end")
        self.inst_preview.insert("1.0", record.get("instructions", ""))
        self.inst_preview.configure(state="disabled")

        self.max_rows_entry.delete(0, "end")
        self.max_rows_entry.insert(0, str(record.get("max_scan_rows", 25)))
        self.estimate_label.configure(
            text="Token estimate: click 'Estimate Tokens' to inspect selected scan",
            text_color=self.colors["text_muted"],
        )
        self.refresh_sources(default_files=record.get("attached_files", []))
        return True

    def refresh_sources(self, default_files=None):
        _, _, output_folder = backend.get_paths()
        workbooks = scan_chat.list_output_workbooks(output_folder)
        current_sel = self.scan_combo.get()

        if workbooks:
            self.scan_combo.configure(values=workbooks)
            if current_sel in workbooks:
                self.scan_combo.set(current_sel)
            else:
                self.scan_combo.set(workbooks[0])
        else:
            self.scan_combo.configure(values=["No output workbooks found"])
            self.scan_combo.set("No output workbooks found")

        if default_files is not None:
            checked_map = {fname: True for fname in default_files}
        else:
            checked_map = {fname: var.get() for fname, var in self.file_vars.items()}
        self.file_vars = self.app._populate_docs_checklist(self.docs_scroll, checked_map)

    def estimate_tokens_ui(self):
        if not self.current_record:
            return
        scan_file = self.scan_combo.get().strip()
        if not scan_file or scan_file == "No output workbooks found":
            return self.app.error("No scan workbook found in output/.")

        try:
            max_rows = int(self.max_rows_entry.get().strip() or self.current_record.get("max_scan_rows", 25))
            selected_files = [fname for fname, var in self.file_vars.items() if var.get()]
            _, _, output_folder = backend.get_paths()

            est = custom_agents.estimate_agent_run_tokens(
                agent_record=self.current_record,
                output_folder=output_folder,
                scan_filename=scan_file,
                sheet_name=self.sheet_entry.get().strip(),
                max_rows_override=max_rows,
                attached_files_override=selected_files,
                project_context=backend.load_project_context(),
            )
            budget_cap = int(llm_client.load_llm_config().get("max_input_tokens_per_call", 24000))
            in_budget = est["estimated_input_tokens"] <= budget_cap
            status_color = self.colors["tag_assistant"] if in_budget else self.colors["tag_error"]
            cur_tag = "Curated" if est["is_curated"] else "Uncurated"

            self.estimate_label.configure(
                text=(
                    f"~{est['estimated_input_tokens']:,} / {budget_cap:,} input tokens  |  "
                    f"Sheet: {est['sheet_name']} ({cur_tag}, {est['rows_included']}/{est['total_rows']} rows)  |  "
                    f"{est['pdf_count']} PDF(s)"
                ),
                text_color=status_color,
            )
        except Exception as e:
            self.estimate_label.configure(text=f"Check failed: {e}", text_color=self.colors["tag_error"])
            self.app.error(str(e))

    def run_agent_ui(self):
        if self.running or not self.current_agent_id:
            return
        scan_file = self.scan_combo.get().strip()
        if not scan_file or scan_file == "No output workbooks found":
            return self.app.error("Select a curated scan workbook from output/ before running.")

        try:
            max_rows = int(self.max_rows_entry.get().strip() or self.current_record.get("max_scan_rows", 25))
        except ValueError:
            return self.app.error("Max Rows must be a whole number.")

        selected_files = [fname for fname, var in self.file_vars.items() if var.get()]
        backend.reset_process_state()
        self.app.progress_bar.set(0)
        self.running = True
        self.btn_run.configure(state="disabled", text="Running...")

        cfg = {
            "agent_id": self.current_agent_id,
            "scan_filename": scan_file,
            "sheet_name": self.sheet_entry.get().strip(),
            "max_rows_override": max_rows,
            "attached_files_override": selected_files,
            "extra_focus": self.focus_entry.get().strip(),
        }

        def worker():
            try:
                res = backend.run_saved_custom_agent_pipeline(
                    cfg, self.app.log, self.app.update_progress
                )
                if isinstance(res, dict) and res.get("text"):
                    text_out = res["text"]
                    out_file = os.path.basename(res.get("output_path", ""))

                    def show_result():
                        self.output_preview.configure(state="normal")
                        self.output_preview.delete("1.0", "end")
                        self.output_preview.insert(
                            "1.0", f"[Saved to output/{out_file}]\n\n{text_out}"
                        )
                        self.output_preview.configure(state="disabled")

                    self.after(0, show_result)
            except Exception as e:
                self.app.log(f"❌ Custom Agent Run Crash: {e}")
                traceback.print_exc()
            finally:
                def unlock():
                    self.running = False
                    self.btn_run.configure(state="normal", text="Run Agent")
                    self.app.refresh_token_usage_display()

                self.after(0, unlock)

        threading.Thread(target=worker, daemon=True).start()

    def edit_agent_ui(self):
        if self.current_agent_id:
            self.app.open_agent_builder_for_edit(self.current_agent_id)

    def delete_agent_ui(self):
        if not self.current_record:
            return
        ok = messagebox.askyesno(
            "Delete Custom Agent?",
            f"Remove '{self.current_record['name']}' from the left sidebar and delete its saved configuration?",
        )
        if not ok:
            return
        _, data_folder, _ = backend.get_paths()
        try:
            custom_agents.delete_custom_agent(data_folder, self.current_agent_id)
            self.app.on_custom_agent_deleted(self.current_agent_id, self.current_record["name"])
        except Exception as e:
            self.app.error(str(e))
