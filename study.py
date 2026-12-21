"""Find everything importable in a DICOM study folder and import it together."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import pydicom

from .ct import load_ct_series
from .dicom_util import check_dicom_image_type
from .dose import load_dose
from .photon_plan import load_photon_plan
from .plan import is_proton_plan, load_proton_plan
from .presets import NO_PRESET
from .progress import progress
from .structure import VOLUME, list_structures, load_structures
from .ui_utils import collect_messages

IMAGE, STRUCTURE, DOSE, PHOTON, PROTON = "IMAGE", "STRUCTURE", "DOSE", "PHOTON", "PROTON"

#: Images come first because everything else registers to them.
IMPORT_ORDER = (IMAGE, STRUCTURE, DOSE, PHOTON, PROTON)

#: Guards against picking a whole drive by mistake.
MAX_FILES = 50_000

_SKIPPED_SUFFIXES = {".vdb", ".blend", ".blend1", ".png", ".jpg", ".zip", ".exe", ".dll"}


@dataclass
class StudyItem:
    kind: str
    label: str
    path: Path
    #: Every file of an image series; just ``path`` for anything else.
    paths: list[Path] = field(default_factory=list)
    selected: bool = True
    series_uid: str = ""
    patient: str = ""
    rois: list = field(default_factory=list)


def _files(folder: Path) -> list[Path]:
    found: list[Path] = []
    for directory, folders, names in os.walk(folder):
        folders.sort()
        for name in sorted(names):
            path = Path(directory) / name
            if path.suffix.lower() in _SKIPPED_SUFFIXES:
                continue
            found.append(path)
            if len(found) > MAX_FILES:
                raise ValueError(
                    f"The folder holds more than {MAX_FILES:,} files. Choose a single study."
                )
    return found


def _text(dataset, *names) -> str:
    for name in names:
        value = str(getattr(dataset, name, "") or "").strip()
        if value:
            return value
    return ""


def _referenced_series(structure) -> set[str]:
    uids = set()
    for frame in getattr(structure, "ReferencedFrameOfReferenceSequence", None) or []:
        for study in getattr(frame, "RTReferencedStudySequence", None) or []:
            for series in getattr(study, "RTReferencedSeriesSequence", None) or []:
                uids.add(_text(series, "SeriesInstanceUID"))
    return uids - {""}


def scan_study(folder: Path) -> list[StudyItem]:
    """List the importable contents of ``folder`` and its subfolders."""

    series: dict[str, StudyItem] = {}
    slice_counts: dict[str, int] = {}
    others: list[StudyItem] = []
    referenced: set[str] = set()
    seen: set[str] = set()
    plan_doses = set()

    files = _files(Path(folder))
    with progress(len(files)) as step:
        for index, path in enumerate(files):
            step(index)
            try:
                ds = pydicom.dcmread(path, stop_before_pixels=True)
                modality = _text(ds, "Modality")
                # The same object can be exported to several subfolders.
                sop_uid = _text(ds, "SOPInstanceUID")
                if not modality or (sop_uid and sop_uid in seen):
                    continue
                patient = _text(ds, "PatientID", "PatientName")

                if check_dicom_image_type(ds):
                    uid = _text(ds, "SeriesInstanceUID")
                    if not uid:
                        continue
                    item = series.get(uid)
                    if item is None:
                        name = _text(ds, "SeriesDescription", "ProtocolName") or "unnamed series"
                        item = StudyItem(
                            IMAGE, f"{modality}: {name}", path, series_uid=uid, patient=patient
                        )
                        series[uid] = item
                    item.paths.append(path)
                    slice_counts[uid] = slice_counts.get(uid, 0) + int(
                        getattr(ds, "NumberOfFrames", None) or 1
                    )
                elif modality == "RTSTRUCT":
                    referenced |= _referenced_series(ds)
                    rois = list_structures(ds)
                    name = _text(ds, "StructureSetLabel", "SeriesDescription") or path.name
                    others.append(
                        StudyItem(STRUCTURE, f"Structures: {name} ({len(rois)} ROIs)", path,
                                  [path], patient=patient, rois=rois)
                    )
                elif modality == "RTDOSE":
                    summation = _text(ds, "DoseSummationType")
                    name = _text(ds, "SeriesDescription") or path.name
                    item = StudyItem(DOSE, f"Dose: {name} {summation}".strip(), path, [path],
                                     patient=patient)
                    others.append(item)
                    if summation in ("PLAN", "MULTI_PLAN"):
                        plan_doses.add(id(item))
                elif is_proton_plan(ds) or getattr(ds, "BeamSequence", None):
                    proton = is_proton_plan(ds)
                    name = _text(ds, "RTPlanLabel", "RTPlanName") or path.name
                    others.append(
                        StudyItem(PROTON if proton else PHOTON,
                                  f"{'Proton' if proton else 'Photon'} plan: {name}", path,
                                  [path], patient=patient)
                    )
                else:
                    continue
                if sop_uid:
                    seen.add(sop_uid)
            except Exception:
                # Anything unreadable is simply not something we can offer.
                continue

    for uid, item in series.items():
        item.label += f" ({slice_counts[uid]} slices)"
    # The planning image is what the structures were drawn on. Without
    # structures, the longest series is the likeliest one, not a localiser.
    chosen = referenced & series.keys()
    if not chosen and series:
        chosen = {max(slice_counts, key=lambda uid: slice_counts[uid])}
    for uid, item in series.items():
        item.selected = uid in chosen
    # Per-beam doses alongside a plan total would be shown on top of it.
    if plan_doses:
        for item in others:
            if item.kind == DOSE:
                item.selected = id(item) in plan_doses

    items = [*series.values(), *others]
    items.sort(key=lambda item: IMPORT_ORDER.index(item.kind))
    return items


def import_items(
    items, image_paths, preset_name: str = NO_PRESET, representation: str = VOLUME
) -> tuple[int, list[str], list[str]]:
    """Import ``(item, roi_numbers)`` pairs: ``(count, failed labels, messages)``.

    ``image_paths`` are all the study's image files, so structures find their
    reference series even when it is in another folder or was not selected.
    """

    items = sorted(items, key=lambda pair: IMPORT_ORDER.index(pair[0].kind))
    imported, failed = 0, []
    with collect_messages() as messages, progress(len(items)) as step:
        for index, (item, roi_numbers) in enumerate(items):
            step(index)
            before = len(messages)
            try:
                if item.kind == IMAGE:
                    success = load_ct_series(item.path, preset_name, slice_paths=item.paths)
                elif item.kind == STRUCTURE:
                    success = load_structures(
                        item.path, roi_numbers=roi_numbers, representation=representation,
                        reference_paths=image_paths,
                    )
                elif item.kind == DOSE:
                    success = load_dose(item.path)
                elif item.kind == PHOTON:
                    success = load_photon_plan(item.path)
                else:
                    success = load_proton_plan(item.path)
            except Exception as exc:
                messages.append(str(exc))
                success = False
            messages[before:] = [f"{item.label}: {text}" for text in messages[before:]]
            if success:
                imported += 1
            else:
                failed.append(item.label)
        return imported, failed, list(messages)
