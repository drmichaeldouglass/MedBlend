"""Isodose surfaces, with a legend, from an imported dose volume."""

from __future__ import annotations

import colorsys
import math
import re

import bpy
import numpy as np

from .presets import srgb_to_linear
from .progress import progress
from .surfaces import extract_surface, mirror_surface_x, new_mesh, surface_material
from .volume_utils import read_volume_array

PERCENT, GY = "PERCENT", "GY"

DEFAULT_LEVELS = "95, 80, 50, 30"

#: Height of a legend row as a fraction of the dose grid's height.
_LEGEND_ROW = 0.06


def parse_levels(text: str) -> list[float]:
    """Read levels separated by commas, semicolons or spaces, highest first."""

    levels = set()
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part:
            continue
        try:
            level = float(part)
        except ValueError as exc:
            raise ValueError(f"'{part}' is not a dose level.") from exc
        if not math.isfinite(level) or level <= 0:
            raise ValueError("Dose levels must be greater than zero.")
        levels.add(level)
    if not levels:
        raise ValueError("Enter at least one dose level.")
    return sorted(levels, reverse=True)


def level_color(index: int, count: int) -> tuple[float, float, float]:
    """Scene-linear colour of a level: red for the highest, blue for the lowest."""

    hue = 0.0 if count < 2 else 0.66 * index / (count - 1)
    red, green, blue = (srgb_to_linear(value) for value in colorsys.hsv_to_rgb(hue, 0.95, 0.95))
    return red, green, blue


def resolve_levels(
    levels, unit: str, reference: float, dose_max: float, dose_units: str
) -> list[tuple[float, str]]:
    """Turn requested levels into ``(voxel value, label)`` pairs.

    ``reference`` is the dose that 100% stands for, or zero for the maximum.
    """

    in_gray = dose_units.strip().upper() == "GY"
    if unit == GY:
        if not in_gray:
            raise ValueError("This dose is not stored in Gy. Use percentage levels instead.")
        return [(level, f"{level:g} Gy") for level in levels]
    reference = reference if reference > 0 else dose_max
    resolved = []
    for level in levels:
        value = level / 100.0 * reference
        resolved.append((value, f"{level:g}% ({value:.4g} Gy)" if in_gray else f"{level:g}%"))
    return resolved


def _add_legend(collection, dose_obj, shape, spacing_mm, title: str, rows) -> None:
    """Stand a colour key beside the dose, readable in Blender's front view."""

    size = np.asarray(shape) * spacing_mm / 1000.0
    corners = np.array(
        [
            [sum(row[k] * c for k, c in enumerate((x, y, z))) + row[3] for row in dose_obj.matrix_world]
            for x in (0, size[0]) for y in (0, size[1]) for z in (0, size[2])
        ]
    )[:, :3]
    x, y, top = corners[:, 0].max(), corners[:, 1].min(), corners[:, 2].max()
    row_height = _LEGEND_ROW * max(np.ptp(corners[:, 2]), 0.05)
    x += row_height

    def add(name, data, location):
        obj = bpy.data.objects.new(name, data)
        obj.location = location
        obj.rotation_euler = (math.pi / 2, 0.0, 0.0)
        collection.objects.link(obj)

    text_material = surface_material("MedBlend Legend Text", (0.8, 0.8, 0.8, 1.0))

    def add_text(text, location):
        curve = bpy.data.curves.new(f"Legend {text}", "FONT")
        curve.body = text
        curve.size = row_height * 0.8
        curve.materials.append(text_material)
        add(curve.name, curve, location)

    add_text(title, (x, y, top))
    half = row_height * 0.35
    for index, (label, material) in enumerate(rows, start=1):
        z = top - index * row_height
        swatch = bpy.data.meshes.new(f"Legend swatch {label}")
        swatch.from_pydata(
            [(-half, -half, 0), (half, -half, 0), (half, half, 0), (-half, half, 0)],
            [],
            [(0, 1, 2, 3)],
        )
        swatch.materials.append(material)
        add(swatch.name, swatch, (x + half, y, z + half))
        add_text(label, (x + 3 * half, y, z))


def _has_negative_determinant(matrix) -> bool:
    linear = np.array([list(row)[:3] for row in matrix][:3], dtype=float)
    return float(np.linalg.det(linear)) < 0.0


def create_isodoses(
    dose_obj, levels, unit: str = PERCENT, reference: float = 0.0,
    opacity: float = 0.35, legend: bool = True,
) -> tuple[bpy.types.Collection, list[str]]:
    """Build one closed surface per level; also return the levels not reached.

    The surfaces are children of the dose volume, so they move with it.
    """

    dose_max = float(dose_obj.get("medblend_dose_max", 0.0))
    if dose_max <= 0:
        raise ValueError("This volume holds no dose.")
    resolved = resolve_levels(
        levels, unit, reference, dose_max, str(dose_obj.get("medblend_dose_units", "") or "")
    )
    array, spacing = read_volume_array(dose_obj)
    bpy.context.view_layer.update()
    mirror = _has_negative_determinant(dose_obj.matrix_world)

    built, missing = [], []
    with progress(len(resolved)) as step:
        for index, (value, label) in enumerate(resolved):
            step(index)
            points, quads = extract_surface(array, spacing, value)
            if not len(quads):
                missing.append(label)
                continue
            if mirror:
                points, quads = mirror_surface_x(points, quads)
            built.append((value, label, level_color(index, len(resolved)), points, quads))
    if not built:
        raise ValueError("None of the levels are reached in this dose grid.")

    collection = bpy.data.collections.new(f"Isodoses - {dose_obj.name}")
    bpy.context.scene.collection.children.link(collection)
    rows = []
    for value, label, color, points, quads in built:
        mesh = new_mesh(f"Isodose {label}", points, quads)
        material = surface_material(f"Isodose {label}", (*color, opacity))
        mesh.materials.append(material)
        obj = bpy.data.objects.new(mesh.name, mesh)
        collection.objects.link(obj)
        obj.parent = dose_obj
        if mirror:
            # Cancel the dose grid's reflection so world-space normals face outwards.
            obj.scale = (-1.0, 1.0, 1.0)
        obj["medblend_isodose_value"] = value
        # The key is opaque: a see-through swatch would not match any surface.
        rows.append((label, surface_material(f"Legend {label}", (*color, 1.0))))
    if legend:
        _add_legend(collection, dose_obj, array.shape, spacing, "Isodose", rows)
    return collection, missing
