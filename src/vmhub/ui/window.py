from __future__ import annotations

import time
from dataclasses import dataclass
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from .. import export, lifecycle, ports, registry  # noqa: E402
from ..errors import AlreadyExists  # noqa: E402
from . import widgets, workers  # noqa: E402
from .pane import VmPane  # noqa: E402

# Both bundle formats the importer reads. The chooser once listed only
# *.vmhub.tar.gz, so after the switch to zstd it showed an empty folder
# full of valid backups.
BUNDLE_PATTERNS = ["*.vmhub.tar.zst", "*.vmhub.tar.gz"]


@dataclass
class TaskRecord:
    """One run_task invocation, from begin to finish."""

    id: int
    label: str
    message: str
    started: float
    state: str = "running"  # running | done | failed
    finished: float = 0.0
    error: str = ""


def _format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


class StatusStrip(Gtk.Box):
    """Newest message + spinner, and a click-through list of every task.

    push/pop/set_idle stay the low-level surface. begin/update/finish add
    a record per task on top, so three concurrent backups each keep their
    own progress line and outcome in the popover instead of overwriting
    one another in the single label.
    """

    FINISHED_KEEP = 10

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.label = Gtk.Label()
        self.label.set_xalign(0.0)
        self.label.set_hexpand(True)
        self.label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.label.set_tooltip_text("")
        self.label.add_css_class("dim")
        self.count_label = Gtk.Label()
        self.count_label.add_css_class("dim")
        self.count_label.set_visible(False)
        self.spinner = Gtk.Spinner()
        self.spinner.set_visible(False)
        self.append(self.label)
        self.append(self.count_label)
        self.append(self.spinner)
        self._active = 0
        self._history: list[str] = []
        self.tasks: list[TaskRecord] = []
        self._next_task_id = 1
        self._tick_tag = 0
        self._build_popover()
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self._toggle_popover())
        self.add_controller(click)

    # -- low-level surface -------------------------------------------------

    def push(self, message: str, *, transient: bool = False) -> None:
        """Show the newest message, and keep a short scrollback on the tooltip.

        Transient messages are the incremental progress a long operation emits.
        They used to be stashed into a set and never displayed, so a clone or an
        export showed nothing at all between "starting" and "done".
        """
        self.label.set_text(message)
        self._history.append(message)
        del self._history[:-8]
        self.label.set_tooltip_text("\n".join(self._history))
        if transient:
            # Incremental progress from a task that is already counted as
            # active. Counting these too leaked one per message, so the
            # count never returned to zero and the spinner kept turning long
            # after the work was finished.
            return
        self._active += 1
        self.spinner.set_visible(True)
        self.spinner.start()
        self._update_count()

    def pop(self) -> None:
        self._active = max(0, self._active - 1)
        if self._active == 0:
            self.spinner.stop()
            self.spinner.set_visible(False)
            self._history.clear()
            self.label.set_tooltip_text("")
        self._update_count()

    def _update_count(self) -> None:
        self.count_label.set_visible(self._active > 1)
        self.count_label.set_text(f"{self._active} tasks")

    # -- per-task tracking -------------------------------------------------

    def begin(self, label: str) -> int:
        task = TaskRecord(
            id=self._next_task_id, label=label, message=label,
            started=time.monotonic(),
        )
        self._next_task_id += 1
        self.tasks.append(task)
        self.push(label)
        self._tasks_changed()
        return task.id

    def update(self, task_id: int, message: str) -> None:
        task = self._task(task_id)
        if task is not None:
            task.message = message
        self.push(message, transient=True)
        self._tasks_changed()

    def finish(self, task_id: int, *, ok: bool = True, error: str = "") -> None:
        task = self._task(task_id)
        if task is not None:
            task.state = "done" if ok else "failed"
            task.finished = time.monotonic()
            task.error = error
        self.pop()
        finished = [t for t in self.tasks if t.state != "running"]
        for old in finished[: -self.FINISHED_KEEP]:
            self.tasks.remove(old)
        self._tasks_changed()

    def clear_finished(self) -> None:
        self.tasks = [t for t in self.tasks if t.state == "running"]
        self._tasks_changed()

    def _task(self, task_id: int) -> TaskRecord | None:
        return next((t for t in self.tasks if t.id == task_id), None)

    # -- the task popover --------------------------------------------------

    def _build_popover(self) -> None:
        self.popover = Gtk.Popover()
        # A readable fixed width: with no request the popover collapsed to
        # the labels' minimum and every task name came out as "exporti...".
        self.popover.set_size_request(460, -1)
        self.popover.set_parent(self)
        # Open above the strip. RIGHT placement centered the bubble on
        # the strip's height, which sits at the window's bottom edge, so
        # half the bubble hung out below the app. TOP is guaranteed to
        # fit vertically; the horizontal shift below keeps it inside the
        # left edge.
        self.popover.set_position(Gtk.PositionType.TOP)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(10)
        self.task_list = Gtk.ListBox()
        self.task_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_max_content_height(320)
        scroll.set_propagate_natural_height(True)
        scroll.set_child(self.task_list)
        self.task_scroll = scroll
        self._task_refs: dict = {}
        self._row_ids: list = []
        self._rows_built = False
        self.clear_button = Gtk.Button(label="Clear finished")
        self.clear_button.connect("clicked", lambda _b: self.clear_finished())
        box.append(scroll)
        box.append(self.clear_button)
        self.popover.set_child(box)
        self.popover.connect("show", self._on_popover_show)
        self.popover.connect("closed", self._on_popover_closed)

    def _toggle_popover(self) -> None:
        if self.popover.get_visible():
            self.popover.popdown()
        else:
            # TOP centers the bubble on the anchor point, so anchor at the
            # strip's left edge and shift the bubble right by half its
            # width (the 460px request). The arrow lands at the bubble's
            # bottom-left corner and the whole popover stays in the window.
            # No height measurement: an unrealized popover reports the
            # wrong natural height, which is why the previous attempt did
            # nothing.
            self.popover.set_pointing_to(
                Gdk.Rectangle(x=0, y=0, width=1, height=max(1, self.get_allocated_height()))
            )
            self.popover.set_offset(230, 0)
            self.popover.popup()

    def _on_popover_show(self, _popover) -> None:
        self._rebuild_task_rows()
        if not self._tick_tag:
            self._tick_tag = GLib.timeout_add_seconds(1, self._tick)

    def _on_popover_closed(self, _popover) -> None:
        if self._tick_tag:
            GLib.source_remove(self._tick_tag)
            self._tick_tag = 0

    def _tick(self) -> bool:
        self._rebuild_task_rows()
        return True

    def _tasks_changed(self) -> None:
        if self.popover.get_visible():
            self._rebuild_task_rows()

    def _rebuild_task_rows(self) -> None:
        running = [t for t in self.tasks if t.state == "running"]
        finished = [t for t in self.tasks if t.state != "running"]
        finished.reverse()  # newest first
        desired = running + finished
        ids = [t.id for t in desired]
        now = time.monotonic()
        if ids != self._row_ids or not self._rows_built:
            # The set or order of tasks changed: rebuild the rows, but
            # restore the scroll position so a completion does not yank
            # the list back to the top.
            adj = self.task_scroll.get_vadjustment()
            value = adj.get_value()
            while True:
                row = self.task_list.get_row_at_index(0)
                if row is None:
                    break
                self.task_list.remove(row)
            self._task_refs = {}
            for task in desired:
                refs = self._task_row(task, now)
                self._task_refs[task.id] = refs
                self.task_list.append(refs["row"])
            if not desired:
                empty = Gtk.Label(label="No tasks yet")
                empty.add_css_class("dim")
                empty.set_margin_top(6)
                empty.set_margin_bottom(6)
                self.task_list.append(empty)
            self._row_ids = ids
            self._rows_built = True
            GLib.idle_add(lambda: (adj.set_value(value), False)[1])
        else:
            # Same tasks: update the text in place. Rebuilding every tick
            # reset the scroll and restarted every spinner.
            for task in desired:
                self._update_task_row(task, self._task_refs[task.id], now)
        self.clear_button.set_visible(bool(finished))

    def _task_row(self, task: TaskRecord, now: float) -> dict:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for side in ("top", "bottom", "start", "end"):
            getattr(row, f"set_margin_{side}")(4)
        mark_box = Gtk.Box()
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text.set_hexpand(True)
        title = Gtk.Label(label=task.label)
        title.set_xalign(0.0)
        title.set_wrap(True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title.set_max_width_chars(48)
        line = Gtk.Label()
        line.set_xalign(0.0)
        line.set_wrap(True)
        line.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        line.set_max_width_chars(48)
        line.add_css_class("dim")
        text.append(title)
        text.append(line)
        clock = Gtk.Label()
        clock.add_css_class("dim")
        row.append(mark_box)
        row.append(text)
        row.append(clock)
        refs = {"row": row, "mark_box": mark_box, "line": line, "clock": clock, "state": ""}
        self._update_task_row(task, refs, now)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a, t=task: self._copy_task(t))
        row.add_controller(click)
        row.set_tooltip_text("Click to copy this task's text")
        return refs

    def _update_task_row(self, task: TaskRecord, refs: dict, now: float) -> None:
        if refs["state"] != task.state:
            box = refs["mark_box"]
            while True:
                child = box.get_first_child()
                if child is None:
                    break
                box.remove(child)
            if task.state == "running":
                mark = Gtk.Spinner()
                mark.start()
            else:
                mark = Gtk.Label(label="✓" if task.state == "done" else "✗")
                if task.state == "failed":
                    mark.add_css_class("errrow")
            box.append(mark)
            refs["state"] = task.state
        refs["line"].set_text(self._task_detail(task))
        elapsed = (now - task.started) if task.state == "running" else (task.finished - task.started)
        refs["clock"].set_text(_format_elapsed(elapsed))

    @staticmethod
    def _task_detail(task: TaskRecord) -> str:
        if task.state == "failed" and task.error:
            return task.error
        if task.state == "running":
            return task.message
        return "finished" if task.state == "done" else "failed"

    def _copy_task(self, task: TaskRecord) -> None:
        detail = task.error if task.state == "failed" and task.error else task.message
        value = GObject.Value(str, f"{task.label}\n{detail}")
        self.get_clipboard().set(value)
        refs = self._task_refs.get(task.id)
        if refs is not None:
            # The next tick restores the clock text.
            refs["clock"].set_text("Copied")

    def set_idle(self, text: str) -> None:
        if self._active == 0:
            self.label.set_text(text)
            self.label.set_tooltip_text("")


class VmhubWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application) -> None:
        super().__init__(application=application)
        self.set_title("vmhub")
        self.set_default_size(1180, 780)
        self.set_size_request(940, 600)

        self.panes: dict[str, VmPane] = {}
        self.rows: dict[str, Gtk.ListBoxRow] = {}
        self.order: list[str] = []
        self.current: str | None = None
        # The tab new panes open on. Console at startup, then whatever the
        # user is looking at -- see remember_tab().
        self._tab = 0
        self._refresh_tag = 0
        self._syncing = False
        self._refreshing = False
        self._refresh_pending = False
        self._closing = False

        self._build()
        self.refresh()
        self._schedule_poll()
        self.connect("close-request", self._on_close)

    def _build(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("toolbar")
        header.set_margin_bottom(1)

        self.search = Gtk.SearchEntry()
        self.search.set_hexpand(True)
        self.search.set_placeholder_text("Filter VMs")
        self.search.connect("search-changed", lambda _e: self._render_list())

        new_button = Gtk.Button(label="New VM")
        new_button.add_css_class("suggested-action")
        new_button.set_tooltip_text("Create a virtual machine (Ctrl+N)")
        new_button.connect("clicked", self._on_new)

        import_button = Gtk.Button(label="Import")
        import_button.set_tooltip_text("Import a vmhub bundle")
        import_button.connect("clicked", self._on_import)

        start_all = Gtk.Button(label="Start all")
        start_all.connect("clicked", self._on_start_all)
        stop_all = Gtk.Button(label="Stop all")
        stop_all.connect("clicked", self._on_stop_all)

        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu = Gio.Menu()
        # One list, so the menu and the test cannot disagree: the menu
        # model itself cannot be read back from Python.
        entries = [
            ("Refresh", "win.refresh"),
            ("Check and fix…", "win.checkfix"),
            ("Doctor", "win.doctor"),
            ("Restore running VMs", "win.restore"),
        ]
        self.overflow_entries = entries + [("Preferences…", "win.prefs")]
        section = Gio.Menu()
        for label, action in entries:
            section.append(label, action)
        menu.append_section(None, section)
        menu.append("Preferences…", "win.prefs")
        menu_button.set_menu_model(menu)
        self._install_actions()

        header.append(self.search)
        header.append(new_button)
        header.append(import_button)
        header.append(start_all)
        header.append(stop_all)
        header.append(menu_button)
        outer.append(header)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(290)
        paned.set_vexpand(True)

        self.list_box = Gtk.ListBox()
        self.list_box.add_css_class("vmlist")
        self.list_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.list_box.connect("row-selected", self._on_row_selected)
        self.list_box.connect("row-activated", self._on_row_activated)
        # The action group has to go into the list box, so it cannot be
        # installed alongside the other actions before this widget exists.
        self._install_row_actions()

        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(self.list_box)
        scroller.set_vexpand(True)
        sidebar.append(scroller)

        self.sidebar_empty = Gtk.Label(
            label="No VMs yet.\n\nUse New VM to create one, or Import to load a bundle."
        )
        self.sidebar_empty.add_css_class("dim")
        self.sidebar_empty.set_wrap(True)
        self.sidebar_empty.set_margin_top(14)
        sidebar.append(self.sidebar_empty)
        self.sidebar = sidebar
        paned.set_start_child(sidebar)

        self.content = Gtk.Stack()
        self.content.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        placeholder_label = Gtk.Label(label="Select a VM on the left")
        placeholder_label.add_css_class("dim")
        self.content_empty = Gtk.Box()
        self.content_empty.set_halign(Gtk.Align.CENTER)
        self.content_empty.set_valign(Gtk.Align.CENTER)
        self.content_empty.append(placeholder_label)
        self.content.add_named(self.content_empty, "empty")
        paned.set_end_child(self.content)
        paned.set_resize_start_child(False)
        paned.set_shrink_start_child(False)

        outer.append(paned)

        self.status_strip = StatusStrip()
        outer.append(self.status_strip)

        self.set_child(outer)
        self._vmhub_status = self.status_strip

    def _install_row_actions(self) -> None:
        """Put the sidebar's actions where the row popovers can reach them.

        A menu entry like "row.delete" means "the action `delete` in the
        group named `row`". No such group existed: the actions were added to
        the window instead, and a PopoverMenu parented to a sidebar row does
        not resolve the window's actions. Every item in the context menu was
        therefore greyed out -- with its label drawn perfectly normally, so
        the menu looked like a menu and did nothing.

        Measured, not assumed: for the same menu model, activate_action()
        returns False with the actions on the window and True once a
        SimpleActionGroup named "row" is inserted into the list box.
        """
        group = Gio.SimpleActionGroup()
        for action_name in ("console", "start", "stop", "clone", "export", "delete"):
            action = Gio.SimpleAction.new(action_name, GLib.VariantType.new("s"))
            action.connect(
                "activate",
                lambda _a, param, kind=action_name: self._row_action(kind, param.get_string()),
            )
            group.add_action(action)
        self.row_actions = group
        self.list_box.insert_action_group("row", group)

    def _install_win_actions(self) -> None:
        """Same story for the header's overflow menu, which asks for win.*."""
        group = Gio.SimpleActionGroup()
        for action_name, handler in (
            ("refresh", self.refresh),
            ("doctor", self._on_doctor),
            ("restore", self._on_restore),
            ("prefs", self._on_prefs),
        ):
            action = Gio.SimpleAction.new(action_name, None)
            # "activate" passes (action, parameter). A one-positional lambda
            # binds fn to that parameter instead of falling back to the
            # handler default -- and the parameter is None for a
            # parameterless action -- so fn() raised
            # "TypeError: 'NoneType' object is not callable" and every item in
            # this group, Preferences included, did nothing when clicked.
            # The two sibling registrations below take two positionals for
            # the same reason.
            action.connect("activate", lambda _a, _p, fn=handler: fn())
            group.add_action(action)
        self.win_actions = group
        self.insert_action_group("win", group)

    def _on_prefs(self) -> None:
        """Edit the app-wide defaults -- the RDP account and shared folder
        that apply to every VM which does not set its own."""
        from .prefs import PreferencesDialog

        PreferencesDialog(self)

    def _install_actions(self) -> None:
        self._install_win_actions()
        refresh = Gio.SimpleAction.new("refresh", None)
        refresh.connect("activate", lambda *a: self.refresh())
        self.add_action(refresh)
        doctor = Gio.SimpleAction.new("doctor", None)
        doctor.connect("activate", lambda *a: self._on_doctor())
        self.add_action(doctor)
        checkfix = Gio.SimpleAction.new("checkfix", None)
        checkfix.connect("activate", lambda *a: self._on_check_and_fix())
        self.add_action(checkfix)
        restore = Gio.SimpleAction.new("restore", None)
        restore.connect("activate", lambda *a: self._on_restore())
        self.add_action(restore)

    def _schedule_poll(self) -> None:
        self._refresh_tag = GLib.timeout_add_seconds(4, self._poll)

    def _poll(self) -> bool:
        if not self.is_visible():
            return True
        self.refresh()
        return True

    def refresh(self) -> None:
        """Collect VM state off the main thread, then render it here.

        list_vms() spawns subprocesses; doing it inline froze the UI for up to a
        second and a half every poll. A pass already in flight is never stacked —
        the newest request is remembered and run once it finishes.
        """
        if self._refreshing:
            self._refresh_pending = True
            return
        self._refreshing = True

        def done(statuses: list) -> bool:
            self._refreshing = False
            if self._closing:
                return False
            self._apply_statuses(statuses)
            if self._refresh_pending:
                self._refresh_pending = False
                self.refresh()
            return False

        def failed(exc: BaseException) -> bool:
            self._refreshing = False
            if not self._closing:
                self.status_strip.set_idle(f"error: {exc}")
            return False

        workers.run_async(
            lambda _progress: lifecycle.list_vms(), on_done=done, on_error=failed
        )

    def _prune_panes(self) -> None:
        """Drop panes whose VM is gone; they were never released before."""
        for name in [n for n in self.panes if n not in self.statuses]:
            # The snapshot is collected in a worker thread, so a VM created
            # a moment ago is not in it yet. The filesystem is the truth
            # about whether a VM is gone, and the snapshot is only a
            # moment old: closing the pane of a VM that is merely newer
            # than the snapshot throws away the edit the user has just
            # typed into it.
            if registry.exists(name):
                continue
            pane = self.panes.pop(name)
            pane.close()
            child = self.content.get_child_by_name(name)
            if child is not None:
                self.content.remove(child)

    def _apply_statuses(self, statuses: list) -> None:
        """Render a collected snapshot. Main thread only."""
        self.statuses = {s.name: s for s in statuses}
        self._prune_panes()
        self._render_list()
        self.sidebar_empty.set_visible(not self.order)
        if self.current and self.current not in self.statuses:
            # The same story as the panes above: the snapshot may be older
            # than the VM, and switching away from it because of that
            # loses whatever the user has typed into it.
            if not registry.exists(self.current):
                self.select_vm(None)
        else:
            # Every open pane, not just the current one. Refreshing only
            # self.current meant a VM that was changed while you were looking
            # at another one -- a start that reassigned a port, a spec edit
            # from the CLI -- kept displaying the old numbers until you
            # selected it again. Selecting is the only other thing that
            # updates a pane, so the symptom was "it only refreshes when I
            # switch tabs".
            for open_name in list(self.panes):
                self._update_pane(open_name)
        running = sum(1 for s in self.statuses.values() if s.powered)
        self.status_strip.set_idle(f"{running} running / {len(self.statuses)} total")

    def _matches(self, status: lifecycle.VmStatus) -> bool:
        needle = self.search.get_text().strip().lower()
        if not needle:
            return True
        haystack = " ".join(
            [status.name, status.blueprint or "", status.template_source or ""]
        ).lower()
        return needle in haystack

    def _render_list(self) -> None:
        statuses = getattr(self, "statuses", {})
        visible = [s for s in statuses.values() if self._matches(s)]
        visible.sort(key=lambda s: (not s.powered, not s.is_template, s.name))
        names = [s.name for s in visible]

        if names != self.order:
            child = self.list_box.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                self._dispose_row_menu(child)
                self.list_box.remove(child)
                child = nxt
            self.rows.clear()
            self.order = names
            if names:
                for status in visible:
                    row = Gtk.ListBoxRow()
                    row.add_css_class("vmrowhost")
                    row.set_child(widgets.VmRow(status))
                    self._attach_row_menu(row, status.name)
                    self.list_box.append(row)
                    self.rows[status.name] = row
            else:
                label = Gtk.Label(label="No matching VMs")
                label.add_css_class("dim")
                label.set_margin_top(18)
                self.list_box.append(Gtk.ListBoxRow(child=label))

        for status in visible:
            row = self.rows.get(status.name)
            if row is not None:
                child = row.get_child()
                if isinstance(child, widgets.VmRow):
                    child.update(status)

        self._sync_selection()

    def _sync_selection(self) -> None:
        self._syncing = True
        try:
            if not self.current:
                self.list_box.unselect_all()
                return
            for name, candidate in self.rows.items():
                should = name == self.current
                if candidate.is_selected() == should:
                    continue
                if should:
                    self.list_box.select_row(candidate)
                else:
                    self.list_box.unselect_row(candidate)
        finally:
            self._syncing = False

    def _dispose_row_menu(self, row: Gtk.Widget) -> None:
        """Let go of a row's popover before the row goes away."""
        popover = getattr(row, "_vmhub_popover", None)
        if popover is not None:
            popover.unparent()
            row._vmhub_popover = None

    def _attach_row_menu(self, row: Gtk.ListBoxRow, name: str) -> None:
        """Right-click actions for one VM, without selecting it first."""
        menu = Gio.Menu()
        menu.append("Open console", f"row.console::{name}")
        menu.append("Start", f"row.start::{name}")
        menu.append("Stop", f"row.stop::{name}")
        section = Gio.Menu()
        section.append("Clone…", f"row.clone::{name}")
        section.append("Export bundle", f"row.export::{name}")
        menu.append_section(None, section)
        danger = Gio.Menu()
        danger.append("Delete…", f"row.delete::{name}")
        menu.append_section(None, danger)

        popover = Gtk.PopoverMenu()
        popover.set_menu_model(menu)
        popover.set_has_arrow(False)
        # The popover needs a parent before it can be popped up. Without
        # one, popup() realises it outside the widget hierarchy, gets no
        # surface, and GTK4 takes the whole process down with it -- so
        # right-clicking a VM in the sidebar killed the app. Parenting it to
        # the row also means it dies with the row when the list is rebuilt.
        popover.set_parent(row)
        # Kept on the row so it can be released when the row is thrown away.
        # A parented popover outlives its parent otherwise, and GTK complains
        # about a row finalised with children still on it every time the list
        # is rebuilt -- which is every time a VM is added, removed or filtered.
        row._vmhub_popover = popover

        gesture = Gtk.GestureClick()
        gesture.set_button(3)
        gesture.connect("pressed", lambda *_: popover.popup())
        row.add_controller(gesture)

    def _row_action(self, action_name: str, name: str) -> None:
        """Handle a sidebar context-menu action."""
        if action_name == "console":
            url = lifecycle.console_url(name)
            if url:
                widgets.open_url(url, report=self.report)
            return
        if action_name == "start":
            widgets.run_task(
                self, lambda progress: lifecycle.start(name, progress=progress),
                label=f"Starting {name}",
            )
            return
        if action_name == "stop":
            widgets.run_task(
                self, lambda progress: lifecycle.stop(name, progress=progress),
                label=f"Stopping {name}",
            )
            return
        if action_name in {"clone", "export", "delete"}:
            # These need the detail pane's dialogs and confirmation wording.
            self.select_vm(name)
            pane = self.panes.get(name)
            if pane is None:
                return
            {"clone": pane._on_clone, "export": pane._on_export, "delete": pane._on_delete}[
                action_name
            ](None)

    def _on_row_selected(self, _list_box, row) -> None:
        if self._syncing or row is None:
            return
        for name, candidate in self.rows.items():
            if candidate is row:
                self.select_vm(name)
                return

    def _on_row_activated(self, _list_box, row) -> None:
        self._on_row_selected(_list_box, row)

    def select_vm(self, name: str | None) -> None:
        # Switching away does not tear the pane down: it stays cached and
        # comes back when the VM is selected again. Closing it here stopped
        # its log timer, and nothing ever started another, so a VM's log
        # froze for the rest of the session after the first switch away.
        #
        # The tab is carried over on the way out, by reading it off the pane
        # being left rather than by listening for a change: Gtk.Notebook
        # emits neither notify::current-page nor switch-page for a
        # set_current_page() done in code, so a listener would only ever fire
        # for a click, and miss every programmatic move.
        leaving = self.panes.get(self.current) if self.current else None
        if leaving is not None:
            self._tab = leaving.notebook.get_current_page()
            # The pane stays cached, so an unsaved RDP edit has to be let go
            # here or its field is frozen for the rest of the session.
            leaving._on_deselected()
        self.current = name
        if not name:
            self.content.set_visible_child_name("empty")
            self.list_box.unselect_all()
            self.sidebar_empty.set_visible(not self.order)
            return
        pane = self.panes.get(name)
        if pane is None:
            pane = VmPane(self, name, self._tab)
            self.panes[name] = pane
            self.content.add_named(pane, name)
        else:
            # An open pane is moved to the remembered tab too, so the tab is
            # the same whichever VM is on screen -- going back to a VM you
            # left on a different tab should not be a jump.
            pane.notebook.set_current_page(
                max(0, min(self._tab, pane.notebook.get_n_pages() - 1))
            )
        self.content.set_visible_child_name(name)
        self.sidebar_empty.set_visible(False)
        self._sync_selection()
        self._update_pane(name)


    def _update_pane(self, name: str) -> None:
        status = getattr(self, "statuses", {}).get(name)
        pane = self.panes.get(name)
        if status is None or pane is None:
            return
        try:
            pane.update(status)
        except Exception as exc:  # noqa: BLE001
            self.status_strip.set_idle(f"{name}: {exc}")

    def report(self, message: str) -> None:
        self.status_strip.set_idle(message)
        self.refresh()

    def new_vm(self) -> None:
        """Public entry point, used by the app's Ctrl+N action."""
        self._on_new(None)

    def _on_new(self, _button) -> None:
        from .newvm import NewVmDialog

        dialog = NewVmDialog(self)
        dialog.present()

    def _on_import(self, _button) -> None:
        chooser = Gtk.FileDialog()
        chooser.set_title("Import a vmhub bundle")
        chooser.set_filters(
            widgets.filter_store("vmhub bundles", BUNDLE_PATTERNS)
        )

        def on_open(source, result) -> None:
            try:
                file = chooser.open_finish(result)
            except Exception:
                return
            self._attempt_import(file.get_path(), name=None)

        chooser.open(self, None, on_open)

    def _attempt_import(self, archive_path: str, name: str | None) -> None:
        """Run import_bundle, and if the chosen name is taken, prompt for a new
        one and retry. The retry path is the same call -- a manual loop keeps
        the staging-on-disk flow simple and avoids re-scanning the archive
        until the user actually picks a usable name."""

        def on_error(exc: BaseException) -> bool:
            if isinstance(exc, AlreadyExists) and exc.name:
                self._prompt_for_new_name(
                    existing=exc.name,
                    # Cancel means "I don't want to import this"; the user has
                    # already seen why the dialog opened, so don't re-surface
                    # the same AlreadyExists when they back out.
                    on_response=lambda new_name: (
                        self._attempt_import(archive_path, name=new_name)
                        if new_name
                        else None
                    ),
                )
                return False
            widgets.report_error(self, exc)
            return False

        widgets.run_task(
            self,
            lambda progress: export.import_bundle(
                archive_path, name=name, progress=progress
            ),
            label=f"Importing {archive_path.rsplit('/', 1)[-1]}",
            on_done=lambda vm: self.select_vm(vm),
            on_error=on_error,
        )

    def _prompt_for_new_name(
        self,
        existing: str,
        on_response,
    ) -> None:
        dialog = widgets.NamePromptDialog(
            self,
            title="Name in use",
            message=f"A VM called \u201c{existing}\u201d already exists. Pick a different name.",
            default=f"{existing}-2",
            confirm_label="Import with this name",
        )
        dialog.open(on_response)

    def _on_start_all(self, _button) -> None:
        pending = [s.name for s in sorted(
            getattr(self, "statuses", {}).values(), key=lambda s: s.name
        ) if not s.powered]
        if not pending:
            return

        def work(progress):
            # Serial, not one thread per VM: each start allocates host ports and
            # writes a spec, so concurrent starts can claim the same port.
            started: list[str] = []
            for name in pending:
                try:
                    lifecycle.start(name, progress=progress)
                    started.append(name)
                except Exception as exc:  # noqa: BLE001
                    progress(f"{name}: {exc}")
            return started

        widgets.run_task(
            self, work, label=f"Starting {len(pending)} VM(s)",
            on_done=lambda done: self.report(f"Started {len(done)} VM(s)"),
        )

    def _on_check_and_fix(self, _button: object = None) -> None:
        """Look for what the app can put right, and offer to put it right.

        Two things qualify. A VM whose container podman lost still has
        its processes running, holding its ports, and nothing can manage
        it. And a host port two VMs both claim stops one of them from
        starting. Both are the app's own bookkeeping, and both have one
        obvious repair, so the user should not have to know the commands.
        """
        leftovers = [s for s in lifecycle.list_vms() if s.leftover]
        clashes = ports.collisions()

        lines: list[str] = []
        for item in leftovers:
            lines.append(
                f"{item.name}: podman lost its container; "
                f"{', '.join(str(pid) for pid in item.leftover_pids)} still running"
            )
        for port, names in sorted(clashes.items()):
            lines.append(f"host port {port} is claimed by {', '.join(names)}")

        if not lines:
            dialog = Gtk.AlertDialog(
                message="Nothing to fix",
                detail="No lost containers, and no host port two VMs both claim.",
                buttons=["Close"],
                default_button=0,
                cancel_button=0,
            )
            dialog.show(self)
            return

        dialog = Gtk.AlertDialog(
            message=f"{len(lines)} problem(s) found",
            detail="\n".join(lines),
            buttons=["Fix", "Close"],
            default_button=0,
            cancel_button=1,
        )

        def on_choice(source, result):
            try:
                chosen = source.choose_finish(result)
            except Exception:
                return
            if chosen == 0:
                self._fix_problems([item.name for item in leftovers])

        dialog.choose(self, None, on_choice)

    def _fix_problems(self, leftovers: list[str]) -> None:
        """Clear the leftovers and give every VM a port it can use."""

        def work(progress):
            notes: list[str] = []
            for name in leftovers:
                notes += lifecycle.stop_leftovers(name, progress=progress)
            for vm, changes in ports.repair_all().items():
                notes += [f"{vm}: {change}" for change in changes]
            return notes

        def done(notes: list[str]) -> None:
            if notes:
                self.report("Fixed: " + "; ".join(notes))
            else:
                self.report("Nothing needed fixing")

        widgets.run_task(
            self, work, label="Fixing", on_done=done,
        )

    def _on_stop_all(self, _button) -> None:
        widgets.run_task(
            self,
            lambda progress: lifecycle.stop_all(progress=progress),
            label="Stopping all VMs",
        )

    def _on_restore(self, _button: object = None) -> None:
        widgets.run_task(
            self,
            lambda progress: lifecycle.restore_run_state(progress=progress),
            label="Restoring VMs",
        )

    def _on_doctor(self, _button: object = None) -> None:
        from .. import autostart, paths
        from .. import disk as disk_mod
        from .. import podman as podman_mod

        try:
            lines = [
                f"podman: {podman_mod.version()}",
                f"rootless: {podman_mod.is_rootless()}",
                f"oci runtime: {podman_mod.oci_runtime()}",
                f"qemu-img: {disk_mod.binary_version()}",
                f"host /dev/kvm: {'readable' if podman_mod.host_has_kvm() else 'NOT ACCESSIBLE'}",
                f"init system: {autostart.detect_init()}",
                f"project root: {paths.project_root()}",
            ]
        except Exception as exc:
            lines = [f"error: {exc}"]
        dialog = Gtk.AlertDialog(
            message="Environment", detail="\n".join(lines),
            buttons=["Close"], default_button=0, cancel_button=0,
        )
        dialog.show(self)

    def _on_close(self, _window) -> bool:
        self._closing = True
        if self._refresh_tag:
            GLib.source_remove(self._refresh_tag)
            self._refresh_tag = 0
        for pane in self.panes.values():
            pane.close()
        return False
