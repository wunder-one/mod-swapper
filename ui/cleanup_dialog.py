from __future__ import annotations

import logging
import sys
import threading
import tkinter.font as tkfont
from typing import TYPE_CHECKING, Literal

import customtkinter

from functions.blob_cleanup import (
    CleanupGroup,
    collect_referenced_hashes,
    compute_cleanup_groups,
    delete_unused_blobs,
)
from functions.manifest import load_global_manifest, save_global_manifest
from functions.manifest import update_manifest, UpdateCancelled
from functions.update_progress import UpdateScanProgress

if TYPE_CHECKING:
    from ui.app import App

logger = logging.getLogger(__name__)

# Per-word colors for the Keep/Delete labels, in (light, dark) variants.
_KEEP_COLOR = ("#1A7F37", "#3FB950")
_DELETE_COLOR = ("#CF2222", "#F85149")

_MONO_FAMILY = {
    "win32": "Consolas",
    "darwin": "Menlo",
}.get(sys.platform, "DejaVu Sans Mono")


def _fmt_size(size: int) -> str:
    if size >= 1_073_741_824:
        return f"{size / 1_073_741_824:.2f} GB"
    if size >= 1_048_576:
        return f"{size / 1_048_576:.1f} MB"
    if size >= 1_024:
        return f"{size / 1_024:.1f} KB"
    return f"{size} B"


