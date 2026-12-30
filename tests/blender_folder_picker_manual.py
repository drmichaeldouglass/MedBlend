"""Interactive regression for real Blender file selectors.

Run with the installed extension enabled:
    blender --python tests/blender_folder_picker_manual.py

Follow the console prompts. Single-click (do not enter) the indicated child
folder, then accept. This deliberately requires the actual UI rather than
calling the operators with already-populated RNA properties.
"""

import tempfile
import time
from pathlib import Path

import bpy
from bl_ext.user_default import medblend
from bl_ext.user_default.medblend import study

assert not bpy.app.background, "Run this test in Blender's interactive UI."
workspace = tempfile.TemporaryDirectory(prefix="medblend-picker-")
parent = Path(workspace.name)
vdb_folder = parent / "Selected VDB Folder"
study_folder = parent / "Selected Study Folder"
for folder in (vdb_folder, study_folder):
    folder.mkdir()

prefs = bpy.context.preferences.addons[medblend.__package__].preferences
old_directory = prefs.vdb_temp_dir
original_scan = study.scan_study
scanned = []
stage = 0
deadline = time.monotonic() + 180


def scan_spy(path):
    # The test is about the file browser's path, not DICOM loading. Never
    # scan the incorrect parent even if the regression reappears.
    scanned.append(Path(path).resolve())
    return []


def finish(message):
    study.scan_study = original_scan
    prefs.vdb_temp_dir = old_directory
    workspace.cleanup()
    print(message, flush=True)


def tick():
    global stage, deadline
    try:
        if time.monotonic() > deadline:
            finish("FAIL: picker test timed out or was cancelled")
            return None
        if stage == 0:
            print("Single-click 'Selected VDB Folder', then accept.", flush=True)
            bpy.ops.medblend.select_vdb_temp_dir("INVOKE_DEFAULT", directory=str(parent))
            stage = 1
        elif stage == 1 and prefs.vdb_temp_dir != old_directory:
            chosen = Path(prefs.vdb_temp_dir).resolve()
            assert chosen == vdb_folder, f"VDB picker selected {chosen}"
            prefs.vdb_temp_dir = old_directory
            # Allow Blender to close the previous file browser first.
            stage = 2
        elif stage == 2:
            print("Single-click 'Selected Study Folder', then accept.", flush=True)
            print("A no-importable-DICOM message is expected for this empty fixture.", flush=True)
            study.scan_study = scan_spy
            bpy.ops.medblend.load_study("INVOKE_DEFAULT", directory=str(parent))
            stage = 3
            deadline = time.monotonic() + 180
        elif stage == 3 and scanned:
            assert scanned == [study_folder], f"Study picker scanned {scanned}"
            finish("PASS: both actual Blender folder pickers used the highlighted child.")
            return None
    except Exception as exc:
        finish(f"FAIL: {exc}")
        raise
    return 0.5


bpy.app.timers.register(tick, first_interval=2)
