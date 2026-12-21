"""Nested progress reporting on Blender's progress cursor."""

from __future__ import annotations

from contextlib import contextmanager

import bpy

_RESOLUTION = 1000

#: Running tasks, outermost first. A task started inside another fills only
#: the part of the range its parent's current step covers.
_tasks: list["_Task"] = []


class _Task:
    def __init__(self, start: float, span: float, total: int):
        self.start = start
        self.span = span
        self.total = max(int(total), 1)
        self.done = 0

    @property
    def position(self) -> float:
        return self.start + self.span * min(self.done, self.total) / self.total


def _call(method: str, *args) -> None:
    # Progress is a courtesy: no window manager must never stop an import.
    try:
        getattr(bpy.context.window_manager, method)(*args)
    except (AttributeError, RuntimeError, TypeError):
        pass


@contextmanager
def progress(total: int):
    """Yield ``step(done)``, to be called as each of ``total`` items starts."""

    if _tasks:
        parent = _tasks[-1]
        task = _Task(parent.position, parent.span / parent.total, total)
    else:
        task = _Task(0.0, 1.0, total)
        _call("progress_begin", 0, _RESOLUTION)

    def step(done: int) -> None:
        task.done = done
        _call("progress_update", int(task.position * _RESOLUTION))

    _tasks.append(task)
    try:
        step(0)
        yield step
    finally:
        _tasks.remove(task)
        if not _tasks:
            _call("progress_end")
