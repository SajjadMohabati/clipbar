"""ClipView: Main floating panel matching ClipView.swift (virtualized QListView)."""

from __future__ import annotations
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from clipbar.clipboard import Clipboard, Icons, ImageStore
from clipbar.qt import (
    QApplication, QWidget, QFrame, QVBoxLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QMenu, QCursor, QDialog, QStackedLayout,
    QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QRect, QSize,
    QGraphicsDropShadowEffect, QAbstractListModel, QModelIndex, QListView,
    QAbstractItemView, QStyledItemDelegate, QToolTip,
    Qt, QEvent, QTimer
)
from clipbar.settings import Settings
from clipbar.store import ClipItem, ClipStore, Filter
from clipbar.styles import CLIPBAR_QSS, get_icon
from clipbar.updater import Updater


def _is_rtl(text: str) -> bool:
    """Returns True if the first strong directional character is RTL (Persian, Arabic, Hebrew)."""
    for ch in text[:120]:
        cp = ord(ch)
        if 0x0590 <= cp <= 0x08FF or 0xFB1D <= cp <= 0xFDFF or 0xFE70 <= cp <= 0xFEFF:
            return True
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            return False
    return False


def format_relative_time(dt: datetime) -> str:
    """Formats relative time like 'now', '2 min. ago', '1 hr. ago', '3 days ago'."""
    if dt.tzinfo is not None:
        now = datetime.now(timezone.utc)
    else:
        now = datetime.now()
    diff = (now - dt).total_seconds()
    if diff < 0:
        diff = 0
    if diff < 60:
        return "now"
    minutes = int(diff // 60)
    if minutes < 60:
        return f"{minutes} min. ago"
    hours = int(minutes // 60)
    if hours < 24:
        return f"{hours} hr. ago"
    days = int(hours // 24)
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


# MARK: - Virtualized List Model, Delegate & View

class ClipListModel(QAbstractListModel):
    """Lightweight model holding section headers and ClipItems with zero widget overhead."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # Each entry: ("header", title, None) or ("item", ClipItem, shortcut_idx)
        self._entries: List[Tuple[str, Any, Optional[int]]] = []
        self._id_to_row: Dict[str, int] = {}

    def set_items(self, items: List[ClipItem], mode: str, flt: Filter) -> None:
        entries: List[Tuple[str, Any, Optional[int]]] = []
        id_to_row: Dict[str, int] = {}

        has_pinned_section = (mode == "history" and flt == Filter.ALL and bool(items) and items[0].pinned)
        inserted_recent = False

        for i, item in enumerate(items):
            if has_pinned_section:
                if i == 0:
                    entries.append(("header", "PINNED", None))
                elif not item.pinned and not inserted_recent:
                    entries.append(("header", "RECENT", None))
                    inserted_recent = True
            shortcut = (i + 1) if i < 9 else None
            id_to_row[item.id] = len(entries)
            entries.append(("item", item, shortcut))

        self.beginResetModel()
        self._entries = entries
        self._id_to_row = id_to_row
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._entries)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._entries)):
            return None
        if role == Qt.ItemDataRole.UserRole:
            return self._entries[index.row()]
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid() or not (0 <= index.row() < len(self._entries)):
            return Qt.ItemFlag.NoItemFlags
        kind = self._entries[index.row()][0]
        if kind == "header":
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def entry_at(self, row: int) -> Optional[Tuple[str, Any, Optional[int]]]:
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def item_at(self, row: int) -> Optional[ClipItem]:
        entry = self.entry_at(row)
        if entry and entry[0] == "item":
            return entry[1]
        return None

    def row_for_id(self, item_id: Optional[str]) -> Optional[int]:
        if not item_id:
            return None
        return self._id_to_row.get(item_id)


class ClipItemDelegate(QStyledItemDelegate):
    """Paints section headers and clip rows directly via QPainter for 60fps virtualized scrolling."""

    HEADER_HEIGHT = 24
    ROW_HEIGHT = 48
    ICON_SIZE = 30
    BTN_SIZE = 24
    BTN_GAP = 2

    def __init__(self, list_view: "ClipListView", store: ClipStore, parent=None):
        super().__init__(parent)
        self.list_view = list_view
        self.store = store

        self._font_header = QFont()
        self._font_header.setPointSizeF(7.8)
        self._font_header.setBold(True)

        self._font_primary = QFont()
        self._font_primary.setPointSizeF(9.8)

        self._font_primary_bold = QFont()
        self._font_primary_bold.setPointSizeF(9.8)
        self._font_primary_bold.setBold(True)

        self._font_secondary = QFont()
        self._font_secondary.setPointSizeF(8.3)

        self._font_mono = QFont("Monospace")
        self._font_mono.setPointSizeF(8.3)

        self._font_badge = QFont()
        self._font_badge.setPointSizeF(7.6)
        self._font_badge.setBold(True)

        # Cache QFontMetrics once instead of constructing per row paint
        self._fm_primary = QFontMetrics(self._font_primary)
        self._fm_primary_bold = QFontMetrics(self._font_primary_bold)
        self._fm_secondary = QFontMetrics(self._font_secondary)
        self._fm_mono = QFontMetrics(self._font_mono)
        self._fm_badge = QFontMetrics(self._font_badge)

    def sizeHint(self, option, index: QModelIndex) -> QSize:
        entry = index.data(Qt.ItemDataRole.UserRole)
        if entry and entry[0] == "header":
            return QSize(option.rect.width(), self.HEADER_HEIGHT)
        return QSize(option.rect.width(), self.ROW_HEIGHT)

    def actions_for_item(self, item: ClipItem) -> List[Tuple[str, str, str, str]]:
        """Returns list of (action_id, icon_name, icon_color, tooltip) for a row."""
        actions: List[Tuple[str, str, str, str]] = []
        if self.store.mode == "history":
            actions.append((
                "pin",
                "pin_fill" if item.pinned else "pin",
                "#ffffff" if item.pinned else "#ced4da",
                "Unpin" if item.pinned else "Pin (Ctrl+P)",
            ))
        if self.store.mode != "saved":
            actions.append(("save", "bookmark", "#ced4da", "Move to Saved (Ctrl+S)"))
        else:
            actions.append(("rename", "rename", "#ced4da", "Rename"))
        actions.append(("edit", "edit", "#ced4da", "View and edit (Ctrl+E)"))
        actions.append(("delete", "trash", "#fa5252", "Delete (Ctrl+Backspace)"))
        return actions

    def action_rects(self, item_rect: QRect, item: ClipItem) -> List[Tuple[str, QRect, str, str, str]]:
        """Computes pixel-accurate rects for hover action buttons inside item_rect."""
        card = item_rect.adjusted(2, 1, -2, -1)
        actions = self.actions_for_item(item)
        total_w = len(actions) * self.BTN_SIZE + max(0, len(actions) - 1) * self.BTN_GAP
        x = card.right() - 8 - total_w
        y = card.top() + (card.height() - self.BTN_SIZE) // 2
        result = []
        for aid, icon_name, color, tip in actions:
            result.append((aid, QRect(x, y, self.BTN_SIZE, self.BTN_SIZE), icon_name, color, tip))
            x += self.BTN_SIZE + self.BTN_GAP
        return result

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        entry = index.data(Qt.ItemDataRole.UserRole)
        if not entry:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        kind = entry[0]
        rect = option.rect

        if kind == "header":
            title: str = entry[1]
            painter.setFont(self._font_header)
            painter.setPen(QColor("#6b7485"))
            painter.drawText(
                rect.adjusted(8, 4, -8, 0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                title,
            )
            painter.restore()
            return

        item: ClipItem = entry[1]
        shortcut_idx: Optional[int] = entry[2]
        row = index.row()

        is_selected = (item.id == self.store.selection)
        is_hovered = (row == self.list_view._hover_row)

        card = rect.adjusted(2, 1, -2, -1)
        card_path = QPainterPath()
        card_path.addRoundedRect(float(card.x()), float(card.y()), float(card.width()), float(card.height()), 10.0, 10.0)

        # 1. Row background & border
        if is_selected:
            painter.fillPath(card_path, QColor("#252f40"))
            painter.setPen(QPen(QColor("#3b4a64"), 1.0))
            painter.drawPath(card_path)
        elif is_hovered:
            painter.fillPath(card_path, QColor("#1d2431"))

        # 2. Left 30x30 Icon Box
        icon_x = card.left() + 8
        icon_y = card.top() + (card.height() - self.ICON_SIZE) // 2
        self._paint_icon_box(painter, item, icon_x, icon_y, self.ICON_SIZE)

        # 3. Right side: Hover action buttons OR Shortcut badge
        if is_hovered:
            btn_list = self.action_rects(rect, item)
            right_reserved = (card.right() - btn_list[0][1].left()) + 6 if btn_list else 8
            hovered_action = self.list_view._hover_action
            for aid, b_rect, icon_name, color, _tip in btn_list:
                if aid == hovered_action:
                    bp = QPainterPath()
                    bp.addRoundedRect(float(b_rect.x()), float(b_rect.y()), float(b_rect.width()), float(b_rect.height()), 7.0, 7.0)
                    painter.fillPath(bp, QColor("#482127" if aid == "delete" else "#334055"))
                ico = get_icon(icon_name, "#ff6b6b" if (aid == "delete" and aid == hovered_action) else color)
                if ico:
                    pad = 5
                    ico.paint(painter, b_rect.adjusted(pad, pad, -pad, -pad))
        elif shortcut_idx is not None:
            badge_text = f"Ctrl+{shortcut_idx}"
            painter.setFont(self._font_badge)
            bw = self._fm_badge.horizontalAdvance(badge_text) + 10
            bh = 19
            bx = card.right() - 8 - bw
            by = card.top() + (card.height() - bh) // 2
            bp = QPainterPath()
            bp.addRoundedRect(float(bx), float(by), float(bw), float(bh), 5.0, 5.0)
            painter.fillPath(bp, QColor("#1c222e"))
            painter.setPen(QPen(QColor("#28303e"), 1.0))
            painter.drawPath(bp)
            painter.setPen(QColor("#6b7485"))
            painter.drawText(QRect(bx, by, bw, bh), int(Qt.AlignmentFlag.AlignCenter), badge_text)
            right_reserved = bw + 14
        else:
            right_reserved = 10

        # 4. Middle Text (2 lines, RTL-aware, elided)
        text_left = icon_x + self.ICON_SIZE + 10
        text_right = card.right() - right_reserved
        text_w = max(10, text_right - text_left)

        top_rect = QRect(text_left, card.top() + 5, text_w, 19)
        bot_rect = QRect(text_left, card.top() + 24, text_w, 16)

        if item.title:
            line1 = " ".join(item.title.split())
            line2 = item.preview
            f1, fm1 = self._font_primary_bold, self._fm_primary_bold
            f2, fm2 = (self._font_mono, self._fm_mono) if item.is_locked else (self._font_secondary, self._fm_secondary)
        else:
            line1 = item.preview
            meta_parts = []
            if item.source:
                meta_parts.append(item.source.capitalize())
            meta_parts.append(format_relative_time(item.date))
            if item.uses > 0:
                meta_parts.append(f"{item.uses}×")
            line2 = " · ".join(meta_parts)
            f1, fm1 = self._font_primary, self._fm_primary
            f2, fm2 = self._font_secondary, self._fm_secondary

        # Line 1
        painter.setFont(f1)
        painter.setPen(QColor("#f3f5f8"))
        elided1 = fm1.elidedText(line1, Qt.TextElideMode.ElideRight, text_w)
        align1 = Qt.AlignmentFlag.AlignRight if _is_rtl(line1) else Qt.AlignmentFlag.AlignLeft
        painter.drawText(top_rect, int(align1 | Qt.AlignmentFlag.AlignVCenter), elided1)

        # Line 2
        painter.setFont(f2)
        painter.setPen(QColor("#8c96a6"))
        elided2 = fm2.elidedText(line2, Qt.TextElideMode.ElideRight, text_w)
        align2 = Qt.AlignmentFlag.AlignRight if _is_rtl(line2) else Qt.AlignmentFlag.AlignLeft
        painter.drawText(bot_rect, int(align2 | Qt.AlignmentFlag.AlignVCenter), elided2)

        painter.restore()

    @staticmethod
    def _paint_icon_box(painter: QPainter, item: ClipItem, x: int, y: int, size: int) -> None:
        s = float(size)
        rect_path = QPainterPath()
        rect_path.addRoundedRect(float(x), float(y), s, s, s * 0.27, s * 0.27)

        if item.is_locked:
            painter.fillPath(rect_path, QColor(247, 103, 7, 45))
            ico = get_icon("lock", "#f76707")
            if ico:
                ico.paint(painter, int(x + s * 0.22), int(y + s * 0.22), int(s * 0.56), int(s * 0.56))
        elif item.kind == "color" and item.color:
            painter.fillPath(rect_path, QColor(item.color))
        elif item.kind == "image" and item.image:
            thumb = ImageStore.thumbnail(item.image, size=int(s * 2))
            if thumb and not thumb.isNull():
                painter.save()
                painter.setClipPath(rect_path)
                painter.drawPixmap(x, y, size, size, thumb)
                painter.restore()
            else:
                painter.fillPath(rect_path, QColor(174, 62, 201, 45))
                ico = get_icon("photo", "#be4bdb")
                if ico:
                    ico.paint(painter, int(x + s * 0.22), int(y + s * 0.22), int(s * 0.56), int(s * 0.56))
        elif item.kind == "files":
            painter.fillPath(rect_path, QColor(245, 159, 0, 45))
            first_path = item.files[0] if item.files else "/"
            ico = Icons.file_icon(first_path)
            if ico and not ico.isNull():
                ico.paint(painter, int(x + s * 0.18), int(y + s * 0.18), int(s * 0.64), int(s * 0.64))
            else:
                doc_ico = get_icon("document", "#f59f00")
                if doc_ico:
                    doc_ico.paint(painter, int(x + s * 0.22), int(y + s * 0.22), int(s * 0.56), int(s * 0.56))
        elif item.kind == "link":
            painter.fillPath(rect_path, QColor(51, 154, 240, 45))
            ico = get_icon("link", "#339af0")
            if ico:
                ico.paint(painter, int(x + s * 0.22), int(y + s * 0.22), int(s * 0.56), int(s * 0.56))
        else:
            painter.fillPath(rect_path, QColor(255, 255, 255, 22))
            ico = get_icon("text", "#ced4da")
            if ico:
                ico.paint(painter, int(x + s * 0.22), int(y + s * 0.22), int(s * 0.56), int(s * 0.56))

        painter.setPen(QPen(QColor(255, 255, 255, 24), 0.8))
        painter.drawPath(rect_path)

        if item.pinned:
            badge_x = x + s - 10
            badge_y = y
            pin_ico = get_icon("pin_fill", "#ffffff")
            if pin_ico:
                painter.save()
                pin_bg = QPainterPath()
                pin_bg.addEllipse(badge_x - 2, badge_y - 2, 14, 14)
                painter.fillPath(pin_bg, QColor(24, 30, 42, 235))
                painter.setPen(QPen(QColor(255, 255, 255, 90), 0.6))
                painter.drawPath(pin_bg)
                pin_ico.paint(painter, int(badge_x), int(badge_y), 10, 10)
                painter.restore()


class ClipListView(QListView):
    """Virtualized list view handling hover actions, clicks, and context menus."""

    def __init__(
        self,
        store: ClipStore,
        on_paste: Callable[[ClipItem, bool], None],
        on_edit: Callable[[ClipItem], None],
        on_rename: Callable[[ClipItem], None],
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.on_paste = on_paste
        self.on_edit = on_edit
        self.on_rename = on_rename

        self._hover_row: int = -1
        self._hover_action: Optional[str] = None
        self._last_tooltip_key: Optional[Tuple[int, str]] = None

        self.list_model = ClipListModel(self)
        self.setModel(self.list_model)
        self.delegate = ClipItemDelegate(self, store, self)
        self.setItemDelegate(self.delegate)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setStyleSheet(
            "QListView { background: transparent; border: none; outline: none; }"
            "QListView::item { background: transparent; border: none; }"
        )
        if self.viewport():
            self.viewport().setStyleSheet("background: transparent;")

    def _update_row(self, row: int) -> None:
        if 0 <= row < self.list_model.rowCount():
            idx = self.list_model.index(row, 0)
            self.viewport().update(self.visualRect(idx))

    def _hit_action(self, row: int, pos) -> Optional[Tuple[str, str]]:
        item = self.list_model.item_at(row)
        if not item:
            return None
        rect = self.visualRect(self.list_model.index(row, 0))
        for aid, b_rect, _ico, _col, tip in self.delegate.action_rects(rect, item):
            if b_rect.contains(pos):
                return (aid, tip)
        return None

    def mouseMoveEvent(self, event) -> None:
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        new_row = idx.row() if (idx.isValid() and self.list_model.item_at(idx.row()) is not None) else -1
        new_action = None
        tip_text = None

        if new_row >= 0:
            self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            hit = self._hit_action(new_row, pos)
            if hit:
                new_action, tip_text = hit
        else:
            self.unsetCursor()

        if new_row != self._hover_row or new_action != self._hover_action:
            old_row = self._hover_row
            self._hover_row = new_row
            self._hover_action = new_action
            self._update_row(old_row)
            self._update_row(new_row)

        tip_key = (new_row, new_action) if (new_row >= 0 and new_action) else None
        if tip_key != self._last_tooltip_key:
            self._last_tooltip_key = tip_key
            if tip_text:
                QToolTip.showText(event.globalPosition().toPoint(), tip_text, self)
            else:
                QToolTip.hideText()

        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_row >= 0:
            old = self._hover_row
            self._hover_row = -1
            self._hover_action = None
            self._last_tooltip_key = None
            self._update_row(old)
            self.unsetCursor()
            QToolTip.hideText()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        item = self.list_model.item_at(idx.row())
        if not item:
            return

        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._hit_action(idx.row(), pos)
            if hit:
                action_id = hit[0]
                if action_id == "pin":
                    self.store.toggle_pin(item)
                elif action_id == "save":
                    self.store.save_item(item)
                elif action_id == "rename":
                    self.on_rename(item)
                elif action_id == "edit":
                    self.on_edit(item)
                elif action_id == "delete":
                    self.store.remove(item)
                return
            self.on_paste(item, True)
            return

        if event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(item, event.globalPosition().toPoint())
            return

    def _show_context_menu(self, item: ClipItem, pos) -> None:
        menu = QMenu(self)
        act_paste = menu.addAction("Paste" if Settings.shared().auto_paste else "Copy and Close")
        act_copy = menu.addAction("Copy")

        act_copy_ocr = menu.addAction("Copy Text from Image") if (item.kind == "image" and item.text) else None
        act_open_url = menu.addAction("Open Link") if item.url else None
        act_show_files = menu.addAction("Show in File Manager") if item.files else None

        menu.addSeparator()

        if self.store.mode == "saved":
            act_rename = menu.addAction("Rename…" if item.title else "Add Title…")
            act_edit = menu.addAction("Edit…")
            act_move_history = menu.addAction("Move to History") if not item.is_locked else None
            act_move_saved = None
            act_pin = None
        else:
            act_rename = None
            act_move_history = None
            act_move_saved = menu.addAction("Move to Saved")
            act_pin = menu.addAction("Unpin" if item.pinned else "Pin") if self.store.mode == "history" else None
            act_edit = menu.addAction("View and Edit…")

        menu.addSeparator()
        act_delete = menu.addAction("Delete")

        selected = menu.exec(pos)
        if not selected:
            return

        if selected == act_paste:
            self.on_paste(item, True)
        elif selected == act_copy:
            self.store.copy_unlocking(item)
        elif act_copy_ocr and selected == act_copy_ocr:
            Clipboard.write(item.text)
            self.store.flash("Copied text")
        elif act_open_url and selected == act_open_url and item.url:
            import webbrowser
            webbrowser.open(item.url)
        elif act_show_files and selected == act_show_files and item.files:
            try:
                subprocess.Popen(["xdg-open", str(Path(item.files[0]).parent)])
            except Exception:
                pass
        elif act_rename and selected == act_rename:
            self.on_rename(item)
        elif act_move_saved and selected == act_move_saved:
            self.store.save_item(item)
        elif act_move_history and selected == act_move_history:
            self.store.unsave(item)
        elif act_pin and selected == act_pin:
            self.store.toggle_pin(item)
        elif selected == act_edit:
            self.on_edit(item)
        elif selected == act_delete:
            self.store.remove(item)

    def refresh_selection(self, old_id: Optional[str], new_id: Optional[str]) -> None:
        old_row = self.list_model.row_for_id(old_id)
        new_row = self.list_model.row_for_id(new_id)
        if old_row is not None:
            self._update_row(old_row)
        if new_row is not None:
            self._update_row(new_row)
            self.scrollTo(self.list_model.index(new_row, 0), QAbstractItemView.ScrollHint.EnsureVisible)


# MARK: - Dialogs

class SavedItemDialog(QDialog):
    """Popover dialog for adding a new saved item."""

    def __init__(self, on_add: Callable[[str, str, bool], None], parent=None):
        super().__init__(parent)
        self.on_add = on_add
        self.setWindowTitle("New Saved Item")
        self.setFixedSize(320, 235)
        self.setStyleSheet(CLIPBAR_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)

        lbl = QLabel("New Saved Item")
        lbl.setStyleSheet("font-size: 14px; font-weight: 600; color: #ffffff;")
        layout.addWidget(lbl)

        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("Title, e.g. Bank name")
        layout.addWidget(self.title_input)

        self.val_input = QLineEdit()
        self.val_input.setPlaceholderText("Value to paste")
        layout.addWidget(self.val_input)

        from clipbar.qt import QCheckBox
        self.lock_check = QCheckBox("Lock with password")
        self.lock_check.setStyleSheet("color: #d0d5dd; font-size: 12px;")
        layout.addWidget(self.lock_check)

        btn_box = QHBoxLayout()
        btn_box.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(cancel_btn)

        add_btn = QPushButton("Add")
        add_btn.setProperty("primary", "true")
        add_btn.setDefault(True)

        def do_add():
            v = self.val_input.text().strip()
            if v:
                if self.on_add(self.title_input.text().strip(), v, self.lock_check.isChecked()) is not False:
                    self.accept()

        add_btn.clicked.connect(do_add)
        btn_box.addWidget(add_btn)
        layout.addLayout(btn_box)


class RenameDialog(QDialog):
    """Small dialog to name / rename a saved item."""

    def __init__(self, current_title: str, on_save: Callable[[str], None], parent=None):
        super().__init__(parent)
        self.on_save = on_save
        self.setWindowTitle("Title")
        self.setFixedSize(280, 140)
        self.setStyleSheet(CLIPBAR_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)

        lbl = QLabel("Title")
        lbl.setStyleSheet("font-size: 14px; font-weight: 600; color: #ffffff;")
        layout.addWidget(lbl)

        self.title_input = QLineEdit(current_title)
        self.title_input.setPlaceholderText("e.g. Bank name")
        layout.addWidget(self.title_input)

        btn_box = QHBoxLayout()
        btn_box.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(cancel_btn)

        save_btn = QPushButton("Save")
        save_btn.setProperty("primary", "true")
        save_btn.setDefault(True)
        save_btn.clicked.connect(lambda: (self.on_save(self.title_input.text().strip()), self.accept()))
        btn_box.addWidget(save_btn)
        layout.addLayout(btn_box)


class ShortcutsDialog(QDialog):
    """Dialog displaying keyboard cheat sheet matching ShortcutsButton in Swift."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("ClipBar Shortcuts")
        self.setFixedSize(320, 400)
        self.setStyleSheet(CLIPBAR_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)

        title = QLabel("Keyboard Shortcuts")
        title.setStyleSheet("font-size: 14px; font-weight: 600; color: #ffffff;")
        layout.addWidget(title)

        shortcuts = [
            ("↵", "Paste selected item"),
            ("Alt + ↵", "Copy without pasting"),
            ("Ctrl + 1–9", "Paste item 1–9"),
            ("↑  ↓", "Move selection"),
            ("Tab", "Next filter"),
            ("Ctrl + [", "Previous tab"),
            ("Ctrl + ]", "Next tab"),
            ("Ctrl + S", "Move to Saved"),
            ("Ctrl + P", "Pin or unpin"),
            ("Ctrl + E", "View and edit"),
            ("Ctrl + ⌫", "Delete"),
            ("Ctrl + ,", "Settings"),
            ("Esc", "Clear search / close"),
        ]

        from clipbar.qt import QGridLayout
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)

        for i, (key, desc) in enumerate(shortcuts):
            key_lbl = QLabel(key)
            key_lbl.setProperty("class", "KeyCap")
            key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(key_lbl, i, 0, Qt.AlignmentFlag.AlignRight)

            desc_lbl = QLabel(desc)
            desc_lbl.setStyleSheet("font-size: 12px; color: #d0d5dd;")
            grid.addWidget(desc_lbl, i, 1)

        layout.addLayout(grid)
        layout.addStretch()


# MARK: - Main Panel

class ClipView(QWidget):
    """Main floating panel window matching ClipView.swift (refined opaque Linux theme)."""

    MARGIN = 10
    PANEL_WIDTH = 400
    PANEL_HEIGHT = 530

    def __init__(
        self,
        store: ClipStore,
        on_paste: Callable[[ClipItem, bool], None],
        on_edit: Callable[[ClipItem], None],
        on_open_settings: Callable[[], None],
        on_close: Callable[[], None],
        on_auto_close: Optional[Callable[[], None]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store
        self.on_paste_callback = on_paste
        self.on_edit_callback = on_edit
        self.on_open_settings_callback = on_open_settings
        self.on_close_callback = on_close
        self.on_auto_close_callback = on_auto_close or on_close

        self._selected_id: Optional[str] = None
        self._modal_open: bool = False
        self._needs_refresh: bool = True
        self._shown_at: float = 0.0
        self._was_activated: bool = False
        self._dragging: bool = False
        self._drag_offset = None
        self._dismissed_update_tag: Optional[str] = None

        self._confirming_clear = False
        self._clear_confirm_timer = QTimer(self)
        self._clear_confirm_timer.setSingleShot(True)
        self._clear_confirm_timer.timeout.connect(self._reset_clear_confirm)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.PANEL_WIDTH + self.MARGIN * 2, self.PANEL_HEIGHT + self.MARGIN * 2)

        self._init_ui()
        self.store.add_listener(self.on_store_updated)
        self.store.add_selection_listener(self._on_selection_changed)
        Updater.shared().add_listener(self._refresh_update_banner)

    def _init_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(self.MARGIN, self.MARGIN, self.MARGIN, self.MARGIN)

        self.container = QFrame()
        self.container.setObjectName("PanelContainer")
        self.container.setStyleSheet(CLIPBAR_QSS)

        shadow = QGraphicsDropShadowEffect(self.container)
        shadow.setBlurRadius(18)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 145))
        self.container.setGraphicsEffect(shadow)

        panel_layout = QVBoxLayout(self.container)
        panel_layout.setContentsMargins(12, 8, 12, 10)
        panel_layout.setSpacing(8)

        # Subtle drag handle pill at top center
        drag_bar = QHBoxLayout()
        drag_bar.setContentsMargins(0, 0, 0, 2)
        drag_bar.addStretch()
        self.drag_pill = QFrame()
        self.drag_pill.setFixedSize(38, 4)
        self.drag_pill.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
        self.drag_pill.setToolTip("Drag to move ClipBar")
        self.drag_pill.setStyleSheet("background: #353f52; border-radius: 2px;")
        drag_bar.addWidget(self.drag_pill)
        drag_bar.addStretch()
        panel_layout.addLayout(drag_bar)

        # 1. Header
        header_layout = QHBoxLayout()
        header_layout.setSpacing(6)

        self.mode_frame = QFrame()
        self.mode_frame.setObjectName("ModeSwitchFrame")
        mode_box = QHBoxLayout(self.mode_frame)
        mode_box.setContentsMargins(2, 2, 2, 2)
        mode_box.setSpacing(2)

        self.btn_history = QPushButton("History")
        self.btn_history.setProperty("class", "ModeButton")
        self.btn_history.setIcon(get_icon("history", "#ffffff"))
        self.btn_history.clicked.connect(lambda: self._set_mode("history"))
        mode_box.addWidget(self.btn_history)

        self.btn_drafts = QPushButton("Drafts")
        self.btn_drafts.setProperty("class", "ModeButton")
        self.btn_drafts.setIcon(get_icon("drafts", "#ffffff"))
        self.btn_drafts.clicked.connect(lambda: self._set_mode("drafts"))
        mode_box.addWidget(self.btn_drafts)

        self.btn_saved = QPushButton("Saved")
        self.btn_saved.setProperty("class", "ModeButton")
        self.btn_saved.setIcon(get_icon("saved", "#ffffff"))
        self.btn_saved.clicked.connect(lambda: self._set_mode("saved"))
        mode_box.addWidget(self.btn_saved)

        header_layout.addWidget(self.mode_frame)

        self.btn_paused = QPushButton("Paused")
        self.btn_paused.setObjectName("PausedButton")
        self.btn_paused.setToolTip("Not recording new copies. Click to resume.")
        self.btn_paused.clicked.connect(self._toggle_pause)
        header_layout.addWidget(self.btn_paused)

        header_layout.addStretch()

        self.btn_add_saved = QPushButton()
        self.btn_add_saved.setProperty("class", "GlassIconButton")
        self.btn_add_saved.setIcon(get_icon("plus", "#ffffff"))
        self.btn_add_saved.setToolTip("Add a saved item")
        self.btn_add_saved.clicked.connect(self._show_add_saved)
        header_layout.addWidget(self.btn_add_saved)

        self.btn_clear_confirm = QPushButton("Clear")
        self.btn_clear_confirm.setObjectName("ClearConfirmButton")
        self.btn_clear_confirm.clicked.connect(self._do_clear)
        header_layout.addWidget(self.btn_clear_confirm)

        self.btn_trash = QPushButton()
        self.btn_trash.setProperty("class", "GlassIconButton")
        self.btn_trash.setIcon(get_icon("trash", "#ffffff"))
        self.btn_trash.clicked.connect(self._toggle_clear_confirm)
        header_layout.addWidget(self.btn_trash)

        self.btn_settings = QPushButton()
        self.btn_settings.setProperty("class", "GlassIconButton")
        self.btn_settings.setIcon(get_icon("gear", "#ffffff"))
        self.btn_settings.setToolTip("Settings (Ctrl+,)")
        self.btn_settings.clicked.connect(self.on_open_settings_callback)
        header_layout.addWidget(self.btn_settings)

        panel_layout.addLayout(header_layout)

        # 2. Search Field
        self.search_frame = QFrame()
        self.search_frame.setObjectName("SearchFrame")
        search_box = QHBoxLayout(self.search_frame)
        search_box.setContentsMargins(8, 4, 8, 4)
        search_box.setSpacing(7)

        search_icon = QLabel()
        search_icon.setPixmap(get_icon("search", "#788294").pixmap(14, 14))
        search_box.addWidget(search_icon)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("SearchInput")
        self.search_input.setPlaceholderText("Search clipboard history")
        self.search_input.textChanged.connect(self._on_search_changed)
        self.search_input.installEventFilter(self)
        search_box.addWidget(self.search_input)

        self.btn_clear_search = QPushButton()
        self.btn_clear_search.setProperty("class", "GlassIconButton")
        self.btn_clear_search.setIcon(get_icon("close", "#8a8e92"))
        self.btn_clear_search.setFixedSize(18, 18)
        self.btn_clear_search.clicked.connect(lambda: self.search_input.setText(""))
        self.btn_clear_search.setVisible(False)
        search_box.addWidget(self.btn_clear_search)

        panel_layout.addWidget(self.search_frame)

        # 3. Filter Bar (History mode)
        self.filter_bar = QWidget()
        filter_layout = QHBoxLayout(self.filter_bar)
        filter_layout.setContentsMargins(2, 0, 2, 0)
        filter_layout.setSpacing(3)

        self.filter_buttons = {}
        for f in Filter:
            btn = QPushButton(f.value)
            btn.setProperty("class", "FilterChip")
            btn.clicked.connect(lambda checked, f_val=f: self._set_filter(f_val))
            filter_layout.addWidget(btn)
            self.filter_buttons[f] = btn

        filter_layout.addStretch()
        panel_layout.addWidget(self.filter_bar)

        # 4. Virtualized List / Empty State Stack (zero lag, zero layout flicker)
        self.body_stack = QStackedLayout()
        self.body_stack.setContentsMargins(0, 0, 0, 0)

        self.list_view = ClipListView(
            store=self.store,
            on_paste=self.on_paste_callback,
            on_edit=self.on_edit_callback,
            on_rename=self._show_rename,
            parent=self.container,
        )
        self.body_stack.addWidget(self.list_view)

        self.empty_lbl = QLabel()
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setWordWrap(True)
        self.empty_lbl.setStyleSheet("color: #788294; font-size: 13px; padding: 24px;")
        self.body_stack.addWidget(self.empty_lbl)

        body_host = QWidget()
        body_host.setStyleSheet("background: transparent;")
        body_host.setLayout(self.body_stack)
        panel_layout.addWidget(body_host, 1)

        # 5. Access Banner (if paste permission / utility is missing)
        self.banner_frame = QFrame()
        self.banner_frame.setStyleSheet(
            "background: #2f2818; border: 1px solid #4d3e1e; border-radius: 9px; padding: 4px 8px;"
        )
        banner_layout = QHBoxLayout(self.banner_frame)
        banner_layout.setContentsMargins(6, 4, 6, 4)
        banner_lbl = QLabel("Install xdotool or wtype to paste into apps. Until then items are copied.")
        banner_lbl.setWordWrap(True)
        banner_lbl.setStyleSheet("color: #fbbf24; font-size: 11px;")
        banner_layout.addWidget(banner_lbl)
        panel_layout.addWidget(self.banner_frame)

        # 5b. Update Available Banner (shown automatically when a newer GitHub release exists)
        self.update_banner = QFrame()
        self.update_banner.setStyleSheet(
            "QFrame { background: #1a2942; border: 1px solid #2b4c7e; border-radius: 9px; }"
        )
        ub_layout = QHBoxLayout(self.update_banner)
        ub_layout.setContentsMargins(10, 5, 6, 5)
        ub_layout.setSpacing(6)

        self.update_banner_lbl = QLabel("Update available")
        self.update_banner_lbl.setStyleSheet("color: #dbeafe; font-size: 11px; font-weight: 600; background: transparent;")
        ub_layout.addWidget(self.update_banner_lbl, 1)

        self.btn_banner_update = QPushButton("Update")
        self.btn_banner_update.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_banner_update.setStyleSheet(
            "QPushButton { background: #2b74e4; color: #ffffff; border: none; border-radius: 6px; padding: 3px 10px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { background: #3b82f6; }"
            "QPushButton:disabled { background: #29436b; color: #94a3b8; }"
        )
        self.btn_banner_update.clicked.connect(lambda: Updater.shared().install_update())
        ub_layout.addWidget(self.btn_banner_update)

        btn_dismiss_update = QPushButton()
        btn_dismiss_update.setProperty("class", "GlassIconButton")
        btn_dismiss_update.setIcon(get_icon("close", "#93c5fd"))
        btn_dismiss_update.setFixedSize(20, 20)
        btn_dismiss_update.clicked.connect(self._dismiss_update_banner)
        ub_layout.addWidget(btn_dismiss_update)

        self.update_banner.setVisible(False)
        panel_layout.addWidget(self.update_banner)

        # Subtle divider above footer
        divider = QFrame()
        divider.setObjectName("FooterDivider")
        panel_layout.addWidget(divider)

        # 6. Footer
        footer_layout = QHBoxLayout()
        footer_layout.setContentsMargins(6, 2, 4, 0)

        self.footer_status = QLabel("0 items")
        self.footer_status.setObjectName("FooterCount")
        footer_layout.addWidget(self.footer_status)

        footer_layout.addStretch()

        self.btn_paste_action = QPushButton()
        self.btn_paste_action.setObjectName("PasteFooterButton")
        paste_layout = QHBoxLayout(self.btn_paste_action)
        paste_layout.setContentsMargins(10, 0, 5, 0)
        paste_layout.setSpacing(6)
        self.paste_label = QLabel("Paste")
        self.paste_label.setObjectName("PasteFooterLabel")
        paste_key = QLabel("↵")
        paste_key.setProperty("class", "KeyCap")
        paste_key.setFixedSize(18, 18)
        paste_key.setAlignment(Qt.AlignmentFlag.AlignCenter)
        paste_layout.addWidget(self.paste_label)
        paste_layout.addWidget(paste_key)
        self.btn_paste_action.setFixedHeight(26)
        self.btn_paste_action.setMinimumWidth(80)
        self.btn_paste_action.clicked.connect(self._on_footer_paste)
        footer_layout.addWidget(self.btn_paste_action)

        self.btn_shortcuts = QPushButton()
        self.btn_shortcuts.setProperty("class", "GlassIconButton")
        self.btn_shortcuts.setIcon(get_icon("keyboard", "#a9b2c0"))
        self.btn_shortcuts.setToolTip("Keyboard shortcuts")
        self.btn_shortcuts.clicked.connect(self._show_shortcuts)
        footer_layout.addWidget(self.btn_shortcuts)

        panel_layout.addLayout(footer_layout)
        root_layout.addWidget(self.container)

        self._update_view()

    # MARK: - Window, Drag & Focus Events

    def focus_search(self) -> None:
        self.search_input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def showEvent(self, event) -> None:
        self._shown_at = time.monotonic()
        self._was_activated = False
        super().showEvent(event)
        if self._needs_refresh:
            self._update_view()

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                self._was_activated = True
            elif (
                self.isVisible()
                and self._was_activated
                and (time.monotonic() - self._shown_at) > 0.30
                and not self._dragging
                and not self._modal_open
                and QApplication.activeModalWidget() is None
                and QApplication.activePopupWidget() is None
            ):
                self.on_auto_close_callback()
        super().changeEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._drag_offset = None
            self.unsetCursor()
            Settings.shared().panel_pos = (self.x(), self.y())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event):
        if obj is self.search_input:
            etype = event.type()
            if etype == QEvent.Type.FocusIn:
                self.search_frame.setProperty("focused", "true")
                self.search_frame.style().unpolish(self.search_frame)
                self.search_frame.style().polish(self.search_frame)
            elif etype == QEvent.Type.FocusOut:
                self.search_frame.setProperty("focused", "false")
                self.search_frame.style().unpolish(self.search_frame)
                self.search_frame.style().polish(self.search_frame)
            elif etype == QEvent.Type.KeyPress:
                key = event.key()
                mods = event.modifiers()
                if key in (
                    Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return,
                    Qt.Key.Key_Enter, Qt.Key.Key_Escape, Qt.Key.Key_Tab, Qt.Key.Key_Backtab,
                ):
                    self.keyPressEvent(event)
                    return True
                if mods & Qt.KeyboardModifier.ControlModifier and (
                    Qt.Key.Key_1 <= key <= Qt.Key.Key_9
                    or key in (
                        Qt.Key.Key_BracketLeft, Qt.Key.Key_BracketRight,
                        Qt.Key.Key_S, Qt.Key.Key_P, Qt.Key.Key_E,
                        Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_Comma,
                    )
                ):
                    self.keyPressEvent(event)
                    return True
        return super().eventFilter(obj, event)

    # MARK: - State Management

    def _set_mode(self, mode: str):
        self._confirming_clear = False
        self._clear_confirm_timer.stop()
        self.search_input.blockSignals(True)
        self.search_input.setText("")
        self.search_input.blockSignals(False)
        self.btn_clear_search.setVisible(False)
        self.store.set_mode(mode)
        self.list_view.scrollToTop()

    def _set_filter(self, f: Filter):
        self.store.set_filter(f)
        self.list_view.scrollToTop()

    def _toggle_pause(self):
        self.store.paused = not self.store.paused
        self._update_view()

    def _toggle_clear_confirm(self):
        self._confirming_clear = not self._confirming_clear
        if self._confirming_clear:
            self._clear_confirm_timer.start(3000)
        else:
            self._clear_confirm_timer.stop()
        self._update_header_controls()

    def _reset_clear_confirm(self):
        self._confirming_clear = False
        self._update_header_controls()

    def _do_clear(self):
        if self.store.mode == "drafts":
            self.store.clear_drafts()
        else:
            self.store.clear(including_pinned=False)
        self._reset_clear_confirm()

    def _on_search_changed(self, text: str):
        self.btn_clear_search.setVisible(bool(text))
        self.store.set_query(text)
        self.list_view.scrollToTop()

    def _run_modal(self, dlg: QDialog):
        self._modal_open = True
        try:
            dlg.exec()
        finally:
            self._modal_open = False

    def _show_add_saved(self):
        self._run_modal(SavedItemDialog(on_add=self.store.add_saved, parent=self))

    def _show_rename(self, item: ClipItem):
        self._run_modal(
            RenameDialog(
                current_title=item.title or "",
                on_save=lambda t: self.store.rename_saved(item.id, t),
                parent=self,
            )
        )

    def _show_shortcuts(self):
        self._run_modal(ShortcutsDialog(self))

    def _on_footer_paste(self):
        item = self.store.selected_item
        if item:
            self.on_paste_callback(item, True)

    def on_store_updated(self):
        if not self.isVisible():
            self._needs_refresh = True
            return
        self._update_view()

    def _on_selection_changed(self, new_id: Optional[str]):
        old_id = self._selected_id
        if old_id == new_id:
            return
        self._selected_id = new_id
        self.list_view.refresh_selection(old_id, new_id)

    def _dismiss_update_banner(self):
        rel = Updater.shared().available
        if rel:
            self._dismissed_update_tag = rel.tag
        self.update_banner.setVisible(False)

    def _refresh_update_banner(self):
        updater = Updater.shared()
        rel = updater.available
        if not rel or rel.tag == self._dismissed_update_tag:
            self.update_banner.setVisible(False)
            return
        if updater.state == "updating":
            self.update_banner_lbl.setText(updater.status or f"Updating to v{rel.version}…")
            self.btn_banner_update.setText("Updating…")
            self.btn_banner_update.setEnabled(False)
        else:
            self.update_banner_lbl.setText(f"Update available: v{rel.version}")
            self.btn_banner_update.setText("Update")
            self.btn_banner_update.setEnabled(True)
        self.update_banner.setVisible(True)

    def _update_header_controls(self):
        showing_saved = self.store.mode == "saved"
        self.btn_add_saved.setVisible(showing_saved)
        self.btn_trash.setVisible(not showing_saved)
        self.btn_clear_confirm.setVisible(not showing_saved and self._confirming_clear)
        self.btn_trash.setIcon(get_icon("close" if self._confirming_clear else "trash", "#ffffff"))

    def _update_view(self):
        self._needs_refresh = False
        settings = Settings.shared()

        if self.search_input.text() != self.store.query:
            self.search_input.blockSignals(True)
            self.search_input.setText(self.store.query)
            self.search_input.blockSignals(False)
            self.btn_clear_search.setVisible(bool(self.store.query))

        # Mode buttons active state
        self.btn_history.setProperty("active", "true" if self.store.mode == "history" else "false")
        self.btn_drafts.setProperty("active", "true" if self.store.mode == "drafts" else "false")
        self.btn_saved.setProperty("active", "true" if self.store.mode == "saved" else "false")
        self.btn_drafts.setVisible(settings.drafts_enabled)

        for btn in (self.btn_history, self.btn_drafts, self.btn_saved):
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        self.btn_paused.setVisible(self.store.paused)
        showing_saved = self.store.mode == "saved"
        self._update_header_controls()

        if showing_saved:
            self.search_input.setPlaceholderText("Search saved items")
        elif self.store.mode == "drafts":
            self.search_input.setPlaceholderText("Search drafts")
        else:
            self.search_input.setPlaceholderText("Search clipboard history")

        self.filter_bar.setVisible(self.store.mode == "history")
        for f, btn in self.filter_buttons.items():
            btn.setProperty("active", "true" if self.store.filter == f else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        self.banner_frame.setVisible(settings.auto_paste and not Clipboard.can_paste())
        self._refresh_update_banner()

        # Instant virtualized list update
        self._render_rows()

        # Footer
        if self.store.toast:
            self.footer_status.setText(f"✓  {self.store.toast}")
            self.footer_status.setStyleSheet("color: #4ade80; font-size: 11px; font-weight: 600;")
        else:
            total = (
                len(self.store.saved) if showing_saved
                else (len(self.store.drafts) if self.store.mode == "drafts" else len(self.store.items))
            )
            shown = len(self.store.visible)
            if shown != total:
                self.footer_status.setText(f"{shown} of {total}")
            elif self.store.mode == "drafts":
                self.footer_status.setText(f"{total} draft" if total == 1 else f"{total} drafts")
            else:
                self.footer_status.setText(f"{total} item" if total == 1 else f"{total} items")
            self.footer_status.setStyleSheet("color: #7d8798; font-size: 11px; font-weight: 500;")

        self.paste_label.setText("Paste" if settings.auto_paste else "Copy")

    def clear_rendered_rows(self):
        """No-op kept for backward compatibility; QListView virtualizes rows automatically."""
        pass

    def _render_rows(self):
        items = self.store.visible
        self.list_view._hover_row = -1
        self.list_view._hover_action = None
        self._selected_id = self.store.selection

        if not items:
            self.list_view.list_model.set_items([], self.store.mode, self.store.filter)
            if self.store.query:
                self.empty_lbl.setText(f"No matches for “{self.store.query}”")
            elif self.store.mode == "saved":
                self.empty_lbl.setText("No saved items\n\nKeep things you paste again and again,\nlike a card number or student ID.")
            elif self.store.mode == "drafts":
                self.empty_lbl.setText("No drafts\n\nLonger text you type in other apps is kept here\nfor a while, in case it gets lost.")
            else:
                self.empty_lbl.setText(f"{self.store.filter.empty_info[0]}\n\nCopy something and it will show up here.")
            self.body_stack.setCurrentWidget(self.empty_lbl)
            return

        self.list_view.list_model.set_items(items, self.store.mode, self.store.filter)
        self.body_stack.setCurrentWidget(self.list_view)

    # MARK: - Key Events

    def keyPressEvent(self, event):
        key = event.key()
        modifiers = event.modifiers()

        if modifiers & Qt.KeyboardModifier.ControlModifier and Qt.Key.Key_1 <= key <= Qt.Key.Key_9:
            idx = key - Qt.Key.Key_1
            if idx < len(self.store.visible):
                self.on_paste_callback(self.store.visible[idx], True)
                return

        if key == Qt.Key.Key_Up:
            self.store.move_selection(-1)
            return
        elif key == Qt.Key.Key_Down:
            self.store.move_selection(1)
            return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.store.selected_item:
                direct = not bool(modifiers & Qt.KeyboardModifier.AltModifier)
                self.on_paste_callback(self.store.selected_item, direct)
            return
        elif key == Qt.Key.Key_Escape:
            if self.search_input.text():
                self.search_input.setText("")
            else:
                self.on_close_callback()
            return
        elif key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and self.store.mode == "history":
            delta = -1 if key == Qt.Key.Key_Backtab or modifiers & Qt.KeyboardModifier.ShiftModifier else 1
            self.store.cycle_filter(delta)
            return
        elif modifiers & Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_BracketLeft:
                self._switch_mode_delta(-1)
                return
            elif key == Qt.Key.Key_BracketRight:
                self._switch_mode_delta(1)
                return
            elif key == Qt.Key.Key_S and self.store.mode != "saved":
                if self.store.selected_item:
                    self.store.save_item(self.store.selected_item)
                return
            elif key == Qt.Key.Key_P and self.store.mode == "history":
                if self.store.selected_item:
                    self.store.toggle_pin(self.store.selected_item)
                return
            elif key == Qt.Key.Key_E:
                if self.store.selected_item:
                    self.on_edit_callback(self.store.selected_item)
                return
            elif key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
                if self.store.selected_item:
                    self.store.remove(self.store.selected_item)
                return
            elif key == Qt.Key.Key_Comma:
                self.on_open_settings_callback()
                return

        super().keyPressEvent(event)

    def _switch_mode_delta(self, delta: int):
        modes = ["history", "drafts", "saved"] if Settings.shared().drafts_enabled else ["history", "saved"]
        curr = modes.index(self.store.mode) if self.store.mode in modes else 0
        new_mode = modes[max(0, min(len(modes) - 1, curr + delta))]
        self._set_mode(new_mode)
