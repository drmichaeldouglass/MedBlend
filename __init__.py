"""MedBlend - DICOM import tools for Blender.

This module deliberately does not use ``from __future__ import annotations``:
Blender registers ``bpy.props`` declarations by reading a class's
``__annotations__``, and silently ignores any entry that is not a property
object. Deferred (PEP 563) annotations are plain strings, so every property in
this file would be dropped at registration.
"""

from pathlib import Path
from typing import Optional

import bpy
from bpy_extras.io_utils import ImportHelper


from . import presets
from .ct import load_ct_series
from .dose import load_dose
from .photon_plan import load_photon_plan
from .plan import load_proton_plan
from .structure import VOLUME, load_structures
from .tool_operators import (
    CLASSES as TOOL_CLASSES,
    MEDBLEND_SliceSettings,
    _representation_enum,
    _smoothing_prop,
    draw_visualisation_tools,
)
from .volume_materials import (
    DEFAULT_DENSITY_SCALE,
    DEFAULT_EMISSION_STRENGTH,
    apply_volume_preset,
)
from .ui_utils import selected_folder, show_message_box
from .volume_utils import GENERATED_VDB_KEY, relocate_session_volumes, volume_kind


def _get_prefs(context) -> Optional[bpy.types.AddonPreferences]:
    addon = context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


class MEDBLEND_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    vdb_temp_dir: bpy.props.StringProperty(
        name="VDB Temp Directory",
        description=(
            "Directory to store generated VDB files. If empty, they are kept in a "
            "'<file name>_vdb' folder beside the .blend file - written there "
            "directly for a saved scene, or copied there from Blender's temporary "
            "directory the first time an unsaved scene is saved"
        ),
        subtype="DIR_PATH",
        default="",
    )

    def draw(self, _context):
        layout = self.layout
        layout.prop(self, "vdb_temp_dir")


def _preset_enum(include_none: bool):
    """Preset dropdown, optionally offering "leave the default material"."""

    return bpy.props.EnumProperty(
        name="Preset",
        description="Volume rendering preset to build the material from",
        items=presets.IMPORT_PRESET_ENUM_ITEMS if include_none else presets.PRESET_ENUM_ITEMS,
        default=presets.NO_PRESET if include_none else presets.VOLUME_PRESETS[0].name,
    )


def _fit_mode_enum():
    return bpy.props.EnumProperty(
        name="Scalar Range",
        description="How the preset's scalar values map onto the imported volume",
        items=presets.FIT_MODE_ENUM_ITEMS,
        default=presets.FIT_AUTO,
    )


def _density_scale_prop():
    return bpy.props.FloatProperty(
        name="Density",
        description=(
            "Extinction of a fully opaque voxel, in 1/m. Raise it for a more solid "
            "volume, lower it to see further inside"
        ),
        default=DEFAULT_DENSITY_SCALE,
        min=0.0,
        soft_max=2000.0,
    )


def _emission_strength_prop():
    return bpy.props.FloatProperty(
        name="Emission",
        description=(
            "Brightness of the volume's own light. Lower it towards zero to light "
            "the volume with scene lights instead"
        ),
        default=DEFAULT_EMISSION_STRENGTH,
        min=0.0,
        soft_max=10.0,
    )


class MEDBLEND_VolumePresetSettings(bpy.types.PropertyGroup):
    """Preset settings shown in the sidebar, stored per scene."""

    preset: _preset_enum(include_none=False)
    fit_mode: _fit_mode_enum()
    density_scale: _density_scale_prop()
    emission_strength: _emission_strength_prop()


