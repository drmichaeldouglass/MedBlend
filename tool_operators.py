"""Operators and settings for study import, isodoses, slices and cleanup.

Like ``__init__``, this module must not use ``from __future__ import
annotations``: Blender ignores property declarations that are strings.
"""

import json
from pathlib import Path

import bpy
import pydicom
from bpy_extras.io_utils import ImportHelper

from . import isodose, presets, slice_planes, study, vdb_cleanup
from .dicom_util import is_structure_file
from .structure import BOTH, DEFAULT_SMOOTHING, MESH, VOLUME, list_structures, load_structures
from .ui_utils import show_message_box
from .volume_utils import volume_kind

REPRESENTATION_ITEMS = (
    (VOLUME, "Volumes", "Import each structure as a volume"),
    (MESH, "Meshes", "Import each structure as a smooth closed surface, for example to 3D print"),
    (BOTH, "Volumes and Meshes", "Import each structure both ways"),
)


def _representation_enum():
    return bpy.props.EnumProperty(
        name="Import As",
        description="How structures are represented in the scene",
        items=REPRESENTATION_ITEMS,
        default=VOLUME,
    )


def _smoothing_prop():
    return bpy.props.IntProperty(
        name="Mesh Smoothing",
        description="Smoothing passes that hide the voxel steps of structure meshes",
        default=DEFAULT_SMOOTHING, min=0, max=100,
    )


def _toggle_all(self, _context):
    for roi in self.rois:
        roi.selected = self.all_rois


class MEDBLEND_RoiChoice(bpy.types.PropertyGroup):
    """One structure offered for import."""

    label: bpy.props.StringProperty()
    roi_type: bpy.props.StringProperty()
    number: bpy.props.IntProperty()
    selected: bpy.props.BoolProperty(name="Import", default=True)


class MEDBLEND_StudyChoice(bpy.types.PropertyGroup):
    """One importable object of a scanned study."""

    label: bpy.props.StringProperty()
    kind: bpy.props.StringProperty()
    filepath: bpy.props.StringProperty()
    paths: bpy.props.StringProperty(description="JSON list of every file of the item")
    selected: bpy.props.BoolProperty(name="Import", default=True)
    show_rois: bpy.props.BoolProperty(name="Choose Structures", default=False)
    all_rois: bpy.props.BoolProperty(
        name="All", description="Tick or untick every structure", default=True, update=_toggle_all
    )
    rois: bpy.props.CollectionProperty(type=MEDBLEND_RoiChoice)
    active_roi: bpy.props.IntProperty()


class MEDBLEND_UL_Rois(bpy.types.UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_property):
        row = layout.row()
        row.prop(item, "selected", text="")
        row.label(text=item.label)
        if item.roi_type:
            row.label(text=item.roi_type.title())


def _fill_rois(target, rois) -> None:
    target.rois.clear()
    # Set while the list is empty, so that it does not tick anything itself.
    target.all_rois = all(roi["selected"] for roi in rois)
    for roi in rois:
        choice = target.rois.add()
        choice.label = roi["name"]
        choice.roi_type = roi["type"]
        choice.number = roi["number"]
        choice.selected = roi["selected"]


def _draw_rois(layout, target, list_id: str) -> None:
    chosen = sum(roi.selected for roi in target.rois)
    row = layout.row()
    row.prop(target, "all_rois")
    row.label(text=f"{chosen} of {len(target.rois)} structures")
    layout.template_list(
        "MEDBLEND_UL_Rois", list_id, target, "rois", target, "active_roi",
        rows=min(max(len(target.rois), 3), 12),
    )


def _chosen_numbers(target) -> list:
    return [roi.number for roi in target.rois if roi.selected]


