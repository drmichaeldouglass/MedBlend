"""Tests for multi-frame, PET, study, isodose, slice and progress logic."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from pydicom.dataset import Dataset

import bpy
import MedBlend
from MedBlend import isodose, photon_plan, progress, slice_planes, study, surfaces, ui_utils
from MedBlend import volume_materials, volume_utils
from MedBlend.multiframe import expand_frames, select_volume
from MedBlend.pet import suv_scaling
from MedBlend.structure import list_structures
from helpers import make_slice, write_slice


def ds(**fields):
    dataset = Dataset()
    for name, value in fields.items():
        setattr(dataset, name, value)
    return dataset


class TestMultiFrame:
    def _enhanced(self, echoes):
        return ds(
            Rows=2, Columns=2, Modality="MR", PixelSpacing=[9, 9],
            SharedFunctionalGroupsSequence=[ds(PixelMeasuresSequence=[ds(PixelSpacing=[1, 2])])],
            PerFrameFunctionalGroupsSequence=[
                ds(
                    PlanePositionSequence=[ds(ImagePositionPatient=[0, 0, z])],
                    MREchoSequence=[ds(EffectiveEchoTime=echo)],
                )
                for z, echo in echoes
            ],
        )

    def test_a_single_frame_image_is_passed_through(self):
        image = make_slice(0)
        assert expand_frames(image) == [image]
        assert select_volume([image, image]) == ([image, image], 1)

    def test_frame_values_override_shared_and_top_level_ones(self):
        frames = expand_frames(self._enhanced([(0, 1), (5, 1)]))
        assert [list(frame.ImagePositionPatient)[2] for frame in frames] == [0, 5]
        assert list(frames[0].PixelSpacing) == [1, 2]
        assert frames[1].Modality == "MR" and frames[1].InstanceNumber == 2
        assert getattr(frames[0], "RescaleSlope", None) is None

    def test_the_fullest_volume_is_selected(self):
        frames = expand_frames(self._enhanced([(0, 10), (0, 80), (5, 80)]))
        chosen, count = select_volume(frames)
        assert count == 2 and chosen == frames[1:]


class TestSuv:
    def _pet(self, **changes):
        fields = {
            "Units": "BQML", "DecayCorrection": "START", "PatientWeight": 70,
            "SeriesDate": "20260101", "SeriesTime": "110000",
            "AcquisitionDate": "20260101", "AcquisitionTime": "110000",
        }
        injection = {
            "RadionuclideTotalDose": 350e6, "RadionuclideHalfLife": 3600,
            "RadiopharmaceuticalStartTime": "100000",
        }
        for name, value in changes.items():
            (injection if name.startswith("Radio") else fields)[name] = value
        return ds(**fields, RadiopharmaceuticalInformationSequence=[ds(**injection)])

    def test_decay_from_injection_to_scan(self):
        factor, units = suv_scaling([self._pet()])
        assert units == "SUVbw" and factor == pytest.approx(70000 / 175e6)

    def test_admin_correction_needs_no_decay(self):
        assert suv_scaling([self._pet(DecayCorrection="ADMIN")])[0] == pytest.approx(2e-4)

    def test_a_scan_after_midnight_uses_the_previous_day(self):
        pet = self._pet(SeriesTime="003000", AcquisitionTime="003000",
                        RadiopharmaceuticalStartTime="233000")
        assert suv_scaling([pet])[0] == pytest.approx(70000 / 175e6)

    def test_a_reprocessed_series_time_is_ignored(self):
        # Decay correction refers to the first bed position, not a later export.
        first, second = self._pet(SeriesTime="180000"), self._pet(AcquisitionTime="113000")
        assert suv_scaling([first, second])[0] == pytest.approx(70000 / 175e6)

    def test_an_already_converted_series_is_unchanged(self):
        assert suv_scaling([self._pet(Units="GML")]) == (1.0, "SUVbw")

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"Units": "CNTS"}, "CNTS"),
            ({"PatientWeight": None}, "PatientWeight"),
            ({"RadionuclideTotalDose": 350}, "becquerels"),
            ({"DecayCorrection": "NONE"}, "decay correction"),
            ({"RadionuclideHalfLife": None}, "half-life"),
            ({"RadiopharmaceuticalStartTime": ""}, "injection time"),
            ({"RadiopharmaceuticalStartDateTime": "20250101100000"}, "inconsistent"),
        ],
    )
    def test_missing_information_is_never_guessed(self, change, reason):
        factor, message = suv_scaling([self._pet(**change)])
        assert factor is None and reason in message


class TestStructureList:
    def test_helpers_are_unticked_and_empty_rois_left_out(self):
        structure = ds(
            StructureSetROISequence=[ds(ROINumber=n, ROIName=f"R{n}") for n in (1, 2, 3)],
            RTROIObservationsSequence=[
                ds(ReferencedROINumber=1, RTROIInterpretedType="PTV"),
                ds(ReferencedROINumber=2, RTROIInterpretedType="SUPPORT"),
            ],
            ROIContourSequence=[
                ds(ReferencedROINumber=1, ContourSequence=[Dataset()]),
                ds(ReferencedROINumber=2, ContourSequence=[Dataset()]),
                ds(ReferencedROINumber=3),
            ],
        )
        assert [(roi["name"], roi["selected"]) for roi in list_structures(structure)] == [
            ("R1", True), ("R2", False)
        ]


class TestStudyScan:
    def test_the_longest_series_is_chosen_without_structures(self, tmp_path):
        for uid, count in (("1.2.1", 1), ("1.2.2", 3)):
            for index in range(count):
                write_slice(tmp_path, make_slice(index, instance=index, series_uid=uid),
                            f"{uid}-{index}.dcm")
        # A second copy of a slice must not count twice.
        write_slice(tmp_path, make_slice(0, instance=0, series_uid="1.2.2"), "copy.dcm")
        (tmp_path / "readme.txt").write_text("no")
        items = study.scan_study(tmp_path)
        assert sorted((len(item.paths), item.selected) for item in items) == [(1, False), (3, True)]

    def test_a_folder_with_far_too_many_files_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(study, "MAX_FILES", 2)
        for index in range(3):
            (tmp_path / str(index)).write_text("")
        with pytest.raises(ValueError, match="single study"):
            study.scan_study(tmp_path)

    def test_one_failure_does_not_stop_the_rest(self, monkeypatch, tmp_path):
        order = []

        def failing(path):
            order.append("dose")
            raise RuntimeError("broken")

        def plan(path):
            order.append("plan")
            ui_utils.show_message_box("assumed")
            return True

        monkeypatch.setattr(study, "load_dose", failing)
        monkeypatch.setattr(study, "load_photon_plan", plan)
        items = [
            (study.StudyItem(study.PHOTON, "Plan A", tmp_path), []),
            (study.StudyItem(study.DOSE, "Dose A", tmp_path), []),
        ]
        imported, failed, messages = study.import_items(items, [])
        assert order == ["dose", "plan"]
        assert (imported, failed) == (1, ["Dose A"])
        assert messages == ["Dose A: broken", "Plan A: assumed"]


class TestIsodoseLevels:
    def test_levels_are_sorted_and_unique(self):
        assert isodose.parse_levels(" 50, 95;80 50") == [95, 80, 50]

    @pytest.mark.parametrize("text", ["", "a", "-5", "0", "nan"])
    def test_bad_levels_are_refused(self, text):
        with pytest.raises(ValueError):
            isodose.parse_levels(text)

    def test_percentages_use_the_reference_then_the_maximum(self):
        assert isodose.resolve_levels([50], "PERCENT", 60, 66, "GY") == [(30, "50% (30 Gy)")]
        assert isodose.resolve_levels([50], "PERCENT", 0, 66, "GY")[0][0] == 33

    def test_gray_levels_need_a_dose_in_gray(self):
        assert isodose.resolve_levels([20], "GY", 60, 66, "GY") == [(20, "20 Gy")]
        with pytest.raises(ValueError, match="not stored in Gy"):
            isodose.resolve_levels([20], "GY", 0, 1, "RELATIVE")


class TestSmoothing:
    def test_smoothing_keeps_volume_and_flattens_steps(self):
        corners = np.array([[x, y, z] for x in (0, 1) for y in (0, 1) for z in (0, 1)], dtype=float)
        quads = np.array([[0, 1, 3, 2], [4, 6, 7, 5], [0, 4, 5, 1], [2, 3, 7, 6], [0, 2, 6, 4],
                          [1, 5, 7, 3]])
        assert surfaces.enclosed_volume(corners, quads) == pytest.approx(1.0)
        assert surfaces.smooth_surface(corners, quads, 0) is corners
        moved = surfaces.smooth_surface(corners, quads, 1)
        assert not np.allclose(moved, corners)
        np.testing.assert_allclose(moved.mean(axis=0), corners.mean(axis=0))


class TestSlices:
    def test_axes_follow_the_image_orientation(self):
        axial = np.column_stack([[0, 0, -3], [0, 1, 0], [1, 0, 0]])
        assert slice_planes.array_axes(axial) == {"AXIAL": 0, "CORONAL": 1, "SAGITTAL": 2}
        sagittal = np.column_stack([[4, 0, 0], [0, 0, -1], [0, 1, 0]])
        assert slice_planes.array_axes(sagittal) == {"AXIAL": 1, "CORONAL": 2, "SAGITTAL": 0}

    def test_an_oblique_image_still_gets_three_different_axes(self):
        axes, _ = np.linalg.qr(np.random.default_rng(1).normal(size=(3, 3)))
        assert sorted(slice_planes.array_axes(axes).values()) == [0, 1, 2]

    def test_trilinear_sampling(self):
        array = np.arange(24, dtype=float).reshape(2, 3, 4)
        points = np.array([[0.5, 1.5, 2.25], [1, 2, 3], [1.4, 2, 3], [1.6, 2, 3], [-1, 0, 0]])
        np.testing.assert_allclose(
            slice_planes.sample_trilinear(array, points), [14.25, 23, 23, 0, 0]
        )

    def test_a_single_plane_grid_can_be_sampled(self):
        assert slice_planes.sample_trilinear(np.full((1, 2, 2), 7.0), np.zeros((1, 3)))[0] == 7


class TestProgress:
    def test_nested_tasks_fill_their_parents_step(self, monkeypatch):
        calls = []
        manager = SimpleNamespace(
            progress_begin=lambda *a: calls.append("begin"),
            progress_update=calls.append,
            progress_end=lambda: calls.append("end"),
        )
        monkeypatch.setattr(bpy.context, "window_manager", manager, raising=False)
        with progress.progress(2) as outer:
            outer(1)
            with progress.progress(4) as inner:
                inner(2)
        assert calls == ["begin", 0, 500, 500, 750, "end"]

    def test_an_error_still_ends_the_progress_display(self):
        with pytest.raises(RuntimeError), progress.progress(1):
            raise RuntimeError
        assert progress._tasks == []


class FakeObject(dict):
    type = "VOLUME"
    name = "x"


class TestPresetProtection:
    def test_only_images_and_foreign_volumes_are_targets(self):
        image = FakeObject(medblend_is_ct=True)
        dose = FakeObject(medblend_dose_max=60.0)
        roi = FakeObject(medblend_roi_name="PTV")
        fluence = FakeObject(medblend_is_fluence=True)
        foreign = FakeObject()
        context = SimpleNamespace(
            selected_objects=[image, dose, roi, fluence, foreign], active_object=dose
        )
        assert MedBlend._target_volumes(context) == [image, foreign]
        context.selected_objects = [dose]
        assert MedBlend._target_volumes(context) == []

    def test_a_direct_call_is_refused_too(self):
        errors = []
        dose = FakeObject(medblend_dose_max=60.0)
        assert volume_materials.apply_volume_preset(dose, "CT-Bone", on_error=errors.append) is None
        assert "dose volume" in errors[0]


def test_a_later_pet_does_not_become_the_registration_anchor(monkeypatch):
    def image(modality, index):
        return FakeObject(
            medblend_is_ct=True, medblend_frame_of_reference_uid="1.2",
            medblend_modality=modality, medblend_ct_import_index=index,
        )

    planning, pet = image("CT", 1), image("PT", 2)
    scene = SimpleNamespace(objects=[planning, pet])
    monkeypatch.setattr(volume_utils.bpy, "context", SimpleNamespace(scene=scene))
    assert volume_utils.find_ct_anchor("1.2") is planning
    scene.objects = [pet]
    assert volume_utils.find_ct_anchor("1.2") is pet


def test_dual_layer_collimator_layers_are_separate_devices():
    layers = [
        ds(RTBeamLimitingDeviceType=kind, NumberOfLeafJawPairs=2,
           LeafPositionBoundaries=boundaries)
        for kind, boundaries in (("MLCX1", [-10, 0, 10]), ("MLCX2", [-15, -5, 5]))
    ]
    warnings = []
    devices = photon_plan._devices(
        ds(SourceAxisDistance=1000, BeamLimitingDeviceSequence=layers), warnings
    )
    assert devices["MLCX1"].height != devices["MLCX2"].height
    assert len(warnings) == 2

    from MedBlend.photon_fluence import _aperture_bounds

    tips = {"MLCX1": np.array([-20, -20, 20, 20.0]), "MLCX2": np.array([-5, -5, 30, 30.0])}
    low, high = _aperture_bounds(devices, tips)
    # Radiation only passes where both layers are open.
    assert low.tolist() == [-5, -10] and high.tolist() == [20, 5]
