"""Write a small, fully synthetic DICOM study with a target at a known point."""

import numpy as np
from pydicom import Dataset, FileMetaDataset
from pydicom.uid import (
    CTImageStorage,
    ExplicitVRLittleEndian,
    RTDoseStorage,
    RTStructureSetStorage,
    generate_uid,
)

#: Target centre in DICOM patient millimetres, off centre along every axis so
#: that any mirrored or swapped axis moves it.
TARGET = np.array([14.0, -9.0, 61.0])
CENTRE = np.array([5.0, -3.0, 50.0])
RADIUS = 9.0

#: Row and column directions of transverse images for each patient position.
ORIENTATIONS = {
    "HFS": (1, 0, 0, 0, 1, 0),
    "HFP": (-1, 0, 0, 0, -1, 0),
    "FFS": (-1, 0, 0, 0, 1, 0),
    "FFP": (1, 0, 0, 0, -1, 0),
    "HFDL": (0, -1, 0, 1, 0, 0),
    "HFDR": (0, 1, 0, -1, 0, 0),
    "FFDL": (0, -1, 0, -1, 0, 0),
    "FFDR": (0, 1, 0, 1, 0, 0),
}


def dataset(**fields):
    ds = Dataset()
    for name, value in fields.items():
        setattr(ds, name, value)
    return ds


def save(ds, path):
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(path, enforce_file_format=True)
    return path


def set_pixels(ds, array, bits=16):
    ds.Rows, ds.Columns = array.shape[-2:]
    ds.BitsAllocated = ds.BitsStored = bits
    ds.HighBit = bits - 1
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.PixelData = np.round(array).astype(f"<u{bits // 8}").tobytes()


def lattice(orientation, shape, spacing):
    """Patient positions ``[slice, row, column, xyz]`` of a grid about CENTRE."""

    along_row = np.array(orientation[:3], dtype=float)
    along_column = np.array(orientation[3:], dtype=float)
    normal = np.cross(along_row, along_column)
    s, r, c = np.meshgrid(*(np.arange(n) - (n - 1) / 2 for n in shape), indexing="ij")
    return (
        CENTRE
        + s[..., None] * spacing[0] * normal
        + r[..., None] * spacing[1] * along_column
        + c[..., None] * spacing[2] * along_row
    )


def blob(points):
    """A smooth, symmetric peak of 1 at the target."""

    return np.exp(-np.sum((points - TARGET) ** 2, axis=-1) / (2 * (RADIUS / 2) ** 2))


def write_images(folder, position, frame_uid, **extra):
    orientation = ORIENTATIONS[position]
    points = lattice(orientation, (24, 40, 36), (3.0, 1.5, 2.0))
    values = 1000 + 1000 * blob(points)
    series_uid = generate_uid()
    for index in range(len(points)):
        ds = dataset(
            SOPClassUID=CTImageStorage, SOPInstanceUID=generate_uid(), Modality="CT",
            SeriesInstanceUID=series_uid, FrameOfReferenceUID=frame_uid, PatientID="PHANTOM",
            SeriesDescription="Planning CT", InstanceNumber=index + 1, PatientPosition=position,
            ImagePositionPatient=points[index, 0, 0].tolist(),
            ImageOrientationPatient=list(orientation), PixelSpacing=[1.5, 2.0], SliceThickness=3,
            RescaleSlope=1, RescaleIntercept=-1000, **extra,
        )
        set_pixels(ds, values[index])
        save(ds, folder / f"ct{index:03}.dcm")
    return series_uid, folder / "ct000.dcm"


def write_structures(path, position, frame_uid, series_uid):
    points = lattice(ORIENTATIONS[position], (24, 40, 36), (3.0, 1.5, 2.0))
    angles = np.linspace(0, 2 * np.pi, 60, endpoint=False)

    def ball(centre, radius):
        contours = []
        for z in points[:, 0, 0, 2]:
            half = radius**2 - (z - centre[2]) ** 2
            if half <= 1:
                continue
            ring = np.column_stack(
                [
                    centre[0] + np.sqrt(half) * np.cos(angles),
                    centre[1] + np.sqrt(half) * np.sin(angles),
                    np.full(60, z),
                ]
            )
            contours.append(
                dataset(ContourGeometricType="CLOSED_PLANAR", NumberOfContourPoints=60,
                        ContourData=np.round(ring, 3).ravel().tolist())
            )
        return contours

    rois = [(1, "PTV 70/35", "PTV", TARGET, RADIUS), (2, "Couch", "SUPPORT", CENTRE, 6.0)]
    ds = dataset(
        SOPClassUID=RTStructureSetStorage, SOPInstanceUID=generate_uid(), Modality="RTSTRUCT",
        FrameOfReferenceUID=frame_uid, PatientID="PHANTOM", StructureSetLabel="Plan",
        ReferencedFrameOfReferenceSequence=[
            dataset(FrameOfReferenceUID=frame_uid, RTReferencedStudySequence=[
                dataset(RTReferencedSeriesSequence=[dataset(SeriesInstanceUID=series_uid)])])
        ],
        StructureSetROISequence=[
            dataset(ROINumber=n, ROIName=name, ReferencedFrameOfReferenceUID=frame_uid)
            for n, name, *_ in rois
        ],
        RTROIObservationsSequence=[
            dataset(ObservationNumber=n, ReferencedROINumber=n, RTROIInterpretedType=kind)
            for n, _name, kind, *_ in rois
        ],
        ROIContourSequence=[
            dataset(ReferencedROINumber=n, ROIDisplayColor=[255, 128, 0],
                    ContourSequence=ball(centre, radius))
            for n, _name, _kind, centre, radius in rois
        ],
    )
    return save(ds, path)


def write_dose(path, position, frame_uid, offsets="relative", peak=60.0):
    """``offsets`` writes GridFrameOffsetVector as relative or as patient z."""

    orientation = ORIENTATIONS[position]
    points = lattice(orientation, (20, 26, 30), (4.0, 2.5, 2.5))
    z = points[:, 0, 0, 2]
    normal_z = np.cross(orientation[:3], orientation[3:])[2]
    vector = z if offsets == "absolute" else (z - z[0]) * normal_z
    ds = dataset(
        SOPClassUID=RTDoseStorage, SOPInstanceUID=generate_uid(), Modality="RTDOSE",
        FrameOfReferenceUID=frame_uid, PatientID="PHANTOM", SeriesDescription="Total",
        DoseSummationType="PLAN", DoseUnits="GY", DoseGridScaling=0.001,
        ImagePositionPatient=points[0, 0, 0].tolist(), ImageOrientationPatient=list(orientation),
        PixelSpacing=[2.5, 2.5], NumberOfFrames=len(points), FrameIncrementPointer=0x3004000C,
        GridFrameOffsetVector=vector.tolist(),
    )
    set_pixels(ds, blob(points) * peak * 1000, bits=32)
    return save(ds, path)
