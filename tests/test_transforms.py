"""Tests for patient-space placement and CT co-registration maths."""

from __future__ import annotations

import bpy
import numpy as np
import pytest
from mathutils import Matrix

from MedBlend.volume_utils import (
    CT_IMPORT_INDEX_KEY,
    _link_object_to_context_collection,
    _sanitize_filename,
    _unique_path,
    align_object_to_ct_frame,
    ct_patient_to_world,
    find_ct_anchor,
    next_ct_import_index,
    set_object_patient_transform,
)


class FakeObject:
    """Stand-in for bpy.types.Object with custom properties and a transform."""

    def __init__(self, **properties):
        self._properties = dict(properties)
        self.matrix_world = Matrix()

    def get(self, key, default=None):
        return self._properties.get(key, default)

    def __getitem__(self, key):
        return self._properties[key]

    def __setitem__(self, key, value):
        self._properties[key] = value


def apply(matrix: Matrix, vector) -> np.ndarray:
    """Apply a 4x4 mathutils-style matrix to a 3-vector."""

    rows = matrix.rows
    point = [float(vector[0]), float(vector[1]), float(vector[2]), 1.0]
    return np.asarray([sum(rows[i][j] * point[j] for j in range(4)) for i in range(3)])


# Axial CT: 3 mm slices, 1 mm rows, 2 mm columns, anchored away from origin.
CT_ORIGIN = np.asarray([10.0, 20.0, 300.0])
CT_SPACING = np.asarray([3.0, 1.0, 2.0])  # (slice, row, col)
CT_BASIS = np.column_stack(
    (
        np.asarray([0.0, 0.0, -1.0]) * CT_SPACING[0],  # slice axis
        np.asarray([0.0, 1.0, 0.0]) * CT_SPACING[1],  # row axis
        np.asarray([1.0, 0.0, 0.0]) * CT_SPACING[2],  # col axis
    )
)


def make_ct_object(frame_uid: str = "1.2.840.frame") -> FakeObject:
    ct = FakeObject(
        medblend_is_ct=True,
        medblend_frame_of_reference_uid=frame_uid,
        medblend_ct_origin_mm=[float(v) for v in CT_ORIGIN],
        medblend_ct_basis_mm=[float(v) for v in CT_BASIS.reshape(-1)],
        medblend_ct_spacing_mm=[float(v) for v in CT_SPACING],
    )
    set_object_patient_transform(
        ct,
        CT_ORIGIN,
        np.asarray([0.0, 0.0, -1.0]),
        np.asarray([0.0, 1.0, 0.0]),
        np.asarray([1.0, 0.0, 0.0]),
    )
    return ct


class TestSetObjectPatientTransform:
    def test_maps_voxel_indices_to_patient_millimetres(self):
        ct = make_ct_object()
        for index in [(0, 0, 0), (2, 5, 7), (4, 1, 3)]:
            # The VDB grid already bakes spacing into its local coordinates.
            local = np.asarray(index, dtype=float) * CT_SPACING / 1000.0
            patient = CT_ORIGIN + CT_BASIS @ np.asarray(index, dtype=float)
            assert np.allclose(apply(ct.matrix_world, local), patient / 1000.0)

    def test_millimetres_are_converted_to_metres(self):
        obj = FakeObject()
        set_object_patient_transform(obj, [1000.0, -2000.0, 500.0], [1, 0, 0], [0, 1, 0], [0, 0, 1])
        assert obj.matrix_world.translation == pytest.approx((1.0, -2.0, 0.5))


