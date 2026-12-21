"""Standardised uptake value (SUV) scaling for PET series."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

#: Longest plausible delay between injection and scan, in half-lives.
_MAX_HALF_LIVES = 10.0

#: Injected activities below this (in Bq) have been written in MBq by mistake.
_MIN_ACTIVITY_BQ = 1e5


def _parse_datetime(text) -> datetime | None:
    """Parse a DICOM DT, or a joined DA and TM, ignoring any UTC offset."""

    digits = str(text or "").replace(":", "").split("+")[0].split("-")[0].strip()
    whole, _, fraction = digits.partition(".")
    if len(whole) < 12:
        return None
    try:
        parsed = datetime.strptime(whole[:14].ljust(14, "0"), "%Y%m%d%H%M%S")
        return parsed + timedelta(seconds=float(f"0.{fraction}") if fraction else 0.0)
    except ValueError:
        return None


def _joined(dataset, date_name: str, time_name: str) -> datetime | None:
    date = str(getattr(dataset, date_name, "") or "")
    time = str(getattr(dataset, time_name, "") or "")
    return _parse_datetime(date + time) if date and time else None


def _positive(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _scan_start(images) -> datetime | None:
    """The time decay-corrected (START) images refer to."""

    acquisitions = [
        moment
        for moment in (_joined(ds, "AcquisitionDate", "AcquisitionTime") for ds in images)
        if moment is not None
    ]
    series = _joined(images[0], "SeriesDate", "SeriesTime")
    if not acquisitions:
        return series
    first = min(acquisitions)
    # Post-processed series can carry a series time later than the scan.
    return series if series is not None and series <= first else first


def suv_scaling(images) -> tuple[float | None, str]:
    """Return ``(factor, units)`` for a PET series, or ``(None, reason)``.

    The factor turns rescaled voxel values into body-weight SUV. Nothing is
    guessed: a series missing any input is left in its stored units.
    """

    first = images[0]
    units = str(getattr(first, "Units", "") or "").strip().upper()
    if units == "GML":
        kind = str(getattr(first, "SUVType", "") or "BW").strip().upper()
        return 1.0, f"SUV{kind.lower()}"
    if units != "BQML":
        return None, f"PET units are {units or 'not stated'}, not BQML"

    weight_kg = _positive(getattr(first, "PatientWeight", None))
    if weight_kg is None:
        return None, "PatientWeight is missing"

    information = getattr(first, "RadiopharmaceuticalInformationSequence", None)
    if not information:
        return None, "the radiopharmaceutical information is missing"
    injection = information[0]
    activity = _positive(getattr(injection, "RadionuclideTotalDose", None))
    if activity is None or activity < _MIN_ACTIVITY_BQ:
        return None, "the injected activity is missing or not in becquerels"

    correction = str(getattr(first, "DecayCorrection", "") or "").strip().upper()
    if correction == "START":
        half_life = _positive(getattr(injection, "RadionuclideHalfLife", None))
        if half_life is None:
            return None, "the radionuclide half-life is missing"
        scan = _scan_start(images)
        if scan is None:
            return None, "the scan time is missing"
        injected = _parse_datetime(getattr(injection, "RadiopharmaceuticalStartDateTime", None))
        if injected is None:
            time = str(getattr(injection, "RadiopharmaceuticalStartTime", "") or "")
            injected = _parse_datetime(scan.strftime("%Y%m%d") + time) if time else None
            if injected is not None and injected > scan:
                # Injected before midnight, scanned after it.
                injected -= timedelta(days=1)
        if injected is None:
            return None, "the injection time is missing"
        delay = (scan - injected).total_seconds()
        if not 0 <= delay <= _MAX_HALF_LIVES * half_life:
            return None, "the injection and scan times are inconsistent"
        activity *= 2.0 ** (-delay / half_life)
    elif correction != "ADMIN":
        return None, f"decay correction is {correction or 'not stated'}"

    return weight_kg * 1000.0 / activity, "SUVbw"
