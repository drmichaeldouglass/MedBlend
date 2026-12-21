"""Find and delete generated VDB files that no volume uses any more."""

from __future__ import annotations

from pathlib import Path

import bpy

from .volume_utils import (
    GENERATED_VDB_KEY,
    _import_openvdb_module,
    blend_vdb_dir,
    session_vdb_paths,
)


def _was_generated(path: Path, openvdb) -> bool:
    """``True`` when the file itself records that MedBlend wrote it."""

    try:
        grids = openvdb.readAllGridMetadata(str(path))
        return any(GENERATED_VDB_KEY in grid.metadata for grid in grids)
    except Exception:
        return False


def _used_paths() -> set[Path]:
    used = set()
    for volume in bpy.data.volumes:
        if volume.users and volume.filepath:
            library = getattr(volume, "library", None)
            used.add(Path(bpy.path.abspath(volume.filepath, library=library)).resolve())
    return used


def find_unused_vdbs() -> list[Path]:
    """Return MedBlend's VDB files that no volume in this scene refers to.

    Only the folder beside the .blend file, Blender's session directory and
    files written in this session are searched. A custom VDB directory can be
    shared by many scenes, so its older files are never offered.
    """

    candidates = set(session_vdb_paths())
    folders = [blend_vdb_dir(bpy.data.filepath), getattr(bpy.app, "tempdir", "")]
    for folder in folders:
        if folder and Path(folder).is_dir():
            candidates.update(Path(folder).glob("*.vdb"))

    used = _used_paths()
    unused = {path.resolve() for path in candidates if path.is_file()} - used
    if not unused:
        return []
    openvdb = _import_openvdb_module()
    return sorted(path for path in unused if _was_generated(path, openvdb))


def delete_vdbs(paths) -> tuple[int, int, list[str]]:
    """Delete ``paths`` that are still unused: ``(count, bytes freed, errors)``."""

    # Checked again because the scene may have changed since they were listed.
    unused = set(find_unused_vdbs())
    paths = [Path(path) for path in paths if Path(path) in unused]

    # A deleted object leaves its volume datablock behind without users.
    for volume in list(bpy.data.volumes):
        if not volume.users and volume.get(GENERATED_VDB_KEY):
            bpy.data.volumes.remove(volume)

    count, freed, errors = 0, 0, []
    for path in paths:
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        count += 1
        freed += size
    return count, freed, errors
