"""Run inside Blender: study import, meshes, legend, slices, PET, cleanup."""

import contextlib
import io
import struct
import sys
import tempfile
from pathlib import Path

import bpy
import numpy as np
from pydicom.uid import (
    EnhancedCTImageStorage,
    PositronEmissionTomographyImageStorage,
    generate_uid,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phantom  # noqa: E402
from bl_ext.user_default.medblend import study, tool_operators, vdb_cleanup  # noqa: E402
from bl_ext.user_default.medblend.volume_utils import (  # noqa: E402
    read_volume_array,
    volume_kind,
)


def of_kind(kind):
    return [obj for obj in bpy.context.scene.objects if volume_kind(obj) == kind]


def select(*objects):
    bpy.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[-1]


def edge_use(mesh):
    counts = {}
    for polygon in mesh.polygons:
        for key in polygon.edge_keys:
            counts[key] = counts.get(key, 0) + 1
    return set(counts.values())


def assert_stl_export(obj, filepath):
    """Read the exported triangles, checking world position and orientation."""
    bpy.context.view_layer.update()
    world = np.array([tuple(obj.matrix_world @ vertex.co) for vertex in obj.data.vertices])
    select(obj)
    assert bpy.ops.wm.stl_export(
        filepath=str(filepath), export_selected_objects=True, ascii_format=False,
        global_scale=1.0, use_scene_unit=False, forward_axis="Y", up_axis="Z",
    ) == {"FINISHED"}
    data = filepath.read_bytes()
    count = struct.unpack_from("<I", data, 80)[0]
    assert count > 0 and len(data) == 84 + 50 * count
    # Each binary STL facet has a normal, three vertices and an attribute word.
    dtype = np.dtype([("normal", "<f4", (3,)), ("vertices", "<f4", (3, 3)), ("attribute", "<u2")])
    vertices = np.frombuffer(data, dtype=dtype, offset=84, count=count)["vertices"].astype(float)
    flat = vertices.reshape(-1, 3)
    np.testing.assert_allclose(flat.min(axis=0), world.min(axis=0), atol=1e-7)
    np.testing.assert_allclose(flat.max(axis=0), world.max(axis=0), atol=1e-7)
    # Use a nearby reference origin to avoid cancellation from patient offsets.
    triangles = vertices - world.mean(axis=0)
    a, b, c = triangles.transpose(1, 0, 2)
    volume = np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6
    import bmesh

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    local_volume = bm.calc_volume(signed=True)
    bm.free()
    expected = local_volume * obj.matrix_world.to_3x3().determinant()
    assert volume > 0 and expected > 0, (obj.name, volume, expected)
    np.testing.assert_allclose(volume, expected, rtol=1e-3, atol=1e-12)


def write_enhanced(path):
    points = phantom.lattice(phantom.ORIENTATIONS["HFS"], (12, 20, 18), (6.0, 3.0, 4.0))
    values = 1000 + 1000 * phantom.blob(points)
    d = phantom.dataset
    # Frames are stored shuffled, and a second time point repeats the positions.
    order = [*range(1, 12, 2), *range(0, 12, 2)]
    ds = d(
        SOPClassUID=EnhancedCTImageStorage, SOPInstanceUID=generate_uid(), Modality="CT",
        SeriesInstanceUID=generate_uid(), FrameOfReferenceUID=generate_uid(),
        NumberOfFrames=24,
        SharedFunctionalGroupsSequence=[d(
            PlaneOrientationSequence=[d(ImageOrientationPatient=[1, 0, 0, 0, 1, 0])],
            PixelMeasuresSequence=[d(PixelSpacing=[3, 4], SliceThickness=6)],
            PixelValueTransformationSequence=[
                d(RescaleSlope=1, RescaleIntercept=-1000, RescaleType="HU")])],
        PerFrameFunctionalGroupsSequence=[
            d(PlanePositionSequence=[d(ImagePositionPatient=points[i, 0, 0].tolist())],
              FrameContentSequence=[d(TemporalPositionIndex=time)])
            for time in (1, 2) for i in order
        ],
    )
    phantom.set_pixels(ds, np.concatenate([values[order], np.zeros_like(values)]))
    return phantom.save(ds, path)


def write_pet(folder, frame_uid):
    points = phantom.lattice(phantom.ORIENTATIONS["HFS"], (8, 10, 10), (5.0, 5.0, 5.0))
    for index in range(len(points)):
        ds = phantom.dataset(
            SOPClassUID=PositronEmissionTomographyImageStorage, SOPInstanceUID=generate_uid(),
            Modality="PT", SeriesInstanceUID="1.2.3.4", FrameOfReferenceUID=frame_uid,
            InstanceNumber=index, ImagePositionPatient=points[index, 0, 0].tolist(),
            ImageOrientationPatient=[1, 0, 0, 0, 1, 0], PixelSpacing=[5, 5], SliceThickness=5,
            RescaleSlope=0.5 * (index + 1), RescaleIntercept=0, Units="BQML",
            DecayCorrection="START", PatientWeight=70, SeriesDate="20260101",
            SeriesTime="110000", AcquisitionDate="20260101", AcquisitionTime="110000",
            RadiopharmaceuticalInformationSequence=[phantom.dataset(
                RadionuclideTotalDose=350e6, RadionuclideHalfLife=3600,
                RadiopharmaceuticalStartTime="100000")],
        )
        # The slope differs per slice, so this is 10 kBq/ml throughout.
        phantom.set_pixels(ds, np.full((10, 10), 20000 / (index + 1)))
        phantom.save(ds, folder / f"pet{index}.dcm")
    return folder / "pet0.dcm"


with tempfile.TemporaryDirectory() as folder:
    folder = Path(folder)
    frame_uid = generate_uid()
    series, _first = phantom.write_images(folder / "a" / "ct", "HFS", frame_uid)
    phantom.write_structures(folder / "a" / "rs.dcm", "HFS", frame_uid, series)
    phantom.write_dose(folder / "a" / "b" / "rd.dcm", "HFS", frame_uid)
    (folder / "a" / "notes.txt").write_text("not DICOM")
    pet = write_pet(folder / "a" / "pet", frame_uid)

    # Scan: the referenced CT is offered, the PET and couch are left unticked.
    items = study.scan_study(folder)
    assert [item.kind for item in items] == ["IMAGE", "IMAGE", "STRUCTURE", "DOSE"]
    assert {item.label: item.selected for item in items if item.kind == "IMAGE"} == {
        "CT: Planning CT (24 slices)": True, "PT: unnamed series (8 slices)": False,
    }
    assert [(roi["name"], roi["selected"]) for roi in items[2].rois] == [
        ("PTV 70/35", True), ("Couch", False)
    ]
    # Exercise real registered RNA properties with both parent and highlighted
    # folder supplied, as the interactive file selector may do.
    other = folder / "other_patient"
    other.mkdir()
    phantom.write_images(other, "HFS", generate_uid())
    assert bpy.ops.medblend.load_study(directory=str(folder), filepath=str(folder / "a")) == {"FINISHED"}
    prefs = bpy.context.preferences.addons["bl_ext.user_default.medblend"].preferences
    previous = prefs.vdb_temp_dir
    try:
        assert bpy.ops.medblend.select_vdb_temp_dir(
            directory=str(folder), filepath=str(other)
        ) == {"FINISHED"}
        assert Path(prefs.vdb_temp_dir) == other
    finally:
        prefs.vdb_temp_dir = previous
    (image,), (dose,), (roi,) = of_kind("IMAGE"), of_kind("DOSE"), of_kind("STRUCTURE")

    # Choosing structures and importing them as closed meshes.
    rs = str(folder / "a" / "rs.dcm")
    choice = [{"name": "", "label": "Couch", "roi_type": "", "number": 2, "selected": True},
              {"name": "", "label": "PTV", "roi_type": "", "number": 1, "selected": False}]
    assert bpy.ops.medblend.choose_structures(
        filepath=rs, rois=choice, representation="MESH"
    ) == {"FINISHED"}
    (couch,) = [obj for obj in of_kind("STRUCTURE") if obj.type == "MESH"]
    assert couch["medblend_roi_name"] == "Couch"
    assert edge_use(couch.data) == {2}, "structure mesh is not closed"
    expected = 4 / 3 * np.pi * 6.0**3
    import bmesh

    bm = bmesh.new()
    bm.from_mesh(couch.data)
    volume = bm.calc_volume(signed=True) * 1e9
    bm.free()
    assert 0.8 * expected < volume < 1.2 * expected, (volume, expected)
    bpy.context.view_layer.update()
    assert couch.matrix_world.to_3x3().determinant() > 0, "structure mesh is inside-out"
    assert_stl_export(couch, folder / "couch.stl")

    # Presets leave dose and structures alone, even when selected with an image.
    before = [list(obj.data.materials) for obj in (dose, roi)]
    select(dose, roi)
    assert not bpy.ops.medblend.apply_volume_preset.poll()
    select(dose, roi, image)
    assert bpy.ops.medblend.apply_volume_preset(preset="CT-Bone") == {"FINISHED"}
    assert before == [list(obj.data.materials) for obj in (dose, roi)]
    assert image.data.materials[0].name.startswith("MedBlend - CT-Bone")

    # Isodoses through the operator, with a legend.
    select(dose)
    assert bpy.ops.medblend.create_isodoses(levels="90; 50 30") == {"FINISHED"}
    bpy.context.view_layer.update()
    isodoses = bpy.data.collections["Isodoses - " + dose.name]
    texts = [obj.data.body for obj in isodoses.objects if obj.type == "FONT"]
    assert len(texts) == 4 and texts[0] == "Isodose" and texts[1].startswith("90% ("), texts
    for obj in isodoses.objects:
        if obj.get("medblend_isodose_value"):
            assert obj.parent == dose and edge_use(obj.data) == {2}
            assert obj.matrix_world.to_3x3().determinant() > 0, "isodose mesh is inside-out"
            assert_stl_export(obj, folder / f"isodose-{obj['medblend_isodose_value']:g}.stl")
    select(dose)
    with contextlib.suppress(RuntimeError):
        assert bpy.ops.medblend.create_isodoses(levels="ninety") == {"CANCELLED"}

    # Slices survive saving and reopening, and still respond afterwards.
    select(image)
    assert bpy.ops.medblend.create_slices(orientations={"AXIAL", "SAGITTAL"}) == {"FINISHED"}
    plane = bpy.context.view_layer.objects.active
    assert plane.medblend_slice.dose_object == dose

    def pixels(obj):
        img = obj.medblend_slice.image
        data = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
        img.pixels.foreach_get(data)
        return data

    # The target is bright and away from the middle slice shown at first.
    ct = read_volume_array(image)[0]
    target_slice = int(np.unravel_index(np.argmax(ct), ct.shape)[plane.medblend_slice.axis])
    plane.medblend_slice.index = target_slice
    target = pixels(plane)
    plane.medblend_slice.index = 1
    edge = pixels(plane)
    assert np.abs(target - edge).max() > 0.2
    name, scene = plane.name, folder / "scene" / "scan.blend"
    scene.parent.mkdir()
    bpy.ops.wm.save_as_mainfile(filepath=str(scene))
    bpy.ops.wm.open_mainfile(filepath=str(scene))
    plane = bpy.data.objects[name]
    np.testing.assert_allclose(pixels(plane), edge, atol=1e-6)
    plane.medblend_slice.index = target_slice
    np.testing.assert_allclose(pixels(plane), target, atol=1e-6)

    # Save As to a different (nested) directory, then move the new project
    # as a pair. Its VDBs must read independently of the original scene.
    originals = {obj.name: (Path(bpy.path.abspath(obj.data.filepath)), read_volume_array(obj)[0].copy())
                 for obj in bpy.data.objects if obj.type == "VOLUME" and volume_kind(obj)}
    copy_scene = folder / "archive" / "nested" / "copy.blend"
    copy_scene.parent.mkdir(parents=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(copy_scene), relative_remap=True, copy=True)
    assert bpy.data.filepath == str(scene)
    for obj_name, (original_path, _voxels) in originals.items():
        assert Path(bpy.path.abspath(bpy.data.objects[obj_name].data.filepath)) == original_path
        assert original_path.is_file()
    moved = folder / "moved_archive"
    copy_scene.parent.rename(moved)
    bpy.ops.wm.open_mainfile(filepath=str(moved / "copy.blend"))
    for obj_name, (original_path, values) in originals.items():
        obj = bpy.data.objects[obj_name]
        assert obj.data.filepath.startswith("//copy_vdb/")
        assert Path(bpy.path.abspath(obj.data.filepath)).parent == moved / "copy_vdb"
        np.testing.assert_array_equal(read_volume_array(obj)[0], values)
        assert original_path.is_file()
    bpy.ops.wm.open_mainfile(filepath=str(scene))

    # Cleanup: only MedBlend's own, unused files go, and only once saved.
    vdb_dir = scene.parent / "scan_vdb"
    foreign = vdb_dir / "foreign.vdb"
    from bl_ext.user_default.medblend.volume_utils import _import_openvdb_module

    openvdb = _import_openvdb_module()
    openvdb.write(str(foreign), openvdb.FloatGrid())
    assert not [p for p in vdb_cleanup.find_unused_vdbs() if p.parent == vdb_dir.resolve()]
    (roi,) = [obj for obj in of_kind("STRUCTURE") if obj.type == "VOLUME"]
    roi_file = Path(bpy.path.abspath(roi.data.filepath)).resolve()
    assert roi_file.parent == vdb_dir.resolve()
    bpy.data.objects.remove(roi, do_unlink=True)
    listed = vdb_cleanup.find_unused_vdbs()
    assert roi_file in listed and foreign.resolve() not in listed
    kept = {Path(bpy.path.abspath(o.data.filepath)).resolve() for o in of_kind("IMAGE") + of_kind("DOSE")}
    assert not kept & set(listed)
    count, freed, errors = vdb_cleanup.delete_vdbs([str(roi_file), str(foreign), *map(str, kept)])
    assert (count, errors) == (1, []) and freed > 0
    assert not roi_file.exists() and foreign.exists() and all(path.exists() for path in kept)
    with contextlib.suppress(RuntimeError):
        assert bpy.ops.medblend.clean_vdb_files() == {"CANCELLED"}

    # Enhanced multi-frame CT: sorted by position, one of its two time points.
    enhanced = write_enhanced(folder / "enhanced" / "ct.dcm")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert bpy.ops.medblend.load_ct(filepath=str(enhanced)) == {"FINISHED"}
    assert "2 volumes at the same positions" in output.getvalue()
    multi = max(of_kind("IMAGE"), key=lambda obj: obj["medblend_ct_import_index"])
    array, spacing = read_volume_array(multi)
    assert array.shape == (12, 20, 18) and np.allclose(spacing, (6, 3, 4))
    peak = np.array(np.unravel_index(np.argmax(array), array.shape)) * spacing / 1000
    position = np.array([list(row) for row in multi.matrix_world]) @ [*peak, 1]
    assert np.abs(position[:3] * 1000 - phantom.TARGET).max() < 3.1, position

    # PET: 10 kBq/ml, 350 MBq injected one half-life earlier, 70 kg -> SUV 4.
    assert bpy.ops.medblend.load_ct(filepath=str(pet)) == {"FINISHED"}
    scan = max(of_kind("IMAGE"), key=lambda obj: obj["medblend_ct_import_index"])
    assert scan["medblend_units"] == "SUVbw" and scan.name.startswith("PET")
    np.testing.assert_allclose(read_volume_array(scan)[0], 4.0, rtol=1e-3)



class RecordingLayout:
    """Stands in for UILayout, which needs a window, and checks every name."""

    def __init__(self):
        self.drawn = []

    def _child(self, **_options):
        return self

    row = box = column = _child

    def label(self, **_options):
        pass

    separator = label

    def prop(self, data, name, **_options):
        assert name in data.bl_rna.properties or hasattr(data, name), (data, name)
        self.drawn.append(name)

    def operator(self, idname, **_options):
        module, name = idname.split(".")
        getattr(getattr(bpy.ops, module), name).get_rna_type()
        self.drawn.append(idname)
        return type("Properties", (), {})()


layout = RecordingLayout()
plane = next(obj for obj in bpy.data.objects if obj.medblend_slice.image_object)
bpy.context.view_layer.objects.active = plane
tool_operators.draw_visualisation_tools(layout, bpy.context)
assert {"medblend.create_isodoses", "medblend.create_slices", "index", "show_dose"} <= set(layout.drawn)
print("Study and visualisation tools passed")
