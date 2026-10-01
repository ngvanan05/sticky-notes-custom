# stickynotes/note_list.py
#
# "Tất cả note" window: every saved note — shown or hidden — in one searchable
# list. Owns no notes itself; TrayManager supplies the entries and acts on the
# signals.

import unicodedata
from dataclasses import dataclass
from datetime import datetime

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLineEdit, QPushButton, QLabel,
    QTreeWidget, QTreeWidgetItem, QHeaderView, QAbstractItemView,
)
from PyQt6.QtCore import Qt, QEvent, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut, QGuiApplication

from . import config
from . import utils

_PREVIEW_CHARS = 120
_ID_ROLE = Qt.ItemDataRole.UserRole
_SORT_ROLE = Qt.ItemDataRole.UserRole + 1


@dataclass
class NoteEntry:
    note_id: str
    title: str
    last_edited: str   # ISO-8601, UTC
    text: str          # plain-text body
    visible: bool
    links: str = ""    # link addresses, searchable but not shown


def fold(s: str) -> str:
    """Lowercase and strip diacritics so "mua sua" finds "Mua sữa"."""
    s = s.casefold().replace("đ", "d")
    return "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )


def _format_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d/%m %H:%M")
    except (TypeError, ValueError):
        return ""


class _Item(QTreeWidgetItem):
    """Sorts the time column by the raw ISO timestamp, not the display text."""

    def __lt__(self, other):
        col = self.treeWidget().sortColumn() if self.treeWidget() else 0
        if col == 3:
            return (self.data(3, _SORT_ROLE) or "") < (other.data(3, _SORT_ROLE) or "")
        return super().__lt__(other)


