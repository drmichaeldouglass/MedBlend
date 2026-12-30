"""RT structure set import helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Collection, Sequence

import bpy
import numpy as np
import pydicom

from .dicom_util import (
    check_dicom_image_type,
    float_or,
    image_orientation_axes,
    is_structure_file,
    position_tolerance,
    positive_float_or,
    uniform_step,
    validate_slice_positions,
)
from .multiframe import expand_frames, select_volume
from .node_groups import apply_structure_material
from .presets import srgb_to_linear
from .progress import progress
from .surfaces import extract_surface, mirror_surface_x, new_mesh, smooth_surface, surface_material
from .ui_utils import show_message_box
from .volume_utils import (
    _link_object_to_context_collection,
    align_object_to_ct_frame,
    ct_patient_to_world,
    find_ct_anchor,
    set_object_patient_transform,
    write_vdb_volume,
)


#: Largest distance, in millimetres, between a contour and the plane it belongs
#: to. Wider than the slice tolerance because the contour and the image position
#: are rounded separately, often to different numbers of decimals.
CONTOUR_TOLERANCE_MM = 0.1


#: How structures are represented in the scene.
VOLUME, MESH, BOTH = "VOLUME", "MESH", "BOTH"

#: Smoothing passes that hide voxel steps without losing small structures.
DEFAULT_SMOOTHING = 10

#: ROI types that are not anatomy or targets, left unticked by default.
_HELPER_ROI_TYPES = {"SUPPORT", "MARKER", "REGISTRATION", "ISOCENTER", "FIXATION", "CONTROL"}

#: Colour for a mesh whose ROI has no display colour.
_DEFAULT_MESH_COLOR = (0.8, 0.8, 0.8, 1.0)


def _roi_number(dataset, attribute: str) -> int:
    return int(float_or(getattr(dataset, attribute, -1), -1))


def list_structures(dicom_structure: pydicom.Dataset) -> list[dict]:
    """Describe the ROIs that have contours, for the user to choose from."""

    names = {
        _roi_number(roi, "ROINumber"): str(getattr(roi, "ROIName", "") or "")
        for roi in getattr(dicom_structure, "StructureSetROISequence", None) or []
    }
    types = {
        _roi_number(item, "ReferencedROINumber"): str(
            getattr(item, "RTROIInterpretedType", "") or ""
        ).upper()
        for item in getattr(dicom_structure, "RTROIObservationsSequence", None) or []
    }
    found = []
    for roi_contour in getattr(dicom_structure, "ROIContourSequence", None) or []:
        if not getattr(roi_contour, "ContourSequence", None):
            continue
        number = _roi_number(roi_contour, "ReferencedROINumber")
        roi_type = types.get(number, "")
        found.append(
            {
                "number": number,
                "name": names.get(number) or f"ROI_{number}",
                "type": roi_type,
                "selected": roi_type not in _HELPER_ROI_TYPES,
            }
        )
    return found


def _contour_tolerance(slice_spacing: float) -> float:
    return min(CONTOUR_TOLERANCE_MM, 0.25 * slice_spacing)


def _load_reference_image_slices(
    directory_path: Path,
    dicom_structure: pydicom.Dataset,
    paths: Sequence[Path] | None = None,
) -> list[pydicom.Dataset]:
    """Read the headers of the images the structures were drawn on.

    They are looked for in ``directory_path`` unless ``paths`` lists them.
    """

    referenced_series_uids: set[str] = set()
    referenced_sop_uids: set[str] = set()

    try:
        frame_refs = dicom_structure.ReferencedFrameOfReferenceSequence
        for frame_ref in frame_refs:
            rt_study_refs = getattr(frame_ref, "RTReferencedStudySequence", [])
            for study_ref in rt_study_refs:
                rt_series_refs = getattr(study_ref, "RTReferencedSeriesSequence", [])
                for series_ref in rt_series_refs:
                    series_uid = getattr(series_ref, "SeriesInstanceUID", None)
                    if series_uid:
                        referenced_series_uids.add(str(series_uid))
                    contour_images = getattr(series_ref, "ContourImageSequence", [])
                    for contour_image in contour_images:
                        sop_uid = getattr(contour_image, "ReferencedSOPInstanceUID", None)
                        if sop_uid:
                            referenced_sop_uids.add(str(sop_uid))
    except Exception:
        # Fall back to modality/series matching when reference metadata is incomplete.
        pass

    # Some exporters omit the series-level ContourImageSequence but retain the
    # image references on each individual contour. Use those references to
    # resolve the series rather than treating every CT/MR in the folder as one
    # image stack.
    for roi_contour in getattr(dicom_structure, "ROIContourSequence", []):
        for contour in getattr(roi_contour, "ContourSequence", []):
            for contour_image in getattr(contour, "ContourImageSequence", []):
                sop_uid = getattr(contour_image, "ReferencedSOPInstanceUID", None)
                if sop_uid:
                    referenced_sop_uids.add(str(sop_uid))

    frame_uid = _get_structure_frame_uid(dicom_structure)
    candidates: list[pydicom.Dataset] = []
    seen_sop_uids: set[str] = set()
    for file_path in sorted(directory_path.iterdir()) if paths is None else paths:
        if not file_path.is_file():
            continue
        try:
            ds = pydicom.dcmread(file_path, stop_before_pixels=True)
        except Exception:
            continue
        if not check_dicom_image_type(ds):
            continue
        image_frame = getattr(ds, "FrameOfReferenceUID", None)
        if frame_uid and image_frame and image_frame != frame_uid:
            continue
        sop_uid = str(getattr(ds, "SOPInstanceUID", "") or "")
        frames = [
            frame
            for frame in expand_frames(ds)
            if hasattr(frame, "ImagePositionPatient") and hasattr(frame, "ImageOrientationPatient")
        ]
        if not frames:
            continue
        # Copies of the same slice (``IMG1.dcm`` and ``IMG1 (1).dcm``) would
        # otherwise inflate the slice count and allocate a mask grid deeper
        # than the series, the same way load_dicom_series guards the CT path.
        if sop_uid:
            if sop_uid in seen_sop_uids:
                continue
            seen_sop_uids.add(sop_uid)
        candidates.extend(frames)

    if len(referenced_series_uids) > 1:
        raise ValueError(
            "The RT Structure Set explicitly references multiple CT/MR series."
        )
    if referenced_series_uids:
        referenced_series_uid = next(iter(referenced_series_uids))
        return [
            ds
            for ds in candidates
            if str(getattr(ds, "SeriesInstanceUID", "")) == referenced_series_uid
        ]

    if referenced_sop_uids:
        referenced_series = {
            str(getattr(ds, "SeriesInstanceUID", ""))
            for ds in candidates
            if str(getattr(ds, "SOPInstanceUID", "")) in referenced_sop_uids
        }
        referenced_series.discard("")
        if len(referenced_series) > 1:
            raise ValueError(
                "The RT Structure Set references images from multiple CT/MR series."
            )
        if len(referenced_series) == 1:
            selected_uid = next(iter(referenced_series))
            return [
                ds
                for ds in candidates
                if str(getattr(ds, "SeriesInstanceUID", "")) == selected_uid
            ]
        return []

    # A PET shares its CT's frame of reference but is rarely contoured on.
    anatomical = [ds for ds in candidates if getattr(ds, "Modality", "") != "PT"]
    candidates = anatomical or candidates
    series_uids = {str(getattr(ds, "SeriesInstanceUID", "")) for ds in candidates}
    if len(series_uids) > 1:
        raise ValueError(
            "The RT Structure Set does not identify its reference image series, "
            "and multiple CT/MR series are present in the selected directory."
        )
    if series_uids == {""}:
        return []

    return candidates


def _build_geometry(image_slices: list[pydicom.Dataset]):
    if not image_slices:
        raise ValueError("No referenced CT/MR slices were found for this RT Structure Set.")

    first = image_slices[0]
    orientation = np.asarray(getattr(first, "ImageOrientationPatient", [1, 0, 0, 0, 1, 0]), dtype=float)
    if orientation.size != 6:
        raise ValueError("Invalid ImageOrientationPatient in referenced images.")

    try:
        row_dir, col_dir, normal_dir = image_orientation_axes(orientation)
    except ValueError as exc:
        raise ValueError(f"Invalid orientation vectors in referenced images: {exc}") from exc

    # Sort slices along the slice normal direction.
    positions = []
    for slice_number, image_slice in enumerate(image_slices, start=1):
        try:
            position = np.asarray(image_slice.ImagePositionPatient, dtype=float).reshape(-1)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Referenced image {slice_number} has invalid ImagePositionPatient."
            ) from exc
        if position.size != 3 or not np.all(np.isfinite(position)):
            raise ValueError(
                f"Referenced image {slice_number} has invalid ImagePositionPatient."
            )
        positions.append(position)
    projections = [float(np.dot(position, normal_dir)) for position in positions]
    sorted_pairs = sorted(
        zip(projections, image_slices, strict=True), key=lambda pair: pair[0]
    )
    sorted_projections = [pair[0] for pair in sorted_pairs]
    sorted_slices = [pair[1] for pair in sorted_pairs]

    pixel_spacing = getattr(sorted_slices[0], "PixelSpacing", None) or [1.0, 1.0]
    if len(pixel_spacing) < 2:
        raise ValueError("Referenced images are missing PixelSpacing.")
    row_spacing = positive_float_or(pixel_spacing[0], 0.0)
    col_spacing = positive_float_or(pixel_spacing[1], 0.0)
    if row_spacing <= 0 or col_spacing <= 0:
        raise ValueError("Referenced images have invalid PixelSpacing.")

    fallback_thickness = positive_float_or(getattr(sorted_slices[0], "SliceThickness", None), 1.0)
    slice_spacing = fallback_thickness
    if len(sorted_projections) > 1:
        deltas = np.diff(np.asarray(sorted_projections))
        if not np.all(np.isfinite(deltas)) or np.any(np.abs(deltas) <= 1e-6):
            raise ValueError(
                "Referenced CT/MR slices contain duplicate or invalid positions."
            )
        slice_spacing = uniform_step(sorted_projections)
        if slice_spacing is None:
            spacing_text = ", ".join(f"{value:.3g}" for value in np.abs(deltas[:6]))
            if len(deltas) > 6:
                spacing_text += ", ..."
            raise ValueError(
                "Referenced CT/MR slice spacing is non-uniform "
                f"({spacing_text} mm). MedBlend cannot rasterise structures onto "
                "a linearly transformed VDB grid without resampling."
            )
    if slice_spacing <= 0:
        slice_spacing = 1.0

    origin = np.asarray(sorted_slices[0].ImagePositionPatient, dtype=float)
    rows = int(getattr(sorted_slices[0], "Rows", 0))
    cols = int(getattr(sorted_slices[0], "Columns", 0))
    if rows <= 0 or cols <= 0:
        raise ValueError("Referenced images have invalid Rows/Columns.")

    for slice_number, image_slice in enumerate(sorted_slices, start=1):
        current_rows = int(getattr(image_slice, "Rows", 0))
        current_cols = int(getattr(image_slice, "Columns", 0))
        if (current_rows, current_cols) != (rows, cols):
            raise ValueError(
                f"Referenced image {slice_number} has Rows/Columns "
                f"{current_rows}x{current_cols}, expected {rows}x{cols}."
            )

        try:
            current_orientation = np.asarray(
                image_slice.ImageOrientationPatient, dtype=float
            )
            current_spacing = np.asarray(image_slice.PixelSpacing, dtype=float)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Referenced image {slice_number} has invalid orientation or spacing."
            ) from exc
        if (
            current_orientation.size != 6
            or not np.all(np.isfinite(current_orientation))
            or not np.allclose(current_orientation, orientation, rtol=1e-5, atol=1e-6)
        ):
            raise ValueError(
                f"Referenced image {slice_number} has inconsistent ImageOrientationPatient."
            )
        if (
            current_spacing.size < 2
            or not np.all(np.isfinite(current_spacing[:2]))
            or not np.allclose(
                current_spacing[:2], [row_spacing, col_spacing], rtol=1e-4, atol=1e-3
            )
        ):
            raise ValueError(
                f"Referenced image {slice_number} has inconsistent PixelSpacing."
            )

    # Basis for [row_index, col_index, slice_index] coordinates.
    row_axis = col_dir * row_spacing
    col_axis = row_dir * col_spacing
    validate_slice_positions(
        [ds.ImagePositionPatient for ds in sorted_slices], normal_dir
    )
    slice_axis = normal_dir * slice_spacing
    basis = np.column_stack((row_axis, col_axis, slice_axis))
    inv_basis = np.linalg.inv(basis)

    return {
        "origin": origin,
        "inv_basis": inv_basis,
        "basis": basis,
        "rows": rows,
        "cols": cols,
        "num_slices": len(sorted_slices),
        "spacing": (slice_spacing, row_spacing, col_spacing),
        "vdb_basis": np.column_stack((slice_axis, row_axis, col_axis)),
        "slice_axis_dir": slice_axis / np.linalg.norm(slice_axis),
        "row_axis_dir": row_axis / np.linalg.norm(row_axis),
        "col_axis_dir": col_axis / np.linalg.norm(col_axis),
    }


def _closed_contour_points(contour: pydicom.Dataset) -> np.ndarray | None:
    """Return finite polygon vertices, ignoring unsupported geometry types."""

    geometric_type = str(getattr(contour, "ContourGeometricType", None) or "CLOSED_PLANAR")
    if geometric_type.strip().upper() not in {"CLOSED_PLANAR", "CLOSEDPLANAR_XOR"}:
        return None
    points = np.asarray(getattr(contour, "ContourData", None), dtype=float).reshape((-1, 3))
    if len(points) < 3 or not np.all(np.isfinite(points)):
        raise ValueError("ContourData must contain at least three finite vertices.")
    return points


def _build_geometry_from_contours(dicom_structure: pydicom.Dataset):
    contour_sets = []
    for roi in getattr(dicom_structure, "ROIContourSequence", []):
        for contour in getattr(roi, "ContourSequence", []):
            try:
                points = _closed_contour_points(contour)
            except (TypeError, ValueError):
                # The mask pass counts malformed polygons for the import report.
                continue
            if points is not None:
                contour_sets.append(points)
    if not contour_sets:
        raise ValueError("No valid contour points found in this RT Structure Set.")

    all_points = np.concatenate(contour_sets, axis=0)
    centroid = np.mean(all_points, axis=0)

    normal_dir = None
    for points in contour_sets:
        base = points[0]
        for index in range(1, points.shape[0] - 1):
            v1 = points[index] - base
            v2 = points[index + 1] - base
            normal = np.cross(v1, v2)
            norm = float(np.linalg.norm(normal))
            if norm > 1e-6:
                normal_dir = normal / norm
                break
        if normal_dir is not None:
            break

    if normal_dir is None:
        cov = np.cov((all_points - centroid).T)
        eigvals, eigvecs = np.linalg.eigh(cov)
        normal_dir = eigvecs[:, int(np.argmin(eigvals))]
        normal_dir = normal_dir / np.linalg.norm(normal_dir)

    row_axis_dir = None
    for points in contour_sets:
        edge_vectors = np.diff(np.vstack((points, points[0])), axis=0)
        for edge in edge_vectors:
            projected = edge - np.dot(edge, normal_dir) * normal_dir
            length = float(np.linalg.norm(projected))
            if length > 1e-6:
                row_axis_dir = projected / length
                break
        if row_axis_dir is not None:
            break

    if row_axis_dir is None:
        trial = np.asarray([1.0, 0.0, 0.0], dtype=float)
        if abs(float(np.dot(trial, normal_dir))) > 0.9:
            trial = np.asarray([0.0, 1.0, 0.0], dtype=float)
        row_axis_dir = trial - np.dot(trial, normal_dir) * normal_dir
        row_axis_dir = row_axis_dir / np.linalg.norm(row_axis_dir)

    col_axis_dir = np.cross(normal_dir, row_axis_dir)
    col_axis_dir = col_axis_dir / np.linalg.norm(col_axis_dir)
    row_axis_dir = np.cross(col_axis_dir, normal_dir)
    row_axis_dir = row_axis_dir / np.linalg.norm(row_axis_dir)

    row_spacing = 1.0
    col_spacing = 1.0

    row_coords = all_points @ row_axis_dir
    col_coords = all_points @ col_axis_dir

    min_row = float(np.min(row_coords))
    max_row = float(np.max(row_coords))
    min_col = float(np.min(col_coords))
    max_col = float(np.max(col_coords))

    contour_slice_positions = []
    for points in contour_sets:
        projected = points @ normal_dir
        if np.ptp(projected) > CONTOUR_TOLERANCE_MM:
            raise ValueError("Structure contours do not lie on parallel planes.")
        contour_slice_positions.append(float(np.mean(projected)))

    unique_slices = []
    for value in sorted(contour_slice_positions):
        if not unique_slices or abs(value - unique_slices[-1]) > 1e-2:
            unique_slices.append(value)

    min_slice, max_slice = unique_slices[0], unique_slices[-1]
    slice_spacing = 1.0
    if len(unique_slices) > 1:
        # A missing contour plane leaves a gap. The median gap may move or
        # merge contours, so verify the inferred lattice against every plane.
        distances = np.asarray(unique_slices) - min_slice
        gaps = np.diff(distances)
        smallest_gap = float(np.min(gaps))
        # The smallest observed gap can itself span missing planes. Try
        # successively finer subdivisions, preferring the coarsest fit.
        # Bound refinement so noise cannot imply an enormous mask.
        slice_spacing = None
        for subdivisions in range(1, 65):
            # Count each gap separately: dividing the full extent by one
            # rounded gap miscounts the planes of a long stack.
            intervals = int(np.sum(np.rint(gaps * subdivisions / smallest_gap)))
            if intervals > 8192:
                break
            candidate = float(distances[-1]) / intervals
            indices = np.rint(distances / candidate)
            if np.all(np.diff(indices) > 0) and np.allclose(
                distances, indices * candidate, rtol=0, atol=position_tolerance(candidate)
            ):
                slice_spacing = candidate
                break
        if slice_spacing is None:
            raise ValueError("Could not infer uniform contour spacing. Supply the reference images.")

    rows = max(1, int(np.ceil((max_row - min_row) / row_spacing)) + 2)
    cols = max(1, int(np.ceil((max_col - min_col) / col_spacing)) + 2)
    # The planes were verified above to sit on whole multiples of the spacing,
    # so round: ceil turns a quotient of 119.0000001 into an extra empty slice.
    num_slices = max(1, int(np.rint((max_slice - min_slice) / slice_spacing)) + 1)

    origin = (
        (row_axis_dir * min_row)
        + (col_axis_dir * min_col)
        + (normal_dir * min_slice)
    )

    row_axis = row_axis_dir * row_spacing
    col_axis = col_axis_dir * col_spacing
    slice_axis = normal_dir * slice_spacing
    basis = np.column_stack((row_axis, col_axis, slice_axis))
    inv_basis = np.linalg.inv(basis)

    return {
        "origin": origin,
        "inv_basis": inv_basis,
        "basis": basis,
        "rows": rows,
        "cols": cols,
        "num_slices": num_slices,
        "spacing": (slice_spacing, row_spacing, col_spacing),
        "vdb_basis": np.column_stack((slice_axis, row_axis, col_axis)),
        "slice_axis_dir": slice_axis / np.linalg.norm(slice_axis),
        "row_axis_dir": row_axis / np.linalg.norm(row_axis),
        "col_axis_dir": col_axis / np.linalg.norm(col_axis),
    }


def _get_structure_frame_uid(dicom_structure: pydicom.Dataset) -> str:
    frame_uids = {getattr(dicom_structure, "FrameOfReferenceUID", None)}
    frame_uids.update(
        getattr(ref, "FrameOfReferenceUID", None)
        for ref in getattr(dicom_structure, "ReferencedFrameOfReferenceSequence", [])
    )
    frame_uids.update(
        getattr(roi, "ReferencedFrameOfReferenceUID", None)
        for roi in getattr(dicom_structure, "StructureSetROISequence", [])
    )
    known_frames = {str(uid) for uid in frame_uids if uid}
    if len(known_frames) > 1:
        raise ValueError("Structure contours reference multiple frames of reference.")
    return next(iter(known_frames), "")


def _polygon_mask(shape: tuple[int, int], polygon_rc: np.ndarray) -> np.ndarray:
    """Rasterise a closed polygon with the even-odd rule.

    Scanline based: an edge can only affect the rows it spans, so each row
    solves for its own crossings and fills by parity. Testing every edge
    against the whole bounding box instead costs O(edges x box area), which
    on a body/external contour (a near-full 512x512 box with hundreds of
    points) took over a second per slice and minutes per ROI.
    """

    rows, cols = shape
    if polygon_rc.shape[0] < 3:
        return np.zeros(shape, dtype=bool)

    poly_r = np.asarray(polygon_rc[:, 0], dtype=float)
    poly_c = np.asarray(polygon_rc[:, 1], dtype=float)

    min_r = max(int(np.floor(np.min(poly_r))), 0)
    max_r = min(int(np.ceil(np.max(poly_r))), rows - 1)
    min_c = max(int(np.floor(np.min(poly_c))), 0)
    max_c = min(int(np.ceil(np.max(poly_c))), cols - 1)
    mask = np.zeros(shape, dtype=bool)
    if min_r > max_r or min_c > max_c:
        return mask

    # Horizontal edges never cross a scanline and would divide by zero.
    r1, c1 = poly_r, poly_c
    r2, c2 = np.roll(poly_r, -1), np.roll(poly_c, -1)
    spans_rows = r1 != r2
    r1, c1, r2, c2 = r1[spans_rows], c1[spans_rows], r2[spans_rows], c2[spans_rows]
    if r1.size == 0:
        return mask

    # Integer indices are voxel centres (ImagePositionPatient references the
    # centre of the first voxel), so sample the polygon at integer coordinates.
    x = np.arange(min_c, max_c + 1, dtype=float)

    for row_index in range(min_r, max_r + 1):
        y = float(row_index)
        crossing = (r1 > y) != (r2 > y)
        if not crossing.any():
            continue
        y1, x1 = r1[crossing], c1[crossing]
        y2, x2 = r2[crossing], c2[crossing]
        crossings = np.sort((x2 - x1) * (y - y1) / (y2 - y1) + x1)
        # Inside where an odd number of crossings lies strictly to the right.
        to_the_right = crossings.size - np.searchsorted(crossings, x, side="right")
        mask[row_index, min_c : max_c + 1] = (to_the_right % 2) == 1

    return mask


def _contour_points_to_ijk(points_xyz: np.ndarray, origin: np.ndarray, inv_basis: np.ndarray) -> np.ndarray:
    diffs = points_xyz - origin
    return (inv_basis @ diffs.T).T


def _roi_display_color(roi_contour: pydicom.Dataset) -> tuple[float, float, float, float] | None:
    display_color = getattr(roi_contour, "ROIDisplayColor", None)
    if display_color is None:
        return None
    try:
        values = [float(component) for component in display_color]
    except (TypeError, ValueError):
        return None
    if len(values) < 3:
        return None
    return (values[0] / 255.0, values[1] / 255.0, values[2] / 255.0, 1.0)


def _scene_linear_color(
    color: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Convert an sRGB display colour to Blender's scene-linear space.

    ``ROIDisplayColor`` holds the display-referred values the planning system
    shows on screen, while object and shader colours in Blender are
    scene-linear. Written across unconverted, every mid-tone renders too
    bright and desaturated - an orange (255, 128, 0) comes out yellow.
    """

    red, green, blue = (srgb_to_linear(min(max(value, 0.0), 1.0)) for value in color[:3])
    return (red, green, blue, color[3])


