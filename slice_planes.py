"""Image slices on planes, with an optional dose colour wash."""

from __future__ import annotations

from contextlib import ExitStack

import bpy
import numpy as np

from .volume_utils import DOSE_IMPORT_INDEX_KEY, read_volume_array

AXIAL, CORONAL, SAGITTAL = "AXIAL", "CORONAL", "SAGITTAL"

#: Patient axis (x, y, z) each plane is perpendicular to.
_PATIENT_AXIS = {AXIAL: 2, CORONAL: 1, SAGITTAL: 0}

#: Soft-tissue window used for a CT, in Hounsfield units.
_CT_WINDOW = (40.0, 400.0)


def array_axes(basis) -> dict[str, int]:
    """Match each orientation to the array axis running closest to its normal.

    ``basis`` holds the patient direction of the slice, row and column axes in
    its columns. An oblique image is cut along its own axes.
    """

    alignment = np.abs(np.asarray(basis, dtype=float).reshape(3, 3))
    alignment = alignment / np.linalg.norm(alignment, axis=0)
    axes = {}
    for _ in range(3):
        patient, axis = np.unravel_index(int(np.argmax(alignment)), (3, 3))
        orientation = next(name for name, value in _PATIENT_AXIS.items() if value == patient)
        axes[orientation] = int(axis)
        alignment[patient, :] = -1
        alignment[:, axis] = -1
    return axes


def sample_trilinear(array: np.ndarray, indices: np.ndarray) -> np.ndarray:
    """Interpolate ``array`` at fractional ``indices`` (..., 3); zero outside."""

    shape = np.asarray(array.shape)
    inside = np.all((indices >= -0.5) & (indices <= shape - 0.5), axis=-1)
    clipped = np.clip(indices, 0, shape - 1)
    low = np.minimum(np.floor(clipped).astype(int), np.maximum(shape - 2, 0))
    high = np.minimum(low + 1, shape - 1)
    weight = clipped - low
    total = np.zeros(indices.shape[:-1])
    for corner in range(8):
        picks = [(corner >> axis) & 1 for axis in range(3)]
        index = tuple((high if pick else low)[..., axis] for axis, pick in enumerate(picks))
        factor = np.ones(indices.shape[:-1])
        for axis, pick in enumerate(picks):
            factor = factor * (weight[..., axis] if pick else 1.0 - weight[..., axis])
        total += array[index] * factor
    return np.where(inside, total, 0.0)


def color_wash(fraction: np.ndarray) -> np.ndarray:
    """Map ``0 - 1`` onto blue, cyan, green, yellow and red."""

    stops = np.linspace(0.0, 1.0, 5)
    ramp = np.array([[0, 0, 1], [0, 1, 1], [0, 1, 0], [1, 1, 0], [1, 0, 0]], dtype=float)
    return np.stack([np.interp(fraction, stops, ramp[:, c]) for c in range(3)], axis=-1)


def _matrix(matrix) -> np.ndarray:
    return np.array([list(row) for row in matrix], dtype=float)


def _in_plane_axes(axis: int) -> tuple[int, int]:
    first, second = (value for value in range(3) if value != axis)
    return first, second


def render_slice(settings) -> np.ndarray:
    """Return the slice as display-referred RGBA, first array row at the bottom."""

    image_obj = settings.image_object
    array, spacing = read_volume_array(image_obj)
    axis = settings.axis
    first, second = _in_plane_axes(axis)
    index = min(max(settings.index, 0), array.shape[axis] - 1)

    values = np.take(array, index, axis=axis).astype(float)
    width = max(settings.width, 1e-6)
    grey = np.clip((values - settings.center) / width + 0.5, 0.0, 1.0)
    rgb = np.repeat(grey[..., None], 3, axis=-1)

    dose_obj = settings.dose_object
    if settings.show_dose and dose_obj is not None:
        dose, dose_spacing = read_volume_array(dose_obj)
        rows, cols = np.indices(values.shape, dtype=float)
        local = np.zeros((*values.shape, 4))
        local[..., axis] = index * spacing[axis] / 1000.0
        local[..., first] = rows * spacing[first] / 1000.0
        local[..., second] = cols * spacing[second] / 1000.0
        local[..., 3] = 1.0
        to_dose = np.linalg.inv(_matrix(dose_obj.matrix_world)) @ _matrix(image_obj.matrix_world)
        sampled = sample_trilinear(
            dose, (local @ to_dose.T)[..., :3] * 1000.0 / dose_spacing
        )
        fraction = sampled / max(float(dose_obj.get("medblend_dose_max", 0.0)), 1e-12)
        shown = (fraction > 0) & (fraction >= settings.dose_threshold / 100.0)
        alpha = np.where(shown, settings.dose_opacity, 0.0)[..., None]
        rgb = rgb * (1.0 - alpha) + color_wash(np.clip(fraction, 0.0, 1.0)) * alpha

    return np.concatenate([rgb, np.ones((*values.shape, 1))], axis=-1).astype(np.float32)


