from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, GObject, Gtk  # noqa: E402

from .. import blueprints, disk, export, iso as isomod, lifecycle, paths, podman, ports, rdp, registry, settings, spec  # noqa: E402
from ..errors import PortConflict, VmhubError  # noqa: E402
# The exposure vocabulary is spec's, not the UI's: vmctl prints the
# same words. Re-exported here so the ports tab and its tests can say
# pane.EXPOSED_BINDS.
from ..spec import EXPOSED_BIND, EXPOSED_BINDS  # noqa: E402,F401
from . import style, widgets, workers  # noqa: E402

DISK_TYPES = ["scsi", "blk", "ide", "sata", "nvme"]

def scope_label(bind: str) -> Gtk.Label:
    """Say how far a published port reaches, without opening a dialog.

    The exposure lived only in a checkbox inside the Change dialog,
    so the table could not tell you which of your ports were open
    to the network until you went and looked at every one.
    """
    exposed = spec.is_exposed(bind)
    label = Gtk.Label(label="Exposed" if exposed else "Localhost only")
    label.set_name("vmhub.port.scope")
    label.add_css_class("warning" if exposed else "hint")
    label.set_xalign(0.0)
    label.set_tooltip_text(
        f"published on host {bind}: "
        + (
            "anything that can reach this machine can reach it"
            if exposed
            else "only this machine can reach it"
        )
    )
    return label

# The three ports vmhub drives itself: the title shown for the row, and the
# guest port behind it. web is the container's own display rather than a
# guest service, which is why it is never gated on network.guest_ports.

ROLE_ROWS = {
    "web": ("Web console", 8006),
    "ssh": ("SSH", 22),
    "rdp": ("RDP", 3389),
}


