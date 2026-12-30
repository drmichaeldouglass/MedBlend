"""UI helpers for MedBlend."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import bpy

#: Lists receiving messages instead of a popup, innermost last.
_collectors: list[list[str]] = []


@contextmanager
def collect_messages():
    """Gather messages in a list rather than stacking one popup per import."""

    messages: list[str] = []
    _collectors.append(messages)
    try:
        yield messages
    finally:
        _collectors.pop()


def show_message_box(message: str = "", title: str = "Message", icon: str = "INFO") -> None:
    """Show a popup, falling back to the console when no window is available.

    ``popup_menu`` requires an interactive window manager, and can crash in
    background/headless runs. Import failures must still be reported there
    rather than masking the original problem with a UI error.
    """

    if _collectors:
        _collectors[-1].append(str(message))
        return

    if bpy.app.background:
        print(f"MedBlend [{title}] {message}")
        return

    def draw(self, _context):
        for line in str(message).splitlines() or [""]:
            self.layout.label(text=line)

    try:
        bpy.context.window_manager.popup_menu(draw, title=title, icon=icon)
    except Exception:
        print(f"MedBlend [{title}] {message}")


def selected_folder(filepath: str, directory: str) -> Path:
    """Resolve the selected item rather than silently scanning its parent."""
    raw = filepath or directory
    if not raw:
        raise ValueError("No directory was selected.")
    folder = Path(bpy.path.abspath(raw))
    if folder.is_file():
        folder = folder.parent
    if not folder.is_dir():
        raise ValueError("Select an existing directory.")
    return folder
