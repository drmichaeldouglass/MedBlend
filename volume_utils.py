"""Helpers for writing volume data to VDB."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

import bpy
import numpy as np
from mathutils import Matrix

from .ui_utils import show_message_box


def _default_temp_base_dir() -> Path:
    temp_dir = bpy.app.tempdir
    if temp_dir:
        return Path(temp_dir)

    cache_dir = getattr(bpy.app, "cachedir", "")
    if cache_dir:
        return Path(cache_dir)

    return Path.cwd()


def _get_vdb_temp_dir() -> Optional[Path]:
    try:
        addon = bpy.context.preferences.addons.get(__package__)
        if not addon:
            return None
        prefs = addon.preferences
        raw_dir = getattr(prefs, "vdb_temp_dir", "")
        if not raw_dir:
            return None
        # A blend-relative ("//") directory has nothing to be relative to
        # until the scene is saved. bpy.path.abspath would then hand back a
        # path relative to Blender's working directory, and the volumes
        # written there are lost as soon as that directory changes.
        if raw_dir.startswith("//") and not getattr(bpy.data, "filepath", ""):
            return None
        resolved = bpy.path.abspath(raw_dir)
        return Path(resolved)
    except Exception:
        # Preferences are unavailable in some background/headless contexts.
        return None


#: Device names that cannot be opened as files on Windows, with or without an
#: extension. An ROI legitimately called "CON" or "AUX" would otherwise write
#: to the console/device rather than to a file.
_WINDOWS_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{digit}" for digit in range(1, 10)}
    | {f"LPT{digit}" for digit in range(1, 10)}
)

#: Leaves room for the "_<counter>" that _unique_path appends, well inside the
#: 255-byte component limit that every filesystem MedBlend runs on enforces.
_MAX_STEM_BYTES = 120


def _sanitize_filename(name: str) -> str:
    """Make ``name`` safe to use as a file name, preserving its extension.

    Only the stem is rewritten. Sanitising the whole name would let an ROI
    called ``...`` collapse to a file with no ``.vdb`` extension at all, which
    Blender then cannot recognise as a volume.
    """

    stem, dot, suffix = name.rpartition(".")
    # Only split off something that is actually an extension. An ROI called
    # "../../etc/passwd" has a trailing dot-segment that is not one, and
    # carrying it through unsanitised would put separators back in the name.
    if not dot or not suffix.isalnum() or len(suffix) > 8:
        stem, suffix = name, ""

    cleaned = "".join(char if (char.isalnum() or char in "._- ") else "_" for char in stem)
    # UTF-8 byte limits matter for non-ASCII ROI names. Ignore only a partial
    # trailing code point when truncating, preserving every complete character.
    cleaned_bytes = cleaned.strip(". ").encode("utf-8")[:_MAX_STEM_BYTES]
    cleaned = cleaned_bytes.decode("utf-8", errors="ignore").strip(". ")
    if not cleaned:
        cleaned = "volume"
    elif cleaned.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_STEMS:
        # Windows reserves the device component even with multiple suffixes.
        cleaned = f"_volume_{cleaned}"

    return f"{cleaned}.{suffix}" if suffix else cleaned


def _unique_path(base_dir: Path, target_name: str) -> Path:
    """Return a path that does not overwrite an existing VDB file.

    Blender volume objects read their data from disk, so overwriting a file
    from a previous import would silently change the contents of volumes
    already in the scene.
    """

    candidate = base_dir / target_name
    if not candidate.exists():
        return candidate

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        candidate = base_dir / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


#: Custom property marking a Volume datablock whose VDB file MedBlend wrote,
#: so saving a scene only relocates files this add-on is responsible for.
GENERATED_VDB_KEY = "medblend_generated_vdb"


#: VDB files written since Blender started, including any in a custom directory.
_session_paths: set[Path] = set()


def session_vdb_paths() -> set[Path]:
    return set(_session_paths)


def volume_kind(obj) -> str:
    """What an object MedBlend imported shows, or ``""`` for anything else."""

    get = getattr(obj, "get", None)
    if get is None:
        return ""
    if get("medblend_is_ct"):
        return "IMAGE"
    if get("medblend_dose_max") is not None:
        return "DOSE"
    if get("medblend_roi_name") is not None:
        return "STRUCTURE"
    if get("medblend_is_fluence"):
        return "FLUENCE"
    return ""


def blend_vdb_dir(blend_path) -> Optional[Path]:
    """The folder kept beside a saved .blend for its generated VDB files.

    ``scan.blend`` gets ``scan_vdb/`` next to it, so the pair can be moved or
    archived together and Blender's relative paths keep resolving.
    """

    if not blend_path:
        return None
    blend_path = Path(str(blend_path))
    return blend_path.parent / f"{blend_path.stem}_vdb"


def _is_inside(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _path_for_save(destination: Path, old_blend, target_blend: Path) -> str:
    """Use the pre-save base so Blender's default Remap Relative Paths works.

    On the first save there is no old base. On Windows, paths on different
    drives cannot be made relative to one another until after the save.
    """
    base = Path(old_blend).resolve().parent if old_blend else target_blend.parent
    try:
        return "//" + Path(os.path.relpath(destination, base)).as_posix()
    except ValueError:
        return str(destination)


def relocate_session_volumes(blend_path) -> list[Path]:
    """Keep session and project-owned VDB files beside the saved project.

    Save As copies the old project's volumes, never moves them: the original
    scene and backups may still need them. External/custom-directory volumes
    and linked library data are not taken over. Existing relative paths are
    based on the current .blend until Blender remaps them during Save As.

    Returns the new file paths; copy errors leave the original path intact.
    """

    destination_dir = blend_vdb_dir(blend_path)
    if destination_dir is None:
        return []

    try:
        target_blend = Path(str(blend_path)).resolve()
        destination_dir = destination_dir.resolve()
        raw_session = getattr(bpy.app, "tempdir", "")
        session_dir = Path(raw_session).resolve() if raw_session else None
        if session_dir is not None and _is_inside(target_blend, session_dir):
            return []
        old_blend = getattr(bpy.data, "filepath", "")
        old_dir = blend_vdb_dir(old_blend)
        old_dir = old_dir.resolve() if old_dir is not None else None
    except OSError:
        return []

    relocated: dict[Path, Path] = {}
    errors: list[str] = []
    for volume in list(getattr(bpy.data, "volumes", ())):
        try:
            if not volume.get(GENERATED_VDB_KEY) or getattr(volume, "library", None):
                continue
            source = Path(bpy.path.abspath(volume.filepath)).resolve()
            if not source.is_file():
                continue
            # Existing target files need no copy. Normalising them also repairs
            # legacy absolute paths on an ordinary save.
            if source.parent == destination_dir:
                volume.filepath = _path_for_save(source, old_blend, target_blend)
                continue
            in_session = session_dir is not None and _is_inside(source, session_dir)
            in_old_project = old_dir is not None and _is_inside(source, old_dir)
            if not (in_session or in_old_project):
                continue

            destination = relocated.get(source)
            if destination is None:
                destination_dir.mkdir(parents=True, exist_ok=True)
                destination = _unique_path(destination_dir, source.name)
                try:
                    shutil.copy2(source, destination)
                except OSError:
                    # A failed copy can leave a partial VDB at the target.
                    destination.unlink(missing_ok=True)
                    raise
                relocated[source] = destination
            volume.filepath = _path_for_save(destination, old_blend, target_blend)
        except Exception as exc:
            errors.append(f"{getattr(volume, 'name', '?')}: {exc}")

    if errors:
        show_message_box(
            "Some volume files could not be copied next to the .blend file; "
            "keep the original files accessible: " + "; ".join(errors[:3]),
            "Warning",
            "ERROR",
        )
    return list(relocated.values())


def resolve_temp_path(target_name: str) -> Path:
    # A scene that is already saved gets its volumes written straight into the
    # folder beside it; an unsaved one uses the session directory and is moved
    # there by relocate_session_volumes on its first save.
    base_dir = (
        _get_vdb_temp_dir()
        or blend_vdb_dir(getattr(bpy.data, "filepath", ""))
        or _default_temp_base_dir()
    )

    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        show_message_box(
            f"Failed to create VDB directory '{base_dir}': {exc}",
            "Error",
            "ERROR",
        )
        base_dir = _default_temp_base_dir()
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
        except Exception as fallback_exc:
            raise RuntimeError(
                f"Failed to create fallback VDB directory '{base_dir}': {fallback_exc}"
            ) from fallback_exc

    return _unique_path(base_dir, _sanitize_filename(target_name))


#: Custom property recording the order CT volumes were imported in.
CT_IMPORT_INDEX_KEY = "medblend_ct_import_index"

#: Custom property recording the order dose volumes were imported in.
DOSE_IMPORT_INDEX_KEY = "medblend_dose_import_index"


def _next_import_index(key: str) -> int:
    highest = 0
    for obj in bpy.data.objects:
        try:
            highest = max(highest, int(obj.get(key, 0)))
        except (TypeError, ValueError):
            continue
    return highest + 1


def next_ct_import_index() -> int:
    """Return an import index one past the highest already in the scene."""

    return _next_import_index(CT_IMPORT_INDEX_KEY)


def next_dose_import_index() -> int:
    """Return a dose import index one past the highest already in the scene."""

    return _next_import_index(DOSE_IMPORT_INDEX_KEY)


def find_ct_anchor(frame_uid: str) -> Optional[bpy.types.Object]:
    """Return the most recently imported CT object matching ``frame_uid``.

    ``bpy.data.objects`` is ordered by name rather than by creation, and the
    names MedBlend generates do not sort in import order past nine imports
    ("CT_10" precedes "CT_9"), so the recorded import index decides instead.
    """

    if not frame_uid or not frame_uid.strip():
        return None
    ct_candidates = [
        obj for obj in bpy.context.scene.objects
        if obj.get("medblend_is_ct") and obj.get("medblend_frame_of_reference_uid") == frame_uid
    ]
    if not ct_candidates:
        return None

    def _import_order(entry) -> tuple[bool, int, int]:
        position, obj = entry
        # Plans are made on the CT or MR, so a PET only anchors on its own.
        anatomical = obj.get("medblend_modality") != "PT"
        try:
            return anatomical, int(obj.get(CT_IMPORT_INDEX_KEY, 0)), position
        except (TypeError, ValueError):
            return anatomical, 0, position

    # Position breaks ties for CT objects carrying no index - volumes imported
    # by an older MedBlend, or tagged by hand.
    return max(enumerate(ct_candidates), key=_import_order)[1]


def _link_object_to_context_collection(obj: bpy.types.Object) -> None:
    collection = bpy.context.collection or bpy.context.scene.collection
    collection.objects.link(obj)
    # Making the new object active and selected is a convenience, not part of
    # the import. Both raise for a collection excluded from the view layer, and
    # letting that escape would make the caller treat a written volume as a
    # failure - and re-import the same file through the operator fallback.
    try:
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
    except (RuntimeError, ReferenceError, AttributeError):
        pass


def set_object_patient_transform(
    obj: bpy.types.Object,
    origin_mm: Sequence[float],
    slice_dir: Sequence[float],
    row_dir: Sequence[float],
    col_dir: Sequence[float],
) -> None:
    rot = Matrix(
        (
            (float(slice_dir[0]), float(row_dir[0]), float(col_dir[0]), 0.0),
            (float(slice_dir[1]), float(row_dir[1]), float(col_dir[1]), 0.0),
            (float(slice_dir[2]), float(row_dir[2]), float(col_dir[2]), 0.0),
            (0.0, 0.0, 0.0, 1.0),
        )
    )
    rot.translation = (
        float(origin_mm[0]) / 1000.0,
        float(origin_mm[1]) / 1000.0,
        float(origin_mm[2]) / 1000.0,
    )
    obj.matrix_world = rot


def _affine_matrix(linear, translation) -> Matrix:
    """Build a 4x4 ``Matrix`` from a 3x3 linear part and a translation."""

    matrix = Matrix(
        (
            (float(linear[0, 0]), float(linear[0, 1]), float(linear[0, 2]), 0.0),
            (float(linear[1, 0]), float(linear[1, 1]), float(linear[1, 2]), 0.0),
            (float(linear[2, 0]), float(linear[2, 1]), float(linear[2, 2]), 0.0),
            (0.0, 0.0, 0.0, 1.0),
        )
    )
    matrix.translation = tuple(float(value) for value in translation)
    return matrix


def ct_patient_to_world(ct_obj: bpy.types.Object) -> Optional[Matrix]:
    """Return the matrix taking DICOM patient coordinates, in metres, to world space.

    The mapping goes through ``ct_obj``'s current world matrix, so anything
    placed with it stays registered to the CT even after the user has moved,
    rotated or scaled the CT object. Returns ``None`` when the CT carries no
    recorded geometry - its placement failed, or it predates these properties.
    """

    ct_basis_flat = ct_obj.get("medblend_ct_basis_mm")
    if not ct_basis_flat or len(ct_basis_flat) != 9:
        return None

    try:
        ct_basis = np.asarray(ct_basis_flat, dtype=float).reshape((3, 3))
        ct_origin = np.asarray(ct_obj.get("medblend_ct_origin_mm", [0.0, 0.0, 0.0]), dtype=float)
        ct_spacing = np.asarray(ct_obj.get("medblend_ct_spacing_mm", [1.0, 1.0, 1.0]), dtype=float)
        if ct_origin.shape != (3,) or ct_spacing.shape != (3,) or np.any(ct_spacing <= 0):
            return None

        # Patient millimetres -> CT index -> CT object-local metres. Patient
        # input is in metres here, so the millimetre scale cancels out of the
        # linear part and only remains on the origin.
        mm_to_local = np.diag(ct_spacing / 1000.0) @ np.linalg.inv(ct_basis)
        linear = mm_to_local * 1000.0
        translation = -(mm_to_local @ ct_origin)
        if not (np.all(np.isfinite(linear)) and np.all(np.isfinite(translation))):
            return None
        return ct_obj.matrix_world @ _affine_matrix(linear, translation)
    except Exception:
        return None


def place_relative_to_ct(obj, ct_obj, patient_to_world, local_to_patient):
    """Preserve shear when a scaled CT and an oblique import have different axes."""
    world = patient_to_world @ local_to_patient
    axes = np.array([list(row)[:3] for row in world][:3], dtype=float)
    lengths = np.linalg.norm(axes, axis=0)
    if not np.all(np.isfinite(lengths)) or np.linalg.det(axes) == 0:
        raise ValueError("Degenerate CT registration transform")
    directions = axes / lengths
    if np.allclose(directions.T @ directions, np.eye(3), atol=1e-6):
        obj.matrix_world = world
        return

    # Blender decomposes matrix_world into translation, rotation and scale.
    # Keep the full affine part in the parent inverse, as for photon beams.
    inverse = ct_obj.matrix_world.inverted() @ patient_to_world
    obj.parent = ct_obj
    obj.matrix_parent_inverse = inverse
    obj.matrix_basis = local_to_patient


def align_object_to_ct_frame(
    obj: bpy.types.Object,
    ct_obj: bpy.types.Object,
    origin_mm: Sequence[float],
    basis_mm: Sequence[Sequence[float]],
    spacing_mm: Sequence[float],
) -> bool:
    patient_to_world = ct_patient_to_world(ct_obj)
    if patient_to_world is None:
        return False

    try:
        source_origin = np.asarray(origin_mm, dtype=float)
        source_basis = np.asarray(basis_mm, dtype=float).reshape((3, 3))
        source_spacing = np.asarray(spacing_mm, dtype=float)
        if np.any(source_spacing <= 0):
            return False

        # VDB-local metres -> source index -> patient metres. The grid bakes
        # spacing into its local coordinates, so dividing it back out leaves
        # the basis directions with the millimetre scale cancelled.
        linear = source_basis @ np.diag(1.0 / source_spacing)
        local_to_patient = _affine_matrix(linear, source_origin / 1000.0)
        place_relative_to_ct(obj, ct_obj, patient_to_world, local_to_patient)
    except Exception:
        return False

    return True


def _new_volume_data(output_path: Path) -> bpy.types.Volume:
    """Create a Volume datablock pointing at ``output_path``.

    ``bpy.data.volumes`` does not expose ``load()`` on every Blender build, so
    fall back to creating an empty Volume and pointing its ``filepath`` at the
    file - Blender reads the grids lazily from there either way.
    """

    loader = getattr(bpy.data.volumes, "load", None)
    if callable(loader):
        try:
            return loader(str(output_path))
        except Exception:
            pass

    volume_data = bpy.data.volumes.new(output_path.stem)
    volume_data.filepath = str(output_path)
    return volume_data


def _import_volume_data_api(output_path: Path) -> bpy.types.Object:
    """Import a VDB file using Blender data API to avoid context-sensitive operators."""

    volume_data = _new_volume_data(output_path)
    obj = bpy.data.objects.new(output_path.stem, volume_data)
    _link_object_to_context_collection(obj)
    return obj


def _import_volume_operator_fallback(output_path: Path) -> bpy.types.Object:
    """Fallback for Blender builds where data API loading is unavailable."""

    before_names = {obj.name for obj in bpy.data.objects}
    result = bpy.ops.object.volume_import(
        filepath=str(output_path),
        directory=str(output_path.parent),
        files=[{"name": output_path.name}],
    )
    if "FINISHED" not in result:
        raise RuntimeError("Volume import operator did not finish successfully")

    active_obj = bpy.context.view_layer.objects.active
    if active_obj and active_obj.name not in before_names:
        return active_obj

    # Fall back to matching by object type and expected base name.
    candidates = [obj for obj in bpy.data.objects if obj.name not in before_names and obj.type == "VOLUME"]
    if candidates:
        return candidates[-1]
    raise RuntimeError("Unable to resolve imported volume object from operator fallback")


def _import_openvdb_module():
    last_exc = None
    for module_name in ("openvdb", "pyopenvdb"):
        try:
            return __import__(module_name)
        except Exception as exc:
            last_exc = exc

    raise ModuleNotFoundError(
        "Neither 'openvdb' nor 'pyopenvdb' could be imported. "
        "Ensure Blender ships a compatible OpenVDB Python module."
    ) from last_exc


#: Custom property holding the voxel count along each axis. The file only
#: records where values differ from the background.
GRID_SHAPE_KEY = "medblend_grid_shape"

#: Most recently read grids, newest last, so moving a slice does not reload.
_array_cache: dict[tuple, tuple[np.ndarray, np.ndarray]] = {}
_ARRAY_CACHE_SIZE = 3


def read_volume_array(obj: bpy.types.Object) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(voxels, spacing in mm)`` of an imported volume.

    The array is shared with a cache, so callers must not change it.
    """

    library = getattr(obj.data, "library", None)
    try:
        resolved = bpy.path.abspath(obj.data.filepath, library=library)
    except TypeError:
        resolved = bpy.path.abspath(obj.data.filepath)
    path = Path(resolved)
    if not path.is_file():
        raise FileNotFoundError(f"The VDB file of '{obj.name}' is missing: {path}")
    shape = tuple(int(size) for size in obj.get(GRID_SHAPE_KEY) or ())
    key = (str(path), path.stat().st_mtime_ns, shape)
    cached = _array_cache.pop(key, None)
    if cached is None:
        grid = _import_openvdb_module().read(str(path), "density")
        if len(shape) != 3:
            # Imported by an older MedBlend: cover what the file does record.
            shape = tuple(int(high) + 1 for high in grid.evalActiveVoxelBoundingBox()[1])
        if min(shape) < 1:
            raise ValueError(f"'{obj.name}' holds no voxels.")
        array = np.empty(shape, dtype=np.float32)
        grid.copyToArray(array)
        cached = array, np.asarray(grid.transform.voxelSize(), dtype=float) * 1000.0
    _array_cache[key] = cached
    while len(_array_cache) > _ARRAY_CACHE_SIZE:
        del _array_cache[next(iter(_array_cache))]
    return cached