def _target_volumes(context) -> list:
    """The volume objects a preset should be applied to.

    Selected volumes are preferred so a preset can be pushed onto several at
    once, falling back to the active object when nothing is selected. Dose,
    structure and fluence volumes are left out: a preset would replace the
    material that gives their values or colour a meaning.
    """

    def accepts(obj) -> bool:
        return obj.type == "VOLUME" and volume_kind(obj) in ("", "IMAGE")

    selected = [obj for obj in getattr(context, "selected_objects", []) or [] if accepts(obj)]
    if selected:
        return selected
    active = getattr(context, "active_object", None)
    return [active] if active is not None and accepts(active) else []


class MEDBLEND_OT_Apply_Volume_Preset(bpy.types.Operator):
    bl_idname = "medblend.apply_volume_preset"
    bl_label = "Apply Preset"
    bl_description = "Build a volume material from the selected preset and assign it"
    bl_options = {"REGISTER", "UNDO"}

    preset: _preset_enum(include_none=False)
    fit_mode: _fit_mode_enum()
    density_scale: _density_scale_prop()
    emission_strength: _emission_strength_prop()

    @classmethod
    def poll(cls, context):
        return bool(_target_volumes(context))

    def execute(self, context):
        volumes = _target_volumes(context)
        if not volumes:
            self.report({"ERROR"}, "Select an imported image volume first.")
            return {"CANCELLED"}

        errors = []
        applied = 0
        for obj in volumes:
            material = apply_volume_preset(
                obj,
                self.preset,
                fit_mode=self.fit_mode,
                density_scale=self.density_scale,
                emission_strength=self.emission_strength,
                on_error=errors.append,
            )
            if material is not None:
                applied += 1

        if not applied:
            self.report({"ERROR"}, errors[0] if errors else "No preset could be applied.")
            return {"CANCELLED"}

        # Only the last report reaches the status bar, so a partial failure has
        # to be part of the same message or the user never sees it.
        if errors:
            self.report(
                {"WARNING"},
                f"Applied '{self.preset}' to {applied} volume(s); "
                f"{len(errors)} skipped: {errors[0]}",
            )
        else:
            self.report({"INFO"}, f"Applied '{self.preset}' to {applied} volume(s).")
        return {"FINISHED"}


class MEDBLEND_PT_Main(bpy.types.Panel):
    bl_label = "MedBlend"
    bl_idname = "MEDBLEND_PT_main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Medical"

    def draw(self, context):
        layout = self.layout
        layout.label(text="Study")
        layout.operator("medblend.load_study", text="Load Study Folder", icon="FILE_FOLDER")
        layout.label(text="Images")
        layout.operator("medblend.load_ct", text="Load DICOM Images", icon="FILEBROWSER")
        layout.label(text="Dose")
        layout.operator("medblend.load_dose", text="Load DICOM Dose", icon="FILEBROWSER")
        layout.label(text="Structures")
        layout.operator("medblend.load_structures", text="Load DICOM Structures", icon="FILEBROWSER")
        layout.label(text="Treatment Plans")
        layout.operator("medblend.load_photon", text="Load Photon Plan", icon="FILEBROWSER")
        layout.operator("medblend.load_proton", text="Load Proton Plan", icon="FILEBROWSER")
        layout.separator()
        draw_visualisation_tools(layout, context)
        layout.separator()
        layout.label(text="Image Volume Presets")
        settings = getattr(context.scene, "medblend_volume_preset", None)
        if settings is not None:
            layout.prop(settings, "preset", text="")
            layout.prop(settings, "fit_mode", text="")
            layout.prop(settings, "density_scale")
            layout.prop(settings, "emission_strength")
            operator = layout.operator(
                "medblend.apply_volume_preset", text="Apply Preset", icon="MATERIAL"
            )
            operator.preset = settings.preset
            operator.fit_mode = settings.fit_mode
            operator.density_scale = settings.density_scale
            operator.emission_strength = settings.emission_strength
        layout.separator()
        layout.label(text="VDB Temp Directory")
        prefs = _get_prefs(context)
        if prefs:
            row = layout.row(align=True)
            row.prop(prefs, "vdb_temp_dir", text="")
            row.operator("medblend.select_vdb_temp_dir", text="", icon="FILE_FOLDER")
            row.operator("medblend.clear_vdb_temp_dir", text="", icon="X")
        else:
            layout.label(text="Add-on preferences not available")
        layout.operator("medblend.clean_vdb_files", text="Delete Unused Files", icon="TRASH")


