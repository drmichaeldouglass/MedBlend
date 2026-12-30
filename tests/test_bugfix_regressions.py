"""Regression tests for bugs identified during addon code review."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from mathutils import Matrix
from pydicom.dataset import Dataset

import bpy
import MedBlend
from MedBlend import (
    ct,
    dicom_util,
    isodose,
    node_groups,
    photon_fluence,
    photon_plan,
    progress,
    slice_planes,
    structure,
    surfaces,
    tool_operators,
    vdb_cleanup,
    volume_materials,
    volume_utils,
)
from helpers import make_slice, write_slice


def _ds(**fields):
    dataset = Dataset()
    for name, value in fields.items():
        setattr(dataset, name, value)
    return dataset


# ---------------------------------------------------------------------------
# 1. Right-handed world placement for structure and isodose meshes
# ---------------------------------------------------------------------------


class TestMeshHandedness:
    @staticmethod
    def _unit_cube():
        points = np.array(
            [[x, y, z] for x in (0, 1) for y in (0, 1) for z in (0, 1)], dtype=float
        )
        quads = np.array(
            [
                [0, 1, 3, 2],
                [4, 6, 7, 5],
                [0, 4, 5, 1],
                [2, 3, 7, 6],
                [0, 2, 6, 4],
                [1, 5, 7, 3],
            ],
            dtype=np.int64,
        )
        return points, quads

    def test_mirror_surface_x_preserves_positive_volume_and_world_positions(self):
        points, quads = self._unit_cube()
        assert surfaces.enclosed_volume(points, quads) == pytest.approx(1.0)

        mirrored_pts, mirrored_quads = surfaces.mirror_surface_x(points, quads)
        assert surfaces.enclosed_volume(mirrored_pts, mirrored_quads) == pytest.approx(1.0)
        # Negating local X axis in the object transform recovers exact world coords.
        recovered = mirrored_pts * np.array([-1.0, 1.0, 1.0])
        np.testing.assert_allclose(recovered, points)

    def test_reference_structure_geometry_is_flipped_to_right_handed_for_meshes(self):
        slices = [make_slice(z, instance=i) for i, z in enumerate((0.0, 2.0, 4.0))]
        geometry = structure._build_geometry(slices)
        assert np.linalg.det(geometry["vdb_basis"]) < 0

        mesh_geometry, mirrored = structure._right_handed_mesh_geometry(None, geometry)
        assert mirrored is True
        assert np.linalg.det(mesh_geometry["vdb_basis"]) > 0
        # Volume placement geometry is left untouched.
        assert np.linalg.det(geometry["vdb_basis"]) < 0

    def test_isodose_mirrors_mesh_and_scale_under_negative_det_dose(self, monkeypatch):
        points, quads = self._unit_cube()
        captured_meshes = []
        created_objects = []

        class FakeMesh:
            def __init__(self, name, pts, qds):
                self.name = name
                self.points = pts
                self.quads = qds
                self.materials = []

        class FakeObj:
            def __init__(self, name, data):
                self.name = name
                self.data = data
                self.parent = None
                self.scale = (1.0, 1.0, 1.0)
                self._props = {}

            def __setitem__(self, key, value):
                self._props[key] = value

        class FakeCollection:
            def __init__(self, name):
                self.name = name
                self.objects = SimpleNamespace(link=lambda obj: None)

        monkeypatch.setattr(
            isodose, "read_volume_array", lambda _obj: (np.ones((2, 2, 2), dtype=np.float32), np.ones(3))
        )
        monkeypatch.setattr(isodose, "extract_surface", lambda *_a: (points.copy(), quads.copy()))
        monkeypatch.setattr(
            isodose,
            "new_mesh",
            lambda name, pts, qds: captured_meshes.append(FakeMesh(name, pts, qds)) or captured_meshes[-1],
        )
        monkeypatch.setattr(isodose, "surface_material", lambda name, rgba: SimpleNamespace(name=name))
        monkeypatch.setattr(
            bpy.data,
            "objects",
            SimpleNamespace(new=lambda name, data: created_objects.append(FakeObj(name, data)) or created_objects[-1]),
            raising=False,
        )
        monkeypatch.setattr(
            bpy.data,
            "collections",
            SimpleNamespace(new=FakeCollection),
            raising=False,
        )
        monkeypatch.setattr(
            bpy.context,
            "scene",
            SimpleNamespace(collection=SimpleNamespace(children=SimpleNamespace(link=lambda _c: None))),
            raising=False,
        )
        monkeypatch.setattr(
            bpy.context, "view_layer", SimpleNamespace(update=lambda: None), raising=False
        )

        # Standard ascending transverse dose transform has determinant -1.
        dose_mat = Matrix(
            ((0, 0, 1, 0), (0, 1, 0, 0), (1, 0, 0, 0), (0, 0, 0, 1))
        )
        dose_obj = SimpleNamespace(
            name="dose",
            matrix_world=dose_mat,
            get=lambda k, d=None: {"medblend_dose_max": 60.0, "medblend_dose_units": "GY"}.get(k, d),
        )

        isodose.create_isodoses(dose_obj, [50.0], legend=False)
        assert len(created_objects) == 1
        iso_obj = created_objects[0]
        assert iso_obj.scale == (-1.0, 1.0, 1.0)
        assert surfaces.enclosed_volume(iso_obj.data.points, iso_obj.data.quads) == pytest.approx(1.0)
        # Combined world matrix has positive determinant and preserves vertex positions.
        scale_mat = Matrix(((-1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1)))
        world = dose_mat @ scale_mat
        assert world.determinant() > 0


# ---------------------------------------------------------------------------
# 2. Folder picker operators prefer highlighted subfolder over parent dir
# ---------------------------------------------------------------------------


class TestFolderPickers:
    def test_select_vdb_temp_dir_prefers_highlighted_subfolder(self, tmp_path):
        sub = tmp_path / "custom_vdb"
        sub.mkdir()
        prefs = SimpleNamespace(vdb_temp_dir="")
        addon = SimpleNamespace(preferences=prefs)
        context = SimpleNamespace(
            preferences=SimpleNamespace(addons=SimpleNamespace(get=lambda _n: addon))
        )

        op = MedBlend.MEDBLEND_OT_Select_Vdb_Temp_Dir()
        op.directory = str(tmp_path)
        op.filepath = str(sub)
        op.report = lambda *_a: None

        assert op.execute(context) == {"FINISHED"}
        assert prefs.vdb_temp_dir == str(sub)

    def test_load_study_prefers_highlighted_subfolder(self, tmp_path, monkeypatch):
        sub = tmp_path / "patient_study"
        sub.mkdir()
        calls = []
        monkeypatch.setattr(
            tool_operators.bpy,
            "ops",
            SimpleNamespace(
                medblend=SimpleNamespace(
                    import_study=lambda mode, **kw: calls.append((mode, kw)) or {"FINISHED"}
                )
            ),
            raising=False,
        )

        op = tool_operators.MEDBLEND_OT_Load_Study()
        op.directory = str(tmp_path)
        op.filepath = str(sub)
        op.report = lambda *_a: None

        assert op.execute(None) == {"FINISHED"}
        assert calls == [("EXEC_DEFAULT", {"directory": str(sub)})]


    def test_invalid_highlighted_folder_does_not_fall_back_to_parent(self, tmp_path, monkeypatch):
        prefs = SimpleNamespace(vdb_temp_dir="unchanged")
        addon = SimpleNamespace(preferences=prefs)
        context = SimpleNamespace(
            preferences=SimpleNamespace(addons=SimpleNamespace(get=lambda _n: addon))
        )
        calls = []
        monkeypatch.setattr(
            tool_operators.bpy, "ops",
            SimpleNamespace(medblend=SimpleNamespace(import_study=lambda *a, **kw: calls.append(kw))),
        )
        for op, ctx in (
            (MedBlend.MEDBLEND_OT_Select_Vdb_Temp_Dir(), context),
            (tool_operators.MEDBLEND_OT_Load_Study(), None),
        ):
            op.directory = str(tmp_path)
            op.filepath = str(tmp_path / "not_a_directory")
            op.report = lambda *_a: None
            assert op.execute(ctx) == {"CANCELLED"}
        assert prefs.vdb_temp_dir == "unchanged"
        assert not calls


# ---------------------------------------------------------------------------
# 4. Empty optional DICOM attributes in photon plans and fluence
# ---------------------------------------------------------------------------


class TestPhotonEmptyAttributes:
    def test_empty_rotation_direction_and_iso_and_table_pos_on_later_cps(self):
        jaw = _ds(RTBeamLimitingDeviceType="ASYMX", NumberOfLeafJawPairs=1)
        tips = _ds(RTBeamLimitingDeviceType="ASYMX", LeafJawPositions=[-50, 50])
        cp0 = _ds(
            ControlPointIndex=0,
            IsocenterPosition=[1, 2, 3],
            GantryAngle=0,
            GantryRotationDirection="CW",
            BeamLimitingDeviceAngle=0,
            PatientSupportAngle=0,
            BeamLimitingDevicePositionSequence=[tips],
        )
        cp1 = _ds(
            ControlPointIndex=1,
            IsocenterPosition="",
            GantryAngle=30,
            GantryRotationDirection="",
            BeamLimitingDeviceAngle="",
            PatientSupportAngle="",
            TableTopVerticalPosition=100.0,
        )
        cp2 = _ds(
            ControlPointIndex=2,
            IsocenterPosition=[],
            GantryAngle=60,
            GantryRotationDirection=None,
            TableTopVerticalPosition=100.0,
        )
        beam = _ds(
            NumberOfControlPoints=None,
            BeamLimitingDeviceSequence=[jaw],
            ControlPointSequence=[cp0, cp1, cp2],
        )
        devices = photon_plan._devices(beam, [])
        points = photon_plan._control_points(beam, devices)
        assert [p.angles[0] for p in points] == [0.0, 30.0, 60.0]
        assert all(p.isocentre == (1.0, 2.0, 3.0) for p in points)

    def test_setup_handles_empty_patient_position_and_string_reference(self):
        plan = _ds(PatientSetupSequence=[_ds(PatientSetupNumber=1, PatientPosition=None)])
        warnings = []
        assert photon_plan._setup(plan, _ds(ReferencedPatientSetupNumber="1"), warnings) == "HFS"
        assert warnings and "HFS assumed" in warnings[0]

    def test_fluence_treats_empty_primary_dosimeter_unit_as_mu(self):
        refs = [SimpleNamespace(ReferencedBeamNumber=1, BeamMeterset=50)]
        ds = SimpleNamespace(FractionGroupSequence=[SimpleNamespace(ReferencedBeamSequence=refs)])
        beams = [SimpleNamespace(BeamNumber=1, PrimaryDosimeterUnit="")]
        assert list(photon_fluence._beam_shares(ds, beams)) == [1.0]


# ---------------------------------------------------------------------------
# 5. build_fluence works without window_manager and nests cleanly in progress()
# ---------------------------------------------------------------------------


def test_build_fluence_survives_missing_window_manager_and_preserves_outer_progress(
    monkeypatch, tmp_path
):
    from MedBlend.photon_plan import ControlPoint, Device

    devices = {
        "MLCX": Device("MLCX", 1, (-10, 10), 0.0005, 0.05),
        "ASYMY": Device("ASYMY", 1, (), 0.0004, 0.06),
    }
    points = [
        ControlPoint((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), {"MLCX": (-5.0, 5.0), "ASYMY": (-5.0, 5.0)}),
        ControlPoint((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), {"MLCX": (-5.0, 5.0), "ASYMY": (-5.0, 5.0)}),
    ]
    source = SimpleNamespace(
        BeamNumber=1,
        SourceAxisDistance=100,
        ControlPointSequence=[
            SimpleNamespace(CumulativeMetersetWeight=0),
            SimpleNamespace(CumulativeMetersetWeight=1),
        ],
        FinalCumulativeMetersetWeight=1,
    )
    ds = SimpleNamespace()
    plan_col = SimpleNamespace(children=SimpleNamespace(link=lambda _c: None))

    class FakeObj(dict):
        def __init__(self, name):
            super().__init__()
            self.data = SimpleNamespace(materials=[])
            self.users_collection = []
            self.name = name
            self.parent = None
            self.location = None

    def _fake_write(_values, _spacing, name, on_error=None):
        path = tmp_path / name
        path.write_bytes(b"x")
        return path, FakeObj(name)

    monkeypatch.setattr(photon_fluence, "write_vdb_volume", _fake_write)
    monkeypatch.setattr(photon_fluence, "_configure_material", lambda _m: None)
    monkeypatch.setattr(photon_fluence, "_curve", lambda *_a, **_k: None)
    monkeypatch.setattr(
        bpy.data,
        "collections",
        SimpleNamespace(
            new=lambda name: SimpleNamespace(name=name, objects=SimpleNamespace(link=lambda _o: None)),
            remove=lambda _c: None,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        bpy.data,
        "materials",
        SimpleNamespace(new=lambda name: SimpleNamespace(name=name), remove=lambda _m: None),
        raising=False,
    )
    monkeypatch.setattr(bpy.context, "window_manager", None, raising=False)

    # Must not raise AttributeError when window_manager is None.
    photon_fluence.build_fluence(
        ds, [source], [("Beam 1", devices, points, "HFS")], plan_col, None, None, 1, 5, 5.0, 2
    )

    # Nested inside an outer progress() task, the outer progress_end must only fire at the end.
    events = []
    wm = SimpleNamespace(
        progress_begin=lambda *a: events.append("begin"),
        progress_update=lambda v: events.append(("update", v)),
        progress_end=lambda: events.append("end"),
    )
    monkeypatch.setattr(bpy.context, "window_manager", wm, raising=False)
    with progress.progress(2) as outer:
        outer(0)
        photon_fluence.build_fluence(
            ds, [source], [("Beam 1", devices, points, "HFS")], plan_col, None, None, 1, 5, 5.0, 2
        )
        assert "end" not in events
    assert events[-1] == "end"


# ---------------------------------------------------------------------------
# 6. surface_material exact logical name matching (no prefix collision)
# ---------------------------------------------------------------------------


def test_surface_material_does_not_collide_on_name_prefixes(monkeypatch):
    class FakeMat(dict):
        def __init__(self, name):
            super().__init__()
            self.name = name
            self.diffuse_color = (0, 0, 0, 1)
            self.node_tree = SimpleNamespace(
                nodes=SimpleNamespace(
                    clear=lambda: None,
                    new=lambda kind: SimpleNamespace(
                        location=(0, 0),
                        inputs={
                            "Base Color": SimpleNamespace(default_value=None),
                            "Alpha": SimpleNamespace(default_value=None),
                            "Roughness": SimpleNamespace(default_value=None),
                            "Surface": object(),
                        },
                        outputs={"BSDF": object()},
                    ),
                ),
                links=SimpleNamespace(new=lambda *_a: None),
            )

    class MatList(list):
        def new(self, name):
            mat = FakeMat(name)
            self.append(mat)
            return mat

    mats = MatList()
    monkeypatch.setattr(bpy.data, "materials", mats, raising=False)

    red = (1.0, 0.0, 0.0, 1.0)
    ptv_boost = surfaces.surface_material("MedBlend Surface - PTV_Boost", red)
    ptv = surfaces.surface_material("MedBlend Surface - PTV", red)
    ptv_again = surfaces.surface_material("MedBlend Surface - PTV", red)

    assert ptv is not ptv_boost
    assert ptv_again is ptv
    assert len(mats) == 2


# ---------------------------------------------------------------------------
# 7 & 13 & 14c. Slice plane rollback, index clamping, and dose ordering
# ---------------------------------------------------------------------------


class TestSlicePlanesFixes:
    def test_create_slice_planes_rolls_back_all_datablocks_on_error(self, monkeypatch):
        created = {"collections": [], "meshes": [], "images": [], "materials": [], "objects": []}

        class Store(list):
            def __init__(self, bucket):
                super().__init__()
                self._bucket = bucket

            def new(self, name, *_a, **_k):
                item = SimpleNamespace(
                    name=name,
                    materials=[],
                    from_pydata=lambda *_a: None,
                    uv_layers=SimpleNamespace(
                        new=lambda **_k: SimpleNamespace(
                            data=SimpleNamespace(foreach_set=lambda *_a: None)
                        )
                    ),
                    objects=SimpleNamespace(link=lambda _o: None),
                    node_tree=SimpleNamespace(
                        nodes=SimpleNamespace(
                            clear=lambda: None,
                            new=lambda _k: SimpleNamespace(
                                location=(0, 0),
                                inputs={"Color": object(), "Surface": object()},
                                outputs={"Color": object(), "Emission": object()},
                            ),
                        ),
                        links=SimpleNamespace(new=lambda *_a: None),
                    ),
                    medblend_slice=SimpleNamespace(
                        setting_up=False,
                        image_object=None,
                        dose_object=None,
                        image=None,
                        axis=0,
                        index=0,
                        center=0.0,
                        width=1.0,
                    ),
                )
                self.append(item)
                created[self._bucket].append(item)
                return item

            def remove(self, item, **_k):
                self.remove_item(item)

            def remove_item(self, item):
                list.remove(self, item)

        stores = {key: Store(key) for key in created}
        for key, store in stores.items():
            monkeypatch.setattr(bpy.data, key, store, raising=False)
        monkeypatch.setattr(
            bpy.context,
            "scene",
            SimpleNamespace(collection=SimpleNamespace(children=SimpleNamespace(link=lambda _c: None))),
            raising=False,
        )
        monkeypatch.setattr(
            slice_planes,
            "read_volume_array",
            lambda _obj: (np.zeros((4, 4, 4), dtype=np.float32), np.ones(3)),
        )
        monkeypatch.setattr(
            slice_planes, "update_plane", lambda _obj: (_ for _ in ()).throw(RuntimeError("singular"))
        )

        image_obj = SimpleNamespace(name="CT", get=lambda k, d=None: d)
        with pytest.raises(RuntimeError, match="singular"):
            slice_planes.create_slice_planes(image_obj, [slice_planes.AXIAL])

        for key, store in stores.items():
            assert len(store) == 0, f"leaked {key}: {store}"

    def test_slice_material_construction_failure_removes_partial_datablock(self, monkeypatch):
        class MaterialStore(list):
            def new(self, name):
                def fail():
                    raise RuntimeError("could not configure nodes")
                material = SimpleNamespace(
                    name=name, node_tree=SimpleNamespace(
                        nodes=SimpleNamespace(clear=fail), links=SimpleNamespace()
                    )
                )
                self.append(material)
                return material

        materials = MaterialStore()
        monkeypatch.setattr(bpy.data, "materials", materials)
        with pytest.raises(RuntimeError, match="could not configure nodes"):
            slice_planes._slice_material("Axial slice", object())
        assert not materials

    def test_update_plane_clamps_out_of_range_settings_index(self, monkeypatch):
        array = np.zeros((5, 4, 4), dtype=np.float32)
        monkeypatch.setattr(slice_planes, "read_volume_array", lambda _obj: (array, np.array([2.0, 1.0, 1.0])))
        monkeypatch.setattr(bpy.context, "view_layer", SimpleNamespace(update=lambda: None), raising=False)

        settings = SimpleNamespace(
            setting_up=False,
            image_object=SimpleNamespace(),
            dose_object=None,
            image=SimpleNamespace(
                pixels=SimpleNamespace(foreach_set=lambda _v: None),
                update=lambda: None,
                pack=lambda: None,
            ),
            axis=0,
            index=999,
            center=0.0,
            width=1.0,
            show_dose=False,
        )
        obj = SimpleNamespace(medblend_slice=settings, location=[0.0, 0.0, 0.0])

        slice_planes.update_plane(obj)
        assert settings.index == 4
        assert obj.location[0] == pytest.approx(4 * 2.0 / 1000.0)

    def test_find_dose_for_uses_import_index_not_alphabetical_order(self, monkeypatch):
        def dose(name, index):
            return {
                "name": name,
                "medblend_dose_max": 50.0,
                "medblend_frame_of_reference_uid": "1.2.3",
                volume_utils.DOSE_IMPORT_INDEX_KEY: index,
            }

        # Alphabetical order puts dose_10 before dose_9, mimicking bpy.context.scene.objects.
        d10, d9 = dose("dose_10", 10), dose("dose_9", 9)
        monkeypatch.setattr(
            bpy.context, "scene", SimpleNamespace(objects=[d10, d9]), raising=False
        )
        image = {"medblend_frame_of_reference_uid": "1.2.3"}
        assert slice_planes.find_dose_for(image) is d10


# ---------------------------------------------------------------------------
# 8. UTF-8 byte truncation for datablock names & cleanup on copy error
# ---------------------------------------------------------------------------


class TestDatablockNameAndCleanup:
    def test_non_ascii_names_stay_within_63_utf8_bytes(self):
        long_unicode = "Structure Material - " + ("日本語構造" * 10)
        variant = node_groups._variant_name(long_unicode, 12)
        assert len(variant.encode("utf-8")) <= 63
        assert variant.endswith("_12")

        preset_cand = volume_materials._candidate_name("MedBlend - " + ("é" * 50), 3)
        assert len(preset_cand.encode("utf-8")) <= 63
        assert preset_cand.endswith("_3")

    def test_failed_windowed_material_copy_is_removed(self, monkeypatch):
        class Registry(dict):
            def remove(self, mat):
                self.pop(mat.name, None)

        registry = Registry()

        class FakeMat:
            def __init__(self, name):
                self._name = name
                self.node_tree = SimpleNamespace(
                    nodes=[
                        SimpleNamespace(
                            inputs={
                                "Min HU": SimpleNamespace(default_value=0.0, is_linked=False),
                                "Max HU": SimpleNamespace(default_value=1.0, is_linked=False),
                            }
                        )
                    ]
                )

            @property
            def name(self):
                return self._name

            @name.setter
            def name(self, value):
                registry.pop(self._name, None)
                self._name = value
                registry[value] = self

            def copy(self):
                clone = FakeMat(f"{self.name}.001")
                registry[clone.name] = clone
                return clone

            def __setitem__(self, _k, _v):
                raise RuntimeError("boom")

        base = FakeMat("Image Material")
        registry[base.name] = base
        monkeypatch.setattr(bpy.data, "materials", registry, raising=False)

        result = node_groups._windowed_material(base, "Image Material", (-1000.0, 3000.0))
        assert result is base
        assert list(registry.keys()) == ["Image Material"]


# ---------------------------------------------------------------------------
# 9. MEDBLEND_OT_Choose_Structures rejects non-RTSTRUCT files without pixels
# ---------------------------------------------------------------------------


def test_choose_structures_rejects_non_rtstruct_without_reading_pixels(tmp_path, monkeypatch):
    ct_path = write_slice(tmp_path, make_slice(0.0), "ct.dcm")
    read_kwargs = []
    real_read = tool_operators.pydicom.dcmread

    def spy_read(*args, **kwargs):
        read_kwargs.append(kwargs)
        return real_read(*args, **kwargs)

    monkeypatch.setattr(tool_operators.pydicom, "dcmread", spy_read)
    op = tool_operators.MEDBLEND_OT_Choose_Structures()
    op.filepath = str(ct_path)
    reports = []
    op.report = lambda level, msg: reports.append((level, msg))

    assert op.invoke(SimpleNamespace(), None) == {"CANCELLED"}
    assert read_kwargs and read_kwargs[0].get("stop_before_pixels") is True
    assert reports and "not an RT Structure Set" in reports[0][1]


# ---------------------------------------------------------------------------
# 10. vdb_cleanup.delete_vdbs resolves symlinks and guards orphan removal
# ---------------------------------------------------------------------------


def test_delete_vdbs_resolves_symlinks_and_only_removes_deleted_orphans(tmp_path, monkeypatch):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    f1 = real_dir / "a.vdb"
    f2 = real_dir / "b.vdb"
    f1.write_bytes(b"1234")
    f2.write_bytes(b"56789")

    class FakeVol(dict):
        def __init__(self, filepath):
            super().__init__({volume_utils.GENERATED_VDB_KEY: True})
            self.users = 0
            self.filepath = str(filepath)
            self.library = None

    vol_a, vol_b = FakeVol(f1), FakeVol(f2)
    volumes = [vol_a, vol_b]

    class VolList(list):
        def remove(self, item):
            super().remove(item)

    vol_store = VolList(volumes)
    monkeypatch.setattr(bpy.data, "volumes", vol_store, raising=False)
    monkeypatch.setattr(vdb_cleanup, "find_unused_vdbs", lambda: [f1.resolve(), f2.resolve()])

    # Empty list must not remove orphan datablocks.
    assert vdb_cleanup.delete_vdbs([]) == (0, 0, [])
    assert len(vol_store) == 2

    # Symlink path for f1 deletes f1 and only removes vol_a.
    count, freed, errors = vdb_cleanup.delete_vdbs([str(link_dir / "a.vdb")])
    assert (count, freed, errors) == (1, 4, [])
    assert not f1.exists() and f2.exists()
    assert vol_store == [vol_b]


# ---------------------------------------------------------------------------
# 11. read_volume_array forwards library to bpy.path.abspath
# ---------------------------------------------------------------------------


def test_read_volume_array_passes_library_to_abspath(tmp_path, monkeypatch):
    vdb_path = tmp_path / "linked.vdb"
    vdb_path.write_bytes(b"fake")
    seen_library = []
    fake_lib = SimpleNamespace(filepath="/libs/source.blend")

    def fake_abspath(value, start=None, library=None):
        seen_library.append(library)
        return str(vdb_path)

    class FakeGrid:
        transform = SimpleNamespace(voxelSize=lambda: (0.001, 0.001, 0.001))

        def copyToArray(self, arr):
            arr.fill(1.0)

    monkeypatch.setattr(bpy.path, "abspath", fake_abspath)
    monkeypatch.setattr(
        volume_utils,
        "_import_openvdb_module",
        lambda: SimpleNamespace(read=lambda _p, _n: FakeGrid()),
    )
    volume_utils._array_cache.clear()

    obj = SimpleNamespace(
        name="Linked",
        data=SimpleNamespace(filepath="//linked.vdb", library=fake_lib),
        get=lambda k, d=None: [2, 2, 2] if k == volume_utils.GRID_SHAPE_KEY else d,
    )
    arr, spacing = volume_utils.read_volume_array(obj)
    assert seen_library == [fake_lib]
    assert arr.shape == (2, 2, 2) and np.allclose(spacing, [1.0, 1.0, 1.0])


# ---------------------------------------------------------------------------
# 12. SOPInstanceUID=None does not drop subsequent slices
# ---------------------------------------------------------------------------


def test_none_sop_instance_uid_does_not_deduplicate_distinct_slices(tmp_path, monkeypatch):
    files = [tmp_path / "s1.dcm", tmp_path / "s2.dcm"]
    for f in files:
        f.write_bytes(b"x")

    headers = {
        files[0]: SimpleNamespace(
            Modality="CT",
            SeriesInstanceUID="1.2.3",
            SOPInstanceUID=None,
            ImagePositionPatient=[0.0, 0.0, 0.0],
            ImageOrientationPatient=[1, 0, 0, 0, 1, 0],
        ),
        files[1]: SimpleNamespace(
            Modality="CT",
            SeriesInstanceUID="1.2.3",
            SOPInstanceUID=None,
            ImagePositionPatient=[0.0, 0.0, 2.0],
            ImageOrientationPatient=[1, 0, 0, 0, 1, 0],
        ),
    }

    monkeypatch.setattr(dicom_util.pydicom, "dcmread", lambda p, **_k: headers[Path(p)])
    monkeypatch.setattr(structure.pydicom, "dcmread", lambda p, **_k: headers[Path(p)])

    loaded_ct = dicom_util.load_dicom_series(tmp_path, "1.2.3", files)
    assert len(loaded_ct) == 2

    ref_slices = structure._load_reference_image_slices(tmp_path, _ds(Modality="RTSTRUCT"), files)
    assert len(ref_slices) == 2


# ---------------------------------------------------------------------------
# 14a. load_ct_series catches ValueError from image_intensity_range
# ---------------------------------------------------------------------------


def test_load_ct_series_reports_non_finite_suv_overflow(tmp_path, monkeypatch):
    ct_path = write_slice(tmp_path, make_slice(0.0), "pet.dcm")
    messages = []
    monkeypatch.setattr(
        ct.pydicom,
        "dcmread",
        lambda *_a, **_k: _ds(Modality="PT", SeriesInstanceUID="1.2.3"),
    )
    monkeypatch.setattr(ct, "load_dicom_series", lambda *_a, **_k: [_ds(Modality="PT")])
    monkeypatch.setattr(ct, "select_volume", lambda imgs: (imgs, 1))
    monkeypatch.setattr(ct, "sort_slices_spatially", lambda imgs: imgs)
    monkeypatch.setattr(
        ct,
        "extract_dicom_data",
        lambda _imgs: (
            np.full((1, 2, 2), 1e38, dtype=np.float32),
            (1.0, 1.0),
            [[0.0, 0.0, 0.0]],
            1.0,
            [0.0, 0.0, 0.0],
            [1, 0, 0, 0, 1, 0],
        ),
    )
    monkeypatch.setattr(ct, "suv_scaling", lambda _imgs: (1e10, "SUVbw"))
    monkeypatch.setattr(ct, "show_message_box", lambda msg, *_a: messages.append(msg))

    with np.errstate(over="ignore"):
        assert ct.load_ct_series(ct_path) is False
    assert messages and "non-finite" in messages[0]