class VmPane(Gtk.Box):
    def __init__(self, window: Gtk.Window, vm_name: str, page: int = 0) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.vm = vm_name
        self.status: lifecycle.VmStatus | None = None
        self._snap_signature: tuple[str, ...] = ()
        self._log_tag = 0
        self._log_source = 0
        self._log_reading = False
        # Whether the user has an unapplied edit in the hardware controls,
        # and whether we are the ones writing into them right now.
        self._dirty = False
        self._loading = False

        self.add_css_class("vmpane")
        self.set_vexpand(True)

        self._build_header()
        self.notebook = Gtk.Notebook()
        self.notebook.set_vexpand(True)
        self.append(self.notebook)
        self._build_console_tab()
        self._build_notes_tab()
        self._build_hardware_tab()
        self._build_ports_tab()
        self._build_details_tab()
        self._build_snapshots_tab()
        self._build_logs_tab()

        # Open on the tab the window asks for. Every VM has the same tabs, so
        # this cannot land out of range in practice, but a pane built before
        # the last tab existed should not raise over it.
        self.notebook.set_current_page(
            max(0, min(page, self.notebook.get_n_pages() - 1))
        )

    def _build_header(self) -> None:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.set_margin_top(10)
        bar.set_margin_bottom(4)
        bar.set_margin_start(14)
        bar.set_margin_end(14)

        self.title = Gtk.Label()
        self.title.add_css_class("big")
        self.title.set_xalign(0.0)
        self.state_label = Gtk.Label()
        self.state_label.add_css_class("vmmeta")
        self.state_label.set_xalign(0.0)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text_box.set_hexpand(True)
        text_box.append(self.title)
        text_box.append(self.state_label)
        bar.append(text_box)

        self.snapshot_button = Gtk.Button(label="Snapshot")
        self.snapshot_button.add_css_class("suggested-action")
        self.snapshot_button.set_tooltip_text("Take an instantaneous copy-on-write snapshot")
        self.snapshot_button.connect("clicked", self._on_snapshot)

        self.power_button = Gtk.Button(label="Start")
        self.power_button.add_css_class("suggested-action")
        self.power_button.connect("clicked", self._on_power)

        # Reset is a two-click button: the first click arms it (it turns
        # red and says so), the second fires. A single click must never
        # reboot a guest, but a confirmation dialog would be too slow for
        # the hung-VM case this exists for. Arming expires on its own.
        self.reset_button = Gtk.Button(label="Reset")
        self.reset_button.set_tooltip_text(
            "Reset the guest instantly, like the reset button on a physical machine. "
            "The container and its ports keep running. Click once to arm, click again "
            "to reset. No shutdown happens, so unsaved work in the guest is lost."
        )
        self.reset_button.connect("clicked", self._on_reset)
        self._reset_armed = False
        self._reset_timer = 0

        self.force_button = Gtk.Button(label="Force stop")
        self.force_button.add_css_class("destructive-action")
        self.force_button.set_tooltip_text(
            "SIGKILL the container immediately. The guest gets no shutdown and no "
            "cleanup runs, so its filesystem may be left inconsistent."
        )
        self.force_button.connect("clicked", self._on_force_stop)

        # Delete lost its button when the Actions tab was dissolved and was
        # reachable only from the sidebar's right-click menu, which is not
        # somewhere to keep the one action that cannot be undone.
        self.delete_button = Gtk.Button(label="Delete…")
        self.delete_button.add_css_class("destructive-action")
        self.delete_button.set_tooltip_text(
            "Remove this VM, its container and its disk. This cannot be undone."
        )
        self.delete_button.connect("clicked", self._on_delete)

        bar.append(self.snapshot_button)
        bar.append(self.power_button)
        bar.append(self.reset_button)
        bar.append(self.force_button)
        bar.append(self.delete_button)
        self.append(bar)
        self.header_bar = bar

        self.error_label = Gtk.Label()
        self.error_label.add_css_class("errrow")
        self.error_label.set_wrap(True)
        self.error_label.set_xalign(0.0)
        self.error_label.set_margin_start(14)
        self.error_label.set_margin_end(14)
        self.append(self.error_label)

    def _add_tab(self, title: str, child: Gtk.Widget) -> None:
        label = Gtk.Label(label=title)
        self.notebook.append_page(child, label)

    def _build_console_tab(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)

        self.console_hint = Gtk.Label()
        self.console_hint.set_wrap(True)
        self.console_hint.set_xalign(0.0)
        box.append(self.console_hint)

        box.append(widgets.section("Web console"))
        self.console_row = widgets.copy_row("")
        box.append(self.console_row)
        open_button = Gtk.Button(label="Open console in browser")
        open_button.set_halign(Gtk.Align.START)
        open_button.connect("clicked", self._on_open_console)
        box.append(open_button)

        box.append(widgets.section("Shell access"))
        self.ssh_row = widgets.copy_row("")
        box.append(self.ssh_row)
        self.rdp_row = widgets.copy_row("")
        box.append(self.rdp_row)
        rdp_hint = Gtk.Label(
            label="The web console has no clipboard or drag-and-drop. "
            "Use RDP for a Windows guest if you need to copy files or text."
        )
        rdp_hint.add_css_class("hint")
        rdp_hint.set_wrap(True)
        rdp_hint.set_xalign(0.0)
        box.append(rdp_hint)

        self.rdp_missing_hint = Gtk.Label(
            label=(
                "No RDP port is published for this VM. RDP is only useful for a "
                "Windows guest; for Linux use the SSH row above. Publish one from "
                "the Ports section on the Info tab."
            )
        )
        self.rdp_missing_hint.add_css_class("hint")
        self.rdp_missing_hint.set_wrap(True)
        self.rdp_missing_hint.set_xalign(0.0)
        self.remmina_button = Gtk.Button(label="Connect with Remmina")
        self.remmina_button.add_css_class("suggested-action")
        self.remmina_button.set_tooltip_text("Open this VM in Remmina over RDP")
        self.remmina_button.connect("clicked", self._on_remmina)
        self.remmina_button.set_halign(Gtk.Align.START)
        box.append(self.remmina_button)
        # Stays put whether or not it can be used. It used to disappear
        # whenever there was no RDP port or Remmina was not installed, which
        # left nothing on screen to say the feature existed at all.
        self.rdp_reason = Gtk.Label()
        self.rdp_reason.add_css_class("hint")
        self.rdp_reason.set_wrap(True)
        self.rdp_reason.set_xalign(0.0)
        box.append(self.rdp_reason)

        # ---- RDP options ----
        # The "Test connection" button that used to live here is gone: it spoke
        # RDP to the port and reported into the status bar, which the 4-second
        # poll overwrote, so in practice it said nothing. These are the two
        # settings Remmina actually needs.
        box.append(widgets.section("RDP options"))

        self.rdp_user_entry = Gtk.Entry()
        self.rdp_user_entry.set_hexpand(True)
        self.rdp_user_entry.set_placeholder_text("Account you created during Windows setup")
        self.rdp_user_entry.set_tooltip_text(
            "Used for the Remmina profile and the RDP URI. Leave empty to fall back "
            "to the blueprint, then to the app-wide default."
        )
        self.rdp_user_entry.connect("changed", self._on_rdp_user_changed)
        box.append(widgets.field("Account", self.rdp_user_entry))

        self.share_entry = Gtk.Entry()
        self.share_entry.set_hexpand(True)
        self.share_entry.set_placeholder_text("Folder to map into the session, e.g. ~/Shared")
        self.share_entry.set_tooltip_text(
            "Mapped as a drive by RDP. Leave empty to use the app-wide default; "
            "set it to '.' to map nothing for this VM."
        )
        self.share_entry.connect("changed", self._on_share_changed)
        share_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        share_row.append(self.share_entry)
        browse = Gtk.Button(label="Browse…")
        browse.set_tooltip_text("Pick the folder to map into every RDP session")
        browse.connect("clicked", self._on_share_browse)
        share_row.append(browse)
        box.append(widgets.field("Shared folder", share_row))

        self.share_source = Gtk.Label()
        self.share_source.add_css_class("hint")
        self.share_source.set_wrap(True)
        self.share_source.set_xalign(0.0)
        box.append(self.share_source)

        # One Save for both fields. They used to save themselves on every
        # keystroke, so each letter queued its own read-modify-write of the
        # whole vm.toml and two of them landing out of order left the older
        # text on disk. It also meant quitting mid-word persisted half of it.
        # They commit together because they are written together: both go
        # into the one .remmina profile Remmina actually reads.
        self._rdp_dirty = False
        self._rdp_save = Gtk.Button(label="Save")
        self._rdp_save.set_name("vmhub.rdp.save")
        self._rdp_save.set_tooltip_text(
            "Write these two settings to vm.toml, and bring this VM's Remmina "
            "profile back in step with them if it has one."
        )
        self._rdp_save.set_sensitive(False)
        self._rdp_save.connect("clicked", self._on_save_rdp)
        save_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        save_row.append(self._rdp_save)
        self._rdp_status = Gtk.Label(label="")
        self._rdp_status.add_css_class("hint")
        save_row.append(self._rdp_status)
        box.append(widgets.field("Save", save_row))

        # Set while a refresh pushes values into the entries, so those writes
        # are not mistaken for the user editing them.
        self._rdp_loading = False

        box.append(widgets.section("Install media"))
        media_hint = Gtk.Label(
            label="The install ISO is attached as a read-only CD-ROM and boots before "
            "the disk. Detach it once installation finishes, or the VM will boot it again."
        )
        media_hint.add_css_class("hint")
        media_hint.set_wrap(True)
        media_hint.set_xalign(0.0)
        box.append(media_hint)

        # This used to exist only inside a notice, and a notice only appears
        # when there is genuinely an ISO to detach or a cached fallback to
        # drop. That is the right condition and the wrong delivery: on a VM
        # with nothing to finish, the button simply was not there, with
        # nothing to say so. It now sits here permanently and says why it is
        # unavailable.
        self.finish_install_button = Gtk.Button(label="Finish install")
        self.finish_install_button.add_css_class("suggested-action")
        self.finish_install_button.set_halign(Gtk.Align.START)
        self.finish_install_button.connect("clicked", self._on_finish_install)
        box.append(self.finish_install_button)

        self.notice_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self.notice_box)

        self.iso_rows: dict[str, dict[str, object]] = {}
        for slot in (isomod.INSTALL_SLOT, isomod.DRIVERS_SLOT, isomod.SEED_SLOT):
            box.append(self._build_iso_row(slot))

        self._add_tab("Console", widgets.scroll(box))

    NOTES_SAVE_DELAY_MS = 800

    def _build_notes_tab(self) -> None:
        """Freeform notes per VM: URLs, commands, logbook entries.

        Stored in the VM's meta.json notes field, so they travel with
        exports and need no new file format. Saves are debounced: no Save
        button to forget, and nothing lost when switching VMs mid-sentence.
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(14)
        box.set_margin_end(14)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.notes_stamp_button = Gtk.Button(label="Timestamp")
        self.notes_stamp_button.set_tooltip_text("Insert the current date and time at the cursor")
        self.notes_stamp_button.connect("clicked", self._on_notes_stamp)
        self.notes_ports_button = Gtk.Button(label="Ports")
        self.notes_ports_button.set_tooltip_text(
            "Insert the custom ports as host:port addresses you can paste into a browser"
        )
        self.notes_ports_button.connect("clicked", self._on_notes_ports)
        self.notes_facts_button = Gtk.Button(label="VM facts")
        self.notes_facts_button.set_tooltip_text("Insert the VM's console, SSH and RDP details")
        self.notes_facts_button.connect("clicked", self._on_notes_facts)
        self.notes_copy_button = Gtk.Button(label="Copy all")
        self.notes_copy_button.connect("clicked", self._on_notes_copy)
        # Clear is a two-click button, like Reset: notes can hold a lot of
        # accumulated context, so a single stray click must not wipe them.
        self.notes_clear_button = Gtk.Button(label="Clear")
        self.notes_clear_button.connect("clicked", self._on_notes_clear)
        self._notes_clear_armed = False
        self._notes_clear_timer = 0
        for button in (
            self.notes_stamp_button, self.notes_ports_button,
            self.notes_facts_button, self.notes_copy_button,
            self.notes_clear_button,
        ):
            bar.append(button)
        self.notes_status = Gtk.Label(label="")
        self.notes_status.add_css_class("dim")
        self.notes_status.set_halign(Gtk.Align.END)
        self.notes_status.set_hexpand(True)
        bar.append(self.notes_status)
        box.append(bar)

        self.notes_view = Gtk.TextView()
        self.notes_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.notes_view.set_accepts_tab(False)
        self.notes_buffer = self.notes_view.get_buffer()
        self.notes_buffer.connect("changed", self._on_notes_changed)
        scrolled = widgets.scroll(self.notes_view)
        scrolled.set_vexpand(True)
        box.append(scrolled)

        self._notes_loading = False
        self._notes_save_tag = 0
        self._notes_loaded = False
        self._notes_load()
        self._add_tab("Notes", box)

    def _notes_load(self) -> None:
        try:
            text = registry.load_meta(self.vm).notes
        except VmhubError:
            text = ""
        self._notes_loading = True
        self.notes_buffer.set_text(text)
        self._notes_loading = False
        self._notes_loaded = True
        self.notes_status.set_text("")

    def _on_notes_changed(self, _buffer) -> None:
        if self._notes_loading:
            return
        self.notes_status.set_text("Unsaved changes")
        if self._notes_save_tag:
            GLib.source_remove(self._notes_save_tag)
        self._notes_save_tag = GLib.timeout_add(
            self.NOTES_SAVE_DELAY_MS, self._notes_save
        )

    def _notes_save(self) -> bool:
        self._notes_save_tag = 0
        start, end = self.notes_buffer.get_bounds()
        text = self.notes_buffer.get_text(start, end, True)
        try:
            meta = registry.load_meta(self.vm)
            meta.notes = text
            registry.save_meta(meta)
        except VmhubError as exc:
            self.notes_status.set_text(f"Save failed: {exc}")
            return False
        self.notes_status.set_text("Saved")
        return False

    def _notes_flush(self) -> None:
        """Save any pending edit now (before the pane goes away)."""
        if self._notes_save_tag:
            GLib.source_remove(self._notes_save_tag)
            self._notes_save()

    def _notes_insert(self, text: str) -> None:
        buf = self.notes_buffer
        cursor = buf.get_iter_at_mark(buf.get_insert())
        # Start the insertion on its own line when mid-text.
        if cursor.get_offset() > 0:
            back = cursor.copy()
            back.backward_char()
            if back.get_char() != "\n":
                buf.insert(cursor, "\n")
                cursor = buf.get_iter_at_mark(buf.get_insert())
        buf.insert(cursor, text)
        self.notes_view.grab_focus()

    def _on_notes_stamp(self, _button) -> None:
        self._notes_insert(time.strftime("%Y-%m-%d %H:%M") + " ")

    def _on_notes_ports(self, _button) -> None:
        """Custom ports only, as host:port, ready to paste into a browser.

        The console/SSH/RDP ports have a role and are left out; a trailing
        double space leaves room for a comment on each line.
        """
        try:
            vm_spec = registry.load_spec(self.vm)
        except VmhubError as exc:
            self.notes_status.set_text(f"Could not read ports: {exc}")
            return
        net = vm_spec.network
        custom = [p for p in net.ports if not p.role and p.host]
        if not custom:
            self.notes_status.set_text("No custom ports to insert")
            return
        lines = []
        for p in sorted(custom, key=lambda p: p.host):
            bind = p.bind or net.bind or "127.0.0.1"
            host = "127.0.0.1" if spec.is_exposed(bind) else bind
            lines.append(f"{host}:{p.host}  ")
        self._notes_insert("\n".join(lines) + "\n")

    def _on_notes_facts(self, _button) -> None:
        status = self.status
        lines = [f"{self.vm}:"]
        console = status.console_url if status else ""
        if console:
            lines.append(f"  console: {console}")
        try:
            ssh = lifecycle.ssh_target(self.vm)
        except VmhubError:
            ssh = ""
        if ssh:
            lines.append(f"  ssh {ssh}")
        try:
            vm_spec = registry.load_spec(self.vm)
            rdp_port = vm_spec.network.host_for("rdp")
        except VmhubError:
            rdp_port = 0
        if rdp_port:
            lines.append(f"  rdp: 127.0.0.1:{rdp_port}")
        self._notes_insert("\n".join(lines) + "\n")

    def _on_notes_copy(self, _button) -> None:
        start, end = self.notes_buffer.get_bounds()
        text = self.notes_buffer.get_text(start, end, True)
        value = GObject.Value(str, text)
        self.get_clipboard().set(value)
        self.notes_status.set_text("Copied to clipboard")

    def _on_notes_clear(self, _button) -> None:
        if not self._notes_clear_armed:
            self._notes_clear_armed = True
            self.notes_clear_button.set_label("Click again to clear")
            self.notes_clear_button.add_css_class("destructive-action")
            if self._notes_clear_timer:
                GLib.source_remove(self._notes_clear_timer)
            self._notes_clear_timer = GLib.timeout_add_seconds(3, self._notes_clear_timeout)
            return
        self._notes_disarm_clear()
        self._notes_loading = True
        self.notes_buffer.set_text("")
        self._notes_loading = False
        self._notes_save()

    def _notes_clear_timeout(self) -> bool:
        self._notes_clear_timer = 0
        self._notes_disarm_clear()
        return False

    def _notes_disarm_clear(self) -> None:
        self._notes_clear_armed = False
        if self._notes_clear_timer:
            GLib.source_remove(self._notes_clear_timer)
            self._notes_clear_timer = 0
        self.notes_clear_button.set_label("Clear")
        self.notes_clear_button.remove_css_class("destructive-action")

    def _build_iso_row(self, slot: str) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        outer.set_margin_top(4)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label=isomod.SLOT_LABELS[slot])
        title.set_xalign(0.0)
        title.set_hexpand(True)
        head.append(title)

        attach = Gtk.Button(label="Attach…")
        attach.connect("clicked", lambda _b, sl=slot: self._on_attach_iso(sl))
        detach = Gtk.Button(label="Detach")
        detach.connect("clicked", lambda _b, sl=slot: self._on_detach_iso(sl))
        detach.add_css_class("destructive-action")
        head.append(attach)
        head.append(detach)
        outer.append(head)

        detail = Gtk.Label()
        detail.add_css_class("hint")
        detail.set_xalign(0.0)
        detail.set_wrap(True)
        outer.append(detail)

        self.iso_rows[slot] = {"attach": attach, "detach": detach, "detail": detail}
        return outer

    def _refresh_iso_rows(self) -> None:
        try:
            entries = lifecycle.iso_status(self.vm)
        except Exception as exc:
            return
        for entry in entries:
            widgets_row = self.iso_rows.get(entry["slot"])
            if widgets_row is None:
                continue
            detail = widgets_row["detail"]
            detach = widgets_row["detach"]
            if not entry["attached"]:
                detail.set_text("not attached")
                detail.remove_css_class("errrow")
                detach.set_sensitive(False)
                continue
            detach.set_sensitive(True)
            info = entry["info"]
            if info is None:
                detail.set_text(f"MISSING — {entry['path']}")
                detail.add_css_class("errrow")
                continue
            detail.remove_css_class("errrow")
            detail.set_text(f"{info.describe()}\n{entry['path']}")

    def _iso_chooser(self, slot: str) -> None:
        chooser = Gtk.FileDialog()
        chooser.set_title(f"Choose an ISO for the {slot} slot")
        chooser.set_filters(
            widgets.filter_store("ISO images", ["*.iso", "*.img", "*.ISO", "*.IMG"])
        )
        for candidate in (Path.home() / "Documents/iso", Path.home() / "Downloads"):
            if candidate.is_dir():
                chooser.set_initial_folder(Gio.File.new_for_path(str(candidate)))
                break

        def on_open(source, result) -> None:
            try:
                selected = chooser.open_finish(result)
            except Exception:
                return
            path = selected.get_path()
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.attach_iso(self.vm, slot, Path(path), progress=progress),
                label=f"Attaching {Path(path).name} to {self.vm}",
            )

        chooser.open(self.window, None, on_open)

    def _on_attach_iso(self, slot: str) -> None:
        self._iso_chooser(slot)

    def _on_detach_iso(self, slot: str) -> None:
        dialog = Gtk.AlertDialog(
            message=f"Detach the {slot} ISO?",
            detail=(
                "The ISO is no longer attached the next time the VM starts."
                if slot == isomod.INSTALL_SLOT
                else "The guest will no longer see the drivers CD-ROM."
            ),
            buttons=["Cancel", "Detach"],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.detach_iso(self.vm, slot, progress=progress),
                label=f"Detaching {slot} ISO from {self.vm}",
            )

        dialog.choose(self.window, None, on_choice)

    def _sync_entry(self, entry: Gtk.Entry, effective: str) -> None:
        """Show `effective` in `entry`, unless there is an unsaved edit.

        `effective` is what is in force, which may come from the blueprint or
        the app-wide default rather than from this VM's own setting.

        While a field holds an edit the poll must not touch it at all. A
        rewrite with identical text still moves the caret, which is how "asda"
        once got saved as "456asda".

        The flag this used was per-entry and was cleared as soon as the text
        happened to match disk, so a save that failed left the field marked
        dirty forever and exempt from every later refresh. It is now one
        pane-wide flag and only Save clears it.
        """
        if self._rdp_dirty:
            return
        if entry.get_text().strip() != effective:
            entry.set_text(effective)

    def _rdp_mark_dirty(self) -> None:
        """Note that a field holds an edit the poll must leave alone."""
        self._rdp_dirty = True
        self._rdp_save.set_sensitive(True)
        self._rdp_status.set_text("not saved yet")

    def _rdp_values(self) -> tuple[str, str]:
        """The two settings as they should be written.

        "." is written through verbatim. It used to be rewritten to "" here, on
        the reasoning that empty is how a VM maps nothing -- but empty is how a
        VM says nothing and inherits the app-wide default, so the rewrite threw
        the opt-out away: Save reported success and the field went straight back
        to reading "Inherited from the app-wide default". rdp.share_path() is
        where "." is resolved to nothing mapped.
        """
        return (
            self.rdp_user_entry.get_text().strip(),
            self.share_entry.get_text().strip(),
        )

    def _on_save_rdp(self, _button: object = None) -> None:
        """Write both fields in one save, then re-derive the profile.

        One save, not one per field and not one per keystroke. It is also the
        only thing that clears the dirty flag, so the poll cannot put the old
        value back over an edit on its way to or from here.
        """
        if not self._rdp_dirty:
            return
        vm = self.vm
        user, share = self._rdp_values()

        def work(_progress):
            fresh = registry.load_spec(vm)
            if fresh.media.rdp_user != user or fresh.media.share_path != share:
                fresh.media.rdp_user = user
                fresh.media.share_path = share
                registry.save_spec(fresh)
            # Refreshed even when the spec was already right: the profile on
            # disk is derived state and may predate this edit.
            refreshed = rdp.refresh_profile(vm)
            self._rdp_profile_note = refreshed is not None
            return True

        def done(_result):
            # A keystroke can land while this save is in flight. Standing down
            # anyway reports that newer edit as saved: the flag is cleared, the
            # button disarms, nothing warns, and leaving the pane drops it.
            # Only stand down if the fields still hold what was just written.
            if self._rdp_values() != (user, share):
                return
            self._rdp_dirty = False
            self._rdp_save.set_sensitive(False)
            self._rdp_status.set_text(
                "saved; profile updated"
                if getattr(self, "_rdp_profile_note", False)
                else "saved"
            )

        def failed(exc):
            # run_task finishes the task itself before calling this; the
            # handler only has to say what went wrong.
            # The edit stays on screen. Freezing the field on top of a failed
            # save is what left it permanently out of step with the spec.
            self.window.report(f"Could not save the RDP settings for {vm}: {exc}")

        widgets.run_task(
            self.window,
            work,
            on_done=done,
            on_error=failed,
            label=f"Saving RDP settings for {vm}",
        )

    def _on_rdp_user_changed(self, entry: Gtk.Entry | None) -> None:
        """Note the edit; Save commits it.

        A handler sweep calls this with a placeholder argument. There is no
        entry to read, and so nothing to note.
        """
        if entry is None or self._rdp_loading:
            return
        self._rdp_mark_dirty()

    def _on_share_changed(self, entry: Gtk.Entry | None) -> None:
        if entry is None or self._rdp_loading:
            return
        self._rdp_mark_dirty()

    def _on_share_browse(self, _button: object = None) -> None:
        chooser = Gtk.FileDialog(title="Folder to map into the RDP session")
        current = self.share_entry.get_text().strip()
        if current and current != ".":
            try:
                chooser.set_initial_folder(
                    Gio.File.parse_name(str(Path(current).expanduser()))
                )
            except Exception:
                # A path that no longer resolves must not stop the chooser
                # from opening.
                pass

        def on_selected(source, result) -> None:
            # Gtk.FileDialog is an async API: PyGObject calls this with
            # (dialog, result) and the folder comes out of select_folder_finish.
            # This used to be a one-argument done(folder), which raised TypeError
            # the moment a folder was chosen -- and the traceback went nowhere,
            # so the button looked like it selected nothing. Every other chooser
            # in the app (ISO attach, bundle import) already had this shape.
            try:
                folder = chooser.select_folder_finish(result)
            except Exception:
                return
            if folder is None:
                return
            path = folder.get_path()
            if path:
                # set_text() emits "changed", which marks the field dirty and
                # arms Save. Choosing a folder used to look like it did nothing,
                # because the dialog took the focus and the poll put the old
                # path straight back over it.
                self.share_entry.set_text(path)

        chooser.select_folder(self.window, None, on_selected)

    def _refresh_notices(self, notices: list) -> None:
        """One row per notice, with the action that resolves it on the row.

        A wall of text said something was wrong and then, further down,
        offered the fix. Putting the button on the line that says what is
        wrong puts the two together, and a notice with no action still
        gets a row of its own instead of a line in a paragraph.
        """
        self._clear_box(self.notice_box)
        for note in notices:
            self.notice_box.append(self._notice_row(note))
        self.notice_box.set_visible(bool(notices))

    def _notice_row(self, note) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        text = Gtk.Label(label=str(note))
        text.add_css_class("hint")
        text.set_wrap(True)
        text.set_xalign(0.0)
        text.set_hexpand(True)
        row.append(text)
        # The action button that used to hang off this row moved to the
        # Install media section, where it is always present rather than
        # appearing and disappearing with the notice that describes it.
        return row

    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        while True:
            child = box.get_first_child()
            if child is None:
                break
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _refresh_ports(self) -> None:
        try:
            net = registry.load_spec(self.vm).network
        except VmhubError as exc:
            self._clear_box(self.roles_box)
            self._clear_box(self.ports_box)
            self._ports_signature = None
            label = Gtk.Label(label=str(exc))
            label.add_css_class("hint")
            self.ports_box.append(label)
            return
        signature = (
            net.internet,
            # net.bind is here because a port with no bind of its own
            # inherits it, and the row shows the inherited value.
            net.bind,
            tuple(
                (port.role or "", port.guest, port.host, port.name or "", port.bind)
                for port in net.ports
            ),
        )
        if signature == self._ports_signature:
            return
        self._ports_signature = signature
        # Populate the widget from the spec without letting the write
        # count as a user choice. The guard has to be in a finally:
        # leaving it set would silently disable every later click.
        if self.internet_check.get_active() != net.internet:
            self._internet_syncing = True
            try:
                self.internet_check.set_active(net.internet)
            finally:
                self._internet_syncing = False
        # From here on the widget means what the spec says, so a
        # toggle is a real choice rather than a default leaking out.
        self._internet_ready = True
        self._clear_box(self.roles_box)
        self._clear_box(self.ports_box)
        for role in spec.PORT_ROLES:
            self.roles_box.append(
                self._role_row(role, net.by_role(role), net.bind)
            )
        extras = [port for port in net.ports if not port.role]
        if extras:
            self.ports_box.append(widgets.section("Also forwarding"))
        for port in extras:
            self.ports_box.append(self._port_row(port, net.bind))

    def _role_row(
        self, role: str, port: spec.Port | None, net_bind: str
    ) -> Gtk.Widget:
        title, guest = ROLE_ROWS[role]
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=title)
        name.set_xalign(0.0)
        name.set_size_request(150, -1)
        row.append(name)
        if port and port.host:
            text = Gtk.Label(label=f"host {port.host} → guest {port.guest}")
            text.add_css_class("mono")
            text.set_xalign(0.0)
            text.set_hexpand(True)
            row.append(text)
            row.append(scope_label(spec.effective_bind(port, net_bind)))
            if role == "rdp":
                test = Gtk.Button(label="Open in Remmina")
                test.set_tooltip_text("Write the Remmina profile and open this VM")
                test.connect("clicked", self._on_remmina)
                row.append(test)
            change = Gtk.Button(label="Change…")
            change.connect("clicked", lambda _b, r=role: self._on_change_role(r))
            row.append(change)
            remove = Gtk.Button(label="Remove")
            remove.add_css_class("destructive-action")
            remove.connect("clicked", lambda _b, r=role: self._on_remove_role(r))
            row.append(remove)
        else:
            text = Gtk.Label(label=f"not published (guest {guest})")
            text.add_css_class("hint")
            text.set_xalign(0.0)
            text.set_hexpand(True)
            row.append(text)
            add = Gtk.Button(label="Publish")
            add.set_tooltip_text(f"Pick a free host port for guest {guest}")
            add.connect("clicked", lambda _b, r=role: self._on_add_role(r))
            row.append(add)
        return row

    def _port_row(self, port: spec.Port, net_bind: str) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=port.name or f"guest {port.guest}")
        name.set_xalign(0.0)
        name.set_size_request(150, -1)
        if port.host:
            text = Gtk.Label(label=f"host {port.host} → guest {port.guest}")
        else:
            text = Gtk.Label(label=f"not published (guest {port.guest})")
            text.add_css_class("hint")
        text.add_css_class("mono")
        text.set_xalign(0.0)
        text.set_hexpand(True)
        change = Gtk.Button(label="Change…")
        change.connect("clicked", lambda _b, p=port: self._on_change_port(p))
        remove = Gtk.Button(label="Remove")
        remove.add_css_class("destructive-action")
        remove.connect("clicked", lambda _b, p=port: self._on_remove_port(p))
        row.append(name)
        row.append(text)
        if port.host:
            row.append(scope_label(spec.effective_bind(port, net_bind)))
        row.append(change)
        row.append(remove)
        return row

    def _parse_port(
        self, text: str, what: str, *, blank_ok: bool = False, floor: int = 1
    ) -> int | None:
        """A port the user typed, or None after saying what was wrong."""
        raw = text.strip()
        if not raw:
            if blank_ok:
                return 0
            self.window.report(f"Enter a {what}.")
            return None
        try:
            port = int(raw)
        except ValueError:
            self.window.report(f"{raw!r} is not a {what}.")
            return None
        if port < floor:
            # Say the floor and the reason, not just the rule. "between
            # 1 and 65535" was true and useless: a host port of 80 is
            # refused by the kernel because vmhub is not root, and the
            # user has no way to act on a bare range.
            if floor > 1:
                self.window.report(
                    f"A {what} must be {floor} or higher. vmhub runs as a "
                    f"normal user, so it cannot publish a port below {floor} "
                    f"(the port inside the VM is not restricted)."
                )
            else:
                self.window.report(
                    f"A {what} must be between 1 and 65535, not {port}."
                )
            return None
        if port > 65535:
            self.window.report(
                f"A {what} must be between {floor} and 65535, not {port}."
            )
            return None
        return port

    def _on_add_role(self, role: str | None = None) -> None:
        # A bare call has no row behind it; the click handlers always pass
        # the role they were built for.
        if not role:
            return
        title, guest = ROLE_ROWS[role]

        def work(progress):
            from .. import ports as ports_mod

            vm_spec = registry.load_spec(self.vm)
            net = vm_spec.network
            if role != "web" and guest not in net.guest_ports:
                # A guest service the container is not forwarding never answers.
                net.guest_ports = sorted({*net.guest_ports, guest})
            host = ports_mod.allocate(
                role, also_wanted=set(ports_mod.used_by_vms(self.vm)) | set(net.published())
            )
            net.set_role(role, guest, host)
            # No invented RDP account. This used to set media.rdp_user to the
            # literal string "user", which meant the Remmina prompt -- the one
            # thing that could ask for the real account -- never appeared, and
            # the session simply failed NLA. rdp.rdp_user() falls back to the
            # blueprint and then to the app-wide default, and stays blank
            # rather than guessing.
            vm_spec.validate()
            registry.save_spec(vm_spec)
            progress(f"{title} will be on host {host} after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Publishing {title.lower()} on {self.vm}")

    def _port_dialog(
        self,
        heading: str,
        body: str,
        *,
        guest: int = 0,
        host: int = 0,
        name: str = "",
        bind: str = "",
        show_label: bool,
        host_optional: bool,
        prefill: bool = True,
        on_save: Callable[[int, int, str, str], None],
    ) -> None:
        """Ask for a port's guest number, host number and label.

        Every one of them is editable. A guest number is as easy to mistype
        as a host one, and before this the only way to correct it was to
        delete the entry and add it again -- which loses the port and any
        habit the user had built up around it.
        """
        guest_entry = Gtk.Entry()
        guest_entry.set_name("vmhub.port.guest")
        host_entry = Gtk.Entry()
        host_entry.set_name("vmhub.port.host")
        name_entry = Gtk.Entry()
        name_entry.set_name("vmhub.port.name")
        # The whole per-port bind UI. Only two states are worth
        # offering: this machine only, or anything that can reach
        # this host. Unchecked leaves bind="" so the entry inherits
        # network.bind (127.0.0.1 by default) rather than writing a
        # redundant "127.0.0.1" into every port in vm.toml.
        expose_check = Gtk.CheckButton(label="Expose on the network")
        expose_check.set_name("vmhub.port.expose")
        expose_check.set_active(spec.is_exposed(bind))
        expose_check.set_tooltip_text(
            "Off: only this machine can reach the port. "
            "On: anything that can reach this host on the network "
            "(0.0.0.0) can, not just your own machine."
        )
        if prefill:
            guest_entry.set_text(str(guest) if guest else "")
            host_entry.set_text(str(host) if host else "")
            name_entry.set_text(name)
        else:
            guest_entry.set_placeholder_text("5432")
            host_entry.set_placeholder_text(
                "leave empty to pick a free one" if host_optional else "e.g. 15432"
            )
            name_entry.set_placeholder_text("optional label")
        rows = [("Guest port", guest_entry), ("Host port", host_entry)]
        if show_label:
            rows.insert(1, ("Label", name_entry))
        rows.append(("Reachable from", expose_check))
        grid = Gtk.Grid(column_spacing=8, row_spacing=6)
        for row, (caption, entry) in enumerate(rows):
            key = Gtk.Label(label=caption)
            key.set_xalign(0.0)
            grid.attach(key, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)

        def accept(_text: str) -> None:
            # Read the entries here, on the main loop. The worker runs off
            # it, and GTK is not safe to touch from there.
            new_guest = self._parse_port(guest_entry.get_text(), "guest port")
            if new_guest is None:
                return
            new_host = self._parse_port(
                host_entry.get_text(),
                "host port",
                blank_ok=host_optional,
                floor=spec.MIN_HOST_PORT,
            )
            if new_host is None:
                return
            new_name = name_entry.get_text().strip() if show_label else name
            # Checked means "not just this machine", which is one bind
            # value. Unchecked means "inherit", so the port is not
            # pinned to an address that network.bind already decides.
            new_bind = EXPOSED_BIND if expose_check.get_active() else ""
            on_save(new_guest, new_host, new_name, new_bind)

        dialog = widgets.prompt_text(
            self.window, heading, body, on_accept=accept, extra=grid, accept_label="Save"
        )
        for entry in (guest_entry, host_entry, name_entry):
            entry.connect("activate", lambda _e: dialog.accept_button.emit("clicked"))
        return dialog

    def _on_change_role(self, role: str | None = None) -> None:
        if not role:
            return
        title, default_guest = ROLE_ROWS[role]
        port = registry.load_spec(self.vm).network.by_role(role)
        self._port_dialog(
            f"Edit the {title} port",
            "The port inside the VM, and the port on this machine that reaches it.",
            guest=port.guest if port else default_guest,
            host=port.host if port else 0,
            bind=port.bind if port else "",
            show_label=False,
            host_optional=False,
            on_save=lambda guest, host, _name, bind: self._apply_role_edit(
                role, guest, host, bind
            ),
        )

    def _apply_role_edit(
        self, role: str, guest: int, host: int, bind: str = ""
    ) -> None:
        title, _default_guest = ROLE_ROWS[role]

        def work(progress):
            from .. import ports as ports_mod

            vm_spec = registry.load_spec(self.vm)
            net = vm_spec.network
            entry = net.by_role(role)
            old_guest = entry.guest if entry else 0
            if ports_mod.host_taken_by_other(net, host, exclude=entry):
                raise VmhubError(f"host port {host} is already published by this VM")
            if entry is None:
                net.ports.append(
                    spec.Port(guest=guest, host=host, role=role, bind=bind)
                )
            else:
                entry.guest = guest
                entry.host = host
                entry.bind = bind
            if role != "web" and guest not in net.guest_ports:
                net.guest_ports = sorted({*net.guest_ports, guest})
            if old_guest and old_guest != guest:
                ports_mod.prune_guest_forward(net, old_guest)
            vm_spec.validate()
            registry.save_spec(vm_spec)
            progress(f"{title} will be guest {guest} on host {host} after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Saving a port on {self.vm}")

    def _on_remove_role(self, role: str | None = None) -> None:
        if not role:
            return
        # `guest`, not `_guest`: work() reads it below to stop forwarding a
        # guest port nothing is listening on any more. The underscore spelling
        # raised NameError inside the worker on every click, so the port was
        # never removed and the error named a variable nobody had heard of.
        title, guest = ROLE_ROWS[role]

        def work(progress):
            from .. import ports as ports_mod

            vm_spec = registry.load_spec(self.vm)
            port = vm_spec.network.by_role(role)
            if port is not None:
                port.host = 0
                vm_spec.network.ports.remove(port)
            ports_mod.prune_guest_forward(vm_spec.network, guest)
            vm_spec.validate()
            registry.save_spec(vm_spec)
            progress(f"{title} will stop being published after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Removing a port on {self.vm}")

    def _on_add_port(self, _button: object = None) -> None:
        def on_save(guest: int, host: int, name: str, bind: str = "") -> None:
            def work(progress):
                from .. import ports as ports_mod

                vm_spec = registry.load_spec(self.vm)
                net = vm_spec.network
                if host and host in net.published():
                    raise VmhubError(
                        f"host port {host} is already published by this VM"
                    )
                # A separate name from the one captured above: rebinding
                # `host` here would make it local to work() and the read
                # above would raise UnboundLocalError.
                chosen = host
                if not chosen:
                    chosen = ports_mod.allocate_any(
                        also_wanted=set(ports_mod.used_by_vms(self.vm)) | set(net.published())
                    )
                net.ports.append(
                    spec.Port(guest=guest, host=chosen, name=name, bind=bind)
                )
                # Forward it in the same breath, so the row is not a promise
                # the container has no way to keep.
                net.guest_ports = sorted({*net.guest_ports, guest})
                vm_spec.validate()
                registry.save_spec(vm_spec)
                progress(f"guest {guest} will be on host {chosen} after the next start")
                return True

            widgets.run_task(self.window, work, label=f"Adding a port on {self.vm}")

        return self._port_dialog(
            "Forward another port",
            "Publish a port of the VM's own on a port of this machine.",
            show_label=True,
            host_optional=True,
            prefill=False,
            on_save=on_save,
        )

    def _on_change_port(self, port: spec.Port | None = None) -> None:
        if port is None:
            return
        guest, old_host, name = port.guest, port.host, port.name
        self._port_dialog(
            f"Edit {name or f'guest {guest}'}",
            "The port inside the VM, and the port on this machine that reaches it.",
            guest=guest,
            host=old_host,
            name=name,
            bind=port.bind,
            show_label=True,
            host_optional=False,
            on_save=lambda new_guest, new_host, new_name, new_bind: self._apply_port_edit(
                (guest, old_host, name), new_guest, new_host, new_name, new_bind
            ),
        )

    def _apply_port_edit(
        self,
        expected: tuple[int, int, str],
        guest: int,
        host: int,
        name: str,
        bind: str = "",
    ) -> None:
        old_guest, old_host, old_name = expected

        def work(progress):
            from .. import ports as ports_mod

            vm_spec = registry.load_spec(self.vm)
            net = vm_spec.network
            entry = self._find_port(net, old_guest, old_host, old_name)
            if entry is None:
                raise VmhubError("the port list changed; try again")
            if ports_mod.host_taken_by_other(net, host, exclude=entry):
                raise VmhubError(f"host port {host} is already published by this VM")
            entry.guest = guest
            entry.host = host
            entry.name = name
            entry.bind = bind
            if guest not in net.guest_ports:
                net.guest_ports = sorted({*net.guest_ports, guest})
            if old_guest != guest:
                ports_mod.prune_guest_forward(net, old_guest)
            vm_spec.validate()
            registry.save_spec(vm_spec)
            progress(f"guest {guest} will be on host {host} after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Saving a port on {self.vm}")

    def _on_internet_toggled(self, button: Gtk.CheckButton) -> None:
        # A refresh setting the widget emits "toggled"; that is the
        # pane telling the checkbox what the spec says, not a user
        # asking for a change.
        if getattr(self, "_internet_syncing", False):
            return
        # Before the first refresh the widget holds a Gtk default,
        # not this VM's value. Saving it would put an invented
        # choice into vm.toml. guicheck's handler sweep reaches
        # here with button=None for the same reason.
        if button is None or not getattr(self, "_internet_ready", False):
            return

        def work(progress):
            vm_spec = registry.load_spec(self.vm)
            vm_spec.network.internet = button.get_active()
            vm_spec.validate()
            registry.save_spec(vm_spec)
            if vm_spec.network.internet:
                progress("guest will reach the internet after the next start")
            else:
                progress("guest will be on the isolated network after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Saving the network mode on {self.vm}")

    def _on_remove_port(self, port: spec.Port | None = None) -> None:
        if port is None:
            return
        guest, host, name = port.guest, port.host, port.name

        def work(progress):
            from .. import ports as ports_mod

            vm_spec = registry.load_spec(self.vm)
            entry = self._find_port(vm_spec.network, guest, host, name)
            if entry is None:
                raise VmhubError("the port list changed; try again")
            vm_spec.network.ports.remove(entry)
            ports_mod.prune_guest_forward(vm_spec.network, guest)
            vm_spec.validate()
            registry.save_spec(vm_spec)
            progress(f"guest {guest} will stop being reachable after the next start")
            return True

        widgets.run_task(self.window, work, label=f"Removing a port on {self.vm}")

    @staticmethod
    def _find_port(net: spec.Network, guest: int, host: int, name: str) -> spec.Port | None:
        """The entry a row was drawn from, matched on what the row showed.

        The table is rebuilt from a poll every few seconds, so the object
        the row holds is a snapshot. Matching on the values the user can
        see means a stale row fails loudly instead of moving the wrong port.
        """
        for port in net.ports:
            if port.guest == guest and port.host == host and port.name == name:
                return port
        return None

    def _on_remmina(self, _button: object = None) -> None:
        try:
            vm_spec = registry.load_spec(self.vm)
        except Exception as exc:
            self.window.report(f"{self.vm}: {exc}")
            return
        if not rdp.target(self.vm).available:
            self.window.report(
                f"{self.vm} has no published RDP port - "
                f"add 3389 to its guest_ports first"
            )
            return
        if vm_spec.media.rdp_user:
            self._launch_remmina()
            return

        def accept(user: str) -> None:
            def work(progress):
                fresh = registry.load_spec(self.vm)
                fresh.media.rdp_user = user
                registry.save_spec(fresh)
                progress(f"Saved RDP account {user!r}; launching Remmina")
                return rdp.launch(self.vm)

            widgets.run_task(
                self.window, work, label=f"Connecting to {self.vm} over RDP"
            )

        widgets.prompt_text(
            self.window,
            "RDP account name",
            "NLA is enabled on the Windows guest, so a real account is required before "
            "the session opens. Enter the account you created during Windows setup - "
            "for a clone it is the same account as the source. Remmina will ask for "
            "the password and can save it.",
            placeholder="e.g. gero",
            accept_label="Connect",
            on_accept=accept,
        )

    def _launch_remmina(self) -> None:
        def work(progress):
            return rdp.launch(self.vm)

        widgets.run_task(
            self.window, work, label=f"Connecting to {self.vm} over RDP"
        )

    def _build_hardware_tab(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)

        box.append(widgets.section("Resources"))
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.cpu_spin = Gtk.SpinButton.new_with_range(1, 128, 1)
        self.ram_entry = Gtk.Entry()
        self.disk_entry = Gtk.Entry()
        self.disk_type_drop = Gtk.DropDown.new_from_strings(DISK_TYPES)
        self.timeout_spin = Gtk.SpinButton.new_with_range(0, 600, 5)
        apply_button = Gtk.Button(label="Apply changes")
        apply_button.set_halign(Gtk.Align.START)
        apply_button.connect("clicked", self._on_apply_resources)

        _hw_rows = [
            ("vCPUs", self.cpu_spin),
            ("RAM", self.ram_entry),
            ("Disk size", self.disk_entry),
            ("Disk bus", self.disk_type_drop),
            ("Shutdown (s)", self.timeout_spin),
        ]
        for row, (label_text, control) in enumerate(_hw_rows):
            lbl = Gtk.Label(label=label_text)
            lbl.set_xalign(0.0)
            lbl.set_size_request(120, -1)
            control.set_halign(Gtk.Align.START)
            grid.attach(lbl, 0, row, 1, 1)
            grid.attach(control, 1, row, 1, 1)
        for _label_text, control in _hw_rows:
            # A DropDown has no "changed" signal at all -- connecting one
            # raises while the pane is being built, which takes the whole
            # window down with it. It notifies on its property instead.
            if isinstance(control, Gtk.DropDown):
                control.connect("notify::selected", self._on_hardware_changed)
            else:
                control.connect("changed", self._on_hardware_changed)
        grid.attach(apply_button, 1, len(_hw_rows), 1, 1)
        box.append(grid)
        self.guest_button = Gtk.Button(label="Query guest agent")
        self.guest_button.set_tooltip_text(
            "Ask qemu-guest-agent for the guest's IP, hostname and OS. "
            "Needs the agent installed in the guest."
        )
        self.guest_button.set_halign(Gtk.Align.START)
        self.guest_button.connect("clicked", self._on_query_guest)
        box.append(self.guest_button)
        self.guest_label = Gtk.Label()
        self.guest_label.add_css_class("hint")
        self.guest_label.set_wrap(True)
        self.guest_label.set_xalign(0.0)
        box.append(self.guest_label)

        apply_hint = Gtk.Label(
            label="Resource changes take effect on the next start. Disk size can grow "
            "but never shrinks; growing does not extend the guest partition."
        )
        apply_hint.add_css_class("hint")
        apply_hint.set_wrap(True)
        apply_hint.set_xalign(0.0)
        box.append(apply_hint)

        self._add_tab("Hardware", widgets.scroll(box))

    def _build_ports_tab(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)

        ports_hint = Gtk.Label(
            label="Each forward sends a port on this machine to a port inside the VM. "
            "Web console, SSH and RDP are set up for you; anything else you add is "
            "yours to keep track of. Changes take effect the next time the VM starts."
        )
        ports_hint.add_css_class("hint")
        ports_hint.set_wrap(True)
        ports_hint.set_xalign(0.0)
        box.append(ports_hint)

        # Internet access toggle. Off is the safe default: the guest is
        # placed on a podman --internal network and has no route out.
        # On keeps the pasta host-passthrough behavior (guest sees the
        # host IP and can reach the LAN and the internet). A click flips
        # network.internet, which the recreate check picks up on next
        # start.
        self.internet_check = Gtk.CheckButton(
            label="Allow internet access from the guest",
        )
        self.internet_check.set_tooltip_text(
            "Off (default): the guest can only reach this host. "
            "On: the guest shares the host network and can reach the internet."
        )
        self.internet_check.connect("toggled", self._on_internet_toggled)
        # Set while the pane is writing the spec's value into the
        # widget. set_active() emits "toggled", so without this the
        # refresh would call the handler that writes the spec, and
        # merely opening a VM would rewrite its vm.toml.
        self._internet_syncing = False
        # Set once a refresh has populated the checkbox. Until then
        # the widget holds a Gtk default rather than the VM's value,
        # and a handler that reads it would save that default.
        self._internet_ready = False
        box.append(self.internet_check)

        # Refreshed on every poll now, so remember what is on screen: a pane
        # that rebuilds its port widgets every four seconds churns widgets for
        # nothing and can flicker.
        self._ports_signature: tuple | None = None
        self.roles_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self.roles_box)
        self.ports_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self.ports_box)
        add_button = Gtk.Button(label="Forward another port…")
        add_button.set_halign(Gtk.Align.START)
        add_button.set_tooltip_text(
            "Publish a port of your own -- a database, say -- on a port of your choosing"
        )
        add_button.connect("clicked", self._on_add_port)
        box.append(add_button)

        self._add_tab("Ports", widgets.scroll(box))

    def _build_details_tab(self) -> None:
        # Ports used to share one tab with this, called "Info". Port forwarding is
        # the only part of it you edit, and it is long enough -- a row per role, a
        # row per custom forward, a hint and a button -- that sharing a tab with
        # six read-only fields meant scrolling past all of them to change one
        # number. The name was the tell: "Info" describes neither half.
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)

        self.details_grid = widgets.key_value_grid([])
        box.append(self.details_grid)
        self._add_tab("Details", widgets.scroll(box))

    def _build_snapshots_tab(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        take = Gtk.Button(label="Take snapshot")
        take.add_css_class("suggested-action")
        take.connect("clicked", self._on_snapshot)
        row.append(take)
        box.append(row)

        self.snapshot_info = Gtk.Label()
        self.snapshot_info.add_css_class("hint")
        self.snapshot_info.set_wrap(True)
        self.snapshot_info.set_xalign(0.0)
        box.append(self.snapshot_info)

        self.snapshot_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.snapshot_list.add_css_class("vmlist")
        box.append(widgets.scroll(self.snapshot_list))

        # The whole "Copies of this VM" block moved here from Hardware, not just
        # the Clone button. Moving only the button left a heading on Hardware that
        # existed purely to justify the leftovers, and put the template switch on
        # the other tab from the thing it exists for: marking a template is
        # precisely what makes a clone cheap.
        box.append(widgets.section("Copies of this VM"))
        self.template_hint = Gtk.Label()
        self.template_hint.set_wrap(True)
        self.template_hint.set_xalign(0.0)
        self.template_hint.add_css_class("hint")
        box.append(self.template_hint)

        copies_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.clone_button = Gtk.Button(label="Clone…")
        self.clone_button.set_tooltip_text("Clone this VM (uses its disk as the source)")
        self.clone_button.connect("clicked", self._on_clone)
        self.template_button = Gtk.Button(label="Mark as template")
        self.template_button.connect("clicked", self._on_toggle_template)
        export_button = Gtk.Button(label="Export bundle…")
        export_button.set_tooltip_text(
            "Write a self-contained bundle -- standalone disk, manifest, checksums "
            "-- that another machine can import"
        )
        export_button.connect("clicked", self._on_export)
        copies_row.append(self.clone_button)
        copies_row.append(self.template_button)
        copies_row.append(export_button)
        copies_row.set_halign(Gtk.Align.START)
        box.append(copies_row)

        self.clone_hint = Gtk.Label()
        self.clone_hint.add_css_class("hint")
        self.clone_hint.set_wrap(True)
        self.clone_hint.set_xalign(0.0)
        box.append(self.clone_hint)

        # Flatten and path repair are the two ways out of the sharing
        # relationship above: flatten makes one clone standalone, and repair
        # rewrites clone headers after the template's disk has moved. They sit
        # below the explanation they act on, and each is shown only when it
        # applies.
        self.flatten_button = Gtk.Button(label="Flatten…")
        self.flatten_button.set_tooltip_text(
            "Copy this clone's used blocks into a standalone disk"
        )
        self.flatten_button.connect("clicked", self._on_flatten)
        self.repair_button = Gtk.Button(label="Repair clone paths…")
        self.repair_button.set_tooltip_text(
            "Rewrite clones whose backing path no longer matches this template's disk"
        )
        self.repair_button.connect("clicked", self._on_repair_paths)
        lineage_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lineage_row.append(self.flatten_button)
        lineage_row.append(self.repair_button)
        lineage_row.set_halign(Gtk.Align.START)
        box.append(lineage_row)

        self.lineage_hint = Gtk.Label()
        self.lineage_hint.add_css_class("hint")
        self.lineage_hint.set_wrap(True)
        self.lineage_hint.set_xalign(0.0)
        box.append(self.lineage_hint)

        # Nothing to act on until a status says this VM is a clone or a
        # template with dependents.
        self.flatten_button.set_visible(False)
        self.repair_button.set_visible(False)

        self._add_tab("Snapshots", widgets.scroll(box))

    def _build_logs_tab(self) -> None:
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_monospace(True)
        self.log_view.add_css_class("logview")
        buffer = self.log_view.get_buffer()
        self._log_buffer = buffer
        follow = Gtk.CheckButton(label="Follow")
        follow.set_active(True)
        follow.connect("toggled", lambda b: self._set_follow(b.get_active()))
        follow.set_halign(Gtk.Align.END)
        follow.set_margin_end(8)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(follow)
        scroller = widgets.scroll(self.log_view)
        scroller.set_vexpand(True)
        outer.append(scroller)
        self._add_tab("Logs", outer)
        self._follow = True
        self._start_follow()

    def _set_follow(self, value: bool) -> None:
        self._follow = value

    def _start_follow(self) -> None:
        self._log_source += 1
        source = self._log_source
        self._log_tag = GLib.timeout_add_seconds(2, self._poll_logs, source)

    def _poll_logs(self, source: int) -> bool:
        if source != self._log_source:
            return False
        if not self.is_visible():
            # Returning False here removes the timeout, and only building
            # the pane again would start another. Being hidden -- another
            # tab, or a minimised window -- is not a reason to stop
            # watching, so keep the timer and do nothing this time round.
            return True
        if not self._follow:
            return True
        if self._log_reading:
            # A read is still in flight. Every open pane polls every two
            # seconds, so without this a slow `podman logs` would have a
            # second copy started behind it.
            return True
        self._log_reading = True
        vm = self.vm

        def read(_progress):
            # podman logs and podman container exists both spawn a process.
            # Doing that from a GLib timeout is doing it on the main loop,
            # which is what the four-second status refresh was fixed for.
            if not podman.exists(vm):
                return ""
            text = podman.logs(vm, tail=200)
            return "\n".join(
                line for line in text.splitlines() if "\x1b[" not in line
            )

        def done(text: str) -> bool:
            self._log_reading = False
            if vm != self.vm:
                return False
            self._log_buffer.set_text(text[-40000:])
            end = self._log_buffer.get_end_iter()
            self.log_view.scroll_to_iter(end, 0.0, False, 0.0, 0.0)
            return False

        def failed(_exc: BaseException) -> bool:
            # A VM whose container has gone away is not an error worth a
            # dialog every two seconds.
            self._log_reading = False
            return False

        workers.run_async(read, on_done=done, on_error=failed)
        return True

    def _stop_follow(self) -> None:
        self._log_source += 1
        if self._log_tag:
            GLib.source_remove(self._log_tag)
            self._log_tag = 0

    def update(self, status: lifecycle.VmStatus) -> None:
        self.status = status
        self.title.set_text(status.name)
        if not status.exists:
            self.error_label.set_text(
                "  ".join(status.errors)
                or "This VM is missing its vm.toml, so vmhub cannot read its settings."
            )
            self.error_label.set_visible(True)
            self.state_label.set_text("unreadable")
            self.force_button.set_visible(False)
            self.reset_button.set_visible(False)
            self._disarm_reset()
            self.snapshot_button.set_sensitive(False)
            self.power_button.set_sensitive(False)
            self._clear_details()
            return
        try:
            self._update_details(status)
        except Exception as exc:  # noqa: BLE001
            self.error_label.set_text(f"Could not read this VM: {exc}")
            self.error_label.set_visible(True)

    def _clear_details(self) -> None:
        for row in self.iso_rows.values():
            detail = row["detail"]
            detail.set_text("unknown")
            row["detach"].set_sensitive(False)
        self._ports_signature = None
        self._clear_box(self.notice_box)
        _replace_grid(self.details_grid, [])
        self._clear_box(self.roles_box)
        self._clear_box(self.ports_box)
        self.flatten_button.set_visible(False)
        self.repair_button.set_visible(False)
        self.lineage_hint.set_text("")

    def _update_details(self, status: lifecycle.VmStatus) -> None:
        parts = [status.summary, f"{status.cpus} vCPU", status.ram, status.disk_size]
        if status.disk_actual:
            parts.append(f"{status.disk_actual} used")
        if status.template_source:
            parts.append(f"clone of {status.template_source}")
        self.state_label.set_text("  ·  ".join(parts))

        running = status.powered
        # update() disables this when the VM is unreadable. Every other
        # control it disables is restored further down this method -- this one
        # was not, so a VM that tripped the error once left Start greyed out
        # for the rest of the session, and selecting the VM again reuses the
        # cached pane rather than rebuilding it.
        self.power_button.set_sensitive(True)
        self.power_button.set_label("Stop" if running else "Start")
        self.power_button.remove_css_class("suggested-action")
        self.power_button.remove_css_class("destructive-action")
        self.power_button.add_css_class("destructive-action" if running else "suggested-action")
        self.force_button.set_visible(running)
        self.reset_button.set_visible(running)
        if not running:
            self._disarm_reset()
        # Cloning reads the source disk, which a running VM holds locked.
        self.clone_button.set_sensitive(not running)
        self.clone_button.set_tooltip_text(
            "Stop the VM first — its disk is locked while running"
            if running
            else "Clone this VM (uses its disk as the source)"
        )
        self.guest_button.set_visible(running)
        # Not gated on running any more: a powered-off VM can be
        # snapshotted offline, which is exactly when a clean install is
        # worth protecting.
        self.snapshot_button.set_sensitive(bool(status.has_disk))
        self.snapshot_button.set_tooltip_text(
            "Take an instantaneous copy-on-write snapshot"
            if running
            else "Snapshot the disk as it is, with the VM powered off"
        )

        # Write the VM's current values into the controls only while the
        # user has no unsaved edit in them. They used to be overwritten on
        # every four-second poll regardless, so a half-typed value vanished
        # before Apply could be pressed. The two entries were exempt, but
        # only for as long as they happened to hold focus -- tab away and
        # the edit was discarded.
        if not self._dirty:
            self._loading = True
            try:
                if self.cpu_spin.get_value() != status.cpus:
                    self.cpu_spin.set_value(status.cpus)
                self.ram_entry.set_text(status.ram)
                self.disk_entry.set_text(status.disk_size)
                try:
                    current = registry.load_spec(status.name).shutdown.timeout
                    if abs(self.timeout_spin.get_value() - current) > 0.5:
                        self.timeout_spin.set_value(current)
                except Exception:
                    pass
                if status.disk_type in DISK_TYPES:
                    self.disk_type_drop.set_selected(DISK_TYPES.index(status.disk_type))
            finally:
                self._loading = False

        url = status.console_url
        self.console_row.set_visible(bool(url))
        if url:
            widgets.set_copy_text(self.console_row, url)
            self.console_hint.set_text(
                f"The container serves the guest's display on port {status.viewer_port}. "
                "It works for installation and quick checks; it has no clipboard "
                "or drag-and-drop."
            )
        else:
            self.console_hint.set_text("No viewer port is published for this VM.")

        ssh = lifecycle.ssh_target(status.name)
        self.ssh_row.set_visible(bool(ssh))
        if ssh:
            widgets.set_copy_text(self.ssh_row, f"ssh {ssh}")

        target = rdp.target(status.name)
        has_rdp = target.available
        self.rdp_row.set_visible(has_rdp)
        if has_rdp:
            widgets.set_copy_text(self.rdp_row, target.uri())
        self.rdp_missing_hint.set_visible(not has_rdp)

        # The button never disappears; it explains itself instead. Two reasons
        # it used to vanish without trace: no published RDP port, and Remmina
        # not installed. On a VM with neither, there was nothing on screen to
        # suggest the feature existed.
        remmina_here = rdp.remmina_available()
        self.remmina_button.set_sensitive(has_rdp and remmina_here)
        if not has_rdp:
            self.remmina_button.set_tooltip_text(
                "This VM has no published RDP port. Publish one from the Ports "
                "section and this button will open the guest."
            )
            self.rdp_reason.set_text(
                "RDP is unavailable until a port is published for this VM."
            )
        elif not remmina_here:
            self.remmina_button.set_tooltip_text(
                "Remmina is not installed on this host"
            )
            self.rdp_reason.set_text(
                "Remmina is not installed, so this button has nothing to open."
            )
        else:
            self.remmina_button.set_tooltip_text("Open this VM in Remmina over RDP")
            self.rdp_reason.set_text("")

        # RDP options. The fields show what is in effect, not only what this
        # VM overrides, so an inherited default is visible rather than blank.
        #
        # Two separate things go wrong when a refresh writes into these fields.
        #
        # set_text() emits "changed", which is the signal these handlers save on,
        # so without _rdp_loading every 4-second refresh rewrote every VM's
        # vm.toml, and two of those writes landing at once tore the file into
        # invalid TOML -- which is how a real VM was damaged.
        #
        # And set_text() moves the caret, so writing the value the field already
        # shows is not a no-op: it is a caret jump. Guarding on keyboard focus
        # was not enough, because the caret and the focus disagree exactly when a
        # refresh lands between two keystrokes or after a dialog takes focus. The
        # caret went to the start and the rest of the word was typed in front:
        # "asda" was saved as "456asda", and that mangled name is what reached the
        # Remmina profile. Choosing a folder in Browse went the same way -- the
        # dialog took focus, the poll put the old path back, and it looked like
        # the chooser had selected nothing.
        #
        # So track edits rather than focus. While a field holds an unsaved edit,
        # the refresh does not touch it at all; and it never writes a value the
        # field already shows, because a rewrite with identical text still moves
        # the caret. _sync_entry clears the flag once the field agrees with what
        # is on disk, so the next refresh is free to refresh again.
        self._rdp_loading = True
        try:
            fresh = registry.load_spec(status.name)
            self._sync_entry(self.rdp_user_entry, target.user)
            # This VM's own folder, which is blank when it inherits the
            # app-wide default and holds the literal "." when it has opted
            # out. Syncing to "" unconditionally showed a blank field for a
            # VM that had made a decision -- and then, because Save writes
            # both fields together, editing the account afterwards saved that
            # blank straight back over the opt-out.
            self._sync_entry(self.share_entry, fresh.media.share_path)
        finally:
            self._rdp_loading = False
        own_share = fresh.media.share_path
        inherited = settings.get("share_path")
        if own_share == rdp.NO_SHARE:
            self.share_source.set_text(
                "This VM maps no folder: '.' overrides the app-wide default. "
                "Clear the field to go back to inheriting it."
            )
        elif own_share:
            self.share_source.set_text(f"This VM maps {own_share}.")
        elif inherited:
            self.share_source.set_text(
                f"Inherited from the app-wide default: {inherited}. "
                f"Put '.' here to map nothing for this VM."
            )
        else:
            self.share_source.set_text(
                "No folder is mapped. Set one here, or set share_path in "
                "~/.config/vmhub/settings.toml to use the same folder everywhere."
            )

        self._refresh_iso_rows()
        self._refresh_notices(list(getattr(status, "notices", [])))

        # Same condition the notices use, so the button and the advice can
        # never disagree -- and when there is nothing to do it says so rather
        # than being absent.
        needed = bool(getattr(status, "finish_install_needed", False))
        self.finish_install_button.set_sensitive(needed)
        if needed:
            self.finish_install_button.set_tooltip_text(
                "Detach any install ISO and drop the cached fallback image, so "
                "this VM boots from its disk and nothing else"
            )
        else:
            self.finish_install_button.set_tooltip_text(
                "Nothing to do: no install ISO is attached to this VM and no "
                "fallback image has been cached"
            )

        self._refresh_ports()

        details = [
            ("Container", podman.container_name(status.name)),
            ("Image", registry.load_spec(status.name).image.ref),
            ("UUID", registry.load_meta(status.name).uuid),
            ("MAC", registry.load_meta(status.name).mac),
            ("Disk bus", status.disk_type),
            ("Boot mode", status.boot_mode),
            ("Backing file", status.backing or "none (self-contained)"),
            ("Guest ports forwarded", ", ".join(str(p) for p in status.guest_ports) or "-"),
            ("Boot media", status.boot_image or "-"),
            ("Guest-to-guest", ", ".join(status.peer_targets)
                if status.peer_targets
                else "not reachable (ports are loopback-only)"),
            ("Shutdown", f"timeout {registry.load_spec(status.name).shutdown.timeout}s (ACPI)"
                if not registry.load_spec(status.name).shutdown.skip_acpi
                else f"timeout {registry.load_spec(status.name).shutdown.timeout}s (no ACPI)"),
            ("Disk has data", "yes" if status.has_disk_data else "no (not installed yet)"),
            ("Disk path", str(paths.disk_path(status.name))),
            ("KVM", "enabled" if status.kvm else "disabled"),
        ]
        _replace_grid(self.details_grid, details)

        signature = tuple(status.snapshots)
        if signature != self._snap_signature:
            self._snap_signature = signature
            self._rebuild_snapshot_list(status)
        if status.has_disk and status.snapshots:
            self.snapshot_info.set_text(
                f"{len(status.snapshots)} snapshot(s). Taking one is instantaneous and "
                "costs almost no disk. Reverting stops the VM and discards every snapshot "
                "taken after the one you pick."
            )
        elif not status.has_disk:
            self.snapshot_info.set_text("This VM has no disk yet.")
        else:
            self.snapshot_info.set_text(
                "No snapshots. Snapshots are copy-on-write, so they are cheap and instant."
            )

        if status.is_template:
            self.clone_hint.set_text(
                "Cloning a template is instant: the clone shares this disk until one "
                "of them is deleted, and neither can run while the other holds it."
            )
        elif status.template_source:
            self.clone_hint.set_text(
                f"A linked clone of {status.template_source} shares its disk, which is why "
                "it can be made instantly and why neither can run while the other does."
            )
        else:
            self.clone_hint.set_text(
                "Cloning copies this disk. A plain copy is standalone and costs real "
                "space; marking this VM a template first lets the clone share its disk "
                "instead, which is instant and nearly free."
            )

        if status.is_template:
            self.template_button.set_label("Remove template mark")
            kids = ", ".join(status.dependents) or "none yet"
            self.template_hint.set_text(
                f"This VM is a template. Clones: {kids}. "
                "A template cannot run while its clones are running, because the clone "
                "holds a read lock on the template's disk."
            )
        else:
            self.template_button.set_label("Mark as template")
            if status.template_source:
                self.template_hint.set_text(
                    f"This VM is a linked clone of {status.template_source}, and shares its "
                    f"disk until that one is deleted — deleting {status.template_source} "
                    "makes this clone standalone rather than breaking it."
                )
            else:
                self.template_hint.set_text(
                    "Mark this VM as a template to make instant, copy-on-write clones from "
                    "it. Stop it first. A linked clone shares this disk, so this VM cannot "
                    "run while one does."
                )

        self.flatten_button.set_visible(bool(status.template_source))
        self.flatten_button.set_sensitive(not running and status.has_disk)
        if running:
            flatten_tip = "Stop the VM first — flattening reads and rewrites its disk"
        elif not status.has_disk:
            flatten_tip = "This VM has no disk to flatten"
        else:
            flatten_tip = "Copy this clone's used blocks into a standalone disk"
        self.flatten_button.set_tooltip_text(flatten_tip)

        stale = (
            self._clones_with_stale_backing(status)
            if status.is_template and status.has_disk
            else []
        )
        self.repair_button.set_visible(bool(stale))
        self.repair_button.set_sensitive(not running)
        # A template's pane only knows its own power state, so the clones'
        # states come from the same snapshot the window just rendered. No
        # podman call belongs on this path; this runs every refresh.
        all_statuses = getattr(self.window, "statuses", {})
        running_clones = [
            clone
            for clone in stale
            if getattr(all_statuses.get(clone), "powered", False)
        ]
        if running:
            repair_tip = (
                "Stop this VM first — repairing clone paths needs its disk free"
            )
        elif running_clones:
            repair_tip = (
                f"Repair {len(stale)} clone path(s); these clones are running and "
                "will be stopped first: " + ", ".join(running_clones)
            )
        else:
            repair_tip = (
                f"Rewrite the backing path in {len(stale)} clone(s) whose header no "
                "longer matches this template's disk"
            )
        self.repair_button.set_tooltip_text(repair_tip)

        if status.template_source:
            self.lineage_hint.set_text(
                f"Flatten copies the blocks this clone uses into a disk of its own, so "
                f"it no longer depends on {status.template_source}. It needs the VM "
                "stopped and copies real data."
            )
        elif stale:
            self.lineage_hint.set_text(
                f"{len(stale)} clone(s) record a backing path that no longer matches "
                "this template's disk. Repair rewrites their headers to the current "
                "path; it copies no data."
            )
        else:
            self.lineage_hint.set_text("")

        self.error_label.set_text("  ".join(status.errors))
        self.error_label.set_visible(bool(status.errors))

    def _clones_with_stale_backing(self, status: lifecycle.VmStatus) -> list[str]:
        """Clones whose qcow2 header points somewhere other than this template's disk.

        A linked clone records its backing path as an absolute path when it is
        created. Moving the project, or the template, leaves that header
        pointing at the old location -- and rewriting it is the only thing
        rebase repairs. Clones whose path already matches are not worth a
        button, so this is what decides whether the action is offered at all.
        """
        expected = paths.disk_path(status.name).resolve()
        all_statuses = getattr(self.window, "statuses", {})
        stale: list[str] = []
        for clone in status.dependents:
            clone_status = all_statuses.get(clone)
            recorded = getattr(clone_status, "backing", None)
            if not recorded:
                continue
            if not disk.backing_points_at(
                recorded, paths.disk_path(clone), expected
            ):
                stale.append(clone)
        return stale

    def _rebuild_snapshot_list(self, status: lifecycle.VmStatus) -> None:
        child = self.snapshot_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.snapshot_list.remove(child)
            child = nxt
        if not status.snapshots:
            label = Gtk.Label(label="No snapshots yet.")
            label.add_css_class("dim")
            label.set_margin_top(10)
            self.snapshot_list.append(label)
            return
        for name in status.snapshots:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.set_margin_top(4)
            row.set_margin_bottom(4)
            label = Gtk.Label(label=name)
            label.set_xalign(0.0)
            label.set_hexpand(True)
            row.append(label)
            revert_button = Gtk.Button(label="Revert")
            revert_button.add_css_class("destructive-action")
            revert_button.connect("clicked", lambda _b, n=name: self._on_revert(n))
            delete_button = Gtk.Button(label="Delete")
            delete_button.connect("clicked", lambda _b, n=name: self._on_delete_snapshot(n))
            row.append(revert_button)
            row.append(delete_button)
            self.snapshot_list.append(row)

    def _on_power(self, _button) -> None:
        status = self.status
        if status is None:
            return
        if status.powered:
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.stop(self.vm, progress=progress),
                label=f"Stopping {self.vm}",
            )
        else:
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.start(self.vm, progress=progress),
                label=f"Starting {self.vm}",
                on_error=self._on_start_failed,
            )

    def _on_start_failed(self, exc: BaseException) -> None:
        """Offer to fix a start that failed for a reason the app can fix.

        A port clash is the app's own bookkeeping: it can be put right
        by moving the port, and a button that does that is a better
        answer than a line telling the user which command to type.
        """
        if not isinstance(exc, PortConflict):
            widgets.report_error(self.window, exc)
            return
        widgets.report_error(
            self.window,
            exc,
            fix=lambda: self._move_the_port_and_start(),
        )

    def _move_the_port_and_start(self) -> None:
        """Give the VM a port it can use, then start it.

        The port moves in vm.toml, so the number the user chose is not
        the number the VM runs on afterwards -- which is why the change
        is said out loud afterwards.
        """

        def work(progress):
            changes = ports.ensure_for(self.vm)
            for change in changes:
                progress(f"port repaired: {change}")
            lifecycle.start(self.vm, progress=progress)
            return changes

        def done(changes):
            if changes:
                self.window.report(f"{self.vm}: " + "; ".join(changes))

        widgets.run_task(
            self.window,
            work,
            label=f"Fixing {self.vm}",
            on_done=done,
        )

    # How long an armed Reset stays armed. Long enough to click twice on
    # purpose, short enough that a stray click is forgotten by the time
    # the next one lands.
    RESET_ARM_SECONDS = 3

    def _on_reset(self, _button) -> None:
        if not self._reset_armed:
            self._arm_reset()
            return
        self._disarm_reset()
        widgets.run_task(
            self.window,
            lambda progress: lifecycle.reset(self.vm, progress=progress),
            label=f"Resetting {self.vm}",
        )

    def _arm_reset(self) -> None:
        self._reset_armed = True
        self.reset_button.set_label("Click again to reset")
        self.reset_button.add_css_class("destructive-action")
        if self._reset_timer:
            GLib.source_remove(self._reset_timer)
        self._reset_timer = GLib.timeout_add_seconds(
            self.RESET_ARM_SECONDS, self._reset_timeout
        )

    def _reset_timeout(self) -> bool:
        self._reset_timer = 0
        self._disarm_reset()
        return False

    def _disarm_reset(self) -> None:
        self._reset_armed = False
        if self._reset_timer:
            GLib.source_remove(self._reset_timer)
            self._reset_timer = 0
        self.reset_button.set_label("Reset")
        self.reset_button.remove_css_class("destructive-action")

    def _on_force_stop(self, _button: object = None) -> None:
        dialog = Gtk.AlertDialog(
            message=f"Force stop {self.vm}?",
            detail=(
                "The container is killed immediately. The guest is not asked to shut "
                "down and nothing is cleaned up, so its filesystem may be left "
                "inconsistent. Use this only if a graceful stop is hanging."
            ),
            buttons=["Cancel", "Force stop"],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.stop(self.vm, mode="force", progress=progress),
                label=f"Force stopping {self.vm}",
            )

        dialog.choose(self.window, None, on_choice)

    def _on_snapshot(self, _button) -> None:
        # Offer a name rather than an empty box. TextPrompt closes before it
        # decides whether to call back, so an empty entry closed the dialog
        # and did nothing -- the `if not name: return` below was unreachable.
        # Same reasoning as the clone dialog prefilling "<source>-copy".
        taken = list(self.status.snapshots) if self.status else []
        number = len(taken) + 1
        while f"snap-{number}" in taken:
            number += 1

        def accept(name: str) -> None:
            if not name:
                return
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.take_snapshot(self.vm, name, progress=progress),
                label=f"Snapshot {name} on {self.vm}",
            )

        widgets.prompt_text(
            self.window,
            "Take a snapshot",
            "Name this point-in-time snapshot. It is instantaneous and copy-on-write.",
            default=f"snap-{number}",
            on_accept=accept,
        )

    def _on_revert(self, name: str) -> None:
        dialog = Gtk.AlertDialog(
            message=f"Revert {self.vm} to '{name}'?",
            detail=(
                "The VM will be stopped, the disk restored to this snapshot, and every "
                "snapshot taken after it will be discarded. The VM restarts afterwards."
            ),
            buttons=["Cancel", "Revert"],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) == 1:
                    widgets.run_task(
                        self.window,
                        lambda progress: lifecycle.revert(self.vm, name, progress=progress),
                        label=f"Reverting {self.vm} to {name}",
                    )
            except Exception:
                pass

        dialog.choose(self.window, None, on_choice)

    def _on_delete_snapshot(self, name: str) -> None:
        widgets.run_task(
            self.window,
            lambda progress: lifecycle.delete_snapshot(self.vm, name, progress=progress),
            label=f"Deleting snapshot {name} on {self.vm}",
        )

    def _on_query_guest(self, _button: object = None) -> None:
        def work(_progress):
            return lifecycle.guest_info(self.vm)

        def done(info) -> bool:
            self.guest_label.set_text(info.describe())
            self.guest_label.set_visible(True)
            return False

        widgets.run_task(self.window, work, on_done=done, label=f"Querying guest agent on {self.vm}")

    def _on_hardware_changed(self, *_args: object) -> None:
        if not self._loading:
            self._dirty = True

    def _on_apply_resources(self, _button) -> None:
        # Read every control here, on the main loop. The worker runs on a
        # thread, where touching a widget is not safe -- and on a busy main
        # loop it can also read a value the user has already changed.
        cpus = int(self.cpu_spin.get_value())
        ram = self.ram_entry.get_text().strip()
        selected = self.disk_type_drop.get_selected()
        disk_type = DISK_TYPES[selected] if 0 <= selected < len(DISK_TYPES) else ""
        timeout = int(self.timeout_spin.get_value())
        requested = self.disk_entry.get_text().strip()

        try:
            grow_to = spec.parse_size(requested) if requested else 0
        except spec.SpecError as exc:
            self.window.report(f"{requested!r} is not a disk size: {exc}")
            return

        # Growing the disk of a running VM is the one failure that can be
        # reported before anything is touched. Say so and apply the rest,
        # rather than failing the whole edit for one field.
        skipped = ""
        if grow_to:
            try:
                current = registry.load_spec(self.vm).resources.disk_bytes
                if grow_to > current and podman.is_running(self.vm):
                    skipped = (
                        f"; left the disk at {spec.format_size(current)} because "
                        f"{self.vm} is running — stop it and apply again"
                    )
                    grow_to = 0
            except Exception as exc:  # noqa: BLE001
                skipped = f"; left the disk alone: {exc}"
                grow_to = 0

        def work(progress):
            if grow_to:
                # resize() saves the spec itself, so it has to happen before
                # the copy below is loaded, or the size it just wrote gets
                # clobbered by this edit.
                progress(f"growing disk to {requested}…")
                lifecycle.resize(self.vm, requested, progress=progress)
            vm_spec = registry.load_spec(self.vm)
            vm_spec.resources.cpus = cpus
            vm_spec.resources.ram = ram
            if disk_type:
                vm_spec.resources.disk_type = disk_type
            vm_spec.shutdown.timeout = timeout
            vm_spec.validate()
            registry.save_spec(vm_spec)
            return True

        def done(_result) -> bool:
            self._dirty = False
            if skipped:
                self.window.report(f"Applied to {self.vm}{skipped}")
            return False

        widgets.run_task(
            self.window, work, on_done=done, label="Applying resource changes"
        )

    def _on_toggle_template(self, _button) -> None:
        if self.status is None:
            return
        if self.status.is_template:
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.unmark_template(self.vm, progress=progress),
                label="Removing template mark",
            )
            return
        dialog = Gtk.AlertDialog(
            message=f"Mark {self.vm} as a template?",
            detail=(
                "Clones made from it share its disk copy-on-write, so they start instantly "
                "and cost almost nothing. Stop the VM first. A template cannot run while "
                "its clones are running."
            ),
            buttons=["Cancel", "Mark"],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return
            def mark(progress):
                if podman.is_running(self.vm):
                    lifecycle.stop(self.vm, progress=progress)
                lifecycle.mark_template(self.vm, progress=progress)
                return True

            widgets.run_task(self.window, mark, label=f"Marking {self.vm} as template")

        dialog.choose(self.window, None, on_choice)

    def _on_flatten(self, _button: object = None) -> None:
        status = self.status
        if status is None or not status.template_source:
            return
        source = status.template_source
        dialog = Gtk.AlertDialog(
            message=f"Flatten {self.vm}?",
            detail=(
                f"This copies the blocks {self.vm} uses, plus the template data it "
                f"references, into a standalone disk, so it no longer depends on "
                f"{source}. It needs the VM stopped and can take a while. This cannot "
                "be undone. Afterwards this VM can be marked as a template in its own "
                "right."
            ),
            buttons=["Cancel", "Flatten"],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.flatten(self.vm, progress=progress),
                label=f"Flattening {self.vm}",
                on_done=lambda _r: self.window.report(
                    f"{self.vm} is now standalone; it can be marked as a template"
                ),
            )

        dialog.choose(self.window, None, on_choice)

    def _on_repair_paths(self, _button: object = None) -> None:
        status = self.status
        if (
            status is None
            or not status.is_template
            or not status.dependents
            or not status.has_disk
        ):
            return
        stale = self._clones_with_stale_backing(status)
        if not stale:
            return
        all_statuses = getattr(self.window, "statuses", {})
        # Only the clones this action repairs need stopping; a running clone
        # whose path is already right is none of its business.
        running = [
            clone
            for clone in stale
            if getattr(all_statuses.get(clone), "powered", False)
        ]
        template_disk = paths.disk_path(self.vm).resolve()
        detail = (
            f"{len(stale)} clone(s) record a backing path that no longer matches "
            f"{self.vm}'s disk at {template_disk}.\n\n"
            "This rewrites the backing path in their qcow2 headers. It copies no data "
            "and does not change their contents. Only do this after moving the project "
            "or the template disk: pointing them at an unrelated image can corrupt "
            "the clones.\n\n"
            f"Clones to repair: {', '.join(stale)}."
        )
        if running:
            detail += f"\n\nRunning and must be stopped first: {', '.join(running)}."
        dialog = Gtk.AlertDialog(
            message=f"Repair clone paths for {self.vm}?",
            detail=detail,
            buttons=[
                "Cancel",
                "Stop clones and repair" if running else "Repair paths",
            ],
            cancel_button=0,
            default_button=1,
        )

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return

            def work(progress):
                # Only the clones that were running when the dialog opened: the
                # button promised to stop those, not whatever started since.
                for clone in running:
                    if podman.is_running(clone):
                        lifecycle.stop(clone, progress=progress)
                return lifecycle.rebase_all(self.vm, progress=progress)

            def done(updated):
                if updated:
                    self.window.report(
                        f"Repaired the backing path of {len(updated)} clone(s) "
                        f"for {self.vm}"
                    )
                else:
                    self.window.report(
                        f"Every clone of {self.vm} already points at its disk"
                    )

            widgets.run_task(
                self.window,
                work,
                label=f"Repairing clone paths for {self.vm}",
                on_done=done,
            )

        dialog.choose(self.window, None, on_choice)

    def _on_clone(self, _button: object = None) -> None:
        if self.status is None:
            return
        source = self.vm
        can_link = bool(self.status.is_template)

        linked = Gtk.CheckButton(
            label="Linked clone — instant, shares the source's storage"
        )
        full = Gtk.CheckButton(
            label="Full clone — independent copy, takes time and real disk"
        )
        # Mutually exclusive: two plain CheckButtons would let both be ticked.
        full.set_group(linked)
        if can_link:
            linked.set_active(True)
        else:
            full.set_active(True)
            linked.set_sensitive(False)
            linked.set_tooltip_text(
                "A linked clone references the source disk, so the source must be a "
                "template. Mark it with 'Mark as template' to enable this."
            )

        choice = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        choice.set_margin_top(8)
        choice.append(linked)
        choice.append(full)
        if not can_link:
            hint = Gtk.Label(
                label="Only full clones are available because this VM is not a template."
            )
            hint.add_css_class("hint")
            hint.set_wrap(True)
            hint.set_xalign(0.0)
            choice.append(hint)

        def accept(target: str) -> None:
            mode = "full" if full.get_active() else "linked"
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.clone(
                    target, source, mode=mode, progress=progress
                ),
                label=f"Cloning {source} to {target} ({mode})",
                on_done=lambda _r: self.window.select_vm(target),
            )

        widgets.prompt_text(
            self.window,
            f"Clone {source}",
            "Name the clone.",
            default=f"{source}-copy",
            placeholder="clone name",
            accept_label="Clone",
            extra=choice,
            # extra= is here for the mode choice, not to replace the entry.
            # Without this, TextPrompt infers entry_is_input from extra being
            # set, builds no entry at all, and hands on_accept an empty
            # string -- which came out as "invalid VM name: ''" with no field
            # on screen to type into.
            show_entry=True,
            on_accept=accept,
        )

    def _on_finish_install(self, _button) -> None:
        widgets.run_task(
            self.window,
            lambda progress: lifecycle.finish_install(self.vm, progress=progress),
            label=f"Finishing install of {self.vm}",
            on_done=lambda actions: self.window.report(
                f"{self.vm}: {'; '.join(actions)}"
                if actions
                else f"{self.vm} already boots from its disk"
            ),
        )

    def _on_export(self, _button) -> None:
        widgets.run_task(
            self.window,
            lambda progress: export.export_vm(self.vm, progress=progress),
            label=f"Exporting {self.vm}",
            on_done=lambda path: self.window.report(f"Exported to {path}"),
        )

    def _delete_dialog(self) -> tuple[Gtk.AlertDialog, bool]:
        """Build the delete confirmation, and say whether it is actually blocked.

        lifecycle.remove() refuses to delete a VM that is still running. The old
        wording promised "This removes the VM, its container and its disk"
        regardless, so deleting a running one looked like it had worked until a
        bare "Operation failed" alert appeared with no way back from it. That is
        what makes a working Delete look broken.

        So say it before the confirmation, and in that case offer no Delete button
        at all -- there is nothing to confirm, so the button would be a lie.

        Returns the dialog and True when the VM is running and cannot be deleted.
        """
        status = self.status
        if status is not None and status.powered:
            return (
                Gtk.AlertDialog(
                    message=f"{self.vm} is running",
                    detail=(
                        "Stop it before deleting. Deleting a VM removes its container "
                        "and its disk, and vmhub will not delete one that is still "
                        "running."
                    ),
                    buttons=["Close"],
                    default_button=0,
                    cancel_button=0,
                ),
                True,
            )
        return (
            Gtk.AlertDialog(
                message=f"Delete {self.vm}?",
                detail="This removes the VM, its container and its disk. "
                "This cannot be undone.",
                buttons=["Cancel", "Delete"],
                cancel_button=0,
                default_button=1,
            ),
            False,
        )

    def _on_delete(self, _button) -> None:
        dialog, blocked = self._delete_dialog()
        if blocked:
            dialog.show(self.window)
            return

        def on_choice(_d, result) -> None:
            try:
                if dialog.choose_finish(result) != 1:
                    return
            except Exception:
                return
            widgets.run_task(
                self.window,
                lambda progress: lifecycle.remove(self.vm, progress=progress),
                label=f"Deleting {self.vm}",
                on_done=lambda _r: self.window.select_vm(None),
            )

        dialog.choose(self.window, None, on_choice)

    def _on_open_console(self, _button) -> None:
        if self.status and self.status.console_url:
            # report= so a browser that refuses the URL says so
            # instead of the button doing nothing at all.
            widgets.open_url(
                self.status.console_url, report=self.window.report
            )

    def _on_deselected(self) -> None:
        """Let go of an unsaved edit once this pane is no longer on screen.

        The dirty flag stops the poll writing into the fields, so a pane that
        kept it showed a stale account for the rest of the session: it came
        back only when the GUI was restarted and every cached pane was thrown
        away. Leaving a VM is where an unsaved edit goes now that Save is
        explicit, so say so, then let the fields resync from the spec.

        Clearing the flag here is also what keeps the message to one: a second
        call, from close() or from a later switch, sees nothing pending.
        """
        if not self._rdp_dirty:
            return
        self._rdp_dirty = False
        self._rdp_save.set_sensitive(False)
        self._rdp_status.set_text("")
        self.window.report(
            f"{self.vm}: the RDP account or shared folder was not saved"
        )

    def close(self) -> None:
        self._on_deselected()
        self._notes_flush()
        self._stop_follow()


def _replace_grid(grid: Gtk.Grid, pairs: list[tuple[str, str]]) -> None:
    while True:
        child = grid.get_first_child()
        if child is None:
            break
        nxt = child.get_next_sibling()
        grid.remove(child)
        child = nxt
    for row, (key, value) in enumerate(pairs):
        key_label = Gtk.Label(label=key)
        key_label.add_css_class("kvkey")
        key_label.set_xalign(0.0)
        key_label.set_size_request(150, -1)
        value_label = Gtk.Label(label=value)
        value_label.set_xalign(0.0)
        value_label.set_wrap(True)
        value_label.set_selectable(True)
        grid.attach(key_label, 0, row, 1, 1)
        grid.attach(value_label, 1, row, 1, 1)