def _new_float_grid(openvdb, background: float):
    """Create a ``FloatGrid`` whose background value is ``background``.

    The constructor argument and the ``background`` property are both tried
    because the OpenVDB Python bindings Blender ships have changed over time.
    A build offering neither still gets a usable grid, with OpenVDB's default
    background of zero.
    """

    if background == 0.0:
        return openvdb.FloatGrid()
    try:
        return openvdb.FloatGrid(background)
    except Exception:
        grid = openvdb.FloatGrid()
        try:
            grid.background = background
        except Exception:
            pass
        return grid


def write_vdb_volume(
    array,
    spacing: Sequence[float],
    target_name: str,
    on_error: Optional[Callable[[str], None]] = None,
    background: float = 0.0,
) -> Optional[Tuple[Path, bpy.types.Object]]:
    """Write ``array`` to a VDB file and return ``(path, imported object)``.

    ``background`` is the value the grid reports everywhere outside the
    array, and voxels equal to it are stored as inactive. Zero suits dose and
    structure masks. A CT is in Hounsfield units, where zero is water: left at
    zero, the air at the edge of the scan borders a background denser than
    itself, so samples interpolated across the boundary and a Volume to Mesh
    threshold below zero both produce a shell on the faces of the bounding
    box. Passing the lowest value in the volume avoids that.

    ``on_error`` receives the failure message instead of a popup being shown.
    A caller importing many volumes in a loop - one per ROI of a structure set
    - can then collect the failures and report them once, rather than stacking
    a separate dialog for every ROI that failed.
    """

    def fail(message: str, title: str = "Error") -> None:
        if on_error is not None:
            on_error(message)
        else:
            show_message_box(message, title, "ERROR")
        return None

    if len(spacing) != 3:
        return fail(f"Expected 3 spacing values (x, y, z), got {len(spacing)}.")
    if any(value <= 0 for value in spacing):
        return fail("Spacing values must be positive to create a VDB volume.")

    # FloatGrid stores single precision; converting up front halves peak memory
    # and avoids dtype-strict copyFromArray builds rejecting float64.
    try:
        voxels = np.ascontiguousarray(array, dtype=np.float32)
    except Exception as exc:
        return fail(f"Voxel data could not be converted for VDB export: {exc}")
    if voxels.ndim != 3 or voxels.size == 0:
        return fail(f"Expected a non-empty 3D voxel array, got shape {tuple(voxels.shape)}.")
    try:
        background = float(background)
    except (TypeError, ValueError):
        background = 0.0
    if not np.isfinite(background):
        background = 0.0

    try:
        openvdb = _import_openvdb_module()
    except Exception as exc:
        return fail(f"openvdb is not available: {exc}", "Missing Dependency")

    try:
        grid = _new_float_grid(openvdb, background)
        grid.copyFromArray(voxels)
        # Pruning collapses uniform regions - the empty space that dominates
        # structure masks and the air around a CT - into tiles, which shrinks
        # the file and speeds up rendering.
        try:
            grid.prune(0.0)
        except Exception:
            pass
        grid.transform = openvdb.createLinearTransform(
            [
                [spacing[0] / 1000.0, 0, 0, 0],
                [0, spacing[1] / 1000.0, 0, 0],
                [0, 0, spacing[2] / 1000.0, 0],
                [0, 0, 0, 1],
            ]
        )
        grid.gridClass = openvdb.GridClass.FOG_VOLUME
        grid.name = "density"
        # Marks the file itself, so cleaning up never touches anyone else's.
        try:
            grid[GENERATED_VDB_KEY] = True
        except Exception:
            pass

        output_path = resolve_temp_path(target_name)
        openvdb.write(str(output_path), grid)
        _session_paths.add(output_path.resolve())

        try:
            imported_obj = _import_volume_data_api(output_path)
        except Exception:
            imported_obj = _import_volume_operator_fallback(output_path)

        try:
            imported_obj.data[GENERATED_VDB_KEY] = True
            imported_obj[GRID_SHAPE_KEY] = [int(size) for size in voxels.shape]
            # A file written beside a saved .blend is referenced relative to
            # it, so the two can be moved together. Blender remaps relative
            # paths on Save As when Remap Relative Paths is enabled.
            blend_dir = blend_vdb_dir(getattr(bpy.data, "filepath", ""))
            if blend_dir is not None and _is_inside(output_path.resolve(), blend_dir.resolve()):
                imported_obj.data.filepath = bpy.path.relpath(str(output_path))
        except Exception:
            # Only costs portability of the saved scene, not the import.
            pass

        return output_path, imported_obj
    except Exception as exc:
        return fail(f"Failed to create VDB volume: {exc}")