class MEDBLEND_OT_Choose_Structures(bpy.types.Operator):
    bl_idname = "medblend.choose_structures"
    bl_label = "Import Structures"
    bl_description = "Choose which structures of an RT Structure Set to import"
    bl_options = {"UNDO", "INTERNAL"}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    representation: _representation_enum()
    smoothing: _smoothing_prop()
    all_rois: bpy.props.BoolProperty(
        name="All", description="Tick or untick every structure", default=True,
        update=_toggle_all, options={"SKIP_SAVE"},
    )
    rois: bpy.props.CollectionProperty(type=MEDBLEND_RoiChoice, options={"SKIP_SAVE"})
    active_roi: bpy.props.IntProperty(options={"SKIP_SAVE"})

    def invoke(self, context, _event):
        try:
            dataset = pydicom.dcmread(self.filepath, stop_before_pixels=True)
        except Exception as exc:
            self.report({"ERROR"}, f"Unable to read structure file: {exc}")
            return {"CANCELLED"}
        if not is_structure_file(dataset):
            self.report({"ERROR"}, "Selected file is not an RT Structure Set.")
            return {"CANCELLED"}
        rois = list_structures(dataset)
        if not rois:
            self.report({"ERROR"}, "The file contains no structures with contours.")
            return {"CANCELLED"}
        _fill_rois(self, rois)
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, _context):
        _draw_rois(self.layout, self, "structures")
        self.layout.prop(self, "representation")
        if self.representation != VOLUME:
            self.layout.prop(self, "smoothing")

    def execute(self, _context):
        numbers = _chosen_numbers(self)
        if not numbers:
            self.report({"ERROR"}, "No structures were selected.")
            return {"CANCELLED"}
        success = load_structures(
            Path(self.filepath), roi_numbers=numbers, representation=self.representation,
            smoothing=self.smoothing,
        )
        return {"FINISHED"} if success else {"CANCELLED"}


class MEDBLEND_OT_Load_Study(bpy.types.Operator, ImportHelper):
    bl_idname = "medblend.load_study"
    bl_label = "Scan Study Folder"
    bl_description = "Find the images, structures, dose and plans in a folder and import them together"
    bl_options = {"UNDO"}

    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    filter_glob: bpy.props.StringProperty(default="", options={"HIDDEN"})
    filter_folder: bpy.props.BoolProperty(default=True, options={"HIDDEN"})

    def invoke(self, context, _event):
        self._interactive = True
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, _context):
        # Prefer ``filepath`` over ``directory``: in Blender's file browser,
        # highlighting a subfolder without opening it leaves ``directory`` on
        # the parent folder and puts the chosen subfolder in ``filepath``.
        raw = getattr(self, "filepath", "") or self.directory
        if not raw:
            self.report({"ERROR"}, "Select a folder containing DICOM files.")
            return {"CANCELLED"}
        folder = Path(bpy.path.abspath(raw))
        if folder.is_file():
            folder = folder.parent
        if not folder.is_dir():
            self.report({"ERROR"}, "Select a folder containing DICOM files.")
            return {"CANCELLED"}
        if getattr(self, "_interactive", False) and not bpy.app.background:
            # The dialog does the import, and adds its own undo step.
            bpy.ops.medblend.import_study("INVOKE_DEFAULT", directory=str(folder))
            return {"CANCELLED"}
        return bpy.ops.medblend.import_study("EXEC_DEFAULT", directory=str(folder))


