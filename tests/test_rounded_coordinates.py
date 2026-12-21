"""Regressions for rounded DICOM coordinates, dose direction and spot metersets."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from pydicom.dataset import Dataset

from MedBlend import plan
from MedBlend.dicom_util import extract_dicom_data, image_orientation_axes, uniform_step
from MedBlend.dose import dose_slice_direction
from MedBlend.structure import _build_geometry, _build_geometry_from_contours, iter_roi_masks
from helpers import make_slice
from test_proton_spot_display import FakeMesh, FakePlanObject, make_beam


def contours_at(positions):
    """A structure set holding one square per z position."""

    roi_contour = Dataset()
    roi_contour.ReferencedROINumber = 1
    roi_contour.ContourSequence = []
    for z in positions:
        contour = Dataset()
        contour.ContourGeometricType = "CLOSED_PLANAR"
        contour.ContourData = [2, 2, z, 8, 2, z, 8, 8, z, 2, 8, z]
        roi_contour.ContourSequence.append(contour)
    roi = Dataset()
    roi.ROINumber = 1
    roi.ROIName = "PTV"
    structure = Dataset()
    structure.StructureSetROISequence = [roi]
    structure.ROIContourSequence = [roi_contour]
    return structure


ROUNDED_STACKS = pytest.mark.parametrize(
    ("start", "spacing", "image_decimals", "contour_decimals"),
    [
        (0.0, 2 / 3, 3, 3),
        (0.0, 0.625, 3, 2),
        (-100.123, 1.5, 3, 2),
        (-100.123, 1.5, 3, 1),
        (0.0, 0.625, 2, 2),
    ],
)


@ROUNDED_STACKS
def test_rounded_contours_all_reach_their_own_slice(
    start, spacing, image_decimals, contour_decimals
):
    true_z = start + spacing * np.arange(300)
    slices = [
        make_slice(round(float(z), image_decimals), rows=16, cols=16, instance=i)
        for i, z in enumerate(true_z)
    ]
    structure = contours_at([round(float(z), contour_decimals) for z in true_z])

    _, mask, _, skipped = next(iter_roi_masks(structure, _build_geometry(slices)))

    assert skipped == 0
    assert mask.any(axis=(1, 2)).all()


@pytest.mark.parametrize("spacing", [2 / 3, 0.625, 1.25])
def test_contour_only_grid_accepts_rounded_planes(spacing):
    structure = contours_at([round(float(z), 2) for z in spacing * np.arange(300)])
    geometry = _build_geometry_from_contours(structure)
    assert geometry["num_slices"] == 300
    assert geometry["spacing"][0] == pytest.approx(spacing, abs=1e-4)
    _, mask, _, skipped = next(iter_roi_masks(structure, geometry))
    assert skipped == 0 and mask.any(axis=(1, 2)).all()


@pytest.mark.parametrize("offset", [0.2, 1.0, 1.5])
def test_contour_between_slices_is_still_skipped(offset):
    slices = [make_slice(3.0 * i, rows=16, cols=16, instance=i) for i in range(4)]
    _, mask, _, skipped = next(
        iter_roi_masks(contours_at([0.0, 3.0 + offset]), _build_geometry(slices))
    )
    assert skipped == 1
    assert np.flatnonzero(mask.any(axis=(1, 2))).tolist() == [0]


@pytest.mark.parametrize("builder", [extract_dicom_data, _build_geometry])
@pytest.mark.parametrize(("position_decimals", "axis_decimals"), [(3, 6), (2, 6), (6, 4)])
def test_rounded_oblique_stacks_are_accepted(builder, position_decimals, axis_decimals):
    rng = np.random.default_rng(0)
    for _ in range(25):
        axes, _ = np.linalg.qr(rng.normal(size=(3, 3)))
        row, col = axes[:, 0], axes[:, 1]
        normal = np.cross(row, col)
        slices = []
        for i in range(40):
            ds = make_slice(0, instance=i)
            position = np.array([-90, -100, 20]) + i * 3.3 * normal
            ds.ImagePositionPatient = np.round(position, position_decimals).tolist()
            ds.ImageOrientationPatient = np.round([*row, *col], axis_decimals).tolist()
            slices.append(ds)
        builder(slices)


def test_rounded_axes_are_returned_orthonormal():
    axes = np.column_stack(image_orientation_axes([0.7072, 0.7071, 0, -0.7071, 0.7070, 0.0002]))
    np.testing.assert_allclose(axes.T @ axes, np.eye(3), atol=1e-12)


@pytest.mark.parametrize(
    "positions",
    [
        [0, 3, 6, 12],
        [0, 3, 6.2, 9],
        # Each step is close to the last, but the stack bends away from a line.
        np.cumsum(np.linspace(1.0, 1.05, 40)),
        [0, 0.02, 0.045, 0.06],
    ],
)
def test_genuinely_uneven_positions_are_still_rejected(positions):
    assert uniform_step(positions) is None


@pytest.mark.parametrize(
    ("normal_z", "origin_z", "offsets", "expected_z"),
    [
        (1, 50, [0, 3, 6], 1),
        (1, 50, [50, 53, 56], 1),
        (1, 50, [50, 47, 44], -1),
        (-1, 50, [0, -3, -6], 1),
        (-1, 50, [0, 3, 6], -1),
        (-1, 50, [50, 53, 56], 1),
        (-1, 50, [50, 47, 44], -1),
        (-1, -50, [-50, -47, -44], 1),
        # Offsets unrelated to the image position keep the relative reading.
        (-1, 50, [10, 13, 16], -1),
    ],
)
def test_dose_planes_step_the_right_way(normal_z, origin_z, offsets, expected_z):
    ds = Dataset()
    ds.ImagePositionPatient = [0, 0, origin_z]
    ds.GridFrameOffsetVector = offsets
    direction = dose_slice_direction(ds, [0, 0, normal_z], offsets[1] - offsets[0])
    np.testing.assert_allclose(direction, [0, 0, expected_z])


def test_oblique_dose_offsets_follow_the_normal():
    ds = Dataset()
    ds.ImagePositionPatient = [0, 0, 50]
    ds.GridFrameOffsetVector = [50, 53]
    np.testing.assert_allclose(dose_slice_direction(ds, [0, 0.6, -0.8], 3), [0, 0.6, -0.8])


def ion_plan(metersets, finals):
    ds = Dataset()
    ds.Modality = "RTPLAN"
    ds.SOPClassUID = plan.RT_ION_PLAN_STORAGE_UID
    ds.IonBeamSequence = []
    group = Dataset()
    group.ReferencedBeamSequence = []
    for number, (meterset, final) in enumerate(zip(metersets, finals, strict=True), 1):
        beam = make_beam(number, [final * 0.25, final * 0.75])
        beam.FinalCumulativeMetersetWeight = final
        ds.IonBeamSequence.append(beam)
        reference = Dataset()
        reference.ReferencedBeamNumber = number
        reference.BeamMeterset = meterset
        group.ReferencedBeamSequence.append(reference)
    ds.FractionGroupSequence = [group]
    return ds


@pytest.fixture
def load_spots(monkeypatch, tmp_path):
    def load(ds):
        meshes, windows, messages = [], [], []
        monkeypatch.setattr(plan.pydicom, "dcmread", lambda _path: ds)
        monkeypatch.setattr(
            plan.bpy, "data", SimpleNamespace(meshes=SimpleNamespace(new=FakeMesh)), raising=False
        )

        def create(mesh, _name):
            meshes.append(mesh)
            return FakePlanObject()

        monkeypatch.setattr(plan, "create_object", create)
        monkeypatch.setattr(plan, "find_ct_anchor", lambda _uid: None)
        monkeypatch.setattr(plan, "show_message_box", lambda *a, **k: messages.append(a[0]))
        monkeypatch.setattr(
            plan, "apply_proton_spots_geo_nodes", lambda **kw: windows.append(kw["weight_range"])
        )
        assert plan.load_proton_plan(tmp_path / "plan.dcm")
        return [mesh.attributes["spot_weight"].values for mesh in meshes], windows, messages

    return load


def test_spot_weights_are_scaled_to_each_beams_meterset(load_spots):
    weights, windows, messages = load_spots(ion_plan([100, 200], [1, 100]))
    assert weights[0] == pytest.approx([25, 75])
    assert weights[1] == pytest.approx([50, 150])
    assert windows == [pytest.approx((0, 150))] * 2
    assert "not comparable" not in " ".join(messages)


def test_unusable_metersets_leave_every_beam_unscaled_and_warn(load_spots):
    missing = ion_plan([100, 200], [1, 100])
    del missing.FractionGroupSequence[0].ReferencedBeamSequence[1].BeamMeterset
    conflicting = ion_plan([100, 200], [1, 100])
    conflicting.FractionGroupSequence.append(deepcopy(conflicting.FractionGroupSequence[0]))
    conflicting.FractionGroupSequence[1].ReferencedBeamSequence[0].BeamMeterset = 50
    units = ion_plan([100, 200], [1, 100])
    units.IonBeamSequence[0].PrimaryDosimeterUnit = "NP"
    for ds in (missing, conflicting, units, ion_plan([0, 200], [1, 100])):
        weights, _, messages = load_spots(ds)
        assert weights == [[0.25, 0.75], [25, 75]]
        assert "not comparable between beams" in messages[0]
