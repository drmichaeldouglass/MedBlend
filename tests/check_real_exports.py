"""Check MedBlend against your own planning-system exports, inside Blender.

    blender --background --python tests/check_real_exports.py -- /path/to/exports

Every subfolder is imported as one study into an empty scene, then compared
with positions read straight from its DICOM files. Nothing is saved, and the
report names folders and structures only. Use anonymised or phantom data and
keep it out of this repository.
"""

import importlib
import sys
from pathlib import Path

import bpy
import numpy as np
import pydicom

medblend = importlib.import_module("bl_ext.user_default.medblend")
study = importlib.import_module("bl_ext.user_default.medblend.study")
volume_utils = importlib.import_module("bl_ext.user_default.medblend.volume_utils")

#: The high-dose region of a sensible plan lies near its target.
MAX_DOSE_TO_TARGET_MM = 30.0


def world_points(obj, threshold):
    array, spacing = volume_utils.read_volume_array(obj)
    indices = np.argwhere(array > threshold)
    matrix = np.array([list(row) for row in obj.matrix_world])
    return (indices * spacing / 1000 @ matrix[:3, :3].T + matrix[:3, 3]) * 1000, spacing


def contour_bounds(path):
    """Bounding box and type of each ROI, straight from the contour points."""

    ds = pydicom.dcmread(path)
    names = {int(roi.ROINumber): str(roi.ROIName) for roi in ds.StructureSetROISequence}
    types = {
        int(item.ReferencedROINumber): str(getattr(item, "RTROIInterpretedType", "") or "")
        for item in getattr(ds, "RTROIObservationsSequence", None) or []
    }
    bounds = {}
    for roi in ds.ROIContourSequence:
        points = [
            np.asarray(contour.ContourData, dtype=float).reshape(-1, 3)
            for contour in getattr(roi, "ContourSequence", None) or []
            if "CLOSED" in str(getattr(contour, "ContourGeometricType", ""))
        ]
        if points:
            points = np.concatenate(points)
            number = int(roi.ReferencedROINumber)
            bounds[names.get(number)] = (points.min(0), points.max(0), types.get(number, ""))
    return bounds


def check(folder):
    problems, notes = [], []
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)

    items = [item for item in study.scan_study(folder) if item.selected]
    images = [path for item in study.scan_study(folder) if item.kind == "IMAGE" for path in item.paths]
    pairs = [(item, [roi["number"] for roi in item.rois]) for item in items]
    imported, failed, messages = study.import_items(pairs, images)
    problems += [f"not imported: {label}" for label in failed]
    notes += messages
    bpy.context.view_layer.update()

    expected = {}
    for item in items:
        if item.kind == "STRUCTURE":
            expected.update(contour_bounds(item.path))
    targets = []
    for obj in bpy.context.scene.objects:
        if volume_utils.volume_kind(obj) != "STRUCTURE":
            continue
        name = obj["medblend_roi_name"]
        low, high, roi_type = expected[name]
        points, spacing = world_points(obj, 0.5)
        # Contours are resolved to whole voxels.
        error = max(np.abs(points.min(0) - low).max(), np.abs(points.max(0) - high).max())
        if error > 1.5 * spacing.max():
            problems.append(f"structure '{name}' is up to {error:.1f} mm from its contours")
        if roi_type.upper() in ("PTV", "CTV", "GTV"):
            targets.append(points.mean(0))

    for obj in bpy.context.scene.objects:
        if volume_utils.volume_kind(obj) != "DOSE":
            continue
        points, _spacing = world_points(obj, 0.8 * obj["medblend_dose_max"])
        centre = points.mean(0)
        if not targets:
            notes.append("no PTV, CTV or GTV to compare the dose with")
            continue
        distance = min(np.linalg.norm(centre - target) for target in targets)
        notes.append(f"high-dose centre is {distance:.1f} mm from the nearest target centre")
        if distance > MAX_DOSE_TO_TARGET_MM:
            problems.append(f"high dose is {distance:.0f} mm from any target; is it mirrored?")
    return imported, problems, notes


def main():
    arguments = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    if len(arguments) != 1 or not Path(arguments[0]).is_dir():
        raise SystemExit("Give the folder holding your exports after '--'.")
    root = Path(arguments[0])
    folders = sorted(path for path in root.iterdir() if path.is_dir()) or [root]
    failures = 0
    for folder in folders:
        try:
            imported, problems, notes = check(folder)
        except Exception as exc:
            imported, problems, notes = 0, [f"{type(exc).__name__}: {exc}"], []
        failures += bool(problems) or not imported
        print(f"\n{'FAIL' if problems or not imported else 'ok  '} {folder.name}: {imported} imported")
        for text in problems:
            print(f"  problem: {text}")
        for text in notes:
            print(f"  note: {text}")
    print(f"\n{len(folders) - failures} of {len(folders)} studies passed")
    if failures:
        raise SystemExit(1)


main()