def crop_mask_to_bounds(
    mask: np.ndarray, geometry
) -> tuple[np.ndarray, np.ndarray]:
    """Trim a full-grid mask to its occupied box and return the shifted origin.

    A structure typically fills a few percent of the CT grid, so writing every
    ROI at full grid extent produces hundreds of megabytes of almost-empty
    voxels per ROI. Cropping keeps the geometry identical by moving the origin
    to the patient position of the first retained voxel.

    The bounds come from three one-dimensional reductions rather than
    ``np.nonzero``, which would materialise three int64 indices per set voxel -
    more than twice the size of the mask itself on a large ROI.
    """

    origin = np.asarray(geometry["origin"], dtype=float)
    occupied_slices = np.any(mask, axis=(1, 2))
    if not occupied_slices.any():
        return mask, origin

    def _bounds(flags: np.ndarray) -> tuple[int, int]:
        indices = np.flatnonzero(flags)
        return int(indices[0]), int(indices[-1])

    slice_start, slice_end = _bounds(occupied_slices)
    row_start, row_end = _bounds(np.any(mask, axis=(0, 2)))
    col_start, col_end = _bounds(np.any(mask, axis=(0, 1)))
    cropped = mask[
        slice_start : slice_end + 1,
        row_start : row_end + 1,
        col_start : col_end + 1,
    ]

    # ``basis`` maps [row, col, slice] index offsets to patient millimetres.
    basis = np.asarray(geometry["basis"], dtype=float)
    shifted_origin = origin + basis @ np.asarray([row_start, col_start, slice_start], dtype=float)
    return np.ascontiguousarray(cropped), shifted_origin