class MEDBLEND_OT_Import_Study(bpy.types.Operator):
    bl_idname = "medblend.import_study"
    bl_label = "Import Study"
    bl_description = "Import the selected parts of a DICOM study"
    bl_options = {"UNDO", "INTERNAL"}

    directory: bpy.props.StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    entries: bpy.props.CollectionProperty(type=MEDBLEND_StudyChoice, options={"SKIP_SAVE"})
    patient_count: bpy.props.IntProperty(options={"SKIP_SAVE"})
    preset: bpy.props.EnumProperty(
        name="Image Preset", description="Volume rendering preset for the images",
        items=presets.IMPORT_PRESET_ENUM_ITEMS, default=presets.NO_PRESET,
    )
    representation: _representation_enum()

    def _scan(self) -> bool:
        try:
            found = study.scan_study(Path(self.directory))
        except (OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return False
        if not found:
            self.report({"ERROR"}, "No importable DICOM files were found in this folder.")
            return False
        self.entries.clear()
        self.patient_count = len({item.patient for item in found if item.patient})
        for item in found:
            choice = self.entries.add()
            choice.label = item.label
            choice.kind = item.kind
            choice.filepath = str(item.path)
            choice.paths = json.dumps([str(path) for path in item.paths])
            choice.selected = item.selected
            _fill_rois(choice, item.rois)
        return True

    def invoke(self, context, _event):
        if not self._scan():
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, _context):
        layout = self.layout
        if self.patient_count > 1:
            layout.label(
                text=f"This folder holds {self.patient_count} different patients.", icon="ERROR"
            )
        for index, item in enumerate(self.entries):
            box = layout.box()
            row = box.row()
            row.prop(item, "selected", text="")
            row.label(text=item.label)
            if len(item.rois) and item.selected:
                row.prop(item, "show_rois", text="", icon="DOWNARROW_HLT")
                if item.show_rois:
                    _draw_rois(box, item, f"study_{index}")
        layout.prop(self, "preset")
        layout.prop(self, "representation")

    def execute(self, _context):
        # Called without the dialog, import what it would have ticked.
        if not len(self.entries) and not self._scan():
            return {"CANCELLED"}

        chosen, image_paths = [], []
        for item in self.entries:
            paths = [Path(path) for path in json.loads(item.paths)]
            if item.kind == study.IMAGE:
                image_paths.extend(paths)
            if not item.selected:
                continue
            numbers = _chosen_numbers(item)
            if item.kind == study.STRUCTURE and not numbers:
                continue
            chosen.append(
                (study.StudyItem(item.kind, item.label, Path(item.filepath), paths), numbers)
            )
        if not chosen:
            self.report({"ERROR"}, "Nothing was selected.")
            return {"CANCELLED"}

        imported, failed, messages = study.import_items(
            chosen, image_paths, preset_name=self.preset, representation=self.representation
        )
        if messages:
            for message in messages:
                print(f"MedBlend: {message}")
            more = len(messages) - 6
            show_message_box(
                "\n".join(messages[:6]) + (f"\n{more} more in the console" if more > 0 else ""),
                "Study Import Notes", "ERROR" if failed else "INFO",
            )
        level = "WARNING" if failed else "INFO"
        self.report(
            {level},
            f"Imported {imported} of {len(chosen)} item(s)."
            + (f" Failed: {', '.join(failed[:3])}" if failed else ""),
        )
        return {"FINISHED"} if imported else {"CANCELLED"}


def _active_of_kind(context, kind: str):
    """The active object when it is of ``kind``, else the first selected one."""

    candidates = [getattr(context, "active_object", None)]
    candidates += list(getattr(context, "selected_objects", None) or [])
    return next((obj for obj in candidates if obj is not None and volume_kind(obj) == kind), None)


class MEDBLEND_OT_Create_Isodoses(bpy.types.Operator):
    bl_idname = "medblend.create_isodoses"
    bl_label = "Create Isodose Surfaces"
    bl_description = "Build a surface for each dose level of the selected dose volume"
    bl_options = {"REGISTER", "UNDO"}

    unit: bpy.props.EnumProperty(
        name="Unit",
        items=(
            (isodose.PERCENT, "%", "Percentage of the reference dose"),
            (isodose.GY, "Gy", "Absolute dose"),
        ),
        default=isodose.PERCENT,
    )
    levels: bpy.props.StringProperty(
        name="Levels", description="Dose levels separated by commas",
        default=isodose.DEFAULT_LEVELS,
    )
    reference: bpy.props.FloatProperty(
        name="100% Dose",
        description="Dose that 100% stands for, such as the prescription. Zero uses the maximum "
        "of the dose grid",
        default=0.0, min=0.0,
    )
    opacity: bpy.props.FloatProperty(name="Opacity", default=0.35, min=0.02, max=1.0)
    legend: bpy.props.BoolProperty(
        name="Legend", description="Add a colour key beside the dose", default=True
    )

    @classmethod
    def poll(cls, context):
        return _active_of_kind(context, "DOSE") is not None

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, _context):
        layout = self.layout
        layout.prop(self, "unit", expand=True)
        layout.prop(self, "levels")
        if self.unit == isodose.PERCENT:
            layout.prop(self, "reference")
        layout.prop(self, "opacity")
        layout.prop(self, "legend")

    def execute(self, context):
        try:
            _collection, missing = isodose.create_isodoses(
                _active_of_kind(context, "DOSE"), isodose.parse_levels(self.levels), self.unit,
                self.reference, self.opacity, self.legend,
            )
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        if missing:
            self.report({"WARNING"}, f"Not reached in this dose: {', '.join(missing)}")
        return {"FINISHED"}


