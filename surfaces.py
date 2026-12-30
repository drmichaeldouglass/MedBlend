"""Closed surface meshes extracted from voxel arrays."""

from __future__ import annotations

from typing import Sequence

import bpy
import numpy as np

from .volume_utils import _import_openvdb_module

_MATERIAL_KEY = "medblend_surface_rgba"
_MATERIAL_NAME_KEY = "medblend_surface_name"


def extract_surface(
    array, spacing_mm: Sequence[float], level: float
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(points in metres, quads)`` enclosing voxels above ``level``.

    Everything outside the array counts as zero, so a region reaching the edge
    of the grid is capped there instead of being left open.
    """

    openvdb = _import_openvdb_module()
    grid = openvdb.FloatGrid()
    grid.copyFromArray(np.ascontiguousarray(array, dtype=np.float32))
    points, triangles, quads = grid.convertToPolygons(isovalue=float(level), adaptivity=0.0)
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    quads = np.asarray(quads, dtype=np.int64).reshape(-1, 4)
    if len(triangles):
        raise RuntimeError("OpenVDB returned an adaptive surface")
    points = points * (np.asarray(spacing_mm, dtype=float) / 1000.0)
    # OpenVDB winds faces for level sets, whose inside is the low side.
    if len(quads) and enclosed_volume(points, quads) < 0:
        quads = quads[:, ::-1]
    return points, quads


def mirror_surface_x(
    points: np.ndarray, quads: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Reflect a surface across local X while keeping outward face winding.

    Used when placing a mesh in a left-handed voxel basis (determinant < 0):
    mirroring both the mesh's local X coordinate and the object's local X axis
    leaves every world vertex unchanged while making the object transform
    right-handed so world-space face normals point outwards.
    """

    mirrored = points.copy()
    if len(mirrored):
        mirrored[:, 0] = -mirrored[:, 0]
    flipped = quads[:, ::-1].copy() if len(quads) else quads
    return mirrored, flipped


def enclosed_volume(points: np.ndarray, quads: np.ndarray) -> float:
    """Signed volume of a closed quad mesh; positive when faces point outwards."""

    a, b, c, d = (points[quads[:, corner]] for corner in range(4))
    return float(
        (np.einsum("ij,ij->i", a, np.cross(b, c)) + np.einsum("ij,ij->i", a, np.cross(c, d))).sum()
        / 6.0
    )


def smooth_surface(points: np.ndarray, quads: np.ndarray, iterations: int) -> np.ndarray:
    """Remove voxel steps with Taubin smoothing.

    Alternating a shrinking and a slightly larger inflating pass keeps the
    volume, where plain averaging would make small structures disappear.
    """

    if iterations <= 0 or not len(quads):
        return points
    edges = np.concatenate([quads[:, [i, (i + 1) % 4]] for i in range(4)])
    edges = np.unique(np.sort(edges, axis=1), axis=0)
    start = np.concatenate([edges[:, 0], edges[:, 1]])
    end = np.concatenate([edges[:, 1], edges[:, 0]])
    count = len(points)
    neighbours = np.maximum(np.bincount(start, minlength=count), 1)[:, None]
    points = points.copy()
    for _ in range(iterations):
        for factor in (0.5, -0.53):
            mean = np.column_stack(
                [np.bincount(start, weights=points[end, axis], minlength=count) for axis in range(3)]
            )
            points += factor * (mean / neighbours - points)
    return points


def new_mesh(name: str, points: np.ndarray, quads: np.ndarray) -> bpy.types.Mesh:
    """Build a smooth-shaded mesh datablock from arrays."""

    mesh = bpy.data.meshes.new(name)
    mesh.vertices.add(len(points))
    mesh.vertices.foreach_set("co", points.astype(np.float32).ravel())
    mesh.loops.add(quads.size)
    mesh.loops.foreach_set("vertex_index", quads.astype(np.int32).ravel())
    mesh.polygons.add(len(quads))
    mesh.polygons.foreach_set("loop_start", np.arange(0, quads.size, 4, dtype=np.int32))
    mesh.update(calc_edges=True)
    mesh.shade_smooth()
    return mesh


def surface_material(name: str, rgba: Sequence[float]) -> bpy.types.Material:
    """Return a plain surface material, reusing one with the same name and colour.

    ``rgba`` is scene-linear; an alpha below one makes the surface see-through.
    """

    rgba = [float(value) for value in rgba]
    for material in bpy.data.materials:
        stored = material.get(_MATERIAL_KEY)
        if stored is None or not np.allclose(list(stored), rgba, atol=1e-6):
            continue
        stored_name = material.get(_MATERIAL_NAME_KEY)
        if stored_name == name or (stored_name is None and material.name == name):
            return material

    material = bpy.data.materials.new(name)
    if getattr(material, "node_tree", None) is None:
        material.use_nodes = True
    nodes = material.node_tree.nodes
    nodes.clear()
    shader = nodes.new("ShaderNodeBsdfPrincipled")
    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (300, 0)
    shader.inputs["Base Color"].default_value = (*rgba[:3], 1.0)
    shader.inputs["Alpha"].default_value = rgba[3]
    shader.inputs["Roughness"].default_value = 0.5
    material.node_tree.links.new(shader.outputs["BSDF"], output.inputs["Surface"])
    material.diffuse_color = rgba
    if rgba[3] < 1.0 and hasattr(material, "surface_render_method"):
        material.surface_render_method = "BLENDED"
    material[_MATERIAL_KEY] = rgba
    material[_MATERIAL_NAME_KEY] = name
    return material