def iter_roi_masks(
    dicom_structure: pydicom.Dataset, geometry, roi_numbers: Collection[int] | None = None
):
    """Yield ``(roi_name, mask, color, skipped_contours)`` one ROI at a time.

    Masks are produced lazily and kept as ``bool`` so only a single ROI volume
    is resident at a time; materialising every ROI as ``float64`` up front cost
    64x the memory and ran out of RAM on full-resolution structure sets.

    ``mask`` is ``None`` when an ROI rasterised to nothing. Those are still
    yielded so the caller can report an ROI that was dropped entirely rather
    than letting it vanish from the import silently.

    ``roi_numbers`` limits the ROIs that are rasterised; ``None`` means all.

    ``skipped_contours`` counts contours that could not be rasterised at all -
    including off-grid planes, tilted contours and malformed coordinates.
    """

    roi_names = {}
    for roi in getattr(dicom_structure, "StructureSetROISequence", []):
        roi_number = int(float_or(getattr(roi, "ROINumber", -1), -1))
        roi_names[roi_number] = str(getattr(roi, "ROIName", "") or f"ROI_{roi_number}")

    rows = geometry["rows"]
    cols = geometry["cols"]
    num_slices = geometry["num_slices"]
    origin = geometry["origin"]
    inv_basis = geometry["inv_basis"]
    slice_spacing = geometry["spacing"][0]
    tolerance_mm = _contour_tolerance(slice_spacing)

    for roi_contour in getattr(dicom_structure, "ROIContourSequence", []):
        roi_number = int(float_or(getattr(roi_contour, "ReferencedROINumber", -1), -1))
        if roi_numbers is not None and roi_number not in roi_numbers:
            continue
        roi_name = roi_names.get(roi_number, f"ROI_{roi_number}")
        volume_mask = np.zeros((num_slices, rows, cols), dtype=bool)
        skipped = 0

        for contour in getattr(roi_contour, "ContourSequence", []):
            try:
                points_xyz = _closed_contour_points(contour)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if points_xyz is None:
                continue

            ijk = _contour_points_to_ijk(points_xyz, origin, inv_basis)
            if np.ptp(ijk[:, 2]) * slice_spacing > tolerance_mm:
                # A mask slice cannot represent a polygon tilted across planes.
                skipped += 1
                continue
            plane = float(np.mean(ijk[:, 2]))
            slice_index = int(np.rint(plane))
            # Never fold contours on a missing plane onto a neighbouring
            # slice, where XOR can erase valid contours.
            distance_mm = abs(plane - slice_index) * slice_spacing
            if not 0 <= slice_index < num_slices or distance_mm > tolerance_mm:
                skipped += 1
                continue

            polygon_rc = ijk[:, :2]
            polygon_mask = _polygon_mask((rows, cols), polygon_rc)

            # XOR composition matches typical RTSTRUCT contour hole semantics.
            volume_mask[slice_index] ^= polygon_mask

        color = _roi_display_color(roi_contour)
        if np.any(volume_mask):
            yield roi_name, volume_mask, color, skipped
        else:
            yield roi_name, None, color, skipped