def _slice_changed(self, _context):
    if self.setting_up:
        return
    try:
        slice_planes.update_plane(self.id_data)
    except Exception as exc:
        print(f"MedBlend: could not update {self.id_data.name}: {exc}")


class MEDBLEND_SliceSettings(bpy.types.PropertyGroup):
    """What a slice plane shows, stored on the plane object."""

    setting_up: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    image_object: bpy.props.PointerProperty(type=bpy.types.Object)
    dose_object: bpy.props.PointerProperty(
        name="Dose", type=bpy.types.Object, update=_slice_changed,
        poll=lambda _self, obj: volume_kind(obj) == "DOSE",
    )
    image: bpy.props.PointerProperty(type=bpy.types.Image)
    axis: bpy.props.IntProperty()
    index: bpy.props.IntProperty(
        name="Slice", description="Slice number through the image", min=0, update=_slice_changed
    )
    center: bpy.props.FloatProperty(
        name="Window Centre", description="Value shown as mid grey", update=_slice_changed
    )
    width: bpy.props.FloatProperty(
        name="Window Width", description="Range of values between black and white",
        default=400.0, min=1e-6, update=_slice_changed,
    )
    show_dose: bpy.props.BoolProperty(name="Show Dose", default=True, update=_slice_changed)
    dose_threshold: bpy.props.FloatProperty(
        name="Dose From (%)", description="Hide dose below this percentage of the maximum",
        default=10.0, min=0.0, max=100.0, update=_slice_changed,
    )
    dose_opacity: bpy.props.FloatProperty(
        name="Dose Opacity", default=0.5, min=0.0, max=1.0, update=_slice_changed
    )


class MEDBLEND_OT_Create_Slices(bpy.types.Operator):
    bl_idname = "medblend.create_slices"
    bl_label = "Create Slice Planes"
    bl_description = "Show slices of the selected image volume, with dose overlaid if available"
    bl_options = {"REGISTER", "UNDO"}

    orientations: bpy.props.EnumProperty(
        name="Planes",
        items=(
            (slice_planes.AXIAL, "Axial", "Perpendicular to the head-foot axis"),
            (slice_planes.CORONAL, "Coronal", "Perpendicular to the front-back axis"),
            (slice_planes.SAGITTAL, "Sagittal", "Perpendicular to the left-right axis"),
        ),
        options={"ENUM_FLAG"},
        default={slice_planes.AXIAL, slice_planes.CORONAL, slice_planes.SAGITTAL},
    )

    @classmethod
    def poll(cls, context):
        return _active_of_kind(context, "IMAGE") is not None

    def draw(self, _context):
        self.layout.prop(self, "orientations")

    def execute(self, context):
        if not self.orientations:
            self.report({"ERROR"}, "Choose at least one plane.")
            return {"CANCELLED"}
        image_obj = _active_of_kind(context, "IMAGE")
        dose_obj = _active_of_kind(context, "DOSE") or slice_planes.find_dose_for(image_obj)
        order = (slice_planes.AXIAL, slice_planes.CORONAL, slice_planes.SAGITTAL)
        try:
            planes = slice_planes.create_slice_planes(
                image_obj, [name for name in order if name in self.orientations], dose_obj
            )
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        # The volume would hide the planes that cut through it.
        image_obj.hide_set(True)
        context.view_layer.objects.active = planes[0]
        note = f" with dose from '{dose_obj.name}'" if dose_obj else ""
        self.report({"INFO"}, f"Added {len(planes)} slice plane(s){note} and hid the volume.")
        return {"FINISHED"}


