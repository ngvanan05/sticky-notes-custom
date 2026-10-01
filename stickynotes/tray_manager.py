# stickynotes/tray_manager.py

import html
import os
import re
import sys

from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu
from PyQt6.QtGui import QAction, QGuiApplication, QTextDocument
from PyQt6.QtCore import QSettings, QTimer
from .note_window import StickyNote, SettingsDialog, AboutDialog, ShortcutsDialog
from .note_list import NoteListWindow, NoteEntry
from . import autostart
from . import backup
from . import links
from . import utils
from . import config


# Set once at import time: are we in the failing case (snap autostart firing
# during a Wayland session, where Mutter overrides our window positions during
# its initial placement phase)? Used to scope the deferred-reapply workaround
# so manual launches and X11 sessions don't pay the cost.
_AUTOSTART_ON_WAYLAND = (
    "--autostart" in sys.argv
    and os.environ.get("XDG_SESSION_TYPE") == "wayland"
)


class TrayManager:
    """Manages the system tray icon and application life cycle."""

    def __init__(self, app: QApplication):
        self.app = app
        # Only notes that currently have a window. Hidden notes live solely in
        # QSettings and get a window when opened — so hundreds of saved notes
        # cost nothing until they're actually shown.
        self.open_notes = {}
        self._plain_text_cache = {}   # note_id -> (last_edited, plain text)
        self._note_list = None
        self._quick_note_id = None    # last note opened via --new-note
        self._settings_dialog = None
        self._about_dialog = None
        self._shortcuts_dialog = None

        self.app.setQuitOnLastWindowClosed(False)
        # app.quit() does not call closeEvent on individual windows, so any
        # unsaved position/size would be lost. Flush every note before exit.
        self.app.aboutToQuit.connect(self._save_all_notes)

        self._setup_tray_icon()
        is_autostart = "--autostart" in sys.argv
        self._load_notes()

        # Decide whether to show a starter note when no notes were restored.
        # Three states map to three behaviors:
        #   - first launch ever (no QSettings flag yet)  → welcoming note
        #   - subsequent manual launch with no notes     → blank starter
        #   - autostart launch with no notes             → silent tray
        #
        # The autostart case is the important one: without this gate, every
        # login on an empty state would flash up an unwanted blank note —
        # the exact "gets in your way" behavior the app is positioned against.
        if not self._note_ids():
            settings = QSettings(config.ORG_NAME, config.APP_NAME)
            is_first_ever = not settings.value(
                "first_launch_completed", False, type=bool
            )

            if is_first_ever:
                self._create_welcome_note()
                # Default autostart ON for new installs — better UX (the
                # app is just there at every login without the user having
                # to discover Settings first). Toggle off any time from
                # Settings if not wanted. Existing users (flag already
                # set) keep whatever preference they previously had —
                # this branch never runs for them.
                try:
                    autostart.set_enabled(True)
                except OSError:
                    pass  # filesystem hiccup; user can enable via Settings
            elif "--new-note" in sys.argv:
                QTimer.singleShot(0, self.quick_note)
            elif not is_autostart:
                self._create_new_note()
            # else: autostart with no saved notes → stay silent in the tray.

            settings.setValue("first_launch_completed", True)
        elif "--new-note" in sys.argv:
            QTimer.singleShot(0, self.quick_note)
        elif not is_autostart:
            # A manual launch (app menu) means "I want my notes": open the
            # list rather than leaving only a tray icon.
            QTimer.singleShot(0, self.show_note_list)

        # Self-heal the autostart entry on every launch. If the user enabled
        # autostart on an older version with a different Exec format (e.g.
        # before --autostart was added), the file in $SNAP_USER_DATA was
        # never rewritten by the snap upgrade. Rewriting it here with the
        # current code's format migrates it forward so the next login uses
        # the up-to-date desktop entry. No-op when autostart is disabled.
        if autostart.is_enabled():
            try:
                autostart.set_enabled(True)
            except OSError:
                pass  # leave the stale file rather than crash on startup

        backup.run_daily_backup()
        self._backup_timer = QTimer(self.app)
        self._backup_timer.setInterval(config.BACKUP_CHECK_INTERVAL_MS)
        self._backup_timer.timeout.connect(backup.run_daily_backup)
        self._backup_timer.start()

    # ------------------------------------------------------------------
    # Note records (shown or hidden)
    # ------------------------------------------------------------------

    def _note_ids(self) -> list:
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        settings.beginGroup("notes")
        ids = settings.childGroups()
        settings.endGroup()
        # A brand-new note may not have hit its first save yet.
        return ids + [nid for nid in self.open_notes if nid not in ids]

    def _plain_text_of_saved(self, note_id, content, last_edited) -> str:
        cached = self._plain_text_cache.get(note_id)
        if cached and cached[0] == last_edited:
            return cached[1]
        if content and content.strip().startswith("<"):
            doc = QTextDocument()
            doc.setHtml(content)
            text = doc.toPlainText()
        else:
            text = content or ""
        self._plain_text_cache[note_id] = (last_edited, text)
        return text

    def note_entries(self) -> list:
        """Every note, shown or hidden, newest-edited first."""
        entries = []
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        settings.beginGroup("notes")
        for nid in self._note_ids():
            note = self.open_notes.get(nid)
            if note is not None:
                entries.append(NoteEntry(
                    nid, note.title or config.DEFAULT_NOTE_TITLE,
                    note.last_edited or "", note.plain_text(), True,
                    " ".join(links.hrefs_in(note.text_edit.document())),
                ))
                continue
            last_edited = settings.value(f"{nid}/last_edited", "") or ""
            content = settings.value(f"{nid}/content", "") or ""
            text = self._plain_text_of_saved(nid, content, last_edited)
            hrefs = " ".join(html.unescape(h) for h in
                             re.findall(r'href="([^"]*)"', content))
            title = settings.value(f"{nid}/title", None) or (
                text.strip().splitlines()[0][:config.MAX_TITLE_LENGTH]
                if text.strip() else config.DEFAULT_NOTE_TITLE
            )
            entries.append(NoteEntry(nid, title, last_edited, text, False, hrefs))
        settings.endGroup()
        entries.sort(key=lambda e: e.last_edited, reverse=True)
        return entries

    def _set_hidden_flag(self, note_id: str, hidden: bool):
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        settings.setValue(f"notes/{note_id}/hidden", hidden)

    def open_note(self, note_id: str):
        """Show a note (creating its window if it's hidden) and focus it."""
        note = self.open_notes.get(note_id)
        if note is None:
            settings = QSettings(config.ORG_NAME, config.APP_NAME)
            settings.beginGroup("notes")
            known = note_id in settings.childGroups()
            settings.endGroup()
            if not known:
                self._refresh_note_list()
                return
            self._create_note_from_settings(note_id)
            self._set_hidden_flag(note_id, False)
            note = self.open_notes[note_id]
        note.show()
        note.raise_()
        note.activateWindow()
        self._refresh_note_list()

    @staticmethod
    def _is_blank(note) -> bool:
        """Nothing typed and never renamed — not worth keeping. A saved
        blank note reloads with the stored default title, hence the second
        check."""
        return (not note.plain_text().strip()
                and (note._title_is_default
                     or note.title == config.DEFAULT_NOTE_TITLE))

    def quick_note(self):
        """Super+E. Opens a blank note centred and ready for typing; pressed
        again while that note is still blank and focused, it closes it."""
        prev = self.open_notes.get(self._quick_note_id)
        if prev is not None and self._is_blank(prev) and prev.isActiveWindow():
            prev._handle_delete()
            return

        screen = QGuiApplication.primaryScreen().availableGeometry()
        w = max(280, min(480, screen.width() // 8))
        h = max(280, min(480, screen.height() // 6))
        self._create_new_note(geometry_data=(
            screen.x() + (screen.width() - w) // 2,
            screen.y() + (screen.height() - h) // 2,
            w, h,
        ))
        note = list(self.open_notes.values())[-1]
        self._quick_note_id = note.note_id

        def focus():
            note.raise_()
            note.activateWindow()
            note.text_edit.setFocus()
        focus()
        # The first activation can lose to the window manager's own focus
        # handling of a freshly mapped window; repeat once it has settled.
        QTimer.singleShot(150, focus)

    def hide_note(self, note_id: str):
        """Close a note's window but keep the note — unless it's blank, in
        which case it's discarded rather than left as an empty list entry."""
        note = self.open_notes.get(note_id)
        if note is None:
            return
        if self._is_blank(note):
            note._handle_delete()
            return
        self.open_notes.pop(note_id)
        note._hidden = True
        note.close()          # closeEvent saves, now with hidden=True
        note.deleteLater()
        self._refresh_note_list()

    def _hide_all_notes(self):
        for nid in list(self.open_notes):
            self.hide_note(nid)

    # ------------------------------------------------------------------
    # Note list window / IPC
    # ------------------------------------------------------------------

    def show_note_list(self):
        if self._note_list is None:
            self._note_list = NoteListWindow(self.note_entries)
            self._note_list.showRequested.connect(self.open_note)
            self._note_list.hideRequested.connect(self.hide_note)
            self._note_list.newNoteRequested.connect(
                lambda: self._create_new_note()
            )
        self._note_list.present()

    def toggle_note_list(self):
        lst = self._note_list
        if lst is not None and lst.isVisible() and lst.isActiveWindow():
            lst.hide()
        else:
            self.show_note_list()

    def _refresh_note_list(self):
        if self._note_list is not None and self._note_list.isVisible():
            self._note_list.refresh()

    def handle_message(self, message: str):
        """A second launch forwarded its request here (see run_stickynotes)."""
        if message == "toggle-list":
            self.toggle_note_list()
        elif message == "new-note":
            self.quick_note()
        else:
            self.show_note_list()

    def _hide_from_dock_enabled(self) -> bool:
        """The effective dock preference for this session.

        Fails SAFE. The stored value is only honoured when there is actually a
        system tray and we're on xcb; otherwise notes stay visible in the dock.
        That matters because the tray is the only route back to a dock-hidden
        app, and Settings itself is opened from the tray — so a user who
        enabled this and later lost their tray (extension removed, different
        desktop, switched to native Wayland) would otherwise be locked out of
        their own notes with no way to undo it.

        The stored value is deliberately left untouched, so the preference
        comes back on its own once a tray is available again.
        """
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        if not settings.value(config.SETTING_HIDE_FROM_DOCK, False, type=bool):
            return False
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return False
        return QApplication.platformName() == "xcb"

    def _apply_hide_from_dock(self, hidden: bool):
        """Push the preference to every open note. The dock lists an app as
        running if ANY of its windows is listed, so this only takes effect when
        all notes agree — which is why the setting is app-global."""
        for note in self.open_notes.values():
            note.set_hidden_from_dock(hidden)

    def _create_welcome_note(self):
        """First-launch onboarding note. Pre-filled with a short tour so a
        brand-new user discovers the non-obvious features (collapse,
        keyboard shortcuts, theme switcher) within seconds of install."""
        # HTML (not plain text). StickyNote routes content starting with '<'
        # through setHtml, the same load path restored notes use. Loading
        # via setPlainText was leaving the char format in an unspecified
        # state — Ctrl+B/I/U/Shift+S applied formatting but couldn't toggle
        # it back. HTML gives every character an explicit char format so
        # the toggle is well-defined from the first press.
        body = (
            "<p>A few quick tips:</p>"
            "<ul>"
            "<li>Double-click the title bar to collapse to a pill</li>"
            "<li>Ctrl+B, Ctrl+I, Ctrl+U for bold, italic, underline</li>"
            "<li>Click the + button to add another note</li>"
            "<li>Click ••• to switch themes or delete</li>"
            "</ul>"
            "<p>Click the title to rename. Edit or delete this note whenever.</p>"
        )
        # Size the welcome note so the tips fit without scrolling — the
        # default new-note size clips most of the lines. Center it on the
        # primary screen so it lands somewhere obvious on first launch.
        w, h = 460, 380
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            g = screen.availableGeometry()
            x = g.x() + (g.width() - w) // 2
            y = g.y() + (g.height() - h) // 2
        else:
            x, y = 250, 200
        self._create_new_note(
            title="Welcome to Sticky Notes",
            content=body,
            geometry_data=(x, y, w, h),
        )

    def _save_all_notes(self):
        for note in list(self.open_notes.values()):
            if self._is_blank(note):
                # Blank notes aren't kept across restarts.
                note._is_being_deleted = True
                self._handle_note_deletion(note.note_id)
            else:
                note._save()

    def _setup_tray_icon(self):
        self.tray_icon = QSystemTrayIcon(utils.create_tray_icon(), parent=self.app)
        self.tray_icon.setToolTip("Sticky Notes")

        self.menu = QMenu()
        # Rebuild the whole menu each time it's shown so the dynamic note
        # list reflects current titles, last-edited order, and open notes.
        self.menu.aboutToShow.connect(self._rebuild_menu)
        self._rebuild_menu()

        self.tray_icon.setContextMenu(self.menu)
        self.tray_icon.show()

    def _rebuild_menu(self):
        """(Re)build the tray menu. Note list lives under a 'Show Note' submenu
        so the main menu stays short; the submenu itself shows newest-edited
        first and is capped by TRAY_MENU_NOTE_LIMIT."""
        self.menu.clear()

        new_note_action = QAction("New Note", parent=self.menu)
        new_note_action.triggered.connect(lambda _checked=False: self._create_new_note())
        self.menu.addAction(new_note_action)

        list_action = QAction("Tất cả note…", parent=self.menu)
        list_action.triggered.connect(self.show_note_list)
        self.menu.addAction(list_action)

        show_all_action = QAction("Hiện tất cả", parent=self.menu)
        show_all_action.triggered.connect(self._show_all_notes)
        self.menu.addAction(show_all_action)

        hide_all_action = QAction("Ẩn tất cả", parent=self.menu)
        hide_all_action.triggered.connect(self._hide_all_notes)
        hide_all_action.setEnabled(bool(self.open_notes))
        self.menu.addAction(hide_all_action)

        # "Show Note ▶" submenu — Qt renders the arrow automatically.
        show_note_menu = self.menu.addMenu("Show Note")
        self._populate_show_note_submenu(show_note_menu)

        self.menu.addSeparator()
        settings_action = QAction("Settings", parent=self.menu)
        settings_action.triggered.connect(self._show_settings)
        self.menu.addAction(settings_action)

        # Sits between Settings and About, the conventional slot for a reference
        # entry: Settings changes things, this only explains them.
        shortcuts_action = QAction("Keyboard Shortcuts", parent=self.menu)
        shortcuts_action.triggered.connect(self._show_shortcuts)
        self.menu.addAction(shortcuts_action)

        about_action = QAction("About Sticky Notes", parent=self.menu)
        about_action.triggered.connect(self._show_about)
        self.menu.addAction(about_action)

        self.menu.addSeparator()
        quit_action = QAction("Quit", parent=self.menu)
        quit_action.triggered.connect(self.app.quit)
        self.menu.addAction(quit_action)

    def _populate_show_note_submenu(self, submenu):
        """Fill the 'Show Note' submenu with the most recently edited notes,
        shown or hidden. The full set lives in the note list window."""
        notes = self.note_entries()
        if not notes:
            empty = QAction("(no saved notes)", parent=submenu)
            empty.setEnabled(False)
            submenu.addAction(empty)
            return

        cap = max(0, int(config.TRAY_MENU_NOTE_LIMIT))
        shown = notes[:cap] if cap else notes
        for note in shown:
            title = note.title or config.DEFAULT_NOTE_TITLE
            # Defensive elide so a rogue long title can't blow out the menu.
            if len(title) > config.MAX_TITLE_LENGTH:
                title = title[: config.MAX_TITLE_LENGTH - 1] + "…"
            action = QAction(("● " if note.visible else "○ ") + title, parent=submenu)
            # Bind note_id at lambda-creation time so the closure doesn't
            # capture the loop variable's final value.
            action.triggered.connect(
                lambda _checked=False, nid=note.note_id: self.open_note(nid)
            )
            submenu.addAction(action)
        hidden = len(notes) - len(shown)
        if hidden > 0:
            submenu.addSeparator()
            more = QAction(f"+{hidden} note khác — mở danh sách…", parent=submenu)
            more.triggered.connect(self.show_note_list)
            submenu.addAction(more)

    def _create_new_note(
        self,
        note_id=None,
        content="",
        geometry_data=None,
        theme=None,
        collapsed=False,
        title=None,
        last_edited=None,
        pinned=False,
    ):
        theme = theme or config.DEFAULT_THEME
        note = StickyNote(
            note_id, content, geometry_data, theme, collapsed, title, last_edited,
            pinned, self._hide_from_dock_enabled(),
        )
        note.noteDeleted.connect(self._handle_note_deletion)
        note.newNoteRequested.connect(self._new_note_from_signal)
        note.hideRequested.connect(self.hide_note)
        note.show()
        self.open_notes[note.note_id] = note
        self._refresh_note_list()

        # Mutter ignores client-requested window positions during its
        # initial placement phase on Wayland autostart launches — xcb
        # loads cleanly via XWayland yet our move()/restoreGeometry calls
        # in __init__ get overridden. Re-asserting position after the
        # compositor has settled is what makes positions actually stick.
        # Scoped tight to the failing case; other launch paths skip.
        if _AUTOSTART_ON_WAYLAND and geometry_data is not None:
            QTimer.singleShot(2000, note._reapply_initial_position)

    def _new_note_from_signal(self, theme_name: str):
        """Slot for StickyNote.newNoteRequested — creates note in same theme."""
        self._create_new_note(theme=theme_name)

    def _show_settings(self):
        # Reuse the existing dialog if it's already open so multiple clicks
        # don't stack windows.
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return
        dlg = SettingsDialog()
        dlg.hideFromDockChanged.connect(self._apply_hide_from_dock)
        dlg.finished.connect(lambda _r: setattr(self, "_settings_dialog", None))
        self._settings_dialog = dlg
        dlg.show()

    def _show_about(self):
        # Same reuse-once pattern as Settings — repeated clicks just refocus.
        if self._about_dialog is not None and self._about_dialog.isVisible():
            self._about_dialog.raise_()
            self._about_dialog.activateWindow()
            return
        dlg = AboutDialog()
        dlg.finished.connect(lambda _r: setattr(self, "_about_dialog", None))
        self._about_dialog = dlg
        dlg.show()

    def _show_shortcuts(self):
        # Same reuse-once pattern as Settings and About.
        if self._shortcuts_dialog is not None and self._shortcuts_dialog.isVisible():
            self._shortcuts_dialog.raise_()
            self._shortcuts_dialog.activateWindow()
            return
        dlg = ShortcutsDialog()
        dlg.finished.connect(lambda _r: setattr(self, "_shortcuts_dialog", None))
        self._shortcuts_dialog = dlg
        dlg.show()

    def _show_all_notes(self):
        ids = self._note_ids()
        if not ids:
            self._create_new_note()
            return
        for nid in ids:
            self.open_note(nid)

    def _handle_note_deletion(self, note_id: str):
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        settings.beginGroup("notes")
        settings.remove(note_id)
        settings.endGroup()

        self.open_notes.pop(note_id, None)
        self._plain_text_cache.pop(note_id, None)
        self._refresh_note_list()
        print(f"✓ Note {note_id} deleted")

    def _load_notes(self):
        """Restore note windows at launch. With "show notes on startup" off
        (the default) nothing is restored and every note is marked hidden, so
        the list and tray menu agree with what's on screen."""
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        show = settings.value(config.SETTING_SHOW_ON_STARTUP, False, type=bool)
        settings.beginGroup("notes")
        ids = []
        for nid in settings.childGroups():
            # Blank notes left behind by an unclean exit (no aboutToQuit).
            title = settings.value(f"{nid}/title", None)
            if (title in (None, "", config.DEFAULT_NOTE_TITLE)
                    and not self._plain_text_of_saved(
                        nid, settings.value(f"{nid}/content", ""), None).strip()):
                settings.remove(nid)
                continue
            ids.append(nid)
        hidden = {nid: settings.value(f"{nid}/hidden", False, type=bool) for nid in ids}
        settings.endGroup()
        for nid in ids:
            if show and not hidden[nid]:
                self._create_note_from_settings(nid)
            elif not hidden[nid]:
                self._set_hidden_flag(nid, True)

    def _create_note_from_settings(self, note_id: str):
        settings = QSettings(config.ORG_NAME, config.APP_NAME)
        settings.beginGroup("notes")
        content   = settings.value(f"{note_id}/content", "")
        theme     = settings.value(f"{note_id}/theme", config.DEFAULT_THEME)
        collapsed = settings.value(f"{note_id}/collapsed", False, type=bool)
        # New in this schema. Defaults False, so every existing note loads
        # exactly as before — nothing becomes pinned on upgrade.
        pinned    = settings.value(f"{note_id}/pinned", False, type=bool)

        # New fields in this schema. Both default to None so legacy notes
        # get the "smart default" behavior in StickyNote.__init__ —
        # title is auto-derived from existing body content, and
        # last_edited will be filled in at first save.
        title       = settings.value(f"{note_id}/title", None)
        last_edited = settings.value(f"{note_id}/last_edited", None)

        # Prefer the QByteArray-encoded geometry (works on Wayland).
        # Fall back to (x, y, w, h) ints for notes saved during the
        # broken intermediate version where we wrote raw coords only.
        geometry = settings.value(f"{note_id}/geometry")
        if geometry is None:
            x = settings.value(f"{note_id}/x")
            y = settings.value(f"{note_id}/y")
            w = settings.value(f"{note_id}/w")
            h = settings.value(f"{note_id}/h")
            if None not in (x, y, w, h):
                geometry = (int(x), int(y), int(w), int(h))
        settings.endGroup()

        self._create_new_note(
            note_id, content, geometry, theme, collapsed, title, last_edited,
            pinned,
        )