def _name_after_roi(obj, roi_name: str) -> None:
    """Give an imported structure object its ROI name.

    The VDB file name has to be sanitised for the filesystem, which turned
    "PTV 70/35" into "PTV 70_35" and an ROI called "CON" into "_volume_CON"
    in the outliner. Blender names accept any character, so the object and
    its volume datablock carry the ROI name exactly; Blender itself adds a
    ".001" suffix when the name is already taken.
    """

    try:
        obj.name = roi_name
        data = getattr(obj, "data", None)
        if data is not None:
            data.name = roi_name
    except (AttributeError, TypeError, ValueError, RuntimeError):
        # A cosmetic rename must never fail an import that already succeeded.
        pass


def _place_structure(obj, ct_anchor, roi_origin, geometry) -> None:
    if ct_anchor and align_object_to_ct_frame(
        obj, ct_anchor, roi_origin, geometry["vdb_basis"], geometry["spacing"]
    ):
        return
    set_object_patient_transform(
        obj,
        roi_origin,
        geometry["slice_axis_dir"],
        geometry["row_axis_dir"],
        geometry["col_axis_dir"],
    )


def _is_left_handed_placement(ct_anchor, geometry) -> bool:
    """Return ``True`` when the structure placement matrix has negative determinant."""

    basis_det = float(np.linalg.det(np.asarray(geometry["vdb_basis"], dtype=float)))
    if ct_anchor is not None:
        patient_to_world = ct_patient_to_world(ct_anchor)
        if patient_to_world is not None:
            linear = np.array([list(row)[:3] for row in patient_to_world][:3], dtype=float)
            world_det = float(np.linalg.det(linear))
            if world_det != 0.0:
                return basis_det * world_det < 0.0
    return basis_det < 0.0


