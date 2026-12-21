"""Present the frames of an enhanced multi-frame image as single slices.

Enhanced CT, MR and PET objects store a whole volume in one file, with each
frame's geometry and rescale values in functional group sequences. The rest of
MedBlend works on one dataset per slice, so frames are wrapped to look alike.
"""

from __future__ import annotations

from collections import Counter

import pydicom

#: Attributes a frame takes from its functional groups.
_FRAME_ATTRIBUTES = (
    ("PlanePositionSequence", ("ImagePositionPatient",)),
    ("PlaneOrientationSequence", ("ImageOrientationPatient",)),
    ("PixelMeasuresSequence", ("PixelSpacing", "SliceThickness")),
    ("PixelValueTransformationSequence", ("RescaleSlope", "RescaleIntercept", "RescaleType")),
)

#: Attributes that tell apart volumes sharing the same slice positions, such as
#: the echoes, time points or diffusion weightings of one MR series.
_VOLUME_KEYS = (
    ("FrameContentSequence", ("StackID", "TemporalPositionIndex")),
    ("MREchoSequence", ("EffectiveEchoTime",)),
    ("MRDiffusionSequence", ("DiffusionBValue", "DiffusionDirectionality")),
    ("CardiacSynchronizationSequence", ("NominalPercentageOfCardiacPhase",)),
    ("CTImageFrameTypeSequence", ("FrameType",)),
    ("MRImageFrameTypeSequence", ("FrameType",)),
    ("PETFrameTypeSequence", ("FrameType",)),
)


def _group_value(frame_groups, shared_groups, sequence_name: str, attribute: str):
    for groups in (frame_groups, shared_groups):
        sequence = getattr(groups, sequence_name, None) if groups is not None else None
        if sequence:
            value = getattr(sequence[0], attribute, None)
            if value is not None:
                return value
    return None


class FrameView:
    """One frame of a multi-frame dataset, with a single-slice interface."""

    def __init__(self, dataset: pydicom.Dataset, index: int, frame_groups, shared_groups):
        self._dataset = dataset
        self._index = index
        self.InstanceNumber = index + 1
        for sequence_name, attributes in _FRAME_ATTRIBUTES:
            for attribute in attributes:
                value = _group_value(frame_groups, shared_groups, sequence_name, attribute)
                if value is not None:
                    setattr(self, attribute, value)
        self.volume_key = tuple(
            str(_group_value(frame_groups, shared_groups, sequence_name, attribute))
            for sequence_name, attributes in _VOLUME_KEYS
            for attribute in attributes
        )

    def __getattr__(self, name):
        # Only reached for attributes the frame does not define itself.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._dataset, name)

    @property
    def pixel_array(self):
        # pydicom caches the decoded array on the dataset.
        frames = self._dataset.pixel_array
        return frames if frames.ndim == 2 else frames[self._index]


def expand_frames(dataset: pydicom.Dataset) -> list:
    """Return ``dataset`` as a list of slices; a single-frame image is one slice."""

    per_frame = getattr(dataset, "PerFrameFunctionalGroupsSequence", None)
    if not per_frame:
        return [dataset]
    shared = getattr(dataset, "SharedFunctionalGroupsSequence", None)
    shared_groups = shared[0] if shared else None
    return [
        FrameView(dataset, index, frame_groups, shared_groups)
        for index, frame_groups in enumerate(per_frame)
    ]


def select_volume(images: list) -> tuple[list, int]:
    """Keep one volume of a multi-frame series; also return how many it holds.

    The volume with the most frames wins, the first stored one on a tie.
    Conventional single-frame slices are returned untouched.
    """

    counts = Counter(image.volume_key for image in images if isinstance(image, FrameView))
    if len(counts) < 2:
        return images, 1
    chosen = counts.most_common(1)[0][0]
    return [image for image in images if getattr(image, "volume_key", None) == chosen], len(counts)