def update_plane(obj) -> None:
    """Redraw a slice plane from its settings and move it into place."""

    settings = obj.medblend_slice
    if settings.image_object is None or settings.image is None:
        return
    # Read before drawing, so a stale transform does not misplace the dose.
    bpy.context.view_layer.update()
    pixels = render_slice(settings)
    _array, spacing = read_volume_array(settings.image_object)
    settings.image.pixels.foreach_set(pixels.ravel())
    settings.image.update()
    # Otherwise the pixels are lost when the scene is saved and reopened.
    settings.image.pack()
    index = min(max(settings.index, 0), _array.shape[settings.axis] - 1)
    if settings.index != index:
        previous = settings.setting_up
        settings.setting_up = True
        try:
            settings.index = index
        finally:
            settings.setting_up = previous
    obj.location[settings.axis] = index * spacing[settings.axis] / 1000.0


def _slice_material(name: str, image) -> bpy.types.Material:
    material = bpy.data.materials.new(name)
    try:
        if getattr(material, "node_tree", None) is None:
            material.use_nodes = True
        nodes, links = material.node_tree.nodes, material.node_tree.links
        nodes.clear()
        texture = nodes.new("ShaderNodeTexImage")
        texture.image = image
        texture.extension = "EXTEND"
        # Emission keeps the greys independent of the scene's lights.
        emission = nodes.new("ShaderNodeEmission")
        emission.location = (300, 0)
        output = nodes.new("ShaderNodeOutputMaterial")
        output.location = (500, 0)
        links.new(texture.outputs["Color"], emission.inputs["Color"])
        links.new(emission.outputs["Emission"], output.inputs["Surface"])
    except Exception:
        bpy.data.materials.remove(material)
        raise
    return material


def find_dose_for(image_obj):
    """Return the newest dose sharing the image's frame of reference."""

    frame_uid = image_obj.get("medblend_frame_of_reference_uid")
    if not frame_uid:
        return None
    doses = [
        obj
        for obj in bpy.context.scene.objects
        if obj.get("medblend_dose_max") is not None
        and obj.get("medblend_frame_of_reference_uid") == frame_uid
    ]
    if not doses:
        return None

    def _import_order(entry) -> tuple[int, int]:
        position, obj = entry
        try:
            return int(obj.get(DOSE_IMPORT_INDEX_KEY, 0)), position
        except (TypeError, ValueError):
            return 0, position

    return max(enumerate(doses), key=_import_order)[1]


def create_slice_planes(image_obj, orientations, dose_obj=None) -> list:
    """Add a plane through the middle of the image for each orientation."""

    array, spacing = read_volume_array(image_obj)
    basis = image_obj.get("medblend_ct_basis_mm")
    # Without a recorded geometry, assume an axial stack.
    axes = array_axes(basis if basis is not None else [0, 0, 1, 0, 1, 0, 1, 0, 0])

    if image_obj.get("medblend_modality") == "CT":
        center, width = _CT_WINDOW
    else:
        low = float(image_obj.get("medblend_intensity_min", array.min()))
        high = float(image_obj.get("medblend_intensity_max", array.max()))
        center, width = (low + high) / 2.0, max(high - low, 1e-6)

    planes = []
    with ExitStack() as rollback:
        collection = bpy.data.collections.new(f"Slices - {image_obj.name}")
        rollback.callback(bpy.data.collections.remove, collection)
        bpy.context.scene.collection.children.link(collection)
        for orientation in orientations:
            axis = axes[orientation]
            first, second = _in_plane_axes(axis)
            rows, cols = array.shape[first], array.shape[second]
            name = f"{orientation.capitalize()} slice"

            mesh = bpy.data.meshes.new(name)
            rollback.callback(bpy.data.meshes.remove, mesh)
            corners = []
            for row, col in ((0, 0), (0, cols), (rows, cols), (rows, 0)):
                corner = [0.0, 0.0, 0.0]
                # Voxel centres sit on whole indices, so the edges are half out.
                corner[first] = (row - 0.5) * spacing[first] / 1000.0
                corner[second] = (col - 0.5) * spacing[second] / 1000.0
                corners.append(corner)
            mesh.from_pydata(corners, [], [(0, 1, 2, 3)])
            uv = mesh.uv_layers.new(name="UVMap")
            uv.data.foreach_set("uv", [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0])

            image = bpy.data.images.new(name, width=cols, height=rows)
            rollback.callback(bpy.data.images.remove, image)
            material = _slice_material(name, image)
            rollback.callback(bpy.data.materials.remove, material)
            mesh.materials.append(material)
            obj = bpy.data.objects.new(name, mesh)
            rollback.callback(bpy.data.objects.remove, obj, do_unlink=True)
            collection.objects.link(obj)
            obj.parent = image_obj
            # The position comes from the slice number, so a stray drag would only
            # show an image where it does not belong.
            obj.lock_location = obj.lock_rotation = obj.lock_scale = (True, True, True)

            settings = obj.medblend_slice
            settings.setting_up = True
            settings.image_object = image_obj
            settings.dose_object = dose_obj
            settings.image = image
            settings.axis = axis
            settings.index = array.shape[axis] // 2
            settings.center = center
            settings.width = width
            settings.setting_up = False
            update_plane(obj)
            planes.append(obj)
        rollback.pop_all()
    return planes
