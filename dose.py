"""Dose import helpers."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pydicom

from .dicom_util import (
    POSITION_TOLERANCE_MM,
    image_orientation_axes,
    is_dose_file,
    positive_float_or,
    uniform_step,
)
from .node_groups import apply_dicom_shader
from .ui_utils import show_message_box
from .volume_utils import (
    DOSE_IMPORT_INDEX_KEY,
    align_object_to_ct_frame,
    find_ct_anchor,
    next_dose_import_index,
    set_object_patient_transform,
    write_vdb_volume,
)


#: Emission strength (1/m) given to an imported dose when the Dose Material
#: leaves its Intensity at zero. Bright enough to read a clinical dose cloud
#: against a dark background without washing the high-dose core out to white.
DEFAULT_DOSE_INTENSITY = 5.0


def dose_grid_spacing(dataset: pydicom.Dataset, plane_count: int | None = None) -> tuple[list[float], float]:
    """Return ``([slice, row, col] spacing in mm, signed slice step)``.

    SliceThickness can be empty. In-plane spacing is essential for registration.
    """
    try:
        row, col = getattr(dataset, "PixelSpacing", None)
        row_spacing, col_spacing = float(row), float(col)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("PixelSpacing must contain row and column spacing.") from exc
    if not all(np.isfinite(v) and v > 0 for v in (row_spacing, col_spacing)):
        raise ValueError("PixelSpacing must contain two finite positive values.")

    raw_offsets = getattr(dataset, "GridFrameOffsetVector", None)
    try:
        offsets = np.atleast_1d(np.asarray([] if raw_offsets is None else raw_offsets, dtype=float))
    except (TypeError, ValueError) as exc:
        raise ValueError("GridFrameOffsetVector contains a non-numeric value.") from exc

    if plane_count is not None and (offsets.size or plane_count > 1) and offsets.size != plane_count:
        raise ValueError(
            "GridFrameOffsetVector must contain one position for every dose plane "
            f"({offsets.size} offsets for {plane_count} planes)."
        )
    if not np.all(np.isfinite(offsets)):
        raise ValueError("GridFrameOffsetVector contains a non-finite value.")

    signed_slice_step = None
    slice_spacing = positive_float_or(getattr(dataset, "SliceThickness", None), 1.0)
    if offsets.size >= 2:
        offset_deltas = np.diff(offsets)
        if np.any(np.abs(offset_deltas) <= 1e-6):
            raise ValueError("GridFrameOffsetVector contains duplicate dose plane positions.")
        if np.any(np.sign(offset_deltas) != np.sign(offset_deltas[0])):
            raise ValueError("GridFrameOffsetVector is not monotonic.")

        signed_slice_step = uniform_step(offsets)
        if signed_slice_step is None:
            spacing_text = ", ".join(f"{value:.3g}" for value in offset_deltas[:6])
            if len(offset_deltas) > 6:
                spacing_text += ", ..."
            raise ValueError(
                "Dose plane spacing is non-uniform "
                f"({spacing_text} mm). MedBlend cannot represent non-uniform "
                "GridFrameOffsetVector positions in a linearly transformed VDB volume."
            )
        slice_spacing = float(abs(signed_slice_step))
    if signed_slice_step is None:
        signed_slice_step = slice_spacing

    return [slice_spacing, row_spacing, col_spacing], signed_slice_step


def dose_slice_direction(dataset: pydicom.Dataset, normal_dir, signed_slice_step: float) -> np.ndarray:
    """Return the patient-space unit vector from one dose plane to the next.

    ``GridFrameOffsetVector`` normally holds offsets along the slice normal,
    starting at zero. Transverse grids may instead list the patient z
    coordinate of every plane, recognisable by a non-zero first value equal to
    the z of ``ImagePositionPatient``. Those run along patient z whichever way
    the normal points, so stepping along a normal facing -z mirrors the dose.
    """

    normal_dir = np.asarray(normal_dir, dtype=float)
    direction = normal_dir if signed_slice_step >= 0 else -normal_dir
    raw_offsets = getattr(dataset, "GridFrameOffsetVector", None)
    if raw_offsets is None:
        return direction
    offsets = np.atleast_1d(np.asarray(raw_offsets, dtype=float))
    if offsets.size < 2:
        return direction

    first = float(offsets[0])
    origin_z = float(dataset.ImagePositionPatient[2])
    is_transverse = abs(normal_dir[2]) > 1.0 - 1e-6
    is_patient_z = abs(first) > 1e-6 and abs(first - origin_z) <= POSITION_TOLERANCE_MM
    if is_transverse and is_patient_z and normal_dir[2] < 0:
        return -direction
    return direction


def dose_grid_scaling(dataset: pydicom.Dataset) -> float:
    """Return a finite, positive DoseGridScaling value.

    DoseGridScaling is required whenever RT Dose pixel data is present. A
    fabricated default can turn stored integers into plausible-looking but
    numerically incorrect doses, so malformed files are rejected instead.
    """

    raw_scaling = getattr(dataset, "DoseGridScaling", None)
    try:
        scaling = float(raw_scaling)
    except (TypeError, ValueError) as exc:
        raise ValueError("DoseGridScaling is missing or non-numeric.") from exc
    if not np.isfinite(scaling) or scaling <= 0:
        raise ValueError("DoseGridScaling must be finite and greater than zero.")
    return scaling


def load_dose(file_path: Path) -> bool:
    try:
        dataset = pydicom.dcmread(file_path)
    except Exception as exc:
        show_message_box(f"Unable to read file: {exc}", "Error", "ERROR")
        return False

    if not is_dose_file(dataset):
        show_message_box("Selected file is not an RT Dose file.", "Error", "ERROR")
        return False

    try:
        pixel_data = dataset.pixel_array
    except Exception as exc:
        show_message_box(f"Unable to parse dose grid: {exc}", "Error", "ERROR")
        return False

    dose_matrix = np.asarray(pixel_data, dtype=np.float32)
    if dose_matrix.ndim == 2:
        dose_matrix = dose_matrix[np.newaxis, ...]
    elif dose_matrix.ndim != 3:
        show_message_box(
            f"Unsupported dose grid with {dose_matrix.ndim} dimensions; expected a 2D or 3D grid.",
            "Error",
            "ERROR",
        )
        return False

    try:
        dose_resolution, signed_slice_step = dose_grid_spacing(dataset, dose_matrix.shape[0])
        dose_grid_scale = dose_grid_scaling(dataset)
    except ValueError as exc:
        show_message_box(str(exc), "Error", "ERROR")
        return False
    slice_spacing, row_spacing, col_spacing = dose_resolution

    dose_matrix = dose_matrix * np.float32(dose_grid_scale)
    if not np.all(np.isfinite(dose_matrix)):
        show_message_box("Dose grid contains non-finite values.", "Error", "ERROR")
        return False

    result = write_vdb_volume(dose_matrix, dose_resolution, "dose.vdb")
    if not result:
        return False
    _output_path, dose_object = result

    placement_error = None
    try:
        dose_origin = np.asarray(getattr(dataset, "ImagePositionPatient", None), dtype=float)
        if dose_origin.shape != (3,) or not np.all(np.isfinite(dose_origin)):
            raise ValueError("ImagePositionPatient must contain three finite values")
        row_dir, col_dir, normal_dir = image_orientation_axes(
            getattr(dataset, "ImageOrientationPatient", None)
        )

        # Keep origin anchored to ImagePositionPatient (frame 0).
        # GridFrameOffsetVector is still used for slice direction/spacing.

        row_axis_dir = col_dir
        col_axis_dir = row_dir
        slice_axis_dir = dose_slice_direction(dataset, normal_dir, signed_slice_step)
        dose_basis = np.column_stack(
            (
                slice_axis_dir * slice_spacing,
                row_axis_dir * row_spacing,
                col_axis_dir * col_spacing,
            )
        )

        # Align dose into the same scene frame used by imported CT data.
        frame_uid = str(getattr(dataset, "FrameOfReferenceUID", "") or "").strip()
        ct_obj = find_ct_anchor(frame_uid)
        aligned = False
        if ct_obj:
            aligned = align_object_to_ct_frame(
                dose_object,
                ct_obj,
                dose_origin,
                dose_basis,
                dose_resolution,
            )
        if not aligned:
            set_object_patient_transform(
                dose_object,
                dose_origin,
                slice_axis_dir,
                row_axis_dir,
                col_axis_dir,
            )
    except Exception as exc:
        # The grid is already imported; keep it rather than discarding a usable
        # dose distribution, but do not let a misplaced dose look co-registered.
        placement_error = str(exc)

    if placement_error:
        show_message_box(
            "The dose grid was imported but could not be placed in DICOM patient "
            f"coordinates ({placement_error}). It sits at the scene origin and "
            "will not line up with the image volume.",
            "Warning",
            "ERROR",
        )

    elif not frame_uid:
        show_message_box(
            "Missing FrameOfReferenceUID. Dose kept in patient coordinates without CT registration.",
            "Warning", "ERROR",
        )

    if not placement_error and frame_uid:
        # Lets slice planes pick the dose that belongs to an image.
        dose_object["medblend_frame_of_reference_uid"] = frame_uid
    dose_max = float(np.max(dose_matrix)) if dose_matrix.size else 0.0
    dose_object[DOSE_IMPORT_INDEX_KEY] = next_dose_import_index()
    dose_object["medblend_dose_max"] = dose_max
    dose_object["medblend_dose_units"] = str(getattr(dataset, "DoseUnits", "") or "")

    # The shipped Dose Material's colour ramp spans its Min Dose - Max Dose
    # inputs, which the asset leaves at a fixed 0 - 1.67. Voxels hold absolute
    # dose, so a clinical plan would otherwise saturate the ramp almost
    # everywhere. Window it from zero to this grid's maximum instead. The
    # asset's Intensity is 0, which emits no light at all, so give the copy a
    # visible default.
    apply_dicom_shader(
        "Dose Material",
        dose_object,
        data_range=(0.0, dose_max),
        zero_input_defaults={"Intensity": DEFAULT_DOSE_INTENSITY},
    )
    return True
