"""CT, MR and PET import helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import numpy as np
import pydicom

from .dicom_util import (
    check_dicom_image_type,
    extract_dicom_data,
    image_intensity_range,
    image_orientation_axes,
    load_dicom_series,
    sort_slices_spatially,
)
from .multiframe import select_volume
from .node_groups import apply_dicom_shader
from .pet import suv_scaling
from .presets import FIT_AUTO, NO_PRESET
from .ui_utils import show_message_box
from .volume_materials import (
    DEFAULT_DENSITY_SCALE,
    DEFAULT_EMISSION_STRENGTH,
    apply_volume_preset,
)
from .volume_utils import (
    CT_IMPORT_INDEX_KEY,
    next_ct_import_index,
    set_object_patient_transform,
    write_vdb_volume,
)


def load_ct_series(
    file_path: Path,
    preset_name: str = NO_PRESET,
    fit_mode: str = FIT_AUTO,
    density_scale: float = DEFAULT_DENSITY_SCALE,
    emission_strength: float = DEFAULT_EMISSION_STRENGTH,
    slice_paths: Sequence[Path] | None = None,
) -> bool:
    """Import the image series ``file_path`` belongs to.

    Its other slices are looked for beside it unless ``slice_paths`` lists them.
    """

    try:
        selected_file = pydicom.dcmread(file_path, stop_before_pixels=True)
    except Exception as exc:
        show_message_box(f"Unable to read file: {exc}", "Error", "ERROR")
        return False

    if not check_dicom_image_type(selected_file):
        show_message_box("Selected file is not a CT, MR or PET DICOM.", "Error", "ERROR")
        return False

    series_uid = getattr(selected_file, "SeriesInstanceUID", None)
    if not series_uid:
        show_message_box("Missing SeriesInstanceUID on selected DICOM.", "Error", "ERROR")
        return False

    try:
        if slice_paths is None:
            images = load_dicom_series(file_path.parent, series_uid)
        else:
            images = load_dicom_series(file_path.parent, series_uid, slice_paths)
    except OSError as exc:
        show_message_box(f"Unable to read image directory: {exc}", "Error", "ERROR")
        return False
    if not images:
        show_message_box(
            "No readable CT, MR or PET slices for this series were found next to the selected "
            f"file. Check that the other slices of series {series_uid} are in "
            f"'{file_path.parent}'.",
            "Error",
            "ERROR",
        )
        return False

    images, volume_count = select_volume(images)
    try:
        sorted_images = sort_slices_spatially(images)
        (
            ct_volume,
            spacing,
            slice_positions_raw,
            slice_spacing,
            image_origin,
            image_orientation,
        ) = extract_dicom_data(sorted_images)
    except Exception as exc:
        show_message_box(str(exc), "Error", "ERROR")
        return False

    # Voxels keep the values the modality LUT produced - Hounsfield units
    # for CT - rather than being normalised, so what is rendered, sampled
    # and thresholded is the number in the DICOM file.
    # PET is only comparable between patients as SUV, so it is converted when
    # the header allows.
    modality = str(getattr(selected_file, "Modality", "") or "")
    suv_note = ""
    units = ""
    try:
        if modality == "CT":
            units = "HU"
        elif modality == "PT":
            suv_factor, units = suv_scaling(sorted_images)
            if suv_factor is None:
                suv_note = f"PET values were left in their stored units because {units}."
                units = str(getattr(sorted_images[0], "Units", "") or "")
            else:
                ct_volume = ct_volume * np.float32(suv_factor)
        ct_volume, intensity_min, intensity_max = image_intensity_range(ct_volume)
    except ValueError as exc:
        show_message_box(str(exc), "Error", "ERROR")
        return False

    slice_spacing = slice_spacing or 1.0
    spacing_values = (float(slice_spacing), float(spacing[0]), float(spacing[1]))

    # Named after the modality so an MR series is not labelled "CT" in the
    # outliner. check_dicom_image_type has already limited it to CT, MR or PT.
    series_name = "PET" if modality == "PT" else modality or "Image"
    # The lowest intensity - air, in a CT - is the grid's background, so the
    # space outside the scan reads as empty rather than as 0 HU water.
    result = write_vdb_volume(
        ct_volume,
        spacing_values,
        f"{series_name}.vdb",
        background=intensity_min,
    )
    if not result:
        return False
    _output_path, ct_object = result

    ct_object["medblend_is_ct"] = True
    # Dose and structure imports pick their alignment anchor by this index
    # rather than by name, which does not sort in import order.
    ct_object[CT_IMPORT_INDEX_KEY] = next_ct_import_index()
    # Volume presets read this to decide whether the voxels are in a
    # calibrated unit (Hounsfield) or a per-scan intensity range.
    ct_object["medblend_modality"] = modality
    ct_object["medblend_units"] = units
    # The range the voxels actually occupy, in the units they are stored in.
    # Volume presets window their transfer functions onto it, and it saves the
    # user reading a histogram to find a threshold. Recorded before the
    # placement below, which can fail without making the values any less true.
    ct_object["medblend_intensity_min"] = float(intensity_min)
    ct_object["medblend_intensity_max"] = float(intensity_max)

    placement_error = None
    try:
        if image_origin is None:
            raise ValueError("ImagePositionPatient is missing")
        row_dir, col_dir, normal_dir = image_orientation_axes(image_orientation)

        # Array axis 0 is flipped in extract_dicom_data, so the imported array origin
        # corresponds to the final source slice position.
        slice_positions = np.asarray(slice_positions_raw, dtype=float)
        if slice_positions.ndim == 2 and slice_positions.shape[1] == 3 and len(slice_positions) > 0:
            array_origin = slice_positions[-1]
        else:
            array_origin = np.asarray(image_origin, dtype=float)

        row_spacing = float(spacing[0])
        col_spacing = float(spacing[1])
        slice_step = float(slice_spacing)

        # Basis columns map [slice, row, col] index steps to patient-space millimetres.
        slice_axis = -normal_dir * slice_step
        row_axis = col_dir * row_spacing
        col_axis = row_dir * col_spacing
        basis = np.column_stack((slice_axis, row_axis, col_axis))

        frame_uid = getattr(selected_file, "FrameOfReferenceUID", "")
        if frame_uid:
            ct_object["medblend_frame_of_reference_uid"] = str(frame_uid)
        ct_object["medblend_ct_origin_mm"] = [float(v) for v in array_origin]
        ct_object["medblend_ct_basis_mm"] = [float(v) for v in basis.reshape(-1)]
        ct_object["medblend_ct_spacing_mm"] = [float(v) for v in spacing_values]

        # Place the CT in DICOM patient coordinates (mm -> m) so dose,
        # structures, and proton plans land in the same frame regardless of
        # import order.
        set_object_patient_transform(
            ct_object,
            array_origin,
            -normal_dir,
            col_dir,
            row_dir,
        )
    except Exception as exc:
        # The voxels are already imported, so keep them rather than discarding
        # a usable volume - but say so, because everything downstream (dose,
        # structures, proton plans) co-registers through this transform.
        placement_error = str(exc)

    if placement_error:
        show_message_box(
            "The image volume was imported but could not be placed in DICOM "
            f"patient coordinates ({placement_error}). It sits at the scene "
            "origin, and dose, structures and plans will not co-register with it.",
            "Warning",
            "ERROR",
        )

    notes = [suv_note] if suv_note else []
    if volume_count > 1:
        notes.append(
            f"The series holds {volume_count} volumes at the same positions, such as echoes "
            "or time points. Only one was imported."
        )
    if notes:
        show_message_box(" ".join(notes), "Image Import Notes", "INFO")

    if preset_name and preset_name != NO_PRESET:
        apply_volume_preset(
            ct_object,
            preset_name,
            fit_mode=fit_mode,
            density_scale=density_scale,
            emission_strength=emission_strength,
        )
    else:
        # The default material's Map Range node is what turns stored
        # intensities into the 0 - 1 the colour ramp behind it expects, so it
        # has to be told the range these voxels occupy.
        apply_dicom_shader(
            "Image Material",
            ct_object,
            data_range=(intensity_min, intensity_max),
        )
    return True