class NoteListWindow(QWidget):
    showRequested = pyqtSignal(str)   # note_id
    hideRequested = pyqtSignal(str)   # note_id
    newNoteRequested = pyqtSignal()

    def __init__(self, entries_provider, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self._entries_provider = entries_provider
        self._search_keys = {}   # note_id -> folded title + body
        self.setWindowTitle("Tất cả note")
        self.setWindowIcon(utils.create_tray_icon())
        self.resize(640, 480)
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Tìm theo tên hoặc nội dung…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["", "Tên", "Nội dung", "Sửa lúc"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setSortingEnabled(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.resizeSection(1, 180)
        self.tree.itemActivated.connect(lambda item, _col: self._show_item(item))
        self.tree.currentItemChanged.connect(lambda *_: self._update_buttons())
        layout.addWidget(self.tree)

        row = QHBoxLayout()
        self.count_label = QLabel()
        self.count_label.setStyleSheet("color: #888; font-size: 9pt;")
        row.addWidget(self.count_label)
        row.addStretch()

        self.new_btn = QPushButton("+ Note mới")
        self.new_btn.clicked.connect(self.newNoteRequested.emit)
        row.addWidget(self.new_btn)

        self.show_btn = QPushButton("Mở")
        self.show_btn.setToolTip("Mở note và đưa lên trên cùng (Enter / nhấn đúp)")
        self.show_btn.clicked.connect(lambda: self._show_item(self.tree.currentItem()))
        row.addWidget(self.show_btn)

        self.hide_btn = QPushButton("Ẩn")
        self.hide_btn.setToolTip(f"Ẩn note ({config.SHORTCUTS['hide_note']})")
        self.hide_btn.clicked.connect(self._hide_current)
        row.addWidget(self.hide_btn)
        layout.addLayout(row)

        hint = QLabel("● đang hiện   ○ đang ẩn   ·   Enter: mở   ·   "
                      f"{config.SHORTCUTS['hide_note']}: ẩn   ·   Esc: đóng")
        hint.setStyleSheet("color: #888; font-size: 9pt;")
        layout.addWidget(hint)

        QShortcut(QKeySequence("Escape"), self, activated=self.hide)
        QShortcut(QKeySequence(config.SHORTCUTS["hide_note"]), self,
                  activated=self._hide_current)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def present(self):
        """Show, refresh, and focus the search box ready for typing."""
        self.refresh()
        if not self.isVisible():
            self._center_on_screen()
        self.show()
        self.raise_()
        self.activateWindow()
        self._focus_search()

    def refresh(self):
        """Rebuild rows from the provider, keeping the current selection."""
        current = self.tree.currentItem()
        keep_id = current.data(0, _ID_ROLE) if current else None

        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self._search_keys.clear()
        restore = None
        for e in self._entries_provider():
            preview = " ".join(e.text.split())[:_PREVIEW_CHARS]
            item = _Item([
                "●" if e.visible else "○",
                e.title,
                preview,
                _format_time(e.last_edited),
            ])
            item.setData(0, _ID_ROLE, e.note_id)
            item.setData(3, _SORT_ROLE, e.last_edited or "")
            item.setToolTip(0, "Đang hiện" if e.visible else "Đang ẩn")
            item.setToolTip(2, e.text[:500])
            self.tree.addTopLevelItem(item)
            self._search_keys[e.note_id] = fold(f"{e.title}\n{e.text}\n{e.links}")
            if e.note_id == keep_id:
                restore = item
        self.tree.setSortingEnabled(True)
        if self.tree.sortColumn() in (-1, 0):
            self.tree.sortItems(3, Qt.SortOrder.DescendingOrder)

        self._apply_filter()
        if restore is not None and not restore.isHidden():
            self.tree.setCurrentItem(restore)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _apply_filter(self, *_):
        words = fold(self.search.text()).split()
        shown = 0
        first = None
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            key = self._search_keys.get(item.data(0, _ID_ROLE), "")
            match = all(w in key for w in words)
            item.setHidden(not match)
            if match:
                shown += 1
                first = first or item
        total = self.tree.topLevelItemCount()
        self.count_label.setText(
            f"{shown}/{total} note" if words else f"{total} note"
        )
        current = self.tree.currentItem()
        if current is None or current.isHidden():
            self.tree.setCurrentItem(first)
        self._update_buttons()

    def _update_buttons(self):
        item = self.tree.currentItem()
        has = item is not None and not item.isHidden()
        self.show_btn.setEnabled(has)
        self.hide_btn.setEnabled(has and item.text(0) == "●")

    def _show_item(self, item):
        if item is not None:
            self.showRequested.emit(item.data(0, _ID_ROLE))

    def _hide_current(self):
        item = self.tree.currentItem()
        if item is not None and not item.isHidden() and item.text(0) == "●":
            self.hideRequested.emit(item.data(0, _ID_ROLE))

    def _focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def _center_on_screen(self):
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        g = screen.availableGeometry()
        self.move(g.x() + (g.width() - self.width()) // 2,
                  g.y() + (g.height() - self.height()) // 2)

    def _move_selection(self, step: int):
        visible = [self.tree.topLevelItem(i)
                   for i in range(self.tree.topLevelItemCount())
                   if not self.tree.topLevelItem(i).isHidden()]
        if not visible:
            return
        current = self.tree.currentItem()
        idx = visible.index(current) if current in visible else -1
        idx = max(0, min(len(visible) - 1, idx + step))
        self.tree.setCurrentItem(visible[idx])

    def eventFilter(self, obj, event):
        # Arrow keys / Enter in the search box drive the list, so a search
        # never needs the mouse: type, ↓↑ to pick, Enter to open.
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self._move_selection(1)
                return True
            if key == Qt.Key.Key_Up:
                self._move_selection(-1)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._show_item(self.tree.currentItem())
                return True
        return super().eventFilter(obj, event)

    def changeEvent(self, event):
        # Notes are edited in their own windows; coming back to the list is
        # the moment its titles/previews/timestamps need to catch up.
        if (event.type() == QEvent.Type.ActivationChange
                and self.isActiveWindow()):
            self.refresh()
        super().changeEvent(event)
