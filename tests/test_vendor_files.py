"""Import vendor-written DICOM files that ship with pydicom.

The other tests write their own DICOM, so they only prove MedBlend agrees with
its own reading of the standard. These files came from real systems.
"""

from __future__ import annotations

import warnings

import numpy as np
import pytest
import pydicom
from pydicom.data import get_testdata_file

from MedBlend.dicom_util import extract_dicom_data
from MedBlend.dose import dose_grid_scaling, dose_grid_spacing, dose_slice_direction
from MedBlend.photon_plan import _control_points, _devices
from MedBlend.structure import list_structures


def read(name):
    path = get_testdata_file(name, download=False)
    if path is None:
        pytest.skip(f"{name} is not bundled with this pydicom")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # The sample RTSTRUCT is a bare dataset without the file header.
        return pydicom.dcmread(path, force=True)


@pytest.mark.parametrize("name", ["CT_small.dcm", "MR_small.dcm", "examples_overlay.dcm"])
def test_image_slices_decode(name):
    array, spacing, positions, *_ = extract_dicom_data([read(name)])
    assert array.ndim == 3 and np.isfinite(array).all() and np.ptp(array) > 0
    assert min(spacing) > 0 and len(positions) == 1


@pytest.mark.parametrize("name", ["rtdose.dcm", "rtdose_rle.dcm"])
def test_dose_grid_geometry(name):
    ds = read(name)
    spacing, step = dose_grid_spacing(ds, ds.pixel_array.shape[0])
    assert spacing[0] == pytest.approx(5.0) and step == pytest.approx(5.0)
    assert dose_grid_scaling(ds) > 0
    np.testing.assert_allclose(dose_slice_direction(ds, [0, 0, 1], step), [0, 0, 1])


def test_photon_plan_control_points():
    beam = read("rtplan.dcm").BeamSequence[0]
    devices = _devices(beam, [])
    assert len(_control_points(beam, devices)) == beam.NumberOfControlPoints


def test_structure_set_lists_its_rois():
    ds = read("rtstruct.dcm")
    names = {str(roi.ROIName) for roi in ds.StructureSetROISequence}
    found = list_structures(ds)
    assert found and {roi["name"] for roi in found} <= names