def _right_handed_mesh_geometry(ct_anchor, geometry) -> tuple[dict, bool]:
    """Return ``(placement geometry, mirrored)`` with positive world determinant."""

    if not _is_left_handed_placement(ct_anchor, geometry):
        return geometry, False
    mirrored_basis = np.asarray(geometry["vdb_basis"], dtype=float).copy()
    mirrored_basis[:, 0] = -mirrored_basis[:, 0]
    return (
        {
            **geometry,
            "vdb_basis": mirrored_basis,
            "slice_axis_dir": -np.asarray(geometry["slice_axis_dir"], dtype=float),
        },
        True,
    )


def _new_structure_mesh(
    mask, spacing, roi_name: str, color, smoothing: int, *, mirror_x: bool = False
):
    """Create the surface of a mask in the same local space as its volume."""

    points, quads = extract_surface(mask, spacing, 0.5)
    if not len(quads):
        raise ValueError("no surface could be extracted")
    points = smooth_surface(points, quads, smoothing)
    if mirror_x:
        points, quads = mirror_surface_x(points, quads)
    mesh = new_mesh(roi_name, points, quads)
    mesh.materials.append(
        surface_material(f"MedBlend Surface - {roi_name}", color or _DEFAULT_MESH_COLOR)
    )
    obj = bpy.data.objects.new(roi_name, mesh)
    _link_object_to_context_collection(obj)
    return obj