class CleanupDialog(customtkinter.CTkToplevel):
    """Lists blobs not referenced by any profile and lets the user delete them."""

    def __init__(self, master: App, *args, **kwargs):
        super().__init__(master, *args, **kwargs)
        self._app: App = master
        self._groups: list[CleanupGroup] = []
        self._dialog_busy = False
        self._deleted = False
        self._cancel_event = threading.Event()
        self._worker_running = False
        self._scan_progress = UpdateScanProgress()

        self.title("Clean Up Blob Store")
        win_width = 500
        win_height = 600
        win_x, win_y = self._app.get_child_window_location(win_width, win_height)
        self.geometry(f"{win_width}x{win_height}+{win_x}+{win_y}")
        self.transient(master)
        # transient() runs after CTk's initial title-bar setup; on Windows 10/11 that
        # resets DWM immersive dark mode for this HWND — re-run CTk's hook.
        if sys.platform == "win32":
            self.after(10, self._reapply_windows_titlebar)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self.title_header = customtkinter.CTkLabel(
            self,
            text="Clean Up Blob Store",
            fg_color=("gray70", "gray30"),
            corner_radius=6,
        )
        self.title_header.grid(row=0, column=0, padx=20, pady=(20, 10), sticky="ew")

        self.status_frame = customtkinter.CTkFrame(self)
        self.status_frame.grid(row=1, column=0, padx=20, pady=10, sticky="ew")
        self.status_frame.grid_columnconfigure(0, weight=1)

        self.phase_label = customtkinter.CTkLabel(
            self.status_frame,
            text="Preparing: Scanning mods for version information...",
            anchor="w",
            justify="left",
        )
        self.phase_label.grid(row=0, column=0, padx=20, pady=(0, 0), sticky="w")

        self.status_progressbar = customtkinter.CTkProgressBar(self.status_frame)
        self.status_progressbar.grid(row=1, column=0, padx=20, pady=(6, 0), sticky="ew")
        self.status_progressbar.set(0)
        self._default_progress_color = self.status_progressbar.cget("progress_color")

        self.status_label = customtkinter.CTkLabel(
            self.status_frame,
            text="Scanning blob store...",
            anchor="w",
            justify="left",
        )
        self.status_label.grid(row=2, column=0, padx=20, pady=(6, 6), sticky="w")

        self.blob_list = customtkinter.CTkTextbox(self)
        self.blob_list.grid(row=2, column=0, padx=20, pady=(10, 20), sticky="nsew")
        self._configure_text_tags()
        self.blob_list.configure(state="disabled")

        self.button_bar = CleanupButtonBar(self, self._app)
        self.button_bar.grid(row=3, column=0, padx=0, pady=(10, 0), sticky="ew")
        self.button_bar.configure(corner_radius=0)
        self.button_bar.delete_button.configure(state="disabled")

        self.bind("<Map>", self._on_map)
        self.protocol("WM_DELETE_WINDOW", self._on_close_requested)
        self._start_scan()

    def _configure_text_tags(self) -> None:
        base_font = tkfont.Font(family=_MONO_FAMILY, size=12)
        italic_font = base_font.copy()
        italic_font.configure(slant="italic")
        # customtkinter's CTkTextbox (5.2.x) has no tag_configure; configure the
        # tags on the underlying tk.Text it wraps. Tk colors can't use CTk's
        # (light, dark) tuples, so resolve against the current appearance mode.
        index = 1 if customtkinter.get_appearance_mode().lower() == "dark" else 0
        text_widget = self.blob_list._textbox
        text_widget.tag_configure("keep", foreground=_KEEP_COLOR[index])
        text_widget.tag_configure("delete", foreground=_DELETE_COLOR[index])
        text_widget.tag_configure("italic", font=italic_font)

    def _reapply_windows_titlebar(self) -> None:
        if not self.winfo_exists():
            return
        try:
            self._windows_set_titlebar_color(self._get_appearance_mode())
        except Exception:
            pass

    def _on_map(self, _event=None):
        # Defer past WM paint; on Windows, lift + focus in the same tick as Map often fails.
        self.after(10, self._bring_to_front)

    def _bring_to_front(self):
        self.lift()
        self.focus_set()

    # --- progress helpers -------------------------------------------------

    def _set_buttons_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.button_bar.cancel_button.configure(state=state)
        self.button_bar.delete_button.configure(state=state)

    def _show_done_button(self) -> None:
        self.button_bar.cancel_button.configure(state="disabled")
        self.button_bar.delete_button.configure(
            text="Done",
            command=self.destroy,
            state="normal",
        )

    def _can_cancel(self) -> bool:
        return not self._deleted and not self._dialog_busy

    def _on_close_requested(self) -> None:
        if not self._can_cancel():
            return
        if self._worker_running:
            if self._cancel_event.is_set():
                return
            self._cancel_event.set()
            self.button_bar.cancel_button.configure(state="disabled")
            self._report_progress("Cancelling...")
            return
        self.destroy()

    def _set_phase(self, text: str) -> None:
        def apply() -> None:
            if not self.winfo_exists():
                return
            self.phase_label.configure(text=text)

        self.after(0, apply)

    def _report_progress(self, message: str, *, progress: float | None = None) -> None:
        def apply() -> None:
            if not self.winfo_exists():
                return
            self.status_label.configure(text=message)
            if progress is not None:
                self.status_progressbar.set(progress)

        self.after(0, apply)

    def _finish_worker(self) -> None:
        self._app.set_busy(False)

    # --- phase 1: catalog scan --------------------------------------------

    def _start_scan(self) -> None:
        self.status_progressbar.configure(progress_color=self._default_progress_color)
        self._set_phase("Scanning mods for version information...")
        self._report_progress("Scanning blob store...", progress=0.0)
        self._app.set_busy(True)
        self.update_idletasks()

        def manifest_progress(message: str, *, progress: float) -> None:
            self._report_progress(
                message,
                progress=self._scan_progress.in_phase(
                    self._scan_progress.manifest, progress
                ),
            )

        def scan_worker() -> None:
            self._worker_running = True
            failed = False
            cancelled = False
            try:
                update_manifest(
                    on_progress=manifest_progress,
                    should_cancel=self._cancel_event.is_set,
                )
                self._groups = compute_cleanup_groups()
            except UpdateCancelled:
                cancelled = True
            except Exception:
                logger.exception("Blob cleanup scan failed.")
                failed = True

            def on_done() -> None:
                self._worker_running = False
                if cancelled:
                    self._finish_worker()
                    if self.winfo_exists():
                        self.destroy()
                    return
                if not self.winfo_exists():
                    self._finish_worker()
                    return
                self._on_scan_complete(failed=failed)

            self._app.after(0, on_done)

        threading.Thread(target=scan_worker, daemon=True).start()

    def _on_scan_complete(self, *, failed: bool = False) -> None:
        if failed:
            self._set_phase("Scan failed")
            self._report_progress("Blob cleanup scan failed.")
            self.status_progressbar.set(0)
            self._finish_worker()
            return

        self.status_progressbar.set(1.0)
        self._render_groups(self._groups)
        delete_files = sum(group["delete_count"] for group in self._groups)
        delete_bytes = sum(group["delete_size"] for group in self._groups)
        if delete_files == 0:
            self._set_phase("Complete — nothing to clean up")
            self._report_progress("Every blob is referenced by a profile.")
            self._show_done_button()
        else:
            self._set_phase("Complete — review the list below")
            self._report_progress(
                f"{delete_files} file(s) marked for deletion — "
                f"{_fmt_size(delete_bytes)} will be freed."
            )
            self.button_bar.delete_button.configure(state="normal")
        self._finish_worker()

    # --- rendering ---------------------------------------------------------

    def _render_groups(self, groups: list[CleanupGroup]) -> None:
        self.blob_list.configure(state="normal")
        self.blob_list.delete("1.0", "end")
        for index, group in enumerate(groups):
            if index > 0:
                self.blob_list.insert("end", "\n")
            self._write_group(group)
        self.blob_list.configure(state="disabled")

    def _write_group(self, group: CleanupGroup) -> None:
        writer = self.blob_list
        writer.insert("end", group["name"])
        if group["author"]:
            writer.insert("end", " ")
            writer.insert("end", "by", "italic")
            writer.insert("end", f" {group['author']}\n")
        else:
            writer.insert("end", " -> No version information found\n")

        if group["has_version_info"]:
            for item in group["items"]:
                self._write_labeled_line(item["disposition"], item["version"])
        else:
            if group["keep_count"] > 0:
                self._write_labeled_line(
                    "keep", self._file_count_text(group["keep_count"])
                )
            if group["delete_count"] > 0:
                if group["keep_count"] == 0 and group["delete_count"] == 1:
                    value = "Unique: 1 file with this name"
                else:
                    value = self._file_count_text(group["delete_count"])
                self._write_labeled_line("delete", value)

    @staticmethod
    def _file_count_text(count: int) -> str:
        if count == 1:
            return "1 file with this name"
        return f"{count} files with this name"

    def _write_labeled_line(
        self, disposition: Literal["keep", "delete"], value: str
    ) -> None:
        writer = self.blob_list
        writer.insert("end", "    ")
        if disposition == "keep":
            writer.insert("end", "Keep", "keep")
            writer.insert("end", "   -> ")
        else:
            writer.insert("end", "Delete", "delete")
            writer.insert("end", " -> ")
        writer.insert("end", f"{value}\n")

    # --- phase 2: deletion --------------------------------------------------

    def _on_delete_clicked(self) -> None:
        if not self._groups:
            return
        self._dialog_busy = True
        self._set_buttons_busy(True)
        self._set_phase("Deleting unused blobs...")
        self._app.set_busy(True)
        self.update_idletasks()

        def delete_worker() -> None:
            failed = False
            deleted_count = 0
            freed = 0
            skipped = 0
            try:
                # Recompute references right before deleting, in case a profile
                # was saved while this dialog was open.
                referenced = collect_referenced_hashes()
                candidates = [
                    hash
                    for group in self._groups
                    for hash in group["delete_hashes"]
                ]
                manifest = load_global_manifest()
                deleted, freed = delete_unused_blobs(
                    self._app.blob_store,
                    candidates,
                    referenced=referenced,
                    manifest=manifest,
                )
                save_global_manifest(manifest)
                deleted_count = len(deleted)
                skipped = len(candidates) - deleted_count
            except Exception:
                logger.exception("Blob cleanup deletion failed.")
                failed = True

            def on_done() -> None:
                self._dialog_busy = False
                self._deleted = True
                if not self.winfo_exists():
                    self._finish_worker()
                    return
                if failed:
                    self._set_phase("Deletion failed")
                    self._report_progress("Deleting unused blobs failed.")
                    self._set_buttons_busy(False)
                    self._finish_worker()
                else:
                    message = (
                        f"Deleted {deleted_count} file(s). Freed {_fmt_size(freed)}."
                    )
                    if skipped:
                        message += (
                            f" {skipped} file(s) kept: a profile now uses them."
                        )
                    self.status_progressbar.configure(progress_color=_KEEP_COLOR)
                    self._set_phase("Complete — blob store cleaned up")
                    self._report_progress(message)
                    self._finish_worker()
                    self._show_done_button()

            self._app.after(0, on_done)

        threading.Thread(target=delete_worker, daemon=True).start()


class CleanupButtonBar(customtkinter.CTkFrame):
    def __init__(self, master: CleanupDialog, app: App) -> None:
        super().__init__(master)
        self._master: CleanupDialog = master
        self._app: App = app
        self.grid_columnconfigure(3, weight=1)

        self.cancel_button = customtkinter.CTkButton(
            self, text="Cancel", command=self._master._on_close_requested, width=100
        )
        self.cancel_button.grid(row=0, column=3, padx=(0, 6), pady=6, sticky="e")

        self.delete_button = customtkinter.CTkButton(
            self,
            text="Delete Files",
            command=self._master._on_delete_clicked,
            width=100,
        )
        self.delete_button.grid(row=0, column=4, padx=(0, 6), pady=6, sticky="e")
