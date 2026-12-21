"""Proton (RT Ion) plan import helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import bpy
import pydicom
from mathutils import Matrix

from .blender_utils import add_data_fields, create_object
from .node_groups import apply_proton_spots_geo_nodes
from .ui_utils import show_message_box
from .volume_utils import ct_patient_to_world, find_ct_anchor, place_relative_to_ct


RT_ION_PLAN_STORAGE_UID = "1.2.840.10008.5.1.4.1.1.481.8"


@dataclass(frozen=True)
class _BeamGeometry:
    """Patient-space geometry inherited at one ion control point."""

    gantry_angle: float = 0.0
    couch_angle: float = 0.0
    isocenter_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class _SpotGroup:
    """Spots that share one patient-space beam transform."""

    geometry: _BeamGeometry
    x_vals: list[float] = field(default_factory=list)
    y_vals: list[float] = field(default_factory=list)
    energies: list[float] = field(default_factory=list)
    weights: list[float] = field(default_factory=list)
    control_point_indices: list[int] = field(default_factory=list)


def is_proton_plan(ds: pydicom.Dataset) -> bool:
    """Return ``True`` when the dataset represents an RT Ion plan.

    Real RT Ion Plan files carry ``Modality`` "RTPLAN" - the RT Series module
    shares its enumerated values with the conventional RT Plan IOD, and the
    ion variant is identified by its SOP Class UID instead. Matching only on a
    literal "RTION" modality rejected every standards-conformant plan, so
    accept the SOP Class UID, and otherwise fall back to an RT plan that
    actually carries an ``IonBeamSequence``.
    """

    try:
        if str(getattr(ds, "SOPClassUID", "")) == RT_ION_PLAN_STORAGE_UID:
            return True
        modality = str(getattr(ds, "Modality", "")).upper().strip()
        if modality == "RTION":
            return True
        if modality == "RTPLAN" and getattr(ds, "IonBeamSequence", None) is not None:
            return True
    except Exception:
        return False
    return False


def _as_float_list(values) -> list[float]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        return []
    if isinstance(values, Iterable):
        return [float(value) for value in values]
    return [float(values)]


def _spot_control_point_data(
    control_point: pydicom.Dataset,
    inherited_energy: float | None = None,
) -> tuple[list[float], list[float], float]:
    """Validate and return spot positions, weights and nominal energy.

    Malformed values are isolated to their control point so one bad energy
    layer does not abort beams that have already imported or prevent later
    valid layers from being processed.
    """

    try:
        positions = _as_float_list(getattr(control_point, "ScanSpotPositionMap", None))
        weights = _as_float_list(getattr(control_point, "ScanSpotMetersetWeights", None))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("spot positions or weights contain a non-numeric value") from exc

    if not positions or not weights:
        raise ValueError("spot positions or weights are missing")
    if len(positions) % 2 != 0:
        raise ValueError("the spot position map contains an odd number of values")

    spot_count = len(positions) // 2
    if len(weights) != spot_count:
        raise ValueError(
            f"the position map contains {spot_count} spots but {len(weights)} weights"
        )

    declared_count = getattr(control_point, "NumberOfScanSpotPositions", None)
    if declared_count not in (None, ""):
        try:
            declared_count = int(declared_count)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("NumberOfScanSpotPositions is non-numeric") from exc
        if declared_count != spot_count:
            raise ValueError(
                f"NumberOfScanSpotPositions is {declared_count}, but the position map "
                f"contains {spot_count} spots"
            )

    raw_energy = getattr(control_point, "NominalBeamEnergy", inherited_energy)
    try:
        nominal_energy_mev = float(raw_energy)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("NominalBeamEnergy is missing or non-numeric") from exc

    numeric_values = positions + weights + [nominal_energy_mev]
    if not all(math.isfinite(value) for value in numeric_values):
        raise ValueError("spot positions, weights and energy must all be finite")
    if nominal_energy_mev <= 0:
        raise ValueError("NominalBeamEnergy must be greater than zero")
    if any(weight < 0 for weight in weights):
        raise ValueError("spot meterset weights cannot be negative")

    return positions, weights, nominal_energy_mev / 1000.0


def _patient_position(dataset: pydicom.Dataset, beam: pydicom.Dataset | None = None) -> str:
    """Resolve one unambiguous patient orientation for this beam."""
    setups = list(getattr(dataset, "PatientSetupSequence", None) or [])
    reference = getattr(beam, "ReferencedPatientSetupNumber", None)
    if reference not in (None, ""):
        matches = [
            setup for setup in setups
            if str(getattr(setup, "PatientSetupNumber", "")) == str(reference)
        ]
        if len(matches) != 1:
            raise ValueError(f"patient setup {reference} is missing or duplicated")
        setups = matches
    positions = {str(getattr(s, "PatientPosition", "") or "").strip().upper() for s in setups}
    if len(positions) > 1:
        raise ValueError("ambiguous patient setup")
    return next(iter(positions), "")


# IEC 61217 fixed (room) axes coincide with the head-first supine patient axes
# used throughout this module. Every other axial setup is that frame rolled
# about the patient's long axis, and feet-first setups are additionally turned
# end for end about the anterior-posterior axis.
_SETUP_ROLL = {"S": 0.0, "P": 180.0, "DL": -90.0, "DR": 90.0}


def is_supported_setup(position: str) -> bool:
    """``True`` for the eight axial DICOM patient positions (HFS ... FFDL)."""

    return position[:2] in ("HF", "FF") and position[2:] in _SETUP_ROLL


def setup_rotation(position: str) -> Matrix:
    """Rotation taking head-first supine room axes to ``position``'s.

    Applied on the patient side of the couch and gantry rotations, it turns a
    beam built for an HFS patient into the same beam for a patient lying in
    ``position``. For HFS it is the identity.
    """

    rotation = Matrix.Rotation(math.radians(_SETUP_ROLL[position[2:]]), 4, "Z")
    if position.startswith("FF"):
        rotation = rotation @ Matrix.Rotation(math.pi, 4, "Y")
    return rotation


def _radiation_type(beam: pydicom.Dataset) -> str:
    """Return the normalised DICOM Radiation Type for an ion beam."""

    return str(getattr(beam, "RadiationType", "") or "").strip().upper()


def _beam_weight_scales(
    dataset: pydicom.Dataset, beams: list[pydicom.Dataset]
) -> list[float] | None:
    """Return the factor turning each beam's spot weights into its meterset.

    Spot weights are only relative to their own beam's
    FinalCumulativeMetersetWeight, so they compare between beams only once
    scaled by BeamMeterset. Returns ``None`` unless that is known, in the same
    unit, for every beam: scaling just some of them would be misleading.
    """

    try:
        metersets: dict[int, float] = {}
        for group in getattr(dataset, "FractionGroupSequence", None) or []:
            for reference in getattr(group, "ReferencedBeamSequence", None) or []:
                raw_meterset = getattr(reference, "BeamMeterset", None)
                if raw_meterset in (None, ""):
                    continue
                number = int(reference.ReferencedBeamNumber)
                meterset = _finite_float(raw_meterset, "BeamMeterset")
                if metersets.setdefault(number, meterset) != meterset:
                    return None

        if len({str(getattr(beam, "PrimaryDosimeterUnit", "") or "MU") for beam in beams}) > 1:
            return None
        scales = []
        for beam in beams:
            meterset = metersets[int(beam.BeamNumber)]
            final = _finite_float(
                getattr(beam, "FinalCumulativeMetersetWeight", None),
                "FinalCumulativeMetersetWeight",
            )
            if meterset <= 0 or final <= 0:
                return None
            scales.append(meterset / final)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    return scales


def _finite_float(value, attribute_name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{attribute_name} is non-numeric") from exc
    if not math.isfinite(result):
        raise ValueError(f"{attribute_name} must be finite")
    return result


def _control_point_geometry(
    control_point: pydicom.Dataset,
    previous: _BeamGeometry | None = None,
) -> _BeamGeometry:
    """Resolve geometry at a control point, inheriting omitted attributes.

    DICOM permits attributes that remain constant for the whole beam to be
    present only at the first control point. Treating an omitted gantry,
    patient-support angle, or isocentre as zero on every later energy layer
    rotates or translates otherwise valid spot maps away from the patient.
    """

    if previous is None:
        previous = _BeamGeometry()

    raw_gantry = getattr(control_point, "GantryAngle", None)
    gantry_angle = (
        previous.gantry_angle
        if raw_gantry in (None, "")
        else _finite_float(raw_gantry, "GantryAngle")
    )

    raw_couch = getattr(control_point, "PatientSupportAngle", None)
    couch_angle = (
        previous.couch_angle
        if raw_couch in (None, "")
        else _finite_float(raw_couch, "PatientSupportAngle")
    )

    raw_isocenter = getattr(control_point, "IsocenterPosition", None)
    if raw_isocenter is None:
        isocenter_mm = previous.isocenter_mm
    else:
        try:
            value_count = len(raw_isocenter)
        except TypeError as exc:
            raise ValueError("IsocenterPosition must contain three values") from exc
        if value_count == 0:
            isocenter_mm = previous.isocenter_mm
        elif value_count != 3:
            raise ValueError("IsocenterPosition must contain three values")
        else:
            isocenter_mm = tuple(
                _finite_float(value, "IsocenterPosition") for value in raw_isocenter
            )

    return _BeamGeometry(gantry_angle, couch_angle, isocenter_mm)


def _collect_spot_groups(
    control_points: Iterable[pydicom.Dataset],
) -> tuple[list[_SpotGroup], list[str]]:
    """Collect irradiation-segment spot maps by their patient transform.

    Every DICOM ion irradiation segment is a pair of control points. The
    first item carries the delivered spot weights. Separate transforms are
    retained for stepped or dynamic arc plans instead of placing the entire
    beam at the geometry of control point zero.
    """

    control_points = list(control_points)
    warnings: list[str] = []
    resolved_geometry: list[_BeamGeometry | None] = []
    current_geometry = _BeamGeometry()
    energies = []
    energy = None

    for index, control_point in enumerate(control_points):
        # Resolve every CP, including segment ends and skipped spot maps.
        # Explicitly invalid energies must never reuse an older valid value.
        energy = getattr(control_point, "NominalBeamEnergy", energy)
        energies.append(energy)
        try:
            current_geometry = _control_point_geometry(control_point, current_geometry)
            resolved_geometry.append(current_geometry)
        except ValueError as exc:
            resolved_geometry.append(None)
            warnings.append(f"control point {index} has invalid geometry: {exc}")

    if len(control_points) % 2:
        warnings.append(
            "the IonControlPointSequence has an odd number of control points; "
            "the final unpaired control point was interpreted as a segment start"
        )

    groups_by_geometry: dict[_BeamGeometry, _SpotGroup] = {}
    for index in range(0, len(control_points), 2):
        geometry = resolved_geometry[index]
        if geometry is None:
            continue

        control_point = control_points[index]
        try:
            positions, weights, nominal_energy = _spot_control_point_data(control_point, energies[index])
        except ValueError as exc:
            warnings.append(f"control point {index} was skipped: {exc}")
            continue

        end_index = index + 1
        if end_index < len(control_points):
            end_geometry = resolved_geometry[end_index]
            if end_geometry is not None and end_geometry != geometry:
                warnings.append(
                    f"control point pair {index}-{end_index} changes gantry, couch, or "
                    "isocentre during irradiation; its spots are shown at the segment's "
                    "starting geometry"
                )

        group = groups_by_geometry.setdefault(geometry, _SpotGroup(geometry))
        group.control_point_indices.append(index)
        for spot_index, weight in enumerate(weights):
            position_index = spot_index * 2
            group.x_vals.append(positions[position_index] / 1000.0)
            group.y_vals.append(positions[position_index + 1] / 1000.0)
            group.energies.append(nominal_energy)
            group.weights.append(weight)

    return list(groups_by_geometry.values()), warnings


# The Proton_Spots node group places each spot at the object-local position
# (spot_x, spot_y, spot_E), so the object's local axes are the IEC 61217 beam
# limiting device axes. For a head-first supine patient at gantry and couch
# zero those map into DICOM patient coordinates as:
#
#     X_b (spot_x) -> +X   patient left
#     Y_b (spot_y) -> +Z   patient superior
#     Z_b (spot_E) -> -Y   patient anterior, back towards the source
#
# which is a +90 degree rotation about X. Leaving it out - as an identity base
# frame does - puts the spot plane in the DICOM XY plane, so spot_y runs
# anterior-posterior instead of superior-inferior, and the gantry rotation
# about +Z never moves the beam axis off the patient's long axis at all.
IEC_BEAM_TO_DICOM = Matrix.Rotation(math.radians(90.0), 4, "X")


def _beam_world_matrix_from_geometry(
    geometry: _BeamGeometry, patient_setup: Matrix | None = None
) -> Matrix:
    """Build a beam transform from already-resolved DICOM geometry.

    ``patient_setup`` is :func:`setup_rotation` for the beam's patient
    position; leaving it out places the beam for a head-first supine patient.
    """

    rotation = (
        Matrix.Rotation(math.radians(geometry.couch_angle), 4, "Y")
        @ Matrix.Rotation(math.radians(geometry.gantry_angle), 4, "Z")
        @ IEC_BEAM_TO_DICOM
    )
    if patient_setup is not None:
        rotation = patient_setup @ rotation
    translation = tuple(value / 1000.0 for value in geometry.isocenter_mm)
    return Matrix.Translation(translation) @ rotation


def _beam_world_matrix(control_point: pydicom.Dataset) -> Matrix:
    """Build the beam object's world matrix in DICOM patient coordinates.

    Describes a head-first supine (HFS) patient; other setups are handled by
    the ``patient_setup`` rotation of
    :func:`_beam_world_matrix_from_geometry`. The IEC gantry rotation axis is
    then the patient superior-inferior axis (DICOM +Z), and the couch
    (PatientSupportAngle) turns the beam about the room-vertical axis, which
    lies along DICOM Y. Composing couch after gantry reproduces the standard
    beam direction of travel ``(-sinG cosT, cosG, sinG sinT)``: gantry 0 enters
    anteriorly and gantry 90 is a left lateral beam.

    ``spot_E`` is stacked along +Z_b, so higher energy layers are drawn further
    back towards the source rather than deeper into the patient. That is the
    existing depiction, kept as-is; the sign of the attribute is what would
    change it, not this matrix.
    """

    return _beam_world_matrix_from_geometry(_control_point_geometry(control_point))


def load_proton_plan(file_path: Path) -> bool:
    try:
        dataset = pydicom.dcmread(file_path)
    except Exception as exc:
        show_message_box(f"Unable to read file: {exc}", "Error", "ERROR")
        return False

    if not is_proton_plan(dataset):
        show_message_box("Selected file is not an RT Ion proton plan.", "Error", "ERROR")
        return False

    ion_beams = getattr(dataset, "IonBeamSequence", None)
    if not ion_beams:
        show_message_box("RT Ion plan is missing IonBeamSequence.", "Error", "ERROR")
        return False

    warnings: list[str] = []

    # Beams are placed in DICOM patient coordinates. Dose and structures go
    # through the matching CT so they follow it after the user has moved it;
    # beams have to do the same or they are left behind at the old position.
    frame_uid = str(getattr(dataset, "FrameOfReferenceUID", "") or "")
    if not frame_uid.strip():
        warnings.append("Missing FrameOfReferenceUID. Spots kept in patient coordinates without CT registration")
    ct_anchor = find_ct_anchor(frame_uid)
    patient_to_world = ct_patient_to_world(ct_anchor) if ct_anchor is not None else None
    if patient_to_world is not None and patient_to_world.determinant() == 0:
        show_message_box("Cannot register proton spots to a CT with zero scale.", "Error", "ERROR")
        return False

    imported_beam_count = 0
    imported_object_count = 0
    spot_objects = []
    max_spot_weight = 0.0

    proton_indices = [
        index for index, beam in enumerate(ion_beams) if _radiation_type(beam) in ("", "PROTON")
    ]
    scales = _beam_weight_scales(dataset, [ion_beams[index] for index in proton_indices])
    weight_scales = dict(zip(proton_indices, scales, strict=True)) if scales else {}
    if scales is None and len(proton_indices) > 1:
        warnings.append(
            "Beam metersets are missing or inconsistent, so spot sizes and colours "
            "are not comparable between beams"
        )

    for beam_index, beam in enumerate(ion_beams):
        radiation_type = _radiation_type(beam)
        if radiation_type and radiation_type != "PROTON":
            warnings.append(
                f"Beam {beam_index} uses RadiationType {radiation_type} and was skipped; "
                "MedBlend's spot visualisation is proton-specific."
            )
            continue
        if not radiation_type:
            warnings.append(
                f"Beam {beam_index} is missing RadiationType; it was treated as PROTON."
            )

        control_points = getattr(beam, "IonControlPointSequence", None)
        if not control_points:
            warnings.append(f"Beam {beam_index} has no control points.")
            continue

        spot_groups, beam_warnings = _collect_spot_groups(control_points)
        warnings.extend(f"Beam {beam_index} {message}." for message in beam_warnings)
        if not spot_groups:
            warnings.append(f"Beam {beam_index} did not contain any valid scan spot data.")
            continue

        # Gantry and couch angles are room angles, so the patient's setup
        # decides which way round the room sits in patient coordinates.
        try:
            patient_position = _patient_position(dataset, beam)
        except ValueError as exc:
            warnings.append(f"Beam {beam_index} skipped: {exc}")
            continue
        patient_setup = None
        if is_supported_setup(patient_position):
            patient_setup = setup_rotation(patient_position)
        elif patient_position:
            warnings.append(
                f"Beam {beam_index} has unsupported patient position "
                f"{patient_position}; its orientation assumes HFS."
            )

        beam_name = str(getattr(beam, "BeamName", "") or "")
        try:
            beam_number = int(getattr(beam, "BeamNumber", beam_index))
        except (TypeError, ValueError, OverflowError):
            beam_number = beam_index
            warnings.append(
                f"Beam {beam_index} has an invalid BeamNumber; index {beam_index} was used."
            )
        imported_group_count = 0
        weight_scale = weight_scales.get(beam_index, 1.0)
        for group_index, group in enumerate(spot_groups):
            spot_weights = [weight * weight_scale for weight in group.weights]
            count = len(spot_weights)
            suffix = "" if len(spot_groups) == 1 else f"_{group_index}"
            mesh = bpy.data.meshes.new(name=f"proton_spots_{beam_index}{suffix}")
            # Add the vertices before the attribute layers so each layer is
            # created already sized to the point domain.
            mesh.vertices.add(count)
            add_data_fields(mesh, ["spot_x", "spot_y", "spot_E", "spot_weight"])

            mesh.attributes["spot_x"].data.foreach_set("value", group.x_vals)
            mesh.attributes["spot_y"].data.foreach_set("value", group.y_vals)
            mesh.attributes["spot_E"].data.foreach_set("value", group.energies)
            mesh.attributes["spot_weight"].data.foreach_set("value", spot_weights)
            coords = [0.0] * (count * 3)
            coords[::3] = [0.01 * row for row in range(count)]
            mesh.vertices.foreach_set("co", coords)

            mesh.validate()
            mesh.update()

            if not mesh.vertices:
                bpy.data.meshes.remove(mesh)
                continue

            obj = create_object(mesh, mesh.name)
            beam_matrix = _beam_world_matrix_from_geometry(group.geometry, patient_setup)
            if patient_to_world is None:
                obj.matrix_world = beam_matrix
            else:
                place_relative_to_ct(obj, ct_anchor, patient_to_world, beam_matrix)
            obj["medblend_beam_number"] = beam_number
            obj["medblend_control_point_indices"] = group.control_point_indices
            if beam_name:
                obj["medblend_beam_name"] = beam_name
            spot_objects.append(obj)
            max_spot_weight = max(max_spot_weight, *spot_weights)
            imported_group_count += 1
            imported_object_count += 1

        if imported_group_count:
            imported_beam_count += 1

    # Applied once the whole plan has been read, so every beam's spots share
    # one weight window and size scale and stay comparable with each other.
    for obj in spot_objects:
        apply_proton_spots_geo_nodes(
            node_tree_name="Proton_Spots",
            obj=obj,
            weight_range=(0.0, max_spot_weight),
        )

    if imported_beam_count == 0:
        show_message_box(
            "No proton beam spot data could be imported from this RT Ion plan. " + "; ".join(warnings[:3]),
            "Error",
            "ERROR",
        )
        return False

    if warnings:
        preview = "; ".join(warnings[:3])
        if len(warnings) > 3:
            preview += f"; and {len(warnings) - 3} more"
        show_message_box(
            f"Imported {imported_beam_count} beam(s) as {imported_object_count} object(s) "
            f"with {len(warnings)} warning(s): {preview}",
            "Proton Import Warnings",
            "INFO",
        )

    return True