class MEDBLEND_OT_Clean_Vdb_Files(bpy.types.Operator):
    bl_idname = "medblend.clean_vdb_files"
    bl_label = "Delete Unused Volume Files"
    bl_description = "Delete VDB files MedBlend generated that nothing in this scene uses any more"
    bl_options = {"INTERNAL"}

    paths: bpy.props.StringProperty(options={"SKIP_SAVE", "HIDDEN"})

    def _find(self):
        # The saved scene may still use a file the open one no longer does.
        if bpy.data.filepath and bpy.data.is_dirty:
            self.report({"ERROR"}, "Save the scene first, so the saved copy no longer needs the files.")
            return None
        try:
            found = vdb_cleanup.find_unused_vdbs()
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return None
        if not found:
            self.report({"INFO"}, "There are no unused volume files.")
        return found

    def invoke(self, context, _event):
        found = self._find()
        if not found:
            return {"CANCELLED"}
        self.paths = json.dumps([str(path) for path in found])
        return context.window_manager.invoke_props_dialog(
            self, width=460, confirm_text="Delete Permanently"
        )

    def draw(self, _context):
        layout = self.layout
        paths = [Path(path) for path in json.loads(self.paths)]
        size = sum(path.stat().st_size for path in paths if path.is_file())
        layout.label(text=f"{len(paths)} file(s), {size / 1e6:.1f} MB:")
        column = layout.column(align=True)
        for path in paths[:10]:
            column.label(text=path.name)
        if len(paths) > 10:
            column.label(text=f"and {len(paths) - 10} more")
        layout.label(text="This cannot be undone.", icon="ERROR")
        layout.label(text="Backups and copies saved from this scene may still use them.")
        layout.label(text="Undoing earlier steps afterwards can bring back empty volumes.")

    def execute(self, _context):
        # Without the list that was confirmed there is nothing to delete.
        if not self.paths:
            self.report({"ERROR"}, "Run this from the MedBlend panel to confirm the files first.")
            return {"CANCELLED"}
        count, freed, errors = vdb_cleanup.delete_vdbs(json.loads(self.paths))
        message = f"Deleted {count} file(s), {freed / 1e6:.1f} MB."
        if errors:
            self.report({"WARNING"}, f"{message} {len(errors)} failed: {errors[0]}")
        else:
            self.report({"INFO"}, message)
        return {"FINISHED"} if count else {"CANCELLED"}


def draw_visualisation_tools(layout, context) -> None:
    """Sidebar buttons acting on the selected dose, image or slice plane."""

    layout.label(text="Visualisation")
    layout.operator("medblend.create_isodoses", text="Isodose Surfaces", icon="MESH_DATA")
    layout.operator("medblend.create_slices", text="Slice Planes", icon="MESH_PLANE")
    obj = getattr(context, "active_object", None)
    settings = getattr(obj, "medblend_slice", None)
    if settings is None or settings.image_object is None:
        return
    box = layout.box()
    box.label(text=obj.name)
    for name in ("index", "center", "width", "dose_object"):
        box.prop(settings, name)
    if settings.dose_object is not None:
        for name in ("show_dose", "dose_threshold", "dose_opacity"):
            box.prop(settings, name)


#: Property groups come before the classes that refer to them.
CLASSES = (
    MEDBLEND_RoiChoice,
    MEDBLEND_StudyChoice,
    MEDBLEND_SliceSettings,
    MEDBLEND_UL_Rois,
    MEDBLEND_OT_Choose_Structures,
    MEDBLEND_OT_Load_Study,
    MEDBLEND_OT_Import_Study,
    MEDBLEND_OT_Create_Isodoses,
    MEDBLEND_OT_Create_Slices,
    MEDBLEND_OT_Clean_Vdb_Files,
)