def load_structures(
    file_path: Path,
    roi_numbers: Collection[int] | None = None,
    representation: str = VOLUME,
    smoothing: int = DEFAULT_SMOOTHING,
    reference_paths: Sequence[Path] | None = None,
) -> bool:
    structure_file_path = Path(file_path)
    directory_path = structure_file_path.parent

    try:
        dicom_structure = pydicom.dcmread(structure_file_path)
    except Exception as exc:
        show_message_box(f"Unable to read structure file: {exc}", "Error", "ERROR")
        return False

    if not is_structure_file(dicom_structure):
        show_message_box("Selected file is not an RT Structure Set.", "Error", "ERROR")
        return False

    try:
        if reference_paths is None:
            image_slices = _load_reference_image_slices(directory_path, dicom_structure)
        else:
            image_slices = _load_reference_image_slices(
                directory_path, dicom_structure, reference_paths
            )
        image_slices, _volume_count = select_volume(image_slices)
        if image_slices:
            geometry = _build_geometry(image_slices)
        else:
            geometry = _build_geometry_from_contours(dicom_structure)
    except Exception as exc:
        show_message_box(
            f"Unable to convert RT Structure contours: {exc}",
            "Error",
            "ERROR",
        )
        return False

    spacing = geometry["spacing"]
    frame_uid = _get_structure_frame_uid(dicom_structure)
    ct_anchor = find_ct_anchor(frame_uid)
    mesh_geometry, mirror_mesh = _right_handed_mesh_geometry(ct_anchor, geometry)

    imported_count = 0
    failed_names: list[str] = []
    empty_names: list[str] = []
    # Collected rather than shown per ROI: a structure set whose volumes cannot
    # be written (no openvdb, unwritable temp directory) fails for every single
    # ROI, and one dialog each would bury the scene in popups.
    write_errors: list[str] = []
    skipped_contours = 0
    fatal_error = None

    roi_total = (
        len(roi_numbers)
        if roi_numbers is not None
        else len(getattr(dicom_structure, "ROIContourSequence", None) or [])
    )
    try:
        roi_masks = iter_roi_masks(dicom_structure, geometry, roi_numbers)
        with progress(roi_total) as step:
            for index, (roi_name, mask, display_color, skipped) in enumerate(roi_masks):
                step(index)
                skipped_contours += skipped
                if mask is None:
                    empty_names.append(roi_name)
                    continue

                # Crop before writing so each ROI only occupies its own bounding
                # box rather than the whole CT grid.
                cropped, roi_origin = crop_mask_to_bounds(mask, geometry)
                del mask

                # ROIDisplayColor is an sRGB display colour; Blender wants
                # scene-linear for both the object and its material.
                color = _scene_linear_color(display_color) if display_color else None
                placed: list[tuple[bpy.types.Object, dict]] = []
                if representation in (VOLUME, BOTH):
                    result = write_vdb_volume(
                        cropped, spacing, f"{roi_name}.vdb", on_error=write_errors.append
                    )
                    if not result:
                        # One unwritable ROI should not discard the ones that worked.
                        failed_names.append(roi_name)
                        continue
                    _output_path, volume_object = result
                    _name_after_roi(volume_object, roi_name)
                    apply_structure_material(volume_object, roi_name, color)
                    placed.append((volume_object, geometry))
                if representation in (MESH, BOTH):
                    name = roi_name if representation == MESH else f"{roi_name} mesh"
                    try:
                        placed.append(
                            (
                                _new_structure_mesh(
                                    cropped, spacing, name, color, smoothing, mirror_x=mirror_mesh
                                ),
                                mesh_geometry,
                            )
                        )
                    except Exception as exc:
                        write_errors.append(f"{roi_name}: {exc}")
                        failed_names.append(roi_name)

                for obj, placement_geometry in placed:
                    if color:
                        obj.color = color
                    obj["medblend_roi_name"] = roi_name
                    _place_structure(obj, ct_anchor, roi_origin, placement_geometry)
                if placed:
                    imported_count += 1
    except Exception as exc:
        # Structures imported before the failure are already in the scene, so
        # report the error but keep them rather than reporting a clean cancel.
        fatal_error = exc

    skipped_note = (
        f"{skipped_contours} contour(s) could not be rasterised and were skipped "
        "(missing or off-grid slice, tilted plane, or malformed coordinates). "
        "Check that the complete reference series is available."
    )
    if imported_count == 0:
        if fatal_error:
            message = f"Unable to convert RT Structure contours: {fatal_error}"
        elif write_errors:
            # Every ROI failed to write; the reason is the same for all of them
            # and would otherwise be lost now that it is no longer popped up.
            message = f"No structures could be written. {write_errors[0]}"
        else:
            message = "No contour masks were generated from this RT Structure Set."
        if skipped_contours:
            message += " " + skipped_note
        show_message_box(message, "Error", "ERROR")
        return False

    notes = []
    if not frame_uid:
        notes.append("Missing FrameOfReferenceUID. Structures kept in patient coordinates without CT registration")
    if fatal_error:
        notes.append(f"import stopped early: {fatal_error}")
    if failed_names:
        note = f"{len(failed_names)} structure(s) could not be written: {', '.join(failed_names[:5])}"
        if write_errors:
            note += f" ({write_errors[0]})"
        notes.append(note)
    if empty_names:
        notes.append(
            f"{len(empty_names)} structure(s) produced no voxels and were skipped: "
            f"{', '.join(empty_names[:5])}"
        )
    if skipped_contours:
        notes.append(skipped_note)
    if notes:
        show_message_box(
            f"Imported {imported_count} structure(s). " + ". ".join(notes) + ".",
            "Structure Import Warnings",
            "INFO",
        )

    return True
