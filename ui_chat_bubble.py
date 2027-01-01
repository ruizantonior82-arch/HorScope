# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Floating Chatbot Bubble & Docked Quick-Chat Drawer
"""

import threading
import traceback

import customtkinter as ctk

import backend
import scan_chat

FONT_FAMILY = "Segoe UI"


class FloatingChatBubble:
    """
    Persistent floating action button anchored at the bottom-right of the active workspace.
    Toggles a docked chat drawer that shares App.chat_session directly with ScanAssistant.
    """

    def __init__(self, parent, app, colors):
        self.parent = parent
        self.app = app
        self.colors = colors
        self.is_open = False

        # Floating Pill Trigger Button
        self.fab_btn = ctk.CTkButton(
            parent,
            text="💬  Ask AI",
            width=126,
            height=46,
            corner_radius=23,
            fg_color=colors["accent"],
            hover_color=colors["accent_hover"],
            border_width=2,
            border_color="#38BDF8",
            text_color=colors["text_main"],
            font=(FONT_FAMILY, 13, "bold"),
            command=self.open_drawer,
        )

        # Docked Floating Chat Drawer
        self.drawer = ctk.CTkFrame(
            parent,
            width=450,
            height=500,
            corner_radius=12,
            fg_color=colors["bg_sidebar"],
            border_width=2,
            border_color=colors["accent"],
        )
        self.drawer.pack_propagate(False)

        # Drawer Header
        hdr = ctk.CTkFrame(self.drawer, fg_color=colors["bg_card"], corner_radius=10)
        hdr.pack(fill="x", padx=6, pady=(6, 4))

        ctk.CTkLabel(
            hdr,
            text="💬 Scan Assistant",
            font=(FONT_FAMILY, 13, "bold"),
            text_color=colors["text_main"],
        ).pack(side="left", padx=12, pady=8)

        ctk.CTkButton(
            hdr,
            text="✕",
            width=30,
            height=26,
            corner_radius=6,
            fg_color=colors["neutral"],
            hover_color=colors["danger"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.close_drawer,
        ).pack(side="right", padx=(4, 8), pady=6)

        ctk.CTkButton(
            hdr,
            text="Full View",
            width=78,
            height=26,
            corner_radius=6,
            fg_color=colors["neutral"],
            hover_color=colors["accent_hover"],
            font=(FONT_FAMILY, 11),
            command=self.pop_out_full_view,
        ).pack(side="right", padx=2, pady=6)

        # Quick Scan Loader Row
        scan_row = ctk.CTkFrame(self.drawer, fg_color="transparent")
        scan_row.pack(fill="x", padx=10, pady=(4, 4))

        self.scan_combo = ctk.CTkComboBox(
            scan_row,
            values=["No output workbooks found"],
            height=30,
            font=(FONT_FAMILY, 11),
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.scan_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_load = ctk.CTkButton(
            scan_row,
            text="Load",
            width=64,
            height=30,
            fg_color=colors["accent"],
            hover_color=colors["accent_hover"],
            font=(FONT_FAMILY, 11, "bold"),
            command=self.quick_load_scan,
        )
        self.btn_load.pack(side="right")

        self.status_lbl = ctk.CTkLabel(
            self.drawer,
            text="No scan loaded",
            font=(FONT_FAMILY, 10),
            text_color=colors["text_muted"],
            anchor="w",
        )
        self.status_lbl.pack(fill="x", padx=12, pady=(0, 4))

        # Transcript Box
        self.transcript = ctk.CTkTextbox(
            self.drawer,
            wrap="word",
            font=(FONT_FAMILY, 11.5),
            fg_color=colors["bg_input"],
            border_width=1,
            border_color=colors["border"],
            text_color=colors["text_main"],
        )
        self.transcript.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.transcript.tag_config("user_hdr", foreground=colors["tag_user"])
        self.transcript.tag_config("asst_hdr", foreground=colors["tag_assistant"])
        self.transcript.tag_config("meta", foreground=colors["tag_tool"])
        self.transcript.tag_config("err", foreground=colors["tag_error"])
        self.transcript.configure(state="disabled")

        # Input Row
        in_row = ctk.CTkFrame(self.drawer, fg_color="transparent")
        in_row.pack(fill="x", padx=10, pady=(0, 10))

        self.entry = ctk.CTkEntry(
            in_row,
            height=36,
            placeholder_text="Ask about your loaded scan...",
            font=(FONT_FAMILY, 12),
            fg_color=colors["bg_input"],
            border_color=colors["border"],
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.entry.bind("<Return>", lambda _e: self.send_message())

        self.btn_send = ctk.CTkButton(
            in_row,
            text="Send",
            width=72,
            height=36,
            fg_color=colors["success"],
            hover_color=colors["success_hover"],
            font=(FONT_FAMILY, 12, "bold"),
            command=self.send_message,
        )
        self.btn_send.pack(side="right")

        self._show_fab()

    def _show_fab(self):
        self.drawer.place_forget()
        self.fab_btn.place(relx=0.985, rely=0.97, anchor="se")
        self.fab_btn.lift()

    def open_drawer(self):
        self.is_open = True
        self.fab_btn.place_forget()
        self.drawer.place(relx=0.985, rely=0.97, anchor="se")
        self.drawer.lift()
        self.sync_workbooks()
        self.sync_from_session()
        self.entry.focus_set()

    def close_drawer(self):
        self.is_open = False
        self._show_fab()

    def pop_out_full_view(self):
        self.close_drawer()
        self.app.select_view("ScanAssistant")

    def lift_overlay(self):
        if self.app.active_view == "ScanAssistant":
            self.drawer.place_forget()
            self.fab_btn.place_forget()
            return
        if self.is_open:
            self.drawer.place(relx=0.985, rely=0.97, anchor="se")
            self.drawer.lift()
        else:
            self._show_fab()

    def sync_workbooks(self, workbooks=None):
        if workbooks is None:
            _, _, output_folder = backend.get_paths()
            workbooks = scan_chat.list_output_workbooks(output_folder)
        if workbooks:
            self.scan_combo.configure(values=workbooks)
            active_file = self.app.chat_session.scan_filename
            if active_file in workbooks:
                self.scan_combo.set(active_file)
            elif self.scan_combo.get() not in workbooks:
                self.scan_combo.set(workbooks[0])
        else:
            self.scan_combo.configure(values=["No output workbooks found"])
            self.scan_combo.set("No output workbooks found")

    def _append_local(self, text, tag=None):
        self.transcript.configure(state="normal")
        if tag:
            self.transcript.insert("end", text, tag)
        else:
            self.transcript.insert("end", text)
        self.transcript.see("end")
        self.transcript.configure(state="disabled")

    def sync_from_session(self):
        sess = self.app.chat_session
        if sess.is_loaded():
            rows = len(sess.sheets[sess.primary_sheet])
            self.status_lbl.configure(
                text=f"Loaded: {sess.scan_filename} ({rows} rows in {sess.primary_sheet})",
                text_color=self.colors["tag_assistant"],
            )
        else:
            self.status_lbl.configure(
                text="Select a workbook above and click Load",
                text_color=self.colors["text_muted"],
            )

        self.transcript.configure(state="normal")
        self.transcript.delete("1.0", "end")
        for turn in sess.history:
            if turn["role"] == "user":
                self.transcript.insert("end", "YOU\n", "user_hdr")
                self.transcript.insert("end", f"{turn['content']}\n\n")
            else:
                self.transcript.insert("end", "ASSISTANT\n", "asst_hdr")
                tools = turn.get("tools_used") or []
                if tools:
                    self.transcript.insert("end", f"[Tools: {', '.join(tools)}]\n", "meta")
                self.transcript.insert("end", f"{turn['content']}\n\n")
        self.transcript.see("end")
        self.transcript.configure(state="disabled")

    def quick_load_scan(self):
        if self.app.chat_busy:
            return
        scan_file = self.scan_combo.get().strip()
        if not scan_file or scan_file == "No output workbooks found":
            return self.app.error("No scan workbook available in output/.")

        selected_pdfs = [
            fname for fname, var in self.app.chat_pdf_vars.items() if var.get()
        ]
        backend.reset_process_state()
        self.app.chat_busy = True
        self.btn_load.configure(state="disabled", text="...")
        self.btn_send.configure(state="disabled")

        def worker():
            try:
                info = self.app.chat_session.load_context(
                    scan_filename=scan_file,
                    selected_pdf_files=selected_pdfs,
                    log_callback=self.app.log,
                    stop_event=backend.STOP_EVENT,
                )

                def on_done():
                    sheets_txt = ", ".join([f"{k}:{v}" for k, v in info["sheets"].items()])
                    self.app.chat_scan_combo.set(info["scan_file"])
                    self.app.chat_status_label.configure(
                        text=f"Loaded: {info['scan_file']} ({sheets_txt} | {info['pdf_chunks']} PDF chunks)",
                        text_color="#34D399",
                    )
                    self.sync_from_session()
                    self._append_local(
                        f"Loaded '{info['scan_file']}' ({info['primary_sheet']}).\n\n",
                        tag="meta",
                    )

                self.parent.after(0, on_done)
            except Exception as e:
                err_msg = str(e)
                self.app.log(f"❌ Quick Chat Load Error: {err_msg}")
                traceback.print_exc()
                self.parent.after(0, lambda: self._append_local(f"Load Error: {err_msg}\n\n", tag="err"))
            finally:
                def unlock():
                    self.app.chat_busy = False
                    self.btn_load.configure(state="normal", text="Load")
                    self.btn_send.configure(state="normal")

                self.parent.after(0, unlock)

        threading.Thread(target=worker, daemon=True).start()

    def send_message(self):
        if self.app.chat_busy:
            return
        if not self.app.chat_session.is_loaded():
            return self._append_local("Select a scan workbook above and click Load first.\n\n", tag="err")

        question = self.entry.get().strip()
        if not question:
            return

        self.entry.delete(0, "end")
        self._append_local("YOU\n", tag="user_hdr")
        self._append_local(f"{question}\n\n")
        self.app._append_chat_text("ANALYST\n", tag="user_hdr")
        self.app._append_chat_text(f"{question}\n\n")

        backend.reset_process_state()
        self.app.chat_busy = True
        self.btn_send.configure(state="disabled", text="...")
        self.btn_load.configure(state="disabled")

        def worker():
            try:
                res = self.app.chat_session.ask(
                    user_message=question,
                    log_callback=self.app.log,
                    stop_event=backend.STOP_EVENT,
                )
                answer = res["answer"]
                tools_used = res.get("tools_used") or []

                def render():
                    self._append_local("ASSISTANT\n", tag="asst_hdr")
                    self.app._append_chat_text("SCAN ASSISTANT\n", tag="asst_hdr")
                    if tools_used:
                        t_str = f"[Tools: {', '.join(tools_used)}]\n"
                        self._append_local(t_str, tag="meta")
                        self.app._append_chat_text(t_str, tag="meta")
                    self._append_local(f"{answer}\n\n")
                    self.app._append_chat_text(f"{answer}\n\n")
                    self.app.refresh_token_usage_display()

                self.parent.after(0, render)
            except Exception as e:
                err_msg = str(e)
                self.app.log(f"❌ Quick Chat Error: {err_msg}")
                traceback.print_exc()
                self.parent.after(0, lambda: self._append_local(f"Error: {err_msg}\n\n", tag="err"))
            finally:
                def unlock():
                    self.app.chat_busy = False
                    self.btn_send.configure(state="normal", text="Send")
                    self.btn_load.configure(state="normal")

                self.parent.after(0, unlock)

        threading.Thread(target=worker, daemon=True).start()