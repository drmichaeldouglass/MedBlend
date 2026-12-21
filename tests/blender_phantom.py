"""Run inside Blender: every import must put the phantom's target where it is.

The DICOM files are written straight from patient coordinates, in all eight
axial patient positions, so a mirrored, swapped or shifted axis anywhere
between the file and the scene moves the target off its known position.
"""

import tempfile
from pathlib import Path

import bpy
import numpy as np
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phantom  # noqa: E402
from bl_ext.user_default.medblend import isodose, slice_planes  # noqa: E402
from bl_ext.user_default.medblend.volume_utils import read_volume_array  # noqa: E402
from pydicom.uid import generate_uid  # noqa: E402

TARGET = phantom.TARGET / 1000


def world(obj, points):
    matrix = np.array([list(row) for row in obj.matrix_world])
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def volume_centroid(obj, threshold):
    array, spacing = read_volume_array(obj)
    indices = np.argwhere(array > threshold)
    weights = array[tuple(indices.T)] - threshold
    return np.average(world(obj, indices * spacing / 1000), axis=0, weights=weights)


def mesh_vertices(obj):
    co = np.empty(len(obj.data.vertices) * 3, dtype=np.float32)
    obj.data.vertices.foreach_get("co", co)
    return world(obj, co.reshape(-1, 3).astype(float))


def close(actual, tolerance_mm, what):
    error = np.linalg.norm(np.asarray(actual) - TARGET) * 1000
    assert error < tolerance_mm, f"{what}: {error:.2f} mm from the target ({actual})"


def by_property(key):
    return [obj for obj in bpy.data.objects if obj.get(key) is not None]


def check(position, offsets, move_ct):
    global TARGET
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    TARGET = phantom.TARGET / 1000
    frame_uid = generate_uid()
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        series, first = phantom.write_images(folder / "images", position, frame_uid)
        structures = phantom.write_structures(folder / "rs.dcm", position, frame_uid, series)
        dose_file = phantom.write_dose(folder / "rd.dcm", position, frame_uid, offsets)

        if move_ct:
            assert bpy.ops.medblend.load_ct(filepath=str(first)) == {"FINISHED"}
            image = by_property("medblend_is_ct")[0]
            image.location.x += 0.2
            image.rotation_euler.rotate_axis("Z", 0.4)
            image.scale = [value * 1.5 for value in image.scale]
            before = volume_centroid(image, 100)
            bpy.context.view_layer.update()
            TARGET = volume_centroid(image, 100)
            assert np.linalg.norm(TARGET - before) > 0.01
            # Structures keep their reference beside them in this path.
            structures = structures.replace(folder / "images" / "rs.dcm")
            assert bpy.ops.medblend.load_structures(
                filepath=str(structures), representation="BOTH"
            ) == {"FINISHED"}
            assert bpy.ops.medblend.load_dose(filepath=str(dose_file)) == {"FINISHED"}
        else:
            assert bpy.ops.medblend.load_study(directory=str(folder)) == {"FINISHED"}
        bpy.context.view_layer.update()

    (image,) = by_property("medblend_is_ct")
    (dose,) = by_property("medblend_dose_max")
    close(volume_centroid(image, 100), 0.4, "image")
    close(volume_centroid(dose, 6), 0.5, "dose")
    scale = 1.5 if move_ct else 1.0
    rois = by_property("medblend_roi_name")
    names = {obj["medblend_roi_name"] for obj in rois}
    # The study import leaves out the couch, a direct script import does not.
    assert names == ({"PTV 70/35", "Couch"} if move_ct else {"PTV 70/35"}), names
    for obj in rois:
        if obj["medblend_roi_name"] == "Couch":
            continue
        if obj.type == "VOLUME":
            close(volume_centroid(obj, 0.5), 0.8, "structure volume")
        else:
            points = mesh_vertices(obj)
            close((points.min(axis=0) + points.max(axis=0)) / 2, 2.2, "structure mesh")
            radii = np.linalg.norm(points - points.mean(axis=0), axis=1) * 1000 / scale
            assert abs(np.median(radii) - phantom.RADIUS) < 1.2, np.median(radii)

    surfaces, missing = isodose.create_isodoses(dose, [70, 35, 200], reference=60)
    bpy.context.view_layer.update()
    assert len(missing) == 1
    levels = [obj for obj in surfaces.objects if obj.get("medblend_isodose_value")]
    assert len(levels) == 2
    for obj in levels:
        points = mesh_vertices(obj)
        close((points.min(axis=0) + points.max(axis=0)) / 2, 0.8 * scale, obj.name)
        fraction = obj["medblend_isodose_value"] / 60
        expected = phantom.RADIUS / 2 * np.sqrt(-2 * np.log(fraction))
        radii = np.linalg.norm(points - TARGET, axis=1) * 1000 / scale
        assert abs(radii.mean() - expected) < 0.5, (obj.name, radii.mean(), expected)

    names = [slice_planes.AXIAL, slice_planes.CORONAL, slice_planes.SAGITTAL]
    planes = slice_planes.create_slice_planes(image, names, slice_planes.find_dose_for(image))
    array, _spacing = read_volume_array(image)
    peak = np.unravel_index(np.argmax(array), array.shape)
    for name, plane, patient_axis in zip(names, planes, (2, 1, 0), strict=True):
        settings = plane.medblend_slice
        assert settings.dose_object == dose
        settings.show_dose = False
        settings.center, settings.width = 0, 2400
        settings.index = int(peak[settings.axis])
        bpy.context.view_layer.update()
        corners = mesh_vertices(plane)
        if not move_ct:
            assert np.ptp(corners[:, patient_axis]) < 1e-6, f"{name} plane is tilted"

        def pixel_position(settings=settings, corners=corners):
            width, height = settings.image.size
            pixels = np.empty(width * height * 4, dtype=np.float32)
            settings.image.pixels.foreach_get(pixels)
            # Yellow to red wash and bright grey both peak at the target.
            value = pixels.reshape(height, width, 4)[..., 0] - 0.5 * (
                pixels.reshape(height, width, 4)[..., 2] if settings.show_dose else 0
            )
            row, col = np.argwhere(value > value.max() - 0.02).mean(axis=0)
            u, v = (col + 0.5) / width, (row + 0.5) / height
            return corners[0] + u * (corners[1] - corners[0]) + v * (corners[3] - corners[0])

        close(pixel_position(), 2.6 * scale, f"{name} slice")
        settings.show_dose = True
        settings.dose_opacity = 1.0
        close(pixel_position(), 2.6 * scale, f"{name} dose overlay")


for orientation in phantom.ORIENTATIONS:
    for style in ("relative", "absolute"):
        check(orientation, style, move_ct=False)
    check(orientation, "absolute", move_ct=True)
print("Phantom positions passed")
