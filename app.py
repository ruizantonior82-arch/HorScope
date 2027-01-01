# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Cloud-Native Desktop Application
"""

import multiprocessing
import os
import threading
import traceback
from tkinter import filedialog
import custom_agents
import ui_custom_agents
import ui_chat_bubble
import customtkinter as ctk
from PIL import Image

import backend
import llm_client
import scan_chat

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

# --- UI DESIGN TOKENS ---
COLORS = {
    "bg_app": "#0B1120",
    "bg_sidebar": "#111827",
    "bg_card": "#1E293B",
    "bg_card_alt": "#162032",
    "bg_input": "#0F172A",
    "border": "#334155",
    "accent": "#0284C7",
    "accent_hover": "#0369A1",
    "success": "#059669",
    "success_hover": "#047857",
    "warning": "#D97706",
    "warning_hover": "#B45309",
    "danger": "#DC2626",
    "danger_hover": "#B91C1C",
    "purple": "#7C3AED",
    "purple_hover": "#6D28D9",
    "neutral": "#334155",
    "neutral_hover": "#475569",
    "text_main": "#F8FAFC",
    "text_muted": "#94A3B8",
    "tag_user": "#38BDF8",
    "tag_assistant": "#34D399",
    "tag_tool": "#FBBF24",
    "tag_error": "#F87171",
}

FONT_FAMILY = "Segoe UI"
FONT_MONO = "Consolas"


class SectionCard(ctk.CTkFrame):
    """Elevated panel container with optional title and subtitle."""

    def __init__(self, parent, title=None, subtitle=None, border_color=None, **kwargs):
        super().__init__(
            parent,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=border_color or COLORS["border"],
            corner_radius=10,
            **kwargs,
        )
        if title:
            header = ctk.CTkFrame(self, fg_color="transparent")
            header.pack(fill="x", padx=16, pady=(12, 4))
            ctk.CTkLabel(
                header,
                text=title,
                font=(FONT_FAMILY, 13, "bold"),
                text_color=COLORS["text_main"],
                anchor="w",
            ).pack(anchor="w")
            if subtitle:
                ctk.CTkLabel(
                    header,
                    text=subtitle,
                    font=(FONT_FAMILY, 11),
                    text_color=COLORS["text_muted"],
                    anchor="w",
                ).pack(anchor="w", pady=(1, 0))


class ColumnSelectPopup(ctk.CTkToplevel):
    def __init__(self, parent, columns, on_confirm):
        super().__init__(parent)
        self.title("Select & Order Columns")
        self.geometry("780x640")
        self.configure(fg_color=COLORS["bg_app"])
        self.on_confirm = on_confirm
        self.all_columns = columns
        self.selected_columns = []
        self.check_vars = {}

        title_frame = ctk.CTkFrame(self, fg_color="transparent")
        title_frame.pack(side="top", fill="x", padx=16, pady=(14, 6))
        title_frame.grid_columnconfigure(0, weight=1)
        title_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            title_frame,
            text="1. Available Columns",
            font=(FONT_FAMILY, 13, "bold"),
            text_color=COLORS["text_main"],
        ).grid(row=0, column=0, sticky="w", padx=4)
        ctk.CTkLabel(
            title_frame,
            text="2. Export Order (Top = First)",
            font=(FONT_FAMILY, 13, "bold"),
            text_color=COLORS["text_main"],
        ).grid(row=0, column=1, sticky="w", padx=8)

        list_frame = ctk.CTkFrame(self, fg_color="transparent")
        list_frame.pack(side="top", fill="both", expand=True, padx=16, pady=6)
        list_frame.grid_columnconfigure(0, weight=1)
        list_frame.grid_columnconfigure(1, weight=1)
        list_frame.grid_rowconfigure(0, weight=1)

        self.left_scroll = ctk.CTkScrollableFrame(
            list_frame,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=8,
        )
        self.left_scroll.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        self.right_scroll = ctk.CTkScrollableFrame(
            list_frame,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=8,
        )
        self.right_scroll.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        for col in self.all_columns:
            var = ctk.BooleanVar(value=False)
            self.check_vars[col] = var
            ctk.CTkCheckBox(
                self.left_scroll,
                text=col,
                variable=var,
                font=(FONT_FAMILY, 12),
                command=lambda c=col: self.on_check(c),
            ).pack(anchor="w", pady=3, padx=8)

        btn_frame = ctk.CTkFrame(
            self,
            fg_color=COLORS["bg_sidebar"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=8,
        )
        btn_frame.pack(side="bottom", fill="x", padx=16, pady=(6, 14))

        ctk.CTkButton(
            btn_frame,
            text="Select All",
            width=110,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.select_all,
        ).pack(side="left", padx=12, pady=10)

        ctk.CTkButton(
            btn_frame,
            text="Clear",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.clear_all,
        ).pack(side="left", padx=4, pady=10)

        ctk.CTkButton(
            btn_frame,
            text="Save & Close",
            width=160,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.confirm,
        ).pack(side="right", padx=12, pady=10)

        self.refresh_right()
        self.transient(parent)
        self.grab_set()

    def select_all(self):
        for col in self.all_columns:
            if col not in self.selected_columns:
                self.check_vars[col].set(True)
                self.selected_columns.append(col)
        self.refresh_right()

    def clear_all(self):
        for col in self.all_columns:
            self.check_vars[col].set(False)
        self.selected_columns.clear()
        self.refresh_right()

    def on_check(self, col):
        if self.check_vars[col].get():
            if col not in self.selected_columns:
                self.selected_columns.append(col)
        else:
            if col in self.selected_columns:
                self.selected_columns.remove(col)
        self.refresh_right()

    def move(self, idx, direction):
        new_idx = idx + direction
        if 0 <= new_idx < len(self.selected_columns):
            self.selected_columns[idx], self.selected_columns[new_idx] = (
                self.selected_columns[new_idx],
                self.selected_columns[idx],
            )
            self.refresh_right()

    def refresh_right(self):
        for w in self.right_scroll.winfo_children():
            w.destroy()
        if not self.selected_columns:
            ctk.CTkLabel(
                self.right_scroll,
                text="No columns selected",
                text_color=COLORS["text_muted"],
                font=(FONT_FAMILY, 11),
            ).pack(pady=14)
            return
        for i, col in enumerate(self.selected_columns):
            f = ctk.CTkFrame(self.right_scroll, fg_color=COLORS["bg_card_alt"], corner_radius=6)
            f.pack(fill="x", pady=2, padx=6)
            ctk.CTkButton(
                f,
                text="▲",
                width=28,
                height=22,
                fg_color=COLORS["neutral"],
                hover_color=COLORS["neutral_hover"],
                command=lambda x=i: self.move(x, -1),
            ).pack(side="left", padx=(4, 2), pady=3)
            ctk.CTkButton(
                f,
                text="▼",
                width=28,
                height=22,
                fg_color=COLORS["neutral"],
                hover_color=COLORS["neutral_hover"],
                command=lambda x=i: self.move(x, 1),
            ).pack(side="left", padx=2, pady=3)
            ctk.CTkLabel(
                f,
                text=col,
                anchor="w",
                font=(FONT_FAMILY, 12),
                text_color=COLORS["text_main"],
            ).pack(side="left", padx=8)

    def confirm(self):
        self.on_confirm(", ".join(self.selected_columns))
        self.destroy()


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Horizon Scanner Toolkit")
        self.geometry("1280x880")
        self.minsize(1060, 740)
        self.configure(fg_color=COLORS["bg_app"])

        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        _, _, output_folder = backend.get_paths()
        self.chat_session = scan_chat.ScanChatSession(
            output_folder=output_folder,
            context_docs_dir=backend.get_context_docs_dir(),
        )

        self.views = {}
        self.view_meta = {}
        self.nav_buttons = {}
        self.active_view = None
        self.agent_rows = []
        self.chat_pdf_vars = {}
        self.chat_busy = False

        self._build_sidebar()
        self._build_main_workspace()
        self._build_all_views()
        self.chat_bubble = ui_chat_bubble.FloatingChatBubble(self.content_host, self, COLORS)
        self.refresh_llm_badges()
        self.refresh_custom_agents_sidebar()
        self.refresh_token_usage_display()
        self._poll_token_usage()

        self.select_view("CompanyFinder")
        self.log("Horizon Scanner Toolkit ready (Cloud AI + Hybrid FAISS/BM25).")

    # ==========================================
    # SHELL: SIDEBAR & WORKSPACE CHROME
    # ==========================================
    def _build_sidebar(self):
        self.sidebar = ctk.CTkFrame(
            self,
            width=248,
            fg_color=COLORS["bg_sidebar"],
            corner_radius=0,
            border_width=0,
        )
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)

        brand_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand_frame.pack(fill="x", padx=16, pady=(18, 12))

        logo_loaded = False
        try:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            logo_path = os.path.join(script_dir, "logo.jpg")
            if os.path.exists(logo_path):
                pil_image = Image.open(logo_path)
                aspect = pil_image.width / pil_image.height
                new_h = 38
                new_w = min(int(new_h * aspect), 205)
                logo_img = ctk.CTkImage(
                    light_image=pil_image, dark_image=pil_image, size=(new_w, new_h)
                )
                ctk.CTkLabel(brand_frame, image=logo_img, text="").pack(anchor="w", pady=(0, 6))
                logo_loaded = True
        except Exception as e:
            print(f"Logo load error: {e}")

        ctk.CTkLabel(
            brand_frame,
            text="Horizon Scanner",
            font=(FONT_FAMILY, 18, "bold"),
            text_color=COLORS["text_main"],
        ).pack(anchor="w")
        ctk.CTkLabel(
            brand_frame,
            text="Market Intelligence Toolkit" + ("" if logo_loaded else "  |  HIN"),
            font=(FONT_FAMILY, 11),
            text_color=COLORS["text_muted"],
        ).pack(anchor="w")

        ctk.CTkFrame(self.sidebar, height=1, fg_color=COLORS["border"]).pack(
            fill="x", padx=14, pady=(4, 8)
        )

        nav_container = ctk.CTkScrollableFrame(self.sidebar, fg_color="transparent")
        nav_container.pack(fill="both", expand=True, padx=8, pady=4)

        nav_groups = [
            (
                "DISCOVERY & CURATION",
                [
                    ("CompanyFinder", "Company Finder"),
                    ("GapFiller", "Gap Filler"),
                    ("CompanyRank", "Company Rank"),
                    ("ThemeAnalysis", "Theme Analysis"),
                    ("UserReviews", "User Reviews"),
                ],
            ),
            (
                "INTELLIGENCE & CHAT",
                [
                    ("ScanAssistant", "Scan Assistant (Chat)"),
                    ("Landscape Report", "Landscape Report"),
                    ("Deep-Dive Intel", "Deep-Dive Intel"),
                    ("Agent Factory", "Agent Factory"),
                ],
            ),
            (
                "CONFIGURATION",
                [
                    ("CloudSettings", "Cloud AI Settings"),
                    ("Prompt Manager", "Prompt & Library"),
                ],
            ),
        ]

        for group_title, items in nav_groups:
            ctk.CTkLabel(
                nav_container,
                text=group_title,
                font=(FONT_FAMILY, 10, "bold"),
                text_color=COLORS["text_muted"],
                anchor="w",
            ).pack(fill="x", padx=10, pady=(10, 4))

            for key, label in items:
                btn = ctk.CTkButton(
                    nav_container,
                    text=f"  {label}",
                    anchor="w",
                    height=35,
                    corner_radius=8,
                    font=(FONT_FAMILY, 13),
                    fg_color="transparent",
                    hover_color=COLORS["bg_card"],
                    text_color=COLORS["text_muted"],
                    command=lambda k=key: self.select_view(k),
                )
                btn.pack(fill="x", padx=4, pady=2)
                self.nav_buttons[key] = btn

        # Dynamic MY CUSTOM AGENTS Section
        ctk.CTkLabel(
            nav_container,
            text="MY CUSTOM AGENTS",
            font=(FONT_FAMILY, 10, "bold"),
            text_color=COLORS["tag_user"],
            anchor="w",
        ).pack(fill="x", padx=10, pady=(12, 4))

        self.custom_agents_nav_frame = ctk.CTkFrame(nav_container, fg_color="transparent")
        self.custom_agents_nav_frame.pack(fill="x")

        ctk.CTkButton(
            nav_container,
            text="  + Create New Agent",
            anchor="w",
            height=32,
            corner_radius=8,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=COLORS["bg_card_alt"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["tag_user"],
            command=self.open_new_agent_builder,
        ).pack(fill="x", padx=4, pady=(4, 8))


        ctk.CTkFrame(self.sidebar, height=1, fg_color=COLORS["border"]).pack(
            fill="x", padx=14, pady=(6, 8)
        )

        status_box = ctk.CTkFrame(
            self.sidebar,
            fg_color=COLORS["bg_card"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=8,
        )
        status_box.pack(fill="x", padx=12, pady=(0, 14))

        self.sidebar_llm_label = ctk.CTkLabel(
            status_box,
            text="AI Engine: --",
            font=(FONT_FAMILY, 10),
            text_color=COLORS["text_muted"],
            anchor="w",
        )
        self.sidebar_llm_label.pack(fill="x", padx=10, pady=(8, 2))

        self.sidebar_tokens_label = ctk.CTkLabel(
            status_box,
            text="Session Tokens: 0",
            font=(FONT_FAMILY, 10),
            text_color=COLORS["tag_tool"],
            anchor="w",
        )
        self.sidebar_tokens_label.pack(fill="x", padx=10, pady=(0, 2))

        self.data_status_label = ctk.CTkLabel(
            status_box,
            text="Database: Not Loaded",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=COLORS["text_muted"],
            anchor="w",
        )
        self.data_status_label.pack(fill="x", padx=10, pady=(0, 6))

        self.btn_preload = ctk.CTkButton(
            status_box,
            text="Preload / Refresh Data",
            height=34,
            corner_radius=6,
            fg_color=COLORS["warning"],
            hover_color=COLORS["warning_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.run_preload,
        )
        self.btn_preload.pack(fill="x", padx=10, pady=(0, 10))

    def _build_main_workspace(self):
        self.workspace = ctk.CTkFrame(self, fg_color=COLORS["bg_app"], corner_radius=0)
        self.workspace.grid(row=0, column=1, sticky="nsew")
        self.workspace.grid_columnconfigure(0, weight=1)
        self.workspace.grid_rowconfigure(0, weight=0)
        self.workspace.grid_rowconfigure(1, weight=1)
        self.workspace.grid_rowconfigure(2, weight=0)

        top_bar = ctk.CTkFrame(
            self.workspace,
            fg_color=COLORS["bg_sidebar"],
            corner_radius=0,
            border_width=0,
        )
        top_bar.grid(row=0, column=0, sticky="ew")

        top_inner = ctk.CTkFrame(top_bar, fg_color="transparent")
        top_inner.pack(fill="x", padx=24, pady=12)

        self.view_title_label = ctk.CTkLabel(
            top_inner,
            text="",
            font=(FONT_FAMILY, 19, "bold"),
            text_color=COLORS["text_main"],
            anchor="w",
        )
        self.view_title_label.pack(anchor="w")

        self.view_subtitle_label = ctk.CTkLabel(
            top_inner,
            text="",
            font=(FONT_FAMILY, 12),
            text_color=COLORS["text_muted"],
            anchor="w",
        )
        self.view_subtitle_label.pack(anchor="w", pady=(2, 0))

        ctk.CTkFrame(top_bar, height=1, fg_color=COLORS["border"]).pack(fill="x")

        self.content_host = ctk.CTkFrame(self.workspace, fg_color="transparent")
        self.content_host.grid(row=1, column=0, sticky="nsew", padx=20, pady=(12, 8))
        self.content_host.grid_columnconfigure(0, weight=1)
        self.content_host.grid_rowconfigure(0, weight=1)

        footer = ctk.CTkFrame(
            self.workspace,
            fg_color=COLORS["bg_sidebar"],
            corner_radius=0,
        )
        footer.grid(row=2, column=0, sticky="ew")
        ctk.CTkFrame(footer, height=1, fg_color=COLORS["border"]).pack(fill="x")

        footer_inner = ctk.CTkFrame(footer, fg_color="transparent")
        footer_inner.pack(fill="x", padx=20, pady=8)

        bar_row = ctk.CTkFrame(footer_inner, fg_color="transparent")
        bar_row.pack(fill="x", pady=(0, 6))

        self.progress_bar = ctk.CTkProgressBar(
            bar_row,
            height=12,
            progress_color=COLORS["accent"],
            fg_color=COLORS["bg_input"],
        )
        self.progress_bar.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.progress_bar.set(0)

        ctk.CTkButton(
            bar_row,
            text="Clear Log",
            width=84,
            height=28,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            font=(FONT_FAMILY, 11),
            command=self.clear_log,
        ).pack(side="right", padx=(6, 0))

        self.btn_stop = ctk.CTkButton(
            bar_row,
            text="Stop Process",
            width=110,
            height=28,
            fg_color=COLORS["danger"],
            hover_color=COLORS["danger_hover"],
            font=(FONT_FAMILY, 11, "bold"),
            command=self.stop_process,
        )
        self.btn_stop.pack(side="right")

        self.console = ctk.CTkTextbox(
            footer_inner,
            height=105,
            font=(FONT_MONO, 11),
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
            text_color=COLORS["text_main"],
        )
        self.console.pack(fill="x")
        self.console.configure(state="disabled")

    def _register_view(self, key, title, subtitle):
        frame = ctk.CTkFrame(self.content_host, fg_color="transparent")
        self.views[key] = frame
        self.view_meta[key] = (title, subtitle)
        return frame

    def select_view(self, key):
        if key.startswith("custom_agent:"):
            agent_id = key.split(":", 1)[1]
            if not self.custom_agent_runner.load_agent(agent_id):
                return
            for k, frame in self.views.items():
                if k == "CustomAgentRunner":
                    frame.grid(row=0, column=0, sticky="nsew")
                else:
                    frame.grid_remove()
            for k, btn in self.nav_buttons.items():
                if k == key:
                    btn.configure(
                        fg_color=COLORS["purple"],
                        hover_color=COLORS["purple_hover"],
                        text_color=COLORS["text_main"],
                        font=(FONT_FAMILY, 13, "bold"),
                    )
                else:
                    btn.configure(
                        fg_color="transparent",
                        hover_color=COLORS["bg_card"],
                        text_color=COLORS["text_muted"],
                        font=(FONT_FAMILY, 13),
                    )
            rec = self.custom_agent_runner.current_record
            self.view_title_label.configure(text=rec["name"])
            self.view_subtitle_label.configure(text=rec.get("description", "Custom sidebar agent."))
            self.active_view = key
            if hasattr(self, 'chat_bubble'):
                self.chat_bubble.lift_overlay()
            return

        if self.active_view == key:
            return
        for k, frame in self.views.items():
            if k == key:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_remove()
        for k, btn in self.nav_buttons.items():
            if k == key:
                btn.configure(
                    fg_color=COLORS["accent"],
                    hover_color=COLORS["accent_hover"],
                    text_color=COLORS["text_main"],
                    font=(FONT_FAMILY, 13, "bold"),
                )
            else:
                btn.configure(
                    fg_color="transparent",
                    hover_color=COLORS["bg_card"],
                    text_color=COLORS["text_muted"],
                    font=(FONT_FAMILY, 13),
                )
        title, subtitle = self.view_meta[key]
        self.view_title_label.configure(text=title)
        self.view_subtitle_label.configure(text=subtitle)
        self.active_view = key

        if key == "ScanAssistant":
            self.refresh_chat_sources()
        elif key == "Agent Factory":
            self.custom_agent_builder.refresh_files()
        elif key == "CloudSettings":
            self.refresh_token_usage_display()
        if hasattr(self, 'chat_bubble'):
            self.chat_bubble.lift_overlay()

    def refresh_custom_agents_sidebar(self):
        for w in self.custom_agents_nav_frame.winfo_children():
            w.destroy()

        stale_keys = [k for k in self.nav_buttons.keys() if k.startswith("custom_agent:")]
        for k in stale_keys:
            del self.nav_buttons[k]

        _, data_folder, _ = backend.get_paths()
        agents = custom_agents.load_custom_agents(data_folder)

        if not agents:
            ctk.CTkLabel(
                self.custom_agents_nav_frame,
                text="  No saved agents yet",
                font=(FONT_FAMILY, 11),
                text_color=COLORS["text_muted"],
                anchor="w",
            ).pack(fill="x", padx=8, pady=2)
            return

        for ag in agents:
            nav_key = f"custom_agent:{ag['id']}"
            is_active = self.active_view == nav_key
            btn = ctk.CTkButton(
                self.custom_agents_nav_frame,
                text=f"  {ag['name']}",
                anchor="w",
                height=34,
                corner_radius=8,
                font=(FONT_FAMILY, 13, "bold" if is_active else "normal"),
                fg_color=COLORS["purple"] if is_active else "transparent",
                hover_color=COLORS["purple_hover"] if is_active else COLORS["bg_card"],
                text_color=COLORS["text_main"] if is_active else COLORS["text_muted"],
                command=lambda k=nav_key: self.select_view(k),
            )
            btn.pack(fill="x", padx=4, pady=2)
            self.nav_buttons[nav_key] = btn

    def open_new_agent_builder(self):
        self.custom_agent_builder.reset_form()
        self.select_view("Agent Factory")

    def open_agent_builder_for_edit(self, agent_id):
        _, data_folder, _ = backend.get_paths()
        rec = custom_agents.get_custom_agent(data_folder, agent_id)
        if rec is None:
            return self.error(f"Agent '{agent_id}' not found.")
        self.custom_agent_builder.load_agent_for_edit(rec)
        self.select_view("Agent Factory")

    def on_custom_agent_saved(self, saved_record):
        self.refresh_custom_agents_sidebar()
        self.log(
            f"✅ Saved and pinned custom agent '{saved_record['name']}' under MY CUSTOM AGENTS on the left sidebar."
        )

    def on_custom_agent_deleted(self, agent_id, agent_name):
        self.active_view = None
        self.refresh_custom_agents_sidebar()
        self.select_view("Agent Factory")
        self.log(f"🗑️ Deleted custom agent '{agent_name}'.")

    def refresh_token_usage_display(self):
        usage = llm_client.get_session_token_usage()
        tot = usage["total_tokens"]
        calls = usage["calls"]
        self.sidebar_tokens_label.configure(text=f"Session Tokens: {tot:,} ({calls} calls)")

        box = getattr(self, "cfg_token_usage_label", None)
        if box is not None:
            by_prov = usage.get("by_provider", {})
            if not by_prov:
                detail = "No cloud LLM calls made in this session yet."
            else:
                parts = [
                    f"{p}: {d['total_tokens']:,} tok ({d['input_tokens']:,} in / {d['output_tokens']:,} out, {d['calls']} calls)"
                    for p, d in by_prov.items()
                ]
                detail = (
                    f"Total: {tot:,} tokens ({usage['input_tokens']:,} in / {usage['output_tokens']:,} out across {calls} calls)\n"
                    + "   |   ".join(parts)
                )
            box.configure(text=detail)

    def _poll_token_usage(self):
        self.refresh_token_usage_display()
        self.after(2500, self._poll_token_usage)


    def _build_all_views(self):
        self.tab_scorpio = self._register_view(
            "CompanyFinder",
            "Company Finder & AI Discovery",
            "Hybrid FAISS + Clinical BM25 retrieval with optional Cloud multi-query decomposition, Pass 2 recall expansion, live web discovery, and batch curation.",
        )
        self.tab_cancer = self._register_view(
            "GapFiller",
            "Gap Filler",
            "Cross-reference missing fields in an output scan workbook against historical internal records using fuzzy entity matching.",
        )
        self.tab_libra = self._register_view(
            "CompanyRank",
            "Company Rank",
            "Score and rank innovations against a structured maturity criteria workbook or sort alphabetically.",
        )
        self.tab_sag = self._register_view(
            "ThemeAnalysis",
            "Theme Analysis",
            "Assign custom keyword tags, NMF topics, or UMAP/HDBSCAN semantic clusters to a completed output file.",
        )
        self.tab_reviews = self._register_view(
            "UserReviews",
            "User & Clinician Reviews Enrichment",
            "Audit public Apple App Store, Google Play, and grounded web/B2B reviews with GDPR anonymisation and sample-size confidence flags.",
        )
        self.tab_chat = self._register_view(
            "ScanAssistant",
            "Scan Assistant (Chat with Your Scan)",
            "Interrogate completed scan workbooks using deterministic Pandas filtering, hybrid semantic search, chunked policy PDF citations, and live due diligence.",
        )
        self.tab_macro = self._register_view(
            "Landscape Report",
            "Landscape Intelligence Report",
            "Cluster a selected output scan or preloaded database and synthesise historical commissioning requests via cloud reasoning agents.",
        )
        self.tab_micro = self._register_view(
            "Deep-Dive Intel",
            "Company Deep-Dive Intelligence",
            "Fuse internal longitudinal scan history with disambiguated UKRI, ClinicalTrials.gov, PubMed, news, and optional public review intelligence.",
        )
        self.tab_agents = self._register_view(
            "Agent Factory",
            "Custom Agent Factory & Synthesiser",
            "Assemble bespoke cloud agent pipelines with chunked Hybrid FAISS+BM25 PDF retrieval and scan cross-referencing.",
        )
        self.tab_cloud = self._register_view(
            "CloudSettings",
            "Cloud AI Provider Settings",
            "Configure API keys and role-based model routing across Groq, Gemini, and Hugging Face Inference Providers.",
        )
        self.tab_prompts = self._register_view(
            "Prompt Manager",
            "Prompt Configuration & Document Library",
            "Edit agent instructions, manage persistent project context, and upload PDF/TXT files to context_docs/.",
        )
        self.tab_custom_runner = self._register_view(
            "CustomAgentRunner",
            "Custom Agent",
            "Run a saved specialist agent against a curated scan workbook.",
        )

        self.setup_scorpio()
        self.setup_cancer()
        self.setup_libra()
        self.setup_sagittarius()
        self.setup_user_reviews()
        self.setup_scan_assistant()
        self.setup_macro_report()
        self.setup_micro_report()
        self.setup_agent_factory()
        self.setup_cloud_settings()
        self.setup_prompt_manager()

        self.custom_agent_runner = ui_custom_agents.CustomAgentRunnerFrame(
            self.tab_custom_runner, self, COLORS, SectionCard
        )
        self.custom_agent_runner.pack(fill="both", expand=True)


    # ==========================================
    # LOGGING, PROGRESS & HELPERS
    # ==========================================
    def log(self, msg):
        self.after(0, lambda: self._log_internal(msg))

    def _log_internal(self, msg):
        self.console.configure(state="normal")
        self.console.insert("end", f">> {msg}\n")
        self.console.see("end")
        self.console.configure(state="disabled")

    def clear_log(self):
        self.console.configure(state="normal")
        self.console.delete("1.0", "end")
        self.console.configure(state="disabled")

    def error(self, msg):
        self.log(f"❌ ERROR: {msg}")

    def update_progress(self, val):
        self.after(0, lambda: self.progress_bar.set(val))

    def stop_process(self):
        backend.stop_current_process()
        self.log("🛑 Stop signal sent. Finishing current step...")

    def open_column_popup(self, columns, target_entry):
        if not columns:
            return self.error("No columns found in data files.")
        ColumnSelectPopup(
            self,
            columns,
            lambda val: (target_entry.delete(0, "end"), target_entry.insert(0, val)),
        )

    def browse_output_file(self, target_entry):
        _, _, output_folder = backend.get_paths()
        if not os.path.exists(output_folder):
            os.makedirs(output_folder)
        selected = filedialog.askopenfilename(
            initialdir=output_folder,
            filetypes=[("Excel Workbooks", "*.xlsx *.xls")],
        )
        if selected:
            target_entry.delete(0, "end")
            target_entry.insert(0, os.path.basename(selected))

    def refresh_llm_badges(self):
        cfg = llm_client.load_llm_config()
        r_str = f"{cfg['reasoning_provider']} / {cfg['reasoning_model']}"
        f_str = f"{cfg['fast_provider']} / {cfg['fast_model']}"
        w_str = f"{cfg['web_provider']} / {cfg['web_model']}"

        self.sidebar_llm_label.configure(text=f"Reasoning: {cfg['reasoning_provider']}")

        summary = f"Active Routing  |  Reasoning: {r_str}   •   Curator: {f_str}   •   Web: {w_str}"
        for lbl_attr in ("sc_routing_label", "mr_routing_label", "dd_routing_label", "af_routing_label", "rev_routing_label"):
            lbl = getattr(self, lbl_attr, None)
            if lbl is not None:
                lbl.configure(text=summary)

    def run_preload(self):
        backend.reset_process_state()
        self.progress_bar.set(0)
        self.btn_preload.configure(state="disabled", text="Loading...")

        def wrapper():
            backend.preload_data(self.log, self.update_progress)
            df = backend.SYSTEM_CACHE.get("df")
            row_count = len(df) if df is not None else 0

            def finish():
                self.btn_preload.configure(state="normal", text="Preload / Refresh Data")
                if row_count > 0:
                    self.data_status_label.configure(
                        text=f"Database: {row_count:,} rows ready",
                        text_color="#34D399",
                    )
                else:
                    self.data_status_label.configure(
                        text="Database: Load failed",
                        text_color="#F87171",
                    )

            self.after(0, finish)

        threading.Thread(target=wrapper, daemon=True).start()

    # ==========================================
    # 1. COMPANY FINDER (HYBRID + CLOUD AI)
    # ==========================================
    def setup_scorpio(self):
        scroll = ctk.CTkScrollableFrame(self.tab_scorpio, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        # Card 1: Brief & Core Retrieval
        c_brief = SectionCard(
            scroll,
            title="Commissioning Brief & Core Search Controls",
            subtitle="Enter the clinical pathway, bottleneck, or technical capability to scan.",
        )
        c_brief.pack(fill="x", pady=(0, 12))

        self.sc_desc = ctk.CTkTextbox(
            c_brief,
            height=90,
            wrap="word",
            font=(FONT_FAMILY, 12),
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
        )
        self.sc_desc.pack(fill="x", padx=16, pady=(6, 10))

        row_opts = ctk.CTkFrame(c_brief, fg_color="transparent")
        row_opts.pack(fill="x", padx=16, pady=(0, 12))

        ctk.CTkLabel(row_opts, text="Top N:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_topn = ctk.CTkEntry(
            row_opts, width=56, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.sc_topn.insert(0, "20")
        self.sc_topn.pack(side="left", padx=(6, 16))

        self.sc_dedup = ctk.CTkCheckBox(row_opts, text="Deduplicate", font=(FONT_FAMILY, 12))
        self.sc_dedup.select()
        self.sc_dedup.pack(side="left", padx=(0, 14))

        self.sc_high_acc = ctk.CTkCheckBox(
            row_opts, text="Cross-Encoder Rerank", font=(FONT_FAMILY, 12)
        )
        self.sc_high_acc.select()
        self.sc_high_acc.pack(side="left", padx=(0, 14))

        self.sc_cluster = ctk.CTkCheckBox(row_opts, text="HDBSCAN Cluster", font=(FONT_FAMILY, 12))
        self.sc_cluster.pack(side="left", padx=(0, 14))

        self.sc_missing = ctk.CTkCheckBox(
            row_opts, text="Highlight Missing", font=(FONT_FAMILY, 12)
        )
        self.sc_missing.select()
        self.sc_missing.pack(side="left", padx=(0, 14))

        self.sc_prompts = ctk.CTkCheckBox(row_opts, text="Gen. Prompts", font=(FONT_FAMILY, 12))
        self.sc_prompts.pack(side="left")

        # Card 2: Structured Metadata Pre-Filters
        c_filt = SectionCard(
            scroll,
            title="Metadata Pre-Filters (Optional)",
            subtitle="Restrict candidate retrieval before scoring using structured scan columns.",
        )
        c_filt.pack(fill="x", pady=(0, 12))

        r_f1 = ctk.CTkFrame(c_filt, fg_color="transparent")
        r_f1.pack(fill="x", padx=16, pady=(6, 12))

        self.sc_filter_ai = ctk.CTkCheckBox(r_f1, text="AI? = Yes Only", font=(FONT_FAMILY, 12))
        self.sc_filter_ai.pack(side="left", padx=(0, 18))

        self.sc_filter_reg = ctk.CTkCheckBox(
            r_f1, text="Regulatory Info Present", font=(FONT_FAMILY, 12)
        )
        self.sc_filter_reg.pack(side="left", padx=(0, 18))

        ctk.CTkLabel(r_f1, text="Care Setting:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_filter_care = ctk.CTkEntry(
            r_f1,
            width=150,
            placeholder_text="Substring filter",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sc_filter_care.pack(side="left", padx=(6, 16))

        ctk.CTkLabel(r_f1, text="Specialty:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_filter_spec = ctk.CTkEntry(
            r_f1,
            width=160,
            placeholder_text="Substring filter",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sc_filter_spec.pack(side="left", padx=(6, 0))

        # Card 3: Cloud AI Multi-Query & Curation
        c_ai = SectionCard(
            scroll,
            title="Cloud Multi-Query Discovery & AI Curation",
            subtitle="Uses your configured Cloud AI Settings to decompose into 6 axes, fuse FAISS + BM25 via RRF, and write 4 auditable Excel sheets.",
            border_color=COLORS["accent"],
        )
        c_ai.pack(fill="x", pady=(0, 12))

        self.sc_routing_label = ctk.CTkLabel(
            c_ai,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_user"],
            anchor="w",
        )
        self.sc_routing_label.pack(fill="x", padx=16, pady=(4, 4))

        r_toggles = ctk.CTkFrame(c_ai, fg_color="transparent")
        r_toggles.pack(fill="x", padx=16, pady=4)

        self.sc_ai_curate = ctk.CTkCheckBox(
            r_toggles,
            text="Enable Cloud Multi-Query & AI Curation",
            font=(FONT_FAMILY, 12, "bold"),
        )
        self.sc_ai_curate.select()
        self.sc_ai_curate.pack(side="left", padx=(0, 20))

        self.sc_pass2 = ctk.CTkCheckBox(
            r_toggles,
            text="Enable Pass 2 Recall Expansion",
            font=(FONT_FAMILY, 12),
        )
        self.sc_pass2.pack(side="left", padx=(0, 20))

        self.sc_web_discover = ctk.CTkCheckBox(
            r_toggles,
            text="Include Live Web Discovery",
            font=(FONT_FAMILY, 12),
        )
        self.sc_web_discover.pack(side="left")

        r_params = ctk.CTkFrame(c_ai, fg_color="transparent")
        r_params.pack(fill="x", padx=16, pady=(6, 14))

        ctk.CTkLabel(r_params, text="Candidate Pool:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_pool_size = ctk.CTkEntry(
            r_params, width=60, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.sc_pool_size.insert(0, "50")
        self.sc_pool_size.pack(side="left", padx=(8, 18))

        ctk.CTkLabel(r_params, text="Batch Size:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_batch_size = ctk.CTkEntry(
            r_params, width=50, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.sc_batch_size.insert(0, "10")
        self.sc_batch_size.pack(side="left", padx=(8, 18))

        ctk.CTkLabel(r_params, text="Exclusion Rules:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_exclusions = ctk.CTkEntry(
            r_params,
            placeholder_text="Optional mandatory exclusion rules",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sc_exclusions.pack(side="left", fill="x", expand=True, padx=(8, 0))

        # Card 4: Export Configuration
        c_exp = SectionCard(
            scroll,
            title="Export Configuration",
            subtitle="Choose export columns and destination workbook filename inside output/.",
        )
        c_exp.pack(fill="x", pady=(0, 12))

        self.sc_cols = ctk.CTkEntry(
            c_exp,
            placeholder_text="Leave blank to export all columns, or select specific columns below",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sc_cols.pack(fill="x", padx=16, pady=(6, 8))

        r_col_btns = ctk.CTkFrame(c_exp, fg_color="transparent")
        r_col_btns.pack(fill="x", padx=16, pady=(0, 10))

        def fetch_data_cols():
            cols = backend.get_data_columns(self.log)
            self.after(0, lambda: self.open_column_popup(cols, self.sc_cols))

        ctk.CTkButton(
            r_col_btns,
            text="Select & Order Columns",
            width=170,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: threading.Thread(target=fetch_data_cols, daemon=True).start(),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            r_col_btns,
            text="Use Standard Columns",
            width=165,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.use_std_cols,
        ).pack(side="left")

        r_file = ctk.CTkFrame(c_exp, fg_color="transparent")
        r_file.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkLabel(r_file, text="Output Filename:", font=(FONT_FAMILY, 12)).pack(side="left")
        self.sc_file = ctk.CTkEntry(
            r_file,
            width=320,
            placeholder_text="Output workbook name (.xlsx)",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sc_file.pack(side="left", padx=(8, 16))

        ctk.CTkButton(
            r_file,
            text="Run Discovery Search",
            height=38,
            width=200,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_scorpio,
        ).pack(side="right")

    def use_std_cols(self):
        std = (
            "Company name,Product Name,Description,Implementation sites,Case-studies,"
            "Benefits,Impact,AI?,Evidence,Regulatory,Maturity,Interoperability,"
            "Care setting,Clinical Specialty?,Costs,Organisation address,Contact"
        )
        self.sc_cols.delete(0, "end")
        self.sc_cols.insert(0, std)

    def run_scorpio(self):
        backend.reset_process_state()
        query = self.sc_desc.get("1.0", "end").strip()
        fname = self.sc_file.get().strip()
        if not query:
            return self.error("Enter a commissioning brief or query description.")
        if not fname:
            return self.error("Enter an output filename.")

        metadata_filters = {
            "ai_only": bool(self.sc_filter_ai.get()),
            "regulatory_present": bool(self.sc_filter_reg.get()),
            "care_setting": self.sc_filter_care.get().strip(),
            "specialty": self.sc_filter_spec.get().strip(),
        }

        cfg = {
            "query": query,
            "top_n": self.sc_topn.get().strip(),
            "clustering": self.sc_cluster.get(),
            "deduplicate": self.sc_dedup.get(),
            "high_accuracy": self.sc_high_acc.get(),
            "fill_gaps": self.sc_prompts.get(),
            "highlight_missing": self.sc_missing.get(),
            "filename": fname,
            "columns": self.sc_cols.get(),
            "pool_size": self.sc_pool_size.get().strip(),
            "batch_size": self.sc_batch_size.get().strip(),
            "exclusion_rules": self.sc_exclusions.get().strip(),
            "enable_web_discovery": self.sc_web_discover.get(),
            "enable_pass2_expansion": self.sc_pass2.get(),
            "metadata_filters": metadata_filters,
        }
        self.progress_bar.set(0)

        target_fn = (
            backend.run_ai_discovery_scan if self.sc_ai_curate.get() else backend.run_scorpio
        )
        threading.Thread(
            target=target_fn, args=(cfg, self.log, self.update_progress), daemon=True
        ).start()

    # ==========================================
    # 2. GAP FILLER (CANCER)
    # ==========================================
    def setup_cancer(self):
        scroll = ctk.CTkScrollableFrame(self.tab_cancer, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Gap Filling Parameters",
            subtitle="Select an output scan file to backfill blank cells from internal historical records.",
        )
        card.pack(fill="x", pady=(0, 12))

        r_file = ctk.CTkFrame(card, fg_color="transparent")
        r_file.pack(fill="x", padx=16, pady=(8, 10))
        ctk.CTkLabel(r_file, text="Target File (output/):", width=150, anchor="w").pack(side="left")
        self.ca_file = ctk.CTkEntry(
            r_file,
            placeholder_text="Select or enter Excel filename",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.ca_file.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_file,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.ca_file),
        ).pack(side="left")

        r_opts = ctk.CTkFrame(card, fg_color="transparent")
        r_opts.pack(fill="x", padx=16, pady=(4, 16))
        ctk.CTkLabel(r_opts, text="Fuzzy Match Threshold:", width=150, anchor="w").pack(side="left")
        self.ca_thresh = ctk.CTkEntry(
            r_opts, width=60, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.ca_thresh.insert(0, "90")
        self.ca_thresh.pack(side="left", padx=(0, 20))

        self.ca_high = ctk.CTkCheckBox(r_opts, text="Highlight Filled Cells")
        self.ca_high.select()
        self.ca_high.pack(side="left", padx=(0, 18))

        self.ca_remove = ctk.CTkCheckBox(r_opts, text="Clear Copilot Prompts on Fill")
        self.ca_remove.pack(side="left")

        ctk.CTkButton(
            card,
            text="Run Gap Filler",
            height=38,
            width=190,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_cancer,
        ).pack(anchor="e", padx=16, pady=(0, 16))

    def run_cancer(self):
        backend.reset_process_state()
        if not self.ca_file.get().strip():
            return self.error("Enter target file.")
        cfg = {
            "target_file": self.ca_file.get().strip(),
            "threshold": self.ca_thresh.get().strip(),
            "highlight": self.ca_high.get(),
            "remove_prompts": self.ca_remove.get(),
        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_gap_filler, args=(cfg, self.log, self.update_progress), daemon=True
        ).start()

    # ==========================================
    # 3. COMPANY RANK (LIBRA)
    # ==========================================
    def setup_libra(self):
        scroll = ctk.CTkScrollableFrame(self.tab_libra, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Ranking & Maturity Scoring",
            subtitle="Both scan and criteria files are read from output/.",
        )
        card.pack(fill="x", pady=(0, 12))

        r_scan = ctk.CTkFrame(card, fg_color="transparent")
        r_scan.pack(fill="x", padx=16, pady=(8, 8))
        ctk.CTkLabel(r_scan, text="Scan File:", width=130, anchor="w").pack(side="left")
        self.li_scan = ctk.CTkEntry(
            r_scan,
            placeholder_text="Select or enter scan workbook",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.li_scan.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_scan,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.li_scan),
        ).pack(side="left")

        r_crit = ctk.CTkFrame(card, fg_color="transparent")
        r_crit.pack(fill="x", padx=16, pady=8)
        ctk.CTkLabel(r_crit, text="Criteria File:", width=130, anchor="w").pack(side="left")
        self.li_crit = ctk.CTkEntry(
            r_crit, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.li_crit.insert(0, "Maturity Scoring Criteria.xlsx")
        self.li_crit.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_crit,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.li_crit),
        ).pack(side="left")

        r_mode = ctk.CTkFrame(card, fg_color="transparent")
        r_mode.pack(fill="x", padx=16, pady=(8, 16))
        ctk.CTkLabel(r_mode, text="Ranking Mode:", width=130, anchor="w").pack(side="left")
        self.li_mode = ctk.CTkComboBox(
            r_mode,
            values=["Score Companies", "Alphabetical"],
            width=220,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.li_mode.pack(side="left")

        ctk.CTkButton(
            r_mode,
            text="Run Ranking",
            height=38,
            width=180,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_libra,
        ).pack(side="right")

    def run_libra(self):
        backend.reset_process_state()
        if not self.li_scan.get().strip():
            return self.error("Enter scan file.")
        cfg = {
            "scan_file": self.li_scan.get().strip(),
            "criteria_file": self.li_crit.get().strip(),
            "mode": self.li_mode.get(),
        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_company_rank, args=(cfg, self.log, self.update_progress), daemon=True
        ).start()

    # ==========================================
    # 4. THEME ANALYSIS (SAGITTARIUS)
    # ==========================================
    def setup_sagittarius(self):
        scroll = ctk.CTkScrollableFrame(self.tab_sag, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Thematic Tagging & Clustering",
            subtitle="Generate keyword, NMF, or semantic clusters for a completed workbook in output/.",
        )
        card.pack(fill="x", pady=(0, 12))

        r_file = ctk.CTkFrame(card, fg_color="transparent")
        r_file.pack(fill="x", padx=16, pady=(8, 8))
        ctk.CTkLabel(r_file, text="Workbook (output/):", width=140, anchor="w").pack(side="left")
        self.sa_file = ctk.CTkEntry(
            r_file,
            placeholder_text="Select or enter Excel filename",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sa_file.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_file,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.sa_file),
        ).pack(side="left")

        r_method = ctk.CTkFrame(card, fg_color="transparent")
        r_method.pack(fill="x", padx=16, pady=8)
        ctk.CTkLabel(r_method, text="Method:", width=140, anchor="w").pack(side="left")
        self.sa_method = ctk.CTkComboBox(
            r_method,
            width=260,
            values=[
                "1. Custom Tagging",
                "2. Fixed NMF",
                "3. Smart Clustering",
                "4. Smart Advanced",
            ],
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sa_method.set("3. Smart Clustering")
        self.sa_method.pack(side="left", padx=(0, 20))

        ctk.CTkLabel(r_method, text="N Tags (Method 2):").pack(side="left")
        self.sa_ntags = ctk.CTkEntry(
            r_method, width=56, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.sa_ntags.insert(0, "5")
        self.sa_ntags.pack(side="left", padx=(8, 0))

        r_cols = ctk.CTkFrame(card, fg_color="transparent")
        r_cols.pack(fill="x", padx=16, pady=8)
        ctk.CTkLabel(r_cols, text="Text Columns:", width=140, anchor="w").pack(side="left")
        self.sa_cols = ctk.CTkEntry(
            r_cols,
            placeholder_text="Columns to analyse",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.sa_cols.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def fetch():
            fname = self.sa_file.get().strip()
            if not fname:
                return self.error("Enter filename.")
            cols = backend.get_output_columns(fname, self.log)
            self.after(0, lambda: self.open_column_popup(cols, self.sa_cols))

        ctk.CTkButton(
            r_cols,
            text="Select Columns",
            width=125,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: threading.Thread(target=fetch, daemon=True).start(),
        ).pack(side="left")

        ctk.CTkButton(
            card,
            text="Run Theme Analysis",
            height=38,
            width=190,
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_sag,
        ).pack(anchor="e", padx=16, pady=(8, 16))

    def run_sag(self):
        backend.reset_process_state()
        if not self.sa_file.get().strip():
            return self.error("Enter filename.")
        if not self.sa_cols.get().strip():
            return self.error("Select columns.")
        cfg = {
            "filename": self.sa_file.get().strip(),
            "columns": self.sa_cols.get(),
            "n_tags": self.sa_ntags.get().strip(),
            "method": self.sa_method.get().split(".")[0],
        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_theme_analysis,
            args=(cfg, self.log, self.update_progress),
            daemon=True,
        ).start()

    # ==========================================
    # 5. USER REVIEWS ENRICHMENT
    # ==========================================
    def setup_user_reviews(self):
        scroll = ctk.CTkScrollableFrame(self.tab_reviews, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Batch User & Clinician Review Enrichment",
            subtitle="Appends verified rating summaries, sample sizes, confidence flags, themes, safety flags, anonymised quotes, and URLs to a workbook in output/.",
        )
        card.pack(fill="x", pady=(0, 12))

        self.rev_routing_label = ctk.CTkLabel(
            card,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_user"],
            anchor="w",
        )
        self.rev_routing_label.pack(fill="x", padx=16, pady=(4, 6))

        r_file = ctk.CTkFrame(card, fg_color="transparent")
        r_file.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_file, text="Target Workbook:", width=140, anchor="w").pack(side="left")
        self.rev_file = ctk.CTkEntry(
            r_file,
            placeholder_text="Select curated or ranked workbook from output/",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.rev_file.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_file,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.rev_file),
        ).pack(side="left")

        r_sheet = ctk.CTkFrame(card, fg_color="transparent")
        r_sheet.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_sheet, text="Sheet Name:", width=140, anchor="w").pack(side="left")
        self.rev_sheet = ctk.CTkEntry(
            r_sheet,
            width=220,
            placeholder_text="Blank = Curated_Shortlist / first sheet",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.rev_sheet.pack(side="left", padx=(0, 18))

        ctk.CTkLabel(r_sheet, text="Max Rows:").pack(side="left")
        self.rev_max_rows = ctk.CTkEntry(
            r_sheet,
            width=70,
            placeholder_text="All",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.rev_max_rows.pack(side="left", padx=(8, 18))

        ctk.CTkLabel(r_sheet, text="Store Reviews / App:").pack(side="left")
        self.rev_max_store = ctk.CTkEntry(
            r_sheet, width=55, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.rev_max_store.insert(0, "20")
        self.rev_max_store.pack(side="left", padx=(8, 0))

        r_sources = ctk.CTkFrame(card, fg_color="transparent")
        r_rev_opt = ctk.CTkFrame(card, fg_color="transparent")
        r_rev_opt.pack(fill="x", padx=16, pady=(4, 4))

        self.rev_skip_done = ctk.CTkCheckBox(
            r_rev_opt,
            text="Skip Already Enriched Rows (resume cleanly from *_reviews_partial.xlsx)",
            font=(FONT_FAMILY, 11.5),
        )
        self.rev_skip_done.select()
        self.rev_skip_done.pack(side="left", padx=(0, 20))

        self.rev_inc_excluded = ctk.CTkCheckBox(
            r_rev_opt,
            text="Include Excluded Rows",
            font=(FONT_FAMILY, 11.5),
        )
        self.rev_inc_excluded.pack(side="left")

        r_sources.pack(fill="x", padx=16, pady=(8, 16))

        self.rev_apple = ctk.CTkCheckBox(r_sources, text="Apple App Store (UK RSS)")
        self.rev_apple.select()
        self.rev_apple.pack(side="left", padx=(0, 20))

        self.rev_google = ctk.CTkCheckBox(r_sources, text="Google Play Store (UK)")
        self.rev_google.select()
        self.rev_google.pack(side="left", padx=(0, 20))

        self.rev_web = ctk.CTkCheckBox(r_sources, text="Grounded Web & B2B Reviews")
        self.rev_web.select()
        self.rev_web.pack(side="left")

        ctk.CTkButton(
            r_sources,
            text="Run Review Enrichment",
            height=38,
            width=210,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_reviews_ui,
        ).pack(side="right")

    def run_reviews_ui(self):
        backend.reset_process_state()
        target = self.rev_file.get().strip()
        if not target:
            return self.error("Select a target Excel workbook from output/.")

        cfg = {
            "target_file": target,
            "sheet_name": self.rev_sheet.get().strip(),
            "max_rows": self.rev_max_rows.get().strip(),
            "max_store_reviews": int(self.rev_max_store.get().strip() or "20"),
            "enable_apple_store": bool(self.rev_apple.get()),
            "enable_google_play": bool(self.rev_google.get()),
            "enable_web_reviews": bool(self.rev_web.get()),
            "skip_already_enriched": bool(self.rev_skip_done.get()),
            "include_excluded": bool(self.rev_inc_excluded.get()),
        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_review_enrichment,
            args=(cfg, self.log, self.update_progress),
            daemon=True,
        ).start()

    # ==========================================
    # 6. SCAN ASSISTANT (CHAT WITH YOUR SCAN)
    # ==========================================
    def setup_scan_assistant(self):
        self.tab_chat.grid_columnconfigure(0, weight=1)
        self.tab_chat.grid_rowconfigure(0, weight=0)
        self.tab_chat.grid_rowconfigure(1, weight=1)
        self.tab_chat.grid_rowconfigure(2, weight=0)

        # Top Session Setup Card
        c_top = SectionCard(self.tab_chat)
        c_top.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        r1 = ctk.CTkFrame(c_top, fg_color="transparent")
        r1.pack(fill="x", padx=14, pady=(10, 6))

        ctk.CTkLabel(r1, text="Scan Workbook:", font=(FONT_FAMILY, 12, "bold")).pack(side="left")
        self.chat_scan_combo = ctk.CTkComboBox(
            r1,
            values=["No output workbooks found"],
            width=310,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.chat_scan_combo.pack(side="left", padx=(8, 8))

        ctk.CTkButton(
            r1,
            text="Refresh",
            width=76,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.refresh_chat_sources,
        ).pack(side="left", padx=(0, 8))

        self.btn_chat_load = ctk.CTkButton(
            r1,
            text="Load Scan & PDFs",
            width=145,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.load_chat_context_ui,
        )
        self.btn_chat_load.pack(side="left", padx=(0, 12))

        self.chat_status_label = ctk.CTkLabel(
            r1,
            text="Status: No scan loaded",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=COLORS["text_muted"],
            anchor="w",
        )
        self.chat_status_label.pack(side="left", fill="x", expand=True)

        # Row 2: Context PDFs checklist + Export controls
        r2 = ctk.CTkFrame(c_top, fg_color="transparent")
        r2.pack(fill="x", padx=14, pady=(2, 10))

        ctk.CTkLabel(r2, text="Attach PDFs:", width=90, anchor="w", font=(FONT_FAMILY, 11)).pack(
            side="left", anchor="n", pady=4
        )
        self.chat_pdfs_scroll = ctk.CTkScrollableFrame(
            r2,
            height=58,
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=6,
        )
        self.chat_pdfs_scroll.pack(side="left", fill="x", expand=True, padx=(0, 12))

        export_box = ctk.CTkFrame(r2, fg_color="transparent")
        export_box.pack(side="right", anchor="n")

        self.chat_export_fmt = ctk.CTkComboBox(
            export_box,
            values=["md", "docx", "txt"],
            width=74,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.chat_export_fmt.set("md")
        self.chat_export_fmt.pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            export_box,
            text="Export Briefing",
            width=118,
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple_hover"],
            font=(FONT_FAMILY, 11, "bold"),
            command=self.export_chat_ui,
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            export_box,
            text="Reset Chat",
            width=88,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            font=(FONT_FAMILY, 11),
            command=self.reset_chat_ui,
        ).pack(side="left")

        # Middle Chat Transcript
        c_mid = SectionCard(self.tab_chat)
        c_mid.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        c_mid.grid_columnconfigure(0, weight=1)
        c_mid.grid_rowconfigure(0, weight=1)

        self.chat_display = ctk.CTkTextbox(
            c_mid,
            wrap="word",
            font=(FONT_FAMILY, 12),
            fg_color=COLORS["bg_input"],
            border_width=0,
            text_color=COLORS["text_main"],
        )
        self.chat_display.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.chat_display.tag_config("user_hdr", foreground=COLORS["tag_user"])
        self.chat_display.tag_config("asst_hdr", foreground=COLORS["tag_assistant"])
        self.chat_display.tag_config("meta", foreground=COLORS["tag_tool"])
        self.chat_display.tag_config("err", foreground=COLORS["tag_error"])
        self.chat_display.configure(state="disabled")

        # Bottom Message Input
        c_bot = ctk.CTkFrame(self.tab_chat, fg_color="transparent")
        c_bot.grid(row=2, column=0, sticky="ew")

        self.chat_input = ctk.CTkEntry(
            c_bot,
            height=40,
            placeholder_text="Ask about counts, regulatory status, NHS sites, case studies, policy alignment, or live due diligence...",
            font=(FONT_FAMILY, 12),
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.chat_input.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.chat_input.bind("<Return>", lambda _e: self.send_chat_message())

        self.btn_chat_send = ctk.CTkButton(
            c_bot,
            text="Send",
            width=110,
            height=40,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.send_chat_message,
        )
        self.btn_chat_send.pack(side="right")

        self.refresh_chat_sources()

    def _append_chat_text(self, text, tag=None):
        self.chat_display.configure(state="normal")
        if tag:
            self.chat_display.insert("end", text, tag)
        else:
            self.chat_display.insert("end", text)
        self.chat_display.see("end")
        self.chat_display.configure(state="disabled")

    def refresh_chat_sources(self):
        _, _, output_folder = backend.get_paths()
        workbooks = scan_chat.list_output_workbooks(output_folder)
        current_sel = self.chat_scan_combo.get()

        if workbooks:
            self.chat_scan_combo.configure(values=workbooks)
            if current_sel in workbooks:
                self.chat_scan_combo.set(current_sel)
            else:
                self.chat_scan_combo.set(workbooks[0])
        else:
            self.chat_scan_combo.configure(values=["No output workbooks found"])
            self.chat_scan_combo.set("No output workbooks found")

        if hasattr(self, 'chat_bubble'):
            self.chat_bubble.sync_workbooks(workbooks)
        prev_checked = {k: v.get() for k, v in self.chat_pdf_vars.items()}
        self.chat_pdf_vars = self._populate_docs_checklist(self.chat_pdfs_scroll, prev_checked)

    def load_chat_context_ui(self):
        if self.chat_busy:
            return
        scan_file = self.chat_scan_combo.get().strip()
        if not scan_file or scan_file == "No output workbooks found":
            return self.error("No scan workbook available in output/.")

        selected_pdfs = [fname for fname, var in self.chat_pdf_vars.items() if var.get()]
        backend.reset_process_state()
        self.chat_busy = True
        self.btn_chat_load.configure(state="disabled", text="Loading...")
        self.btn_chat_send.configure(state="disabled")

        def worker():
            try:
                info = self.chat_session.load_context(
                    scan_filename=scan_file,
                    selected_pdf_files=selected_pdfs,
                    log_callback=self.log,
                    stop_event=backend.STOP_EVENT,
                )

                def on_done():
                    sheets_txt = ", ".join([f"{k}:{v}" for k, v in info["sheets"].items()])
                    self.chat_status_label.configure(
                        text=f"Loaded: {info['scan_file']} ({sheets_txt} | {info['pdf_chunks']} PDF chunks)",
                        text_color="#34D399",
                    )
                    self.chat_display.configure(state="normal")
                    self.chat_display.delete("1.0", "end")
                    self.chat_display.configure(state="disabled")
                    self._append_chat_text(
                        f"Session initialised for '{info['scan_file']}' "
                        f"(Primary sheet: {info['primary_sheet']}; Attached PDFs: "
                        f"{', '.join(info['pdf_files']) if info['pdf_files'] else 'None'}).\n\n",
                        tag="meta",
                    )

                self.after(0, on_done)
            except Exception as e:
                err_msg = str(e)
                self.log(f"❌ Scan Assistant Load Error: {err_msg}")
                traceback.print_exc()
                self.after(
                    0,
                    lambda: (
                        self.chat_status_label.configure(
                            text="Status: Load failed", text_color=COLORS["tag_error"]
                        ),
                        self._append_chat_text(f"Load Error: {err_msg}\n\n", tag="err"),
                    ),
                )
            finally:
                def unlock():
                    self.chat_busy = False
                    self.btn_chat_load.configure(state="normal", text="Load Scan & PDFs")
                    self.btn_chat_send.configure(state="normal")

                self.after(0, unlock)

        threading.Thread(target=worker, daemon=True).start()

    def send_chat_message(self):
        if self.chat_busy:
            return
        if not self.chat_session.is_loaded():
            return self.error("Click 'Load Scan & PDFs' first to attach a completed scan.")

        question = self.chat_input.get().strip()
        if not question:
            return

        self.chat_input.delete(0, "end")
        self._append_chat_text("ANALYST\n", tag="user_hdr")
        self._append_chat_text(f"{question}\n\n")

        backend.reset_process_state()
        self.chat_busy = True
        self.btn_chat_send.configure(state="disabled", text="Thinking...")
        self.btn_chat_load.configure(state="disabled")

        def worker():
            try:
                res = self.chat_session.ask(
                    user_message=question,
                    log_callback=self.log,
                    stop_event=backend.STOP_EVENT,
                )
                answer = res["answer"]
                tools_used = res.get("tools_used") or []

                def render():
                    self._append_chat_text("SCAN ASSISTANT\n", tag="asst_hdr")
                    if tools_used:
                        self._append_chat_text(
                            f"[Tools: {', '.join(tools_used)}]\n", tag="meta"
                        )
                    self._append_chat_text(f"{answer}\n\n")

                self.after(0, render)
            except Exception as e:
                err_msg = str(e)
                self.log(f"❌ Scan Assistant Error: {err_msg}")
                traceback.print_exc()
                self.after(
                    0,
                    lambda: self._append_chat_text(f"Error: {err_msg}\n\n", tag="err"),
                )
            finally:
                def unlock():
                    self.chat_busy = False
                    self.btn_chat_send.configure(state="normal", text="Send")
                    self.btn_chat_load.configure(state="normal")

                self.after(0, unlock)

        threading.Thread(target=worker, daemon=True).start()

    def reset_chat_ui(self):
        self.chat_session.reset_history()
        self.chat_display.configure(state="normal")
        self.chat_display.delete("1.0", "end")
        self.chat_display.configure(state="disabled")
        self.log("🔄 Scan Assistant conversation history cleared.")

    def export_chat_ui(self):
        fmt = self.chat_export_fmt.get()
        try:
            stem = os.path.splitext(self.chat_session.scan_filename or "Scan_Briefing")[0]
            out_path = self.chat_session.export_transcript(
                filename_prefix=f"Briefing_{stem}", fmt=fmt
            )
            self.log(f"✅ Exported Scan Assistant briefing to {os.path.basename(out_path)}")
        except Exception as e:
            self.error(str(e))

    # ==========================================
    # 7. LANDSCAPE REPORT (CLOUD MULTI-AGENT)
    # ==========================================
    def setup_macro_report(self):
        scroll = ctk.CTkScrollableFrame(self.tab_macro, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Landscape Synthesis Configuration",
            subtitle="Executes Agents 1–4 across grounded company cluster dossiers and historical workbook request sheets.",
        )
        card.pack(fill="x", pady=(0, 12))

        self.mr_routing_label = ctk.CTkLabel(
            card,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_user"],
            anchor="w",
        )
        self.mr_routing_label.pack(fill="x", padx=16, pady=(4, 6))

        r_scan = ctk.CTkFrame(card, fg_color="transparent")
        r_scan.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_scan, text="Curated Scan File:", width=140, anchor="w").pack(side="left")
        self.mr_scan_file = ctk.CTkEntry(
            r_scan,
            placeholder_text="Select a curated or ranked workbook from output/",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.mr_scan_file.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_scan,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.mr_scan_file),
        ).pack(side="left")

        r_mr_opt = ctk.CTkFrame(card, fg_color="transparent")
        r_mr_opt.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(r_mr_opt, text="Max Curated Rows:", width=140, anchor="w").pack(side="left")
        self.mr_max_rows = ctk.CTkEntry(
            r_mr_opt, width=60, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.mr_max_rows.insert(0, "40")
        self.mr_max_rows.pack(side="left", padx=(0, 20))

        self.mr_allow_uncurated = ctk.CTkCheckBox(
            r_mr_opt,
            text="Allow Uncurated Input (higher token usage)",
            font=(FONT_FAMILY, 11.5),
        )
        self.mr_allow_uncurated.pack(side="left")

        r_topic = ctk.CTkFrame(card, fg_color="transparent")
        r_topic.pack(fill="x", padx=16, pady=(6, 16))
        ctk.CTkLabel(r_topic, text="Strategic Focus:", width=140, anchor="w").pack(side="left")
        self.mr_topic = ctk.CTkEntry(
            r_topic,
            placeholder_text="Enter strategic topic or clinical area",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.mr_topic.pack(side="left", fill="x", expand=True, padx=(0, 14))

        ctk.CTkButton(
            r_topic,
            text="Generate Landscape Report",
            height=38,
            width=220,
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.trigger_macro_report,
        ).pack(side="right")


    def trigger_macro_report(self):
        backend.reset_process_state()
        topic = self.mr_topic.get().strip()
        if not topic:
            return self.error("Please enter a strategic topic for the report.")

        cfg = {
            "topic": topic,
            "scan_file": self.mr_scan_file.get().strip(),
            "max_rows": int(self.mr_max_rows.get().strip() or "40"),
            "allow_uncurated": bool(self.mr_allow_uncurated.get()),
        }

        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_landscape_intelligence,
            args=(cfg, self.log, self.update_progress),
            daemon=True,
        ).start()

    # ==========================================
    # 8. DEEP-DIVE INTEL (CLOUD MULTI-AGENT)
    # ==========================================
    def setup_micro_report(self):
        scroll = ctk.CTkScrollableFrame(self.tab_micro, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        card = SectionCard(
            scroll,
            title="Entity Due Diligence Configuration",
            subtitle="Executes disambiguated Deep-Dive Agents 0–5 across internal history, UKRI, ClinicalTrials.gov, PubMed, news, and optional public reviews.",
        )
        card.pack(fill="x", pady=(0, 12))

        self.dd_routing_label = ctk.CTkLabel(
            card,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_user"],
            anchor="w",
        )
        self.dd_routing_label.pack(fill="x", padx=16, pady=(4, 6))

        r_comp = ctk.CTkFrame(card, fg_color="transparent")
        r_comp.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_comp, text="Target Company:", width=130, anchor="w").pack(side="left")
        self.dd_company = ctk.CTkEntry(
            r_comp,
            placeholder_text="Enter company name",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.dd_company.pack(side="left", fill="x", expand=True)

        r_opts = ctk.CTkFrame(card, fg_color="transparent")
        r_opts.pack(fill="x", padx=16, pady=(8, 16))

        self.dd_include_reviews = ctk.CTkCheckBox(
            r_opts,
            text="Include Public User & Clinician Reviews (App Store + Google Play + Grounded Web)",
            font=(FONT_FAMILY, 12),
        )
        self.dd_include_reviews.select()
        self.dd_include_reviews.pack(side="left")

        ctk.CTkButton(
            r_opts,
            text="Build Intelligence Profile",
            height=38,
            width=220,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.trigger_micro_report,
        ).pack(side="right")

    def trigger_micro_report(self):
        backend.reset_process_state()
        company = self.dd_company.get().strip()
        if not company:
            return self.error("Please enter a target company name.")

        cfg = {
            "company_name": company,
            "include_reviews": bool(self.dd_include_reviews.get()),
        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_company_deep_dive,
            args=(cfg, self.log, self.update_progress),
            daemon=True,
        ).start()

    # ==========================================
    # 9. AGENT FACTORY (CLOUD + CHUNKED PDF RAG)
    # ==========================================
    def setup_agent_factory(self):
        self.agent_scroll = ctk.CTkScrollableFrame(self.tab_agents, fg_color="transparent")
        self.agent_scroll.pack(fill="both", expand=True)

        ui_custom_agents.AgentGuideCard(self.agent_scroll, COLORS, SectionCard).pack(fill="x")
        self.custom_agent_builder = ui_custom_agents.CustomAgentBuilderFrame(
            self.agent_scroll, self, COLORS, SectionCard
        )
        self.custom_agent_builder.pack(fill="x")

        c_global = SectionCard(
            self.agent_scroll,
            title="2. Multi-Agent Synthesis Pipeline (Multi-Section Report)",
            subtitle="Agents retrieve page-tagged passages from selected PDF/TXT documents via Hybrid FAISS+BM25 and cross-reference your chosen curated scan workbook.",
        )
        c_global.pack(fill="x", pady=(0, 12))

        self.af_routing_label = ctk.CTkLabel(
            c_global,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_user"],
            anchor="w",
        )
        self.af_routing_label.pack(fill="x", padx=16, pady=(4, 4))

        r_top = ctk.CTkFrame(c_global, fg_color="transparent")
        r_top.pack(fill="x", padx=16, pady=6)

        ctk.CTkLabel(r_top, text="Report Title:", width=110, anchor="w").pack(side="left")
        self.af_title_entry = ctk.CTkEntry(
            r_top, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.af_title_entry.insert(0, "Custom_Synthesis_Report")
        self.af_title_entry.pack(side="left", fill="x", expand=True, padx=(0, 12))

        ctk.CTkButton(
            r_top,
            text="Refresh Files & Templates",
            width=185,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.refresh_agent_factory_cards,
        ).pack(side="right")

        r_scan = ctk.CTkFrame(c_global, fg_color="transparent")
        r_scan.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_scan, text="Scan Workbook:", width=110, anchor="w").pack(side="left")
        self.af_scan_file = ctk.CTkEntry(
            r_scan,
            placeholder_text="Select a curated or ranked workbook from output/",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.af_scan_file.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            r_scan,
            text="Browse",
            width=90,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=lambda: self.browse_output_file(self.af_scan_file),
        ).pack(side="left")

        r_opts = ctk.CTkFrame(c_global, fg_color="transparent")
        r_opts.pack(fill="x", padx=16, pady=(4, 14))

        ctk.CTkLabel(r_opts, text="Max Scan Rows:", width=110, anchor="w").pack(side="left")
        self.af_max_rows = ctk.CTkEntry(
            r_opts, width=56, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.af_max_rows.insert(0, "30")
        self.af_max_rows.pack(side="left", padx=(0, 18))

        ctk.CTkLabel(r_opts, text="RAG Top-K Chunks:").pack(side="left")
        self.af_topk_entry = ctk.CTkEntry(
            r_opts, width=52, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.af_topk_entry.insert(0, "8")
        self.af_topk_entry.pack(side="left", padx=(8, 18))

        self.af_allow_uncurated = ctk.CTkCheckBox(
            r_opts,
            text="Allow Uncurated Input (higher token usage)",
            font=(FONT_FAMILY, 11.5),
        )
        self.af_allow_uncurated.pack(side="left")

        self.agents_container = ctk.CTkFrame(self.agent_scroll, fg_color="transparent")
        self.agents_container.pack(fill="both", expand=True)

        self.agent_rows = []
        self.add_agent_row()

        f_controls = ctk.CTkFrame(self.agent_scroll, fg_color="transparent")
        f_controls.pack(fill="x", pady=(8, 16))

        ctk.CTkButton(
            f_controls,
            text="+ Add Agent Slot",
            height=38,
            width=160,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.add_agent_row,
        ).pack(side="left")

        ctk.CTkButton(
            f_controls,
            text="Execute Multi-Agent Synthesis",
            height=38,
            width=240,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.run_custom_agents_ui,
        ).pack(side="right")


    def _populate_docs_checklist(self, docs_scroll, previous_selections=None):
        previous_selections = previous_selections or {}
        for w in docs_scroll.winfo_children():
            w.destroy()

        available_files = backend.get_available_context_files()
        file_vars = {}
        if not available_files:
            ctk.CTkLabel(
                docs_scroll,
                text="No files found in context_docs/ (upload via Prompt & Library)",
                text_color=COLORS["text_muted"],
                font=(FONT_FAMILY, 11),
            ).pack(anchor="w", padx=6, pady=6)
        else:
            for fname in available_files:
                var = ctk.BooleanVar(value=bool(previous_selections.get(fname, False)))
                file_vars[fname] = var
                ctk.CTkCheckBox(
                    docs_scroll, text=fname, variable=var, font=(FONT_FAMILY, 11)
                ).pack(anchor="w", pady=2, padx=6)
        return file_vars

    def refresh_agent_factory_cards(self):
        prompts_dict = backend.load_prompts()
        template_names = [k for k in prompts_dict.keys() if not k.startswith("_")]
        for row in self.agent_rows:
            prev = {fname: var.get() for fname, var in row["file_vars"].items()}
            row["file_vars"] = self._populate_docs_checklist(row["docs_scroll"], prev)
            row["tmpl_combo"].configure(values=["(Custom / Blank)"] + template_names)
            row["prompts_ref"].clear()
            row["prompts_ref"].update(prompts_dict)
        self.log("🔄 Refreshed Agent Factory file lists and prompt templates.")

    def add_agent_row(self):
        card = SectionCard(self.agents_container)
        card.pack(fill="x", pady=(0, 10))

        prompts_dict = backend.load_prompts()
        template_names = [k for k in prompts_dict.keys() if not k.startswith("_")]
        idx = len(self.agent_rows) + 1

        header = ctk.CTkFrame(card, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(10, 4))
        slot_label = ctk.CTkLabel(
            header,
            text=f"Agent Slot #{idx}",
            font=(FONT_FAMILY, 13, "bold"),
            text_color=COLORS["text_main"],
        )
        slot_label.pack(side="left")

        row_record = {}

        def remove_this_row():
            if len(self.agent_rows) <= 1:
                return self.error("At least one agent slot is required.")
            card.destroy()
            if row_record in self.agent_rows:
                self.agent_rows.remove(row_record)
            for i, r in enumerate(self.agent_rows, start=1):
                r["slot_label"].configure(text=f"Agent Slot #{i}")

        ctk.CTkButton(
            header,
            text="Remove",
            width=74,
            height=24,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["danger"],
            font=(FONT_FAMILY, 11),
            command=remove_this_row,
        ).pack(side="right")

        r_meta = ctk.CTkFrame(card, fg_color="transparent")
        r_meta.pack(fill="x", padx=16, pady=4)

        ctk.CTkLabel(r_meta, text="Load Template:", width=110, anchor="w").pack(side="left")
        name_entry_ref = None
        prompt_box_ref = None

        def on_template_select(choice):
            if choice in prompts_dict and prompt_box_ref is not None and name_entry_ref is not None:
                prompt_box_ref.delete("1.0", "end")
                prompt_box_ref.insert("1.0", prompts_dict[choice])
                name_entry_ref.delete(0, "end")
                name_entry_ref.insert(0, choice)

        tmpl_combo = ctk.CTkComboBox(
            r_meta,
            values=["(Custom / Blank)"] + template_names,
            command=on_template_select,
            width=260,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        tmpl_combo.set("(Custom / Blank)")
        tmpl_combo.pack(side="left", padx=(0, 18))

        ctk.CTkLabel(r_meta, text="Section Name:", width=95, anchor="w").pack(side="left")
        name_entry = ctk.CTkEntry(
            r_meta, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        name_entry.insert(0, f"Section_{idx}")
        name_entry.pack(side="left", fill="x", expand=True)
        name_entry_ref = name_entry

        r_docs = ctk.CTkFrame(card, fg_color="transparent")
        r_docs.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(r_docs, text="Context Files:", width=110, anchor="w").pack(
            side="left", anchor="n", pady=4
        )

        docs_scroll = ctk.CTkScrollableFrame(
            r_docs,
            height=78,
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
            corner_radius=6,
        )
        docs_scroll.pack(side="left", fill="x", expand=True)
        file_vars = self._populate_docs_checklist(docs_scroll)

        r_prompt = ctk.CTkFrame(card, fg_color="transparent")
        r_prompt.pack(fill="x", padx=16, pady=(4, 14))
        ctk.CTkLabel(r_prompt, text="Agent Prompt:", width=110, anchor="w").pack(
            side="left", anchor="n", pady=4
        )
        prompt_box = ctk.CTkTextbox(
            r_prompt,
            height=84,
            wrap="word",
            font=(FONT_MONO, 11),
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
        )
        prompt_box.insert(
            "1.0",
            "Analyse the assigned documents and extract core themes, quantitative metrics, and strategic insights relevant to this section.",
        )
        prompt_box.pack(side="left", fill="x", expand=True)
        prompt_box_ref = prompt_box

        row_record.update(
            {
                "card": card,
                "slot_label": slot_label,
                "name_entry": name_entry,
                "docs_scroll": docs_scroll,
                "file_vars": file_vars,
                "prompt_box": prompt_box,
                "tmpl_combo": tmpl_combo,
                "prompts_ref": prompts_dict,
            }
        )
        self.agent_rows.append(row_record)

    def run_custom_agents_ui(self):
        backend.reset_process_state()

        title = self.af_title_entry.get().strip() or "Custom_Report"
        scan_file = self.af_scan_file.get().strip()
        top_k_chunks = int(self.af_topk_entry.get().strip() or "10")

        agents_data = []
        for row in self.agent_rows:
            name = row["name_entry"].get().strip() or "Unnamed_Section"
            selected_files = [fname for fname, var in row["file_vars"].items() if var.get()]
            prompt = row["prompt_box"].get("1.0", "end").strip()
            agents_data.append({"name": name, "files": selected_files, "prompt": prompt})

        if not agents_data:
            return self.error("Please configure at least one custom agent.")

        cfg = {
            "title": title,
            "scan_file": scan_file,
            "top_k_chunks": top_k_chunks,
            "agents": agents_data,
            "max_scan_rows": int(self.af_max_rows.get().strip() or "30"),
            "allow_uncurated": bool(self.af_allow_uncurated.get()),

        }
        self.progress_bar.set(0)
        threading.Thread(
            target=backend.run_custom_agent_pipeline,
            args=(cfg, self.log, self.update_progress),
            daemon=True,
        ).start()

    # ==========================================
    # 10. CLOUD AI PROVIDER SETTINGS
    # ==========================================
    def setup_cloud_settings(self):
        scroll = ctk.CTkScrollableFrame(self.tab_cloud, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        cfg = llm_client.load_llm_config()

        # Card 1: API Keys
        c_keys = SectionCard(
            scroll,
            title="Cloud Provider API Keys",
            subtitle="Saved locally in data/llm_config.json. Leave a field blank to use its environment variable (GROQ_API_KEY, GEMINI_API_KEY, HF_TOKEN).",
        )
        c_keys.pack(fill="x", pady=(0, 12))

        self.cfg_groq_key = self._make_key_row(c_keys, "Groq API Key:", cfg.get("groq_api_key", ""))
        self.cfg_gemini_key = self._make_key_row(
            c_keys, "Gemini API Key:", cfg.get("gemini_api_key", "")
        )
        self.cfg_hf_key = self._make_key_row(
            c_keys, "Hugging Face Token:", cfg.get("hf_api_key", "")
        )

        self.cfg_show_keys = ctk.CTkCheckBox(
            c_keys,
            text="Show API Keys",
            command=self._toggle_key_visibility,
            font=(FONT_FAMILY, 11),
        )
        self.cfg_show_keys.pack(anchor="w", padx=16, pady=(4, 14))

        # Card 2: Role-Based Model Routing
        c_roles = SectionCard(
            scroll,
            title="Role-Based Model Routing",
            subtitle="Assign the preferred cloud provider and model to each analytical role. You may also type any valid model ID directly.",
            border_color=COLORS["accent"],
        )
        c_roles.pack(fill="x", pady=(0, 12))

        all_providers = list(llm_client.PROVIDER_MODELS.keys())
        web_providers = ["Groq", "Gemini"]

        self.cfg_r_prov, self.cfg_r_mod = self._make_role_row(
            c_roles,
            "Reasoning / Chat / Synthesis:",
            all_providers,
            cfg["reasoning_provider"],
            cfg["reasoning_model"],
            web_only=False,
        )
        self.cfg_f_prov, self.cfg_f_mod = self._make_role_row(
            c_roles,
            "Fast Curation & Verification:",
            all_providers,
            cfg["fast_provider"],
            cfg["fast_model"],
            web_only=False,
        )
        self.cfg_w_prov, self.cfg_w_mod = self._make_role_row(
            c_roles,
            "Live Web Discovery & Reviews:",
            web_providers,
            cfg["web_provider"],
            cfg["web_model"],
            web_only=True,
        )
        ctk.CTkFrame(c_roles, height=8, fg_color="transparent").pack()

        # Card 3: Token Guard, Rate-Limit & Session Usage
        c_tok = SectionCard(
            scroll,
            title="Token Budget, Rate-Limit Guard & Session Usage",
            subtitle="Protects against context overflows and transient 429 limits. Hard quota exhaustion halts cleanly and saves partial checkpoints.",
        )
        c_tok.pack(fill="x", pady=(0, 12))

        r_guard = ctk.CTkFrame(c_tok, fg_color="transparent")
        r_guard.pack(fill="x", padx=16, pady=(6, 8))

        ctk.CTkLabel(r_guard, text="Max Input Tokens / Call:").pack(side="left")
        self.cfg_max_in_tok = ctk.CTkEntry(
            r_guard, width=85, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.cfg_max_in_tok.insert(0, str(cfg.get("max_input_tokens_per_call", 24000)))
        self.cfg_max_in_tok.pack(side="left", padx=(8, 18))

        ctk.CTkLabel(r_guard, text="429 Max Retries:").pack(side="left")
        self.cfg_rl_retries = ctk.CTkEntry(
            r_guard, width=50, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.cfg_rl_retries.insert(0, str(cfg.get("rate_limit_max_retries", 3)))
        self.cfg_rl_retries.pack(side="left", padx=(8, 18))

        ctk.CTkLabel(r_guard, text="Max Wait (sec):").pack(side="left")
        self.cfg_rl_wait = ctk.CTkEntry(
            r_guard, width=55, fg_color=COLORS["bg_input"], border_color=COLORS["border"]
        )
        self.cfg_rl_wait.insert(0, str(cfg.get("rate_limit_max_wait_sec", 65)))
        self.cfg_rl_wait.pack(side="left", padx=(8, 0))

        r_usage = ctk.CTkFrame(c_tok, fg_color="transparent")
        r_usage.pack(fill="x", padx=16, pady=(4, 14))

        self.cfg_token_usage_label = ctk.CTkLabel(
            r_usage,
            text="No cloud LLM calls made in this session yet.",
            font=(FONT_FAMILY, 11),
            text_color=COLORS["tag_tool"],
            justify="left",
            anchor="w",
        )
        self.cfg_token_usage_label.pack(side="left", fill="x", expand=True, padx=(0, 10))

        ctk.CTkButton(
            r_usage,
            text="Reset Session Counter",
            width=155,
            height=30,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            font=(FONT_FAMILY, 11),
            command=lambda: (llm_client.reset_session_token_usage(), self.refresh_token_usage_display()),
        ).pack(side="right")

        # Bottom Save Action Bar (applies to Cards 1, 2, and 3)
        r_save = ctk.CTkFrame(scroll, fg_color="transparent")
        r_save.pack(fill="x", pady=(2, 16))
        ctk.CTkButton(
            r_save,
            text="Save Cloud Configuration",
            height=40,
            width=230,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.save_cloud_settings_ui,
        ).pack(side="right")


    def _make_key_row(self, parent, label_text, initial_val):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(row, text=label_text, width=155, anchor="w").pack(side="left")
        entry = ctk.CTkEntry(
            row,
            show="*",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        if initial_val:
            entry.insert(0, initial_val)
        entry.pack(side="left", fill="x", expand=True)
        return entry

    def _toggle_key_visibility(self):
        mask = "" if self.cfg_show_keys.get() else "*"
        for entry in (self.cfg_groq_key, self.cfg_gemini_key, self.cfg_hf_key):
            entry.configure(show=mask)

    def _make_role_row(self, parent, label_text, providers, init_provider, init_model, web_only=False):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=8)

        ctk.CTkLabel(row, text=label_text, width=210, anchor="w", font=(FONT_FAMILY, 12)).pack(
            side="left"
        )

        def models_for(prov):
            if web_only and prov == "Groq":
                return sorted(list(llm_client.GROQ_WEB_SEARCH_MODELS))
            return list(llm_client.PROVIDER_MODELS.get(prov, []))

        model_combo_ref = [None]

        def on_prov_change(selected_prov):
            vals = models_for(selected_prov)
            mc = model_combo_ref[0]
            if mc is not None:
                mc.configure(values=vals)
                if vals:
                    mc.set(vals[0])

        prov_combo = ctk.CTkComboBox(
            row,
            values=providers,
            command=on_prov_change,
            width=145,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        prov_combo.set(init_provider if init_provider in providers else providers[0])
        prov_combo.pack(side="left", padx=(0, 12))

        init_models = models_for(prov_combo.get())
        model_combo = ctk.CTkComboBox(
            row,
            values=init_models,
            width=310,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        model_combo.set(init_model)
        model_combo.pack(side="left", fill="x", expand=True)
        model_combo_ref[0] = model_combo

        return prov_combo, model_combo

    def save_cloud_settings_ui(self):
        
        try:
            max_in_tok = int(self.cfg_max_in_tok.get().strip())
            rl_retries = int(self.cfg_rl_retries.get().strip())
            rl_wait = int(self.cfg_rl_wait.get().strip())
        except ValueError:
            return self.error("Token budget and rate-limit fields must be whole numbers.")

        new_cfg = {
            "groq_api_key": self.cfg_groq_key.get().strip(),
            "gemini_api_key": self.cfg_gemini_key.get().strip(),
            "hf_api_key": self.cfg_hf_key.get().strip(),
            "reasoning_provider": self.cfg_r_prov.get().strip(),
            "reasoning_model": self.cfg_r_mod.get().strip(),
            "fast_provider": self.cfg_f_prov.get().strip(),
            "fast_model": self.cfg_f_mod.get().strip(),
            "web_provider": self.cfg_w_prov.get().strip(),
            "web_model": self.cfg_w_mod.get().strip(),
            "max_input_tokens_per_call": max_in_tok,
            "rate_limit_max_retries": rl_retries,
            "rate_limit_max_wait_sec": rl_wait,

        }
        llm_client.save_llm_config(new_cfg)
        self.refresh_llm_badges()
        self.log(
            f"✅ Saved Cloud AI settings (Reasoning: {new_cfg['reasoning_provider']}/{new_cfg['reasoning_model']}, "
            f"Fast: {new_cfg['fast_provider']}/{new_cfg['fast_model']}, "
            f"Web: {new_cfg['web_provider']}/{new_cfg['web_model']})."
        )

    # ==========================================
    # 11. PROMPT MANAGER & DOCUMENT LIBRARY
    # ==========================================
    def setup_prompt_manager(self):
        scroll = ctk.CTkScrollableFrame(self.tab_prompts, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        self.prompts_data = backend.load_prompts()
        profile_names = [k for k in self.prompts_data.keys() if not k.startswith("_")]

        c_prompts = SectionCard(
            scroll,
            title="Agent Prompt Profiles",
            subtitle="Modify built-in system agents or add new reusable templates.",
        )
        c_prompts.pack(fill="x", pady=(0, 12))

        r_select = ctk.CTkFrame(c_prompts, fg_color="transparent")
        r_select.pack(fill="x", padx=16, pady=(6, 8))

        ctk.CTkLabel(r_select, text="Agent Profile:").pack(side="left")
        self.pm_dropdown = ctk.CTkComboBox(
            r_select,
            values=profile_names,
            command=self.load_selected_prompt,
            width=280,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.pm_dropdown.pack(side="left", padx=(8, 16))

        ctk.CTkButton(
            r_select,
            text="Save Prompt",
            width=120,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.save_current_prompt,
        ).pack(side="right")

        self.pm_textbox = ctk.CTkTextbox(
            c_prompts,
            height=175,
            wrap="word",
            font=(FONT_MONO, 11),
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
        )
        self.pm_textbox.pack(fill="x", padx=16, pady=(0, 10))

        if profile_names:
            self.pm_dropdown.set(profile_names[0])
            self.load_selected_prompt(profile_names[0])

        r_add = ctk.CTkFrame(c_prompts, fg_color="transparent")
        r_add.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkLabel(r_add, text="New Profile Name:").pack(side="left")
        self.pm_new_name = ctk.CTkEntry(
            r_add,
            width=260,
            placeholder_text="Enter name for new agent template",
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.pm_new_name.pack(side="left", padx=(8, 10))
        ctk.CTkButton(
            r_add,
            text="+ Add Profile",
            width=120,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.add_new_prompt,
        ).pack(side="left")

        c_ctx = SectionCard(
            scroll,
            title="Persistent Project Context",
            subtitle="Injected into Landscape Reports, Agent Factory runs, and Scan Assistant sessions.",
        )
        c_ctx.pack(fill="x", pady=(0, 12))

        self.pm_context_textbox = ctk.CTkTextbox(
            c_ctx,
            height=100,
            wrap="word",
            font=(FONT_FAMILY, 12),
            fg_color=COLORS["bg_input"],
            border_width=1,
            border_color=COLORS["border"],
        )
        self.pm_context_textbox.pack(fill="x", padx=16, pady=(6, 8))
        self.pm_context_textbox.insert("1.0", backend.load_project_context())

        ctk.CTkButton(
            c_ctx,
            text="Save Project Context",
            width=165,
            fg_color=COLORS["success"],
            hover_color=COLORS["success_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.save_project_context_ui,
        ).pack(anchor="e", padx=16, pady=(0, 14))

        c_docs = SectionCard(
            scroll,
            title="Context Document Library (PDF / TXT)",
            subtitle="Files uploaded here are copied into context_docs/ and become selectable in Agent Factory and Scan Assistant.",
        )
        c_docs.pack(fill="x", pady=(0, 12))

        r_docs = ctk.CTkFrame(c_docs, fg_color="transparent")
        r_docs.pack(fill="x", padx=16, pady=(6, 14))

        self.pm_doc_combo = ctk.CTkComboBox(
            r_docs,
            values=["No documents found"],
            width=380,
            fg_color=COLORS["bg_input"],
            border_color=COLORS["border"],
        )
        self.pm_doc_combo.pack(side="left", padx=(0, 10))

        ctk.CTkButton(
            r_docs,
            text="+ Upload Document",
            width=155,
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.upload_context_document,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            r_docs,
            text="Refresh",
            width=85,
            fg_color=COLORS["neutral"],
            hover_color=COLORS["neutral_hover"],
            command=self.refresh_document_dropdown,
        ).pack(side="left")

        self.refresh_document_dropdown()

    def refresh_document_dropdown(self):
        docs = backend.get_available_context_files()
        if docs:
            self.pm_doc_combo.configure(values=docs)
            self.pm_doc_combo.set(f"{len(docs)} document(s) available in library")
        else:
            self.pm_doc_combo.configure(values=["No documents found"])
            self.pm_doc_combo.set("No documents found")

    def upload_context_document(self):
        filepaths = filedialog.askopenfilenames(filetypes=[("Documents", "*.pdf;*.txt")])
        if filepaths:
            for path in filepaths:
                backend.add_context_document(path)
            self.refresh_document_dropdown()
            self.refresh_agent_factory_cards()
            self.refresh_chat_sources()
            self.log(f"✅ Uploaded {len(filepaths)} document(s) to context_docs/.")
            self.custom_agent_builder.refresh_files()
            self.custom_agent_runner.refresh_sources()

    def save_project_context_ui(self):
        context_text = self.pm_context_textbox.get("1.0", "end").strip()
        backend.save_project_context(context_text)
        self.prompts_data["_project_context"] = context_text
        self.log("✅ Updated persistent project context.")

    def load_selected_prompt(self, selection):
        self.pm_textbox.delete("1.0", "end")
        self.pm_textbox.insert("1.0", self.prompts_data.get(selection, ""))

    def save_current_prompt(self):
        selection = self.pm_dropdown.get()
        new_text = self.pm_textbox.get("1.0", "end").strip()
        if not new_text:
            return self.error("Prompt instructions cannot be empty.")

        self.prompts_data = backend.load_prompts()
        self.prompts_data[selection] = new_text
        backend.save_prompts(self.prompts_data)
        self.refresh_agent_factory_cards()
        self.log(f"✅ Saved prompt profile '{selection}'.")

    def add_new_prompt(self):
        name = self.pm_new_name.get().strip()
        if not name:
            return self.error("Please enter a name for the new prompt profile.")
        if name.startswith("_"):
            return self.error("Profile names cannot start with an underscore.")

        self.prompts_data = backend.load_prompts()
        if name in self.prompts_data:
            return self.error("A prompt profile with this name already exists.")

        self.prompts_data[name] = (
            "Enter custom agent instructions here. Include {context} where intelligence data should be injected."
        )
        backend.save_prompts(self.prompts_data)

        profile_names = [k for k in self.prompts_data.keys() if not k.startswith("_")]
        self.pm_dropdown.configure(values=profile_names)
        self.pm_dropdown.set(name)
        self.load_selected_prompt(name)
        self.pm_new_name.delete(0, "end")
        self.refresh_agent_factory_cards()
        self.log(f"✅ Created new prompt profile '{name}'.")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    app = App()
    app.mainloop()