class TestAlignObjectToCtFrame:
    def _dose_setup(self):
        dose_origin = np.asarray([-40.0, 5.0, 280.0])
        dose_spacing = np.asarray([5.0, 2.5, 2.5])  # (slice, row, col)
        dose_basis = np.column_stack(
            (
                np.asarray([0.0, 0.0, 1.0]) * dose_spacing[0],
                np.asarray([0.0, 1.0, 0.0]) * dose_spacing[1],
                np.asarray([1.0, 0.0, 0.0]) * dose_spacing[2],
            )
        )
        return dose_origin, dose_spacing, dose_basis

    def test_dose_voxels_land_on_their_patient_position(self):
        ct = make_ct_object()
        dose = FakeObject()
        dose_origin, dose_spacing, dose_basis = self._dose_setup()

        assert align_object_to_ct_frame(dose, ct, dose_origin, dose_basis, dose_spacing)

        for index in [(0, 0, 0), (3, 4, 6), (1, 9, 2)]:
            local = np.asarray(index, dtype=float) * dose_spacing / 1000.0
            patient = dose_origin + dose_basis @ np.asarray(index, dtype=float)
            assert np.allclose(apply(dose.matrix_world, local), patient / 1000.0, atol=1e-9)

    def test_alignment_follows_a_moved_ct(self):
        ct = make_ct_object()
        # The user drags the CT 1 m along +X after importing it.
        ct.matrix_world = Matrix.Translation((1.0, 0.0, 0.0)) @ ct.matrix_world

        dose = FakeObject()
        dose_origin, dose_spacing, dose_basis = self._dose_setup()
        assert align_object_to_ct_frame(dose, ct, dose_origin, dose_basis, dose_spacing)

        patient = dose_origin + dose_basis @ np.asarray([2.0, 3.0, 4.0])
        local = np.asarray([2.0, 3.0, 4.0]) * dose_spacing / 1000.0
        expected = patient / 1000.0 + np.asarray([1.0, 0.0, 0.0])
        assert np.allclose(apply(dose.matrix_world, local), expected, atol=1e-9)

    def test_returns_false_without_ct_metadata(self):
        assert not align_object_to_ct_frame(FakeObject(), FakeObject(), [0, 0, 0], np.eye(3), [1, 1, 1])

    def test_returns_false_for_non_positive_spacing(self):
        ct = make_ct_object()
        dose_origin, _, dose_basis = self._dose_setup()
        assert not align_object_to_ct_frame(FakeObject(), ct, dose_origin, dose_basis, [0.0, 1.0, 1.0])


class TestCtPatientToWorld:
    def test_is_identity_for_a_ct_left_where_it_was_imported(self):
        ct = make_ct_object()
        matrix = ct_patient_to_world(ct)
        for point in ([0.0, 0.0, 0.0], [0.01, -0.2, 0.3]):
            assert np.allclose(apply(matrix, point), point, atol=1e-12)

    def test_follows_a_moved_and_rotated_ct(self):
        ct = make_ct_object()
        move = Matrix.Translation((1.0, 2.0, 0.0)) @ Matrix.Rotation(0.5, 4, "Z")
        ct.matrix_world = move @ ct.matrix_world
        point = [0.01, 0.02, 0.29]
        assert np.allclose(apply(ct_patient_to_world(ct), point), apply(move, point), atol=1e-12)

    def test_returns_none_without_ct_geometry(self):
        assert ct_patient_to_world(FakeObject(medblend_is_ct=True)) is None

    def test_returns_none_for_non_positive_spacing(self):
        ct = make_ct_object()
        ct["medblend_ct_spacing_mm"] = [0.0, 1.0, 1.0]
        assert ct_patient_to_world(ct) is None


class TestFindCtAnchor:
    def setup_method(self):
        self._saved = list(bpy.data.objects)
        bpy.data.objects.clear()

    def teardown_method(self):
        bpy.data.objects.clear()
        bpy.data.objects.extend(self._saved)

    def test_prefers_matching_frame_of_reference(self):
        other = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="other")
        wanted = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="wanted")
        bpy.data.objects.extend([other, wanted])
        assert find_ct_anchor("wanted") is wanted

    def test_no_match_for_frame_uid_returns_none(self):
        bpy.data.objects.append(FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a"))
        # Falling back to an unrelated CT would silently misregister the dose.
        assert find_ct_anchor("b") is None

    def test_blank_frame_uid_never_selects_a_ct(self):
        first = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a")
        second = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="b")
        bpy.data.objects.extend([first, second])
        assert find_ct_anchor("") is None

    def test_ignores_non_ct_objects(self):
        bpy.data.objects.append(FakeObject())
        assert find_ct_anchor("") is None

    def test_highest_import_index_wins_over_name_order(self):
        # bpy.data.objects is ordered by name, and "CT_10" sorts before "CT_9",
        # so name order is not import order once past nine imports.
        newest = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a", **{CT_IMPORT_INDEX_KEY: 10})
        older = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a", **{CT_IMPORT_INDEX_KEY: 9})
        bpy.data.objects.extend([newest, older])
        assert find_ct_anchor("a") is newest

    def test_indexed_ct_beats_an_untagged_one(self):
        untagged = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a")
        indexed = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a", **{CT_IMPORT_INDEX_KEY: 1})
        bpy.data.objects.extend([indexed, untagged])
        assert find_ct_anchor("a") is indexed

    def test_unreadable_index_does_not_raise(self):
        broken = FakeObject(medblend_is_ct=True, medblend_frame_of_reference_uid="a", **{CT_IMPORT_INDEX_KEY: "not a number"})
        bpy.data.objects.append(broken)
        assert find_ct_anchor("a") is broken