class MEDBLEND_OT_Select_Vdb_Temp_Dir(bpy.types.Operator):
    bl_idname = "medblend.select_vdb_temp_dir"
    bl_label = "Select VDB Temp Directory"
    bl_description = "Choose directory for temporary VDB files"

    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")

    def execute(self, context):
        prefs = _get_prefs(context)
        if not prefs:
            self.report({"ERROR"}, "MedBlend preferences are not available.")
            return {"CANCELLED"}
        try:
            selected_dir = selected_folder(self.filepath, self.directory)
        except (ValueError, OSError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        prefs.vdb_temp_dir = str(selected_dir)
        return {"FINISHED"}

    def invoke(self, context, _event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class MEDBLEND_OT_Clear_Vdb_Temp_Dir(bpy.types.Operator):
    bl_idname = "medblend.clear_vdb_temp_dir"
    bl_label = "Clear VDB Temp Directory"
    bl_description = "Use Blender temporary directory for VDB files"

    def execute(self, context):
        prefs = _get_prefs(context)
        if not prefs:
            return {"CANCELLED"}
        prefs.vdb_temp_dir = ""
        return {"FINISHED"}


def _run_import(operator, loader) -> set:
    """Validate the file browser selection, then run ``loader`` on it.

    DICOM files frequently have no extension, so ``filter_glob`` stays at ``*``
    and the selection is checked here instead - picking a directory or leaving
    the field blank would otherwise reach pydicom as a confusing read error.
    """

    if not operator.filepath:
        operator.report({"ERROR"}, "No file was selected.")
        return {"CANCELLED"}

    selected = Path(operator.filepath)
    if not selected.is_file():
        operator.report({"ERROR"}, f"'{selected}' is not a file. Select a single DICOM file.")
        return {"CANCELLED"}

    return {"FINISHED"} if loader(selected) else {"CANCELLED"}


class MEDBLEND_OT_Load_Ct(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_ct"
    bl_label = "Load Images"
    bl_description = "Load a CT, MR or PET series"
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: bpy.props.StringProperty(default="*", options={"HIDDEN"})

    preset: _preset_enum(include_none=True)
    fit_mode: _fit_mode_enum()
    density_scale: _density_scale_prop()
    emission_strength: _emission_strength_prop()

    def execute(self, _context):
        def loader(path):
            return load_ct_series(
                path,
                preset_name=self.preset,
                fit_mode=self.fit_mode,
                density_scale=self.density_scale,
                emission_strength=self.emission_strength,
            )

        return _run_import(self, loader)


class MEDBLEND_OT_Load_Photon(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_photon"
    bl_label = "Load Photon Plan"
    bl_description = "Animate MLC leaves and jaws from a DICOM photon treatment plan"
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: bpy.props.StringProperty(default="*", options={"HIDDEN"})

    fluence: bpy.props.BoolProperty(
        name="Animate Cumulative Fluence",
        description="Bake a meterset-weighted volume from the apertures to isocentre",
        default=False,
    )
    voxel_mm: bpy.props.FloatProperty(
        name="Fluence Voxel Size (mm)", default=6, min=1, max=25,
        description="Smaller voxels resolve finer apertures and take more memory",
    )
    snapshots: bpy.props.IntProperty(
        name="Maximum Fluence Frames", default=48, min=2, max=240,
        description="Maximum number of cumulative states displayed across the plan",
    )

    def draw(self, _context):
        self.layout.prop(self, "fluence")
        if self.fluence:
            self.layout.prop(self, "voxel_mm")
            self.layout.prop(self, "snapshots")

    def execute(self, _context):
        if not self.fluence:
            return _run_import(self, load_photon_plan)
        return _run_import(self, lambda path: load_photon_plan(
            path, fluence=True, voxel_mm=self.voxel_mm, snapshots=self.snapshots
        ))


class MEDBLEND_OT_Load_Proton(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_proton"
    bl_label = "Load Proton"
    bl_description = "Load Proton Spots and Weights"
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: bpy.props.StringProperty(default="*", options={"HIDDEN"})

    def execute(self, _context):
        return _run_import(self, load_proton_plan)


class MEDBLEND_OT_Load_Dose(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_dose"
    bl_label = "Load Dose"
    bl_description = "Load a DICOM Dose File"
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: bpy.props.StringProperty(default="*", options={"HIDDEN"})

    def execute(self, _context):
        return _run_import(self, load_dose)


class MEDBLEND_OT_Load_Structures(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_structures"
    bl_label = "Load Structures"
    bl_description = "Load a DICOM Structure Set"
    bl_options = {"REGISTER", "UNDO"}
    filter_glob: bpy.props.StringProperty(default="*", options={"HIDDEN"})

    choose: bpy.props.BoolProperty(
        name="Choose Structures",
        description="Pick the structures to import from a list, instead of importing all of them",
        default=True,
    )
    representation: _representation_enum()
    smoothing: _smoothing_prop()

    def draw(self, _context):
        self.layout.prop(self, "choose")
        if not self.choose:
            self.layout.prop(self, "representation")
            if self.representation != VOLUME:
                self.layout.prop(self, "smoothing")

    def invoke(self, context, event):
        # Scripts call execute directly and import everything.
        self._interactive = True
        return super().invoke(context, event)

    def execute(self, _context):
        def loader(path):
            return load_structures(
                path, representation=self.representation, smoothing=self.smoothing
            )

        if self.choose and getattr(self, "_interactive", False) and not bpy.app.background:

            def loader(path):
                bpy.ops.medblend.choose_structures("INVOKE_DEFAULT", filepath=str(path))
                # The dialog does the import, and adds its own undo step.
                return False

        return _run_import(self, loader)


#: Menu entries for File > Import. The manifest tags MedBlend as
#: Import-Export, and Blender users reach importers through this menu at least
#: as often as through a sidebar panel.
_FILE_IMPORT_ENTRIES = (
    ("medblend.load_study", "DICOM Study Folder"),
    ("medblend.load_ct", "DICOM Image Series (CT/MR/PET)"),
    ("medblend.load_dose", "DICOM RT Dose"),
    ("medblend.load_structures", "DICOM RT Structure Set"),
    ("medblend.load_photon", "DICOM RT Plan (photon MLC and jaws)"),
    ("medblend.load_proton", "DICOM RT Ion Plan (proton spots)"),
)


def _draw_file_import_menu(self, _context):
    for operator_id, label in _FILE_IMPORT_ENTRIES:
        self.layout.operator(operator_id, text=label)


# Save Copy must not repoint the working scene at the copy's VDB files.
# Keep original paths until Blender reports the save's outcome.
_pending_vdb_paths = []


@bpy.app.handlers.persistent
def _relocate_volumes_on_save(filepath, *_args):
    """Keep generated VDB files alive past the session they were made in."""
    _pending_vdb_paths.clear()
    try:
        original = [
            (volume, volume.filepath)
            for volume in bpy.data.volumes
            if volume.get(GENERATED_VDB_KEY) and not volume.library
        ]
        relocate_session_volumes(filepath)
        old_blend = bpy.data.filepath
        base = Path(old_blend or filepath).resolve().parent
        for volume, previous in original:
            current = volume.filepath
            if current == previous:
                continue
            expected = (base / current[2:] if current.startswith("//") else Path(current)).resolve()
            _pending_vdb_paths.append((volume, previous, expected))
    except Exception as exc:
        print(f"MedBlend: could not relocate volume files: {exc}")


def _restore_vdb_paths():
    for volume, previous, _expected in _pending_vdb_paths:
        try:
            volume.filepath = previous
        except (ReferenceError, RuntimeError) as exc:
            print(f"MedBlend: could not restore VDB path: {exc}")
    _pending_vdb_paths.clear()


@bpy.app.handlers.persistent
def _restore_vdb_paths_after_failed_save(_filepath, *_args):
    _restore_vdb_paths()


@bpy.app.handlers.persistent
def _finish_vdb_save(filepath, *_args):
    """Restore working paths after Save Copy; check Blender's relative remap."""
    if not _pending_vdb_paths:
        return
    if not bpy.data.filepath or Path(bpy.data.filepath).resolve() != Path(filepath).resolve():
        _restore_vdb_paths()
        return
    repaired = False
    try:
        for volume, _previous, expected in _pending_vdb_paths:
            desired = bpy.path.relpath(str(expected), start=str(Path(filepath).resolve().parent))
            if (Path(bpy.path.abspath(volume.filepath)).resolve() != expected
                    or not volume.filepath.startswith("//")):
                volume.filepath = desired
                repaired = True
    except Exception as exc:
        print(f"MedBlend: could not verify saved VDB paths: {exc}")
    finally:
        _pending_vdb_paths.clear()
    if repaired:
        show_message_box(
            "Blender did not remap all VDB paths. The working scene has been "
            "corrected; save it again before moving the project. Enable "
            "Remap Relative Paths when using Save As.",
            "Warning", "ERROR",
        )


classes: tuple[type, ...] = (
    *TOOL_CLASSES,
    MEDBLEND_Preferences,
    MEDBLEND_VolumePresetSettings,
    MEDBLEND_PT_Main,
    MEDBLEND_OT_Apply_Volume_Preset,
    MEDBLEND_OT_Select_Vdb_Temp_Dir,
    MEDBLEND_OT_Clear_Vdb_Temp_Dir,
    MEDBLEND_OT_Load_Ct,
    MEDBLEND_OT_Load_Photon,
    MEDBLEND_OT_Load_Proton,
    MEDBLEND_OT_Load_Dose,
    MEDBLEND_OT_Load_Structures,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.medblend_volume_preset = bpy.props.PointerProperty(
        type=MEDBLEND_VolumePresetSettings
    )

    bpy.types.Object.medblend_slice = bpy.props.PointerProperty(type=MEDBLEND_SliceSettings)

    bpy.types.TOPBAR_MT_file_import.append(_draw_file_import_menu)

    for handlers, callback in (
        (bpy.app.handlers.save_pre, _relocate_volumes_on_save),
        (bpy.app.handlers.save_post, _finish_vdb_save),
        (bpy.app.handlers.save_post_fail, _restore_vdb_paths_after_failed_save),
    ):
        if callback not in handlers:
            handlers.append(callback)


def unregister():
    for handlers, callback in (
        (bpy.app.handlers.save_pre, _relocate_volumes_on_save),
        (bpy.app.handlers.save_post, _finish_vdb_save),
        (bpy.app.handlers.save_post_fail, _restore_vdb_paths_after_failed_save),
    ):
        if callback in handlers:
            handlers.remove(callback)
    _pending_vdb_paths.clear()

    try:
        bpy.types.TOPBAR_MT_file_import.remove(_draw_file_import_menu)
    except ValueError:
        # The entry is absent when register() failed part-way through. Letting
        # that escape would abandon the rest of unregister(), leaving classes
        # registered and the add-on impossible to re-enable.
        pass

    if hasattr(bpy.types.Scene, "medblend_volume_preset"):
        del bpy.types.Scene.medblend_volume_preset
    if hasattr(bpy.types.Object, "medblend_slice"):
        del bpy.types.Object.medblend_slice

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