class TestCtImportIndex:
    @pytest.fixture(autouse=True)
    def _clear_objects(self):
        bpy.data.objects.clear()
        yield
        bpy.data.objects.clear()

    def test_first_import_starts_at_one(self):
        assert next_ct_import_index() == 1

    def test_index_increases_past_the_highest_present(self):
        bpy.data.objects.append(FakeObject(**{CT_IMPORT_INDEX_KEY: 4}))
        bpy.data.objects.append(FakeObject(**{CT_IMPORT_INDEX_KEY: 2}))
        assert next_ct_import_index() == 5

    def test_non_numeric_index_is_ignored(self):
        bpy.data.objects.append(FakeObject(**{CT_IMPORT_INDEX_KEY: "junk"}))
        assert next_ct_import_index() == 1


class TestLinkObjectToCollection:
    """Selecting the new object is a convenience and must never fail an import."""

    class _Collection:
        def __init__(self):
            self.linked = []
            self.objects = self

        def link(self, obj):
            self.linked.append(obj)

    class _UnselectableObject:
        def select_set(self, _value):
            raise RuntimeError("Object can't be selected because it is not in View Layer")

    def test_unselectable_object_is_still_linked(self, monkeypatch):
        collection = self._Collection()
        view_layer = type("_ViewLayer", (), {"objects": type("_Objs", (), {"active": None})()})()
        monkeypatch.setattr(
            bpy, "context", type("_Ctx", (), {"collection": collection, "view_layer": view_layer})()
        )

        obj = self._UnselectableObject()
        # A RuntimeError here used to escape write_vdb_volume, which then
        # re-imported the same file through the operator fallback.
        _link_object_to_context_collection(obj)
        assert collection.linked == [obj]


class TestTempPaths:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("PTV_70", "PTV_70"),
            ("Parotid (L)", "Parotid _L_"),
            ("../../etc/passwd", "_.._etc_passwd"),
            ("Bowel/Bag", "Bowel_Bag"),
            ("...", "volume"),
            ("", "volume"),
        ],
    )
    def test_roi_names_are_sanitised_into_filenames(self, raw, expected):
        # ROI names come from the planning system and may contain separators.
        assert _sanitize_filename(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("PTV 50.4.vdb", "PTV 50.4.vdb"),
            ("Bowel/Bag.vdb", "Bowel_Bag.vdb"),
            # Sanitising the whole name used to leave a file called "vdb" with
            # no extension, which Blender cannot recognise as a volume.
            ("....vdb", "volume.vdb"),
            ("   .vdb", "volume.vdb"),
        ],
    )
    def test_the_extension_always_survives_sanitising(self, raw, expected):
        assert _sanitize_filename(raw) == expected

    @pytest.mark.parametrize("reserved", ["CON", "con", "PRN", "AUX", "NUL", "COM1", "LPT9"])
    def test_windows_device_names_are_never_used_as_filenames(self, reserved):
        # Opening "CON.vdb" on Windows writes to the console, not to a file.
        result = _sanitize_filename(f"{reserved}.vdb")
        assert result.rpartition(".")[0].upper() not in {
            "CON", "PRN", "AUX", "NUL", "COM1", "LPT9",
        }
        assert result.endswith(".vdb")

    def test_long_roi_names_stay_within_the_filesystem_limit(self):
        result = _sanitize_filename("A" * 400 + ".vdb")
        assert len(result) < 255
        assert result.endswith(".vdb")

    def test_existing_files_are_never_overwritten(self, tmp_path):
        (tmp_path / "CT.vdb").write_text("first")
        (tmp_path / "CT_1.vdb").write_text("second")
        assert _unique_path(tmp_path, "CT.vdb").name == "CT_2.vdb"

    def test_free_name_is_used_as_is(self, tmp_path):
        assert _unique_path(tmp_path, "dose.vdb").name == "dose.vdb"


def test_ct_in_another_scene_is_not_an_alignment_anchor(monkeypatch):
    ct = make_ct_object("1.2.3")
    monkeypatch.setattr(bpy.data, "objects", [ct])
    monkeypatch.setattr(bpy.context.scene, "objects", [])
    assert find_ct_anchor("1.2.3") is None
