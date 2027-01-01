"""Main application window: menus, toolbar, and wiring between widgets."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, QSettings, QSize, Qt, QTimer
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .constants import APP_NAME, APP_ORG, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from .core.convert import pil_to_qpixmap
from .core.image_document import ANIMATED_SAVE_FORMATS, ImageDocument
from .core.image_ops import load_with_orientation
from .dialogs.autostack_dialog import AutoStackDialog
from .dialogs.batch_dialog import BatchDialog
from .workers.batch_journal import undo_journal
from .dialogs.stitch_dialog import StitchDialog
from .dialogs.triage_dialog import run_photo_triage
from .workers.triage_journal import TRIAGE_JOURNAL_SETTINGS_KEY, undo_triage_journal
from .models.file_model import FolderNavigator
from .widgets.adjustments_panel import AdjustmentsPanel
from .widgets.compare_panel import NEXT as COMPARE_NEXT
from .widgets.compare_panel import PREV as COMPARE_PREV
from .widgets.compare_panel import ComparePanel
from .widgets.gif_transport import GifTransportBar
from .widgets.image_view import ImageView
from .widgets.thumbnail_panel import ThumbnailPanel
from .widgets.video_view import MULTIMEDIA_AVAILABLE, VideoView

# Pillow reports some GIFs with duration=0 ("as fast as possible"); replaying
# those at the UI timer's natural speed would busy-loop the event loop, so
# playback is floored at this interval regardless of the encoded duration.
GIF_MIN_FRAME_MS = 20

try:
    from send2trash import send2trash
except Exception:  # pragma: no cover - optional dependency
    send2trash = None

SAVE_EXTENSIONS = {
    "JPEG (*.jpg *.jpeg)": ".jpg",
    "PNG (*.png)": ".png",
    "BMP (*.bmp)": ".bmp",
    "TIFF (*.tif *.tiff)": ".tif",
    "WEBP (*.webp)": ".webp",
    "GIF (*.gif)": ".gif",
}
SAVE_FILTERS = ";;".join(SAVE_EXTENSIONS)
SLIDESHOW_INTERVALS = {"2 seconds": 2, "3 seconds": 3, "5 seconds": 5, "10 seconds": 10}

# The app previously carried no stylesheet at all, so toolbar buttons,
# dialog buttons and the thumbnail strip gave no visual feedback on hover or
# click - clicking a hair off a small icon looked exactly like clicking
# nothing. `palette()` roles keep this adaptive to the user's light/dark
# theme instead of hardcoding colors.
APP_STYLESHEET = """
QToolButton, QPushButton {
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 4px;
}
QToolBar QToolButton {
    /* Several toolbar actions (Rotate, Flip, Crop, Adjustments, Slideshow,
       Fullscreen, Batch, Join) have no icon, only text, so Qt sized them
       shorter than their icon-only neighbors. That left uneven vertical
       hit-zones across the same toolbar row - clicking near the top/bottom
       of a text button, at a height that lands fine on an icon button right
       next to it, missed. Force every toolbar button to the icon buttons'
       height so the whole row is a uniform, predictable target. */
    min-height: 22px;
}
QToolButton:hover, QPushButton:hover {
    background-color: palette(midlight);
    border: 1px solid palette(mid);
}
QToolButton:pressed, QPushButton:pressed {
    background-color: palette(mid);
}
QToolButton:checked {
    background-color: palette(highlight);
    border: 1px solid palette(highlight);
}
QListWidget::item {
    border-radius: 4px;
}
QListWidget::item:hover {
    background-color: palette(midlight);
}
QListWidget::item:selected {
    background-color: palette(highlight);
    color: palette(highlighted-text);
}
"""


LAST_BATCH_JOURNAL_KEY = "batch/last_journal"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)

        self.settings = QSettings(APP_ORG, APP_NAME)
        self.navigator = FolderNavigator()
        self.document: ImageDocument | None = None
        self.is_video = False
        self._suspend_thumb_sync = False
        self._opening_media = False

        self.slideshow_timer = QTimer(self)
        self.slideshow_timer.timeout.connect(self._slideshow_step)
        self.slideshow_interval_s = 3

        self.gif_timer = QTimer(self)
        self.gif_timer.setSingleShot(True)
        self.gif_timer.timeout.connect(self._gif_advance_frame)
        self._gif_playing = False

        # Onion-skin / blink comparison against the previous/next file in
        # the folder - see widgets/compare_panel.py.
        self.compare_mode = "off"  # "off" | "onion" | "blink"
        self.compare_direction = COMPARE_PREV
        self._blink_showing_reference = False
        self.blink_timer = QTimer(self)
        self.blink_timer.timeout.connect(self._blink_tick)

        # Adjustment sliders emit valueChanged continuously while dragging,
        # each of which redoes the full-resolution PIL pass; recomputing on
        # every tick makes dragging visibly lag on large photos. Coalesce
        # bursts into one refresh roughly every frame instead.
        self._adjust_refresh_timer = QTimer(self)
        self._adjust_refresh_timer.setSingleShot(True)
        # recenter=False: this refresh is a live preview of the same image
        # (brightness/contrast/... while dragging), not a new photo, so the
        # view shouldn't hop back to center on every tick - that would undo
        # any panning the user did to check a specific part of the image.
        self._adjust_refresh_timer.timeout.connect(lambda: self.refresh_view(recenter=False))

        self._build_central_widgets()
        self._build_docks()
        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_statusbar()
        self._update_actions_enabled()

        # restoreGeometry() also reapplies a maximized/fullscreen state, so
        # this is what makes the window reliably reopen the way it was left
        # instead of always landing back at a fixed size.
        geometry = self.settings.value("window_geometry")
        if not (geometry and self.restoreGeometry(geometry)):
            self.resize(1280, 820)

        # Changing dock sizes (resizeDocks/restoreState) before the window is
        # ever shown leaves QListWidget's item-layout cache computed against
        # a stale viewport: the thumbnail grid ends up with items squashed
        # into ~14px-tall slivers that never recover, even though the dock
        # itself ends up the right width. Deferring this past the first show
        # avoids that - same reasoning as the initial-folder-load deferral
        # below, just for a different Qt layout quirk.
        QTimer.singleShot(0, self._restore_dock_layout)

    def _restore_dock_layout(self) -> None:
        # Dock/toolbar layout (sizes, floating, docked area) was never saved,
        # so the browser panel always fell back to Qt's default width - just
        # wide enough for a single thumbnail column, which looked broken.
        # Restore whatever the user last dragged it to, or give it a
        # sensible multi-column width on first run.
        state = self.settings.value("window_state")
        if not (state and self.restoreState(state)):
            self.resizeDocks([self.browser_dock], [260], Qt.Orientation.Horizontal)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_central_widgets(self) -> None:
        self.image_view = ImageView()
        self.image_view.zoomChanged.connect(self._on_zoom_changed)
        self.image_view.cropCommitted.connect(self._on_crop_committed)
        self.image_view.cropRectChanged.connect(self._on_crop_rect_changed)
        self.image_view.quadCropCommitted.connect(self._on_quad_crop_committed)

        self.video_view = VideoView()
        if MULTIMEDIA_AVAILABLE:
            self.video_view.playbackError.connect(
                lambda msg: self.statusBar().showMessage(f"Playback error: {msg}", 5000)
            )

        self.stack = QStackedWidget()
        self.stack.addWidget(self.image_view)
        self.stack.addWidget(self.video_view)

        self.gif_bar = GifTransportBar()
        self.gif_bar.playToggled.connect(self._on_gif_play_toggled)
        self.gif_bar.frameChanged.connect(self._on_gif_frame_changed)
        self.gif_bar.hide()

        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self.stack, stretch=1)
        central_layout.addWidget(self.gif_bar)
        self.setCentralWidget(central)

    def _build_docks(self) -> None:
        self.thumbnail_panel = ThumbnailPanel()
        self.thumbnail_panel.fileActivated.connect(self._on_thumbnail_activated)
        self.thumbnail_panel.currentFileChanged.connect(self._on_thumbnail_current_changed)

        self.browser_dock = QDockWidget("Browser", self)
        self.browser_dock.setObjectName("browser_dock")
        self.browser_dock.setWidget(self.thumbnail_panel)
        self.browser_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        # No float button: it's a tiny, easy to hit by accident, and popping
        # this panel into its own window isn't something this app needs to
        # support. Still movable between the left/right dock areas and
        # closable via the View menu's toggle action.
        self.browser_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.browser_dock)

        self.adjustments_panel = AdjustmentsPanel()
        self.adjustments_panel.adjustmentChanged.connect(self._on_adjustment_changed)
        self.adjustments_panel.applyRequested.connect(self._on_adjustments_apply)
        self.adjustments_panel.resetRequested.connect(self._on_adjustments_reset)
        self.adjustments_panel.cancelRequested.connect(self._on_adjustments_cancel)

        self.adjust_dock = QDockWidget("Adjustments", self)
        self.adjust_dock.setObjectName("adjust_dock")
        self.adjust_dock.setWidget(self.adjustments_panel)
        self.adjust_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.adjust_dock)
        self.adjust_dock.hide()
        self.adjust_dock.visibilityChanged.connect(self._on_adjust_dock_visibility)

        self.compare_panel = ComparePanel(show_direction=True)
        self.compare_panel.onionToggled.connect(self._on_onion_toggled)
        self.compare_panel.opacityChanged.connect(self._on_compare_opacity_changed)
        self.compare_panel.blinkToggled.connect(self._on_blink_toggled)
        self.compare_panel.intervalChanged.connect(self._on_blink_interval_changed)
        self.compare_panel.directionChanged.connect(self._on_compare_direction_changed)

        self.compare_dock = QDockWidget("Compare (Onion Skin / Blink)", self)
        self.compare_dock.setObjectName("compare_dock")
        self.compare_dock.setWidget(self.compare_panel)
        self.compare_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.compare_dock)
        self.compare_dock.hide()

    def _icon(self, standard) -> QIcon:
        return self.style().standardIcon(standard)

    def _zoom_icon(self, zoom_in: bool) -> QIcon:
        """A small magnifying-glass icon with a +/- in the lens.

        QStyle's standard icon set has no zoom glyphs, and the previous code
        reused the generic up/down arrow icons for Zoom In/Out - those read
        as scroll/navigation arrows, not zoom, which is exactly the kind of
        "wrong icon" that makes a toolbar hard to trust at a glance.
        """
        size = 22
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().color(self.foregroundRole()), 1.6))
        lens = QRectF(2.5, 2.5, 12, 12)
        painter.drawEllipse(lens)
        painter.drawLine(QPointF(11.8, 11.8), QPointF(19, 19))
        cx, cy = lens.center().x(), lens.center().y()
        painter.drawLine(QPointF(cx - 3, cy), QPointF(cx + 3, cy))
        if zoom_in:
            painter.drawLine(QPointF(cx, cy - 3), QPointF(cx, cy + 3))
        painter.end()
        return QIcon(pixmap)

    def _nav_icon(self, forward: bool) -> QIcon:
        """A single filled triangle for Previous/Next.

        Distinct in outline from the curved Undo/Redo arrows below so the
        two pairs (which used to both be "arrow" glyphs, one single, one
        double-chevron) can't be mistaken for each other at a glance.
        """
        size = 22
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(self.palette().color(self.foregroundRole())))
        if forward:
            points = [QPointF(7, 4), QPointF(17, 11), QPointF(7, 18)]
        else:
            points = [QPointF(15, 4), QPointF(5, 11), QPointF(15, 18)]
        painter.drawPolygon(QPolygonF(points))
        painter.end()
        return QIcon(pixmap)

    def _undo_redo_icon(self, redo: bool) -> QIcon:
        """A curved "U-turn" arrow for Undo/Redo.

        The platform's stock back/forward arrow icons (QStyle SP_ArrowBack/
        SP_ArrowForward) are drawn in a fixed dark color by Qt's fallback
        style rather than the active palette, so on a dark toolbar they can
        render as black-on-black and effectively disappear - and their
        straight-arrow shape looks too much like the Previous/Next icons
        above. This is palette-colored and a different shape entirely.
        """
        size = 22
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if redo:
            painter.translate(size, 0)
            painter.scale(-1, 1)
        color = self.palette().color(self.foregroundRole())
        pen = QPen(color, 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        arc_rect = QRectF(4, 5, 13, 13)
        # Qt angles are in 1/16ths of a degree, counterclockwise from 3 o'clock.
        painter.drawArc(arc_rect, 0, 300 * 16)
        tip = QPointF(arc_rect.center().x() + arc_rect.width() / 2, arc_rect.center().y())
        painter.drawLine(tip, QPointF(tip.x() - 1, tip.y() - 5))
        painter.drawLine(tip, QPointF(tip.x() + 5, tip.y() - 1))
        painter.end()
        return QIcon(pixmap)

    def _auto_adjust_icon(self) -> QIcon:
        """A small magic-wand-with-sparkles glyph for the one-click Auto
        Adjust action, so it reads as "automatic" rather than blending into
        the manual crop/rotate/adjustments cluster next to it."""
        size = 22
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self.palette().color(self.foregroundRole())

        pen = QPen(color, 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(4, 18), QPointF(13, 9))

        def sparkle(cx: float, cy: float, r: float, width: float) -> None:
            pen = QPen(color, width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - r, cy), QPointF(cx + r, cy))
            painter.drawLine(QPointF(cx, cy - r), QPointF(cx, cy + r))

        sparkle(16.5, 6, 3.4, 1.5)
        sparkle(20, 13, 1.7, 1.2)
        sparkle(6, 4.5, 1.7, 1.2)
        painter.end()
        return QIcon(pixmap)

    def _build_actions(self) -> None:
        style = QStyle.StandardPixmap

        self.act_open_file = QAction(self._icon(style.SP_FileIcon), "Open File...", self)
        self.act_open_file.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open_file.triggered.connect(self.open_file_dialog)

        self.act_open_folder = QAction(self._icon(style.SP_DirOpenIcon), "Open Folder...", self)
        self.act_open_folder.setShortcut("Ctrl+Shift+O")
        self.act_open_folder.triggered.connect(self.open_folder_dialog)

        self.act_save = QAction(self._icon(style.SP_DialogSaveButton), "Save", self)
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)
        self.act_save.triggered.connect(self.save_current)

        self.act_save_as = QAction("Save As...", self)
        self.act_save_as.setShortcut("Ctrl+Shift+S")
        self.act_save_as.triggered.connect(self.save_current_as)

        self.act_revert = QAction("Revert to Original", self)
        self.act_revert.triggered.connect(self.revert_current)

        self.act_rename = QAction("Rename...", self)
        self.act_rename.setShortcut("F2")
        self.act_rename.triggered.connect(self.rename_current)

        self.act_delete = QAction(self._icon(style.SP_TrashIcon), "Delete File...", self)
        self.act_delete.setShortcut(QKeySequence.StandardKey.Delete)
        self.act_delete.triggered.connect(self.delete_current)

        self.act_exit = QAction("Exit", self)
        self.act_exit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_exit.triggered.connect(self.close)

        self.act_undo = QAction(self._undo_redo_icon(redo=False), "Undo", self)
        self.act_undo.setShortcut(QKeySequence.StandardKey.Undo)
        self.act_undo.triggered.connect(self.undo)

        self.act_redo = QAction(self._undo_redo_icon(redo=True), "Redo", self)
        self.act_redo.setShortcut(QKeySequence.StandardKey.Redo)
        self.act_redo.triggered.connect(self.redo)

        self.act_rotate_left = QAction("Rotate Left", self)
        self.act_rotate_left.setShortcut("Ctrl+L")
        self.act_rotate_left.triggered.connect(lambda: self.rotate(clockwise=False))

        self.act_rotate_right = QAction("Rotate Right", self)
        self.act_rotate_right.setShortcut("Ctrl+R")
        self.act_rotate_right.triggered.connect(lambda: self.rotate(clockwise=True))

        self.act_flip_h = QAction("Flip Horizontal", self)
        self.act_flip_h.setShortcut("H")
        self.act_flip_h.triggered.connect(self.flip_horizontal)

        self.act_flip_v = QAction("Flip Vertical", self)
        self.act_flip_v.setShortcut("V")
        self.act_flip_v.triggered.connect(self.flip_vertical)

        self.act_crop = QAction("Crop", self)
        self.act_crop.setShortcut("C")
        self.act_crop.setCheckable(True)
        self.act_crop.triggered.connect(self.toggle_crop)

        self.act_crop_apply = QAction("Apply Crop", self)
        self.act_crop_apply.setShortcut("Return")
        self.act_crop_apply.triggered.connect(self.image_view.commit_crop)
        self.act_crop_apply.setEnabled(False)

        self.act_crop_cancel = QAction("Cancel Crop", self)
        self.act_crop_cancel.setShortcut("Escape")
        self.act_crop_cancel.triggered.connect(self.cancel_crop)
        self.act_crop_cancel.setEnabled(False)

        self.act_quad_crop = QAction("Perspective Crop (Document)", self)
        self.act_quad_crop.setShortcut("Shift+C")
        self.act_quad_crop.setCheckable(True)
        self.act_quad_crop.triggered.connect(self.toggle_quad_crop)

        self.act_quad_crop_apply = QAction("Apply Perspective Crop", self)
        self.act_quad_crop_apply.setShortcut("Shift+Return")
        self.act_quad_crop_apply.triggered.connect(self.image_view.commit_quad_crop)
        self.act_quad_crop_apply.setEnabled(False)

        self.act_quad_crop_cancel = QAction("Cancel Perspective Crop", self)
        self.act_quad_crop_cancel.setShortcut("Escape")
        self.act_quad_crop_cancel.triggered.connect(self.cancel_quad_crop)
        self.act_quad_crop_cancel.setEnabled(False)

        self.act_adjustments = QAction("Adjustments...", self)
        self.act_adjustments.setShortcut("Ctrl+U")
        self.act_adjustments.setCheckable(True)
        self.act_adjustments.triggered.connect(self.toggle_adjustments)

        self.act_auto_adjust = QAction(self._auto_adjust_icon(), "Auto Adjust", self)
        self.act_auto_adjust.setShortcut("Ctrl+Shift+A")
        self.act_auto_adjust.triggered.connect(self.auto_adjust)

        self.act_zoom_in = QAction(self._zoom_icon(zoom_in=True), "Zoom In", self)
        self.act_zoom_in.setShortcut(QKeySequence.StandardKey.ZoomIn)
        self.act_zoom_in.triggered.connect(self.image_view.zoom_in)

        self.act_zoom_out = QAction(self._zoom_icon(zoom_in=False), "Zoom Out", self)
        self.act_zoom_out.setShortcut(QKeySequence.StandardKey.ZoomOut)
        self.act_zoom_out.triggered.connect(self.image_view.zoom_out)

        self.act_zoom_fit = QAction("Fit to Window", self)
        self.act_zoom_fit.setShortcut("Ctrl+0")
        self.act_zoom_fit.triggered.connect(self.image_view.fit_to_window)

        self.act_zoom_100 = QAction("Actual Size (100%)", self)
        self.act_zoom_100.setShortcut("Ctrl+1")
        self.act_zoom_100.triggered.connect(self.image_view.reset_zoom)

        self.act_fullscreen = QAction("Fullscreen", self)
        self.act_fullscreen.setShortcut("F11")
        self.act_fullscreen.setCheckable(True)
        self.act_fullscreen.triggered.connect(self.toggle_fullscreen)

        self.act_toggle_browser = self.browser_dock.toggleViewAction()
        self.act_toggle_browser.setText("Browser Panel")

        self.act_toggle_compare = self.compare_dock.toggleViewAction()
        self.act_toggle_compare.setText("Compare Panel (Onion Skin / Blink)")

        self.act_onion_skin = QAction("Onion Skin", self, checkable=True)
        self.act_onion_skin.setShortcut("O")
        self.act_onion_skin.setToolTip("Overlay the previous/next file at partial opacity")
        self.act_onion_skin.toggled.connect(self.compare_panel.set_onion_checked)

        self.act_blink_mode = QAction("Blink Mode", self, checkable=True)
        self.act_blink_mode.setShortcut("B")
        self.act_blink_mode.setToolTip("Flip between this file and the previous/next one on a timer")
        self.act_blink_mode.toggled.connect(self.compare_panel.set_blink_checked)

        self.act_slideshow = QAction("Start Slideshow", self)
        self.act_slideshow.setShortcut("F5")
        self.act_slideshow.setCheckable(True)
        self.act_slideshow.triggered.connect(self.toggle_slideshow)

        self.act_prev = QAction(self._nav_icon(forward=False), "Previous", self)
        self.act_prev.setShortcut("Left")
        self.act_prev.triggered.connect(self.go_previous)

        self.act_next = QAction(self._nav_icon(forward=True), "Next", self)
        self.act_next.setShortcut("Right")
        self.act_next.triggered.connect(self.go_next)

        self.act_batch = QAction("Batch Rename && Edit...", self)
        self.act_batch.setShortcut("Ctrl+B")
        self.act_batch.triggered.connect(self.open_batch_dialog)

        self.act_undo_batch = QAction("Undo Last Batch...", self)
        self.act_undo_batch.triggered.connect(self.undo_last_batch)

        self.act_undo_triage = QAction("Undo Last Triage...", self)
        self.act_undo_triage.triggered.connect(self.undo_last_triage)

        self.act_keep_metadata = QAction("Keep Metadata on Save", self, checkable=True)
        self.act_keep_metadata.setToolTip("Keep EXIF and the ICC colour profile when saving (orientation is reset)")
        self.act_keep_metadata.setChecked(self.settings.value("save/keep_metadata", True, type=bool))
        self.act_keep_metadata.toggled.connect(self._set_keep_metadata)

        self.act_stitch = QAction("Join Images...", self)
        self.act_stitch.setShortcut("Ctrl+J")
        self.act_stitch.triggered.connect(self.open_stitch_dialog)

        self.act_triage = QAction("Photo Triage (Keep / Favourite / Trash)...", self)
        self.act_triage.setShortcut("Ctrl+Shift+K")
        self.act_triage.triggered.connect(self.open_triage_dialog)

        self.act_autostack = QAction("Auto-Stack (Smart Stitch)...", self)
        self.act_autostack.setShortcut("Ctrl+Shift+J")
        self.act_autostack.triggered.connect(self.open_autostack_dialog)

        self.act_about = QAction("About", self)
        self.act_about.triggered.connect(self.show_about)

        self.slideshow_interval_actions = QActionGroup(self)
        self.slideshow_interval_actions.setExclusive(True)

    def _build_menus(self) -> None:
        menubar = self.menuBar()

        file_menu = menubar.addMenu("&File")
        file_menu.addAction(self.act_open_file)
        file_menu.addAction(self.act_open_folder)
        file_menu.addSeparator()
        file_menu.addAction(self.act_save)
        file_menu.addAction(self.act_save_as)
        file_menu.addAction(self.act_revert)
        file_menu.addAction(self.act_keep_metadata)
        file_menu.addSeparator()
        file_menu.addAction(self.act_rename)
        file_menu.addAction(self.act_delete)
        file_menu.addSeparator()
        file_menu.addAction(self.act_exit)

        edit_menu = menubar.addMenu("&Edit")
        edit_menu.addAction(self.act_undo)
        edit_menu.addAction(self.act_redo)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_rotate_left)
        edit_menu.addAction(self.act_rotate_right)
        edit_menu.addAction(self.act_flip_h)
        edit_menu.addAction(self.act_flip_v)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_crop)
        edit_menu.addAction(self.act_crop_apply)
        edit_menu.addAction(self.act_crop_cancel)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_quad_crop)
        edit_menu.addAction(self.act_quad_crop_apply)
        edit_menu.addAction(self.act_quad_crop_cancel)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_adjustments)
        edit_menu.addAction(self.act_auto_adjust)

        view_menu = menubar.addMenu("&View")
        view_menu.addAction(self.act_zoom_in)
        view_menu.addAction(self.act_zoom_out)
        view_menu.addAction(self.act_zoom_fit)
        view_menu.addAction(self.act_zoom_100)
        view_menu.addSeparator()
        view_menu.addAction(self.act_fullscreen)
        view_menu.addAction(self.act_toggle_browser)
        view_menu.addSeparator()
        view_menu.addAction(self.act_onion_skin)
        view_menu.addAction(self.act_blink_mode)
        view_menu.addAction(self.act_toggle_compare)
        view_menu.addSeparator()
        slideshow_menu = view_menu.addMenu("Slideshow Interval")
        for label, seconds in SLIDESHOW_INTERVALS.items():
            action = QAction(label, self, checkable=True)
            action.setChecked(seconds == self.slideshow_interval_s)
            action.triggered.connect(lambda _checked, s=seconds: self._set_slideshow_interval(s))
            self.slideshow_interval_actions.addAction(action)
            slideshow_menu.addAction(action)
        view_menu.addAction(self.act_slideshow)

        nav_menu = menubar.addMenu("&Navigate")
        nav_menu.addAction(self.act_prev)
        nav_menu.addAction(self.act_next)

        tools_menu = menubar.addMenu("&Tools")
        tools_menu.addAction(self.act_batch)
        tools_menu.addAction(self.act_undo_batch)
        tools_menu.addAction(self.act_undo_triage)
        tools_menu.addAction(self.act_stitch)
        tools_menu.addAction(self.act_autostack)
        tools_menu.addAction(self.act_triage)

        help_menu = menubar.addMenu("&Help")
        help_menu.addAction(self.act_about)

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main Toolbar", self)
        toolbar.setObjectName("main_toolbar")
        toolbar.setIconSize(QSize(22, 22))
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        for action in (
            self.act_open_file,
            self.act_open_folder,
            self.act_save,
        ):
            toolbar.addAction(action)
        toolbar.addSeparator()
        for action in (self.act_prev, self.act_next):
            toolbar.addAction(action)
        toolbar.addSeparator()
        for action in (self.act_undo, self.act_redo):
            toolbar.addAction(action)
        toolbar.addSeparator()
        for action in (self.act_rotate_left, self.act_rotate_right, self.act_flip_h, self.act_flip_v, self.act_crop, self.act_quad_crop):
            toolbar.addAction(action)
        toolbar.addSeparator()
        for action in (self.act_zoom_out, self.act_zoom_fit, self.act_zoom_in):
            toolbar.addAction(action)
        toolbar.addSeparator()
        toolbar.addAction(self.act_adjustments)
        toolbar.addAction(self.act_auto_adjust)
        toolbar.addAction(self.act_onion_skin)
        toolbar.addAction(self.act_blink_mode)
        toolbar.addAction(self.act_slideshow)
        toolbar.addAction(self.act_fullscreen)
        toolbar.addSeparator()
        toolbar.addAction(self.act_batch)
        toolbar.addAction(self.act_stitch)

    def _build_statusbar(self) -> None:
        bar = QStatusBar()
        self.setStatusBar(bar)
        self.path_label = QLabel("No file open")
        self.size_label = QLabel("")
        self.zoom_label = QLabel("")
        bar.addWidget(self.path_label, stretch=1)
        bar.addPermanentWidget(self.size_label)
        bar.addPermanentWidget(self.zoom_label)

    # ------------------------------------------------------------------
    # Opening files / folders
    # ------------------------------------------------------------------
    def open_file_dialog(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(IMAGE_EXTENSIONS | VIDEO_EXTENSIONS))
        path, _ = QFileDialog.getOpenFileName(self, "Open File", "", f"Media Files ({exts})")
        if path:
            self.open_folder(str(Path(path).parent), select_path=path)

    def open_folder_dialog(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Open Folder")
        if folder:
            self.open_folder(folder)

    def open_folder(self, folder: str, select_path: str | None = None) -> None:
        if not self._confirm_discard_if_dirty():
            return
        self.navigator.set_folder(folder, select_path=select_path)
        self.thumbnail_panel.load_folder(folder)
        self.settings.setValue("last_folder", folder)
        entry = self.navigator.current()
        if entry:
            self.open_media(entry.path, sync_thumbnail=True)
        else:
            self._clear_view()
            self.statusBar().showMessage("No images or videos found in this folder", 4000)

    def open_media(self, path: str, sync_thumbnail: bool = True) -> None:
        if self._opening_media:
            # processEvents() below can pump a pending slideshow timer tick,
            # which calls back into open_media() while this call is still
            # decoding - without this guard the reentrant call's result gets
            # clobbered when the outer call resumes and finishes opening its
            # now-stale path, silently reverting the navigation.
            return
        if not self._confirm_discard_if_dirty():
            return
        self._opening_media = True
        # Decoding a large photo below happens synchronously on this thread
        # and can take a real, visible moment - worst case, right at startup
        # for whatever image was last open. Without this, the window (and
        # its first image on startup) just sits there giving no sign it's
        # doing anything, which reads as "the app is frozen/slow to start".
        self.statusBar().showMessage(f"Opening {Path(path).name}...")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        QApplication.processEvents()
        error: Exception | None = None
        try:
            ext = Path(path).suffix.lower()
            if ext in VIDEO_EXTENSIONS:
                self._open_video(path)
            else:
                self._open_image(path)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            error = exc
        finally:
            QApplication.restoreOverrideCursor()
            self.statusBar().clearMessage()
            self._opening_media = False

        if error is not None:
            # Restoring the cursor above before showing this, rather than
            # after, is what keeps the dialog from appearing under a busy
            # wait cursor until the user dismisses it.
            QMessageBox.warning(self, "Could not open file", f"{path}\n\n{error}")
            return

        self.navigator.select(path)
        if sync_thumbnail:
            self._suspend_thumb_sync = True
            self.thumbnail_panel.select_path(path)
            self._suspend_thumb_sync = False
        self._update_actions_enabled()

    def _open_image(self, path: str) -> None:
        if self.is_video:
            self.video_view.stop_and_release()
        self.is_video = False
        self.stack.setCurrentWidget(self.image_view)
        self.document = ImageDocument(path)
        self.document.keep_metadata = self.act_keep_metadata.isChecked()
        self.adjustments_panel.set_values(brightness=0, contrast=0, saturation=0, red=0, green=0, blue=0)
        self._stop_gif_playback()
        if self.document.is_animated:
            self.gif_bar.show()
            self.gif_bar.configure(self.document.frame_count)
            self._start_gif_playback()
        else:
            self.gif_bar.hide()
        self.refresh_view()
        self._update_status(path)
        if self.compare_mode != "off":
            self._refresh_compare_reference()
        self._update_blink_timer_state()

    def _open_video(self, path: str) -> None:
        self.document = None
        self.is_video = True
        self._stop_gif_playback()
        self.gif_bar.hide()
        self.stack.setCurrentWidget(self.video_view)
        self.video_view.load(path)
        self._update_status(path, is_video=True)
        self._update_blink_timer_state()

    def _clear_view(self) -> None:
        if self.is_video:
            self.video_view.stop_and_release()
        self.document = None
        self.is_video = False
        self._stop_gif_playback()
        self.gif_bar.hide()
        self.image_view.clear()
        self.path_label.setText("No file open")
        self.size_label.setText("")
        self.zoom_label.setText("")
        self.setWindowTitle(APP_NAME)
        self._update_blink_timer_state()

    # -- animated GIF playback -------------------------------------------------
    def _start_gif_playback(self) -> None:
        self._gif_playing = True
        self.gif_bar.set_playing(True)
        duration = self.document.frame_durations[self.document.current_frame_index]
        self.gif_timer.start(max(GIF_MIN_FRAME_MS, duration))

    def _stop_gif_playback(self) -> None:
        self._gif_playing = False
        self.gif_timer.stop()
        self.gif_bar.set_playing(False)

    def _gif_advance_frame(self) -> None:
        if self.document is None or not self._gif_playing or not self.document.is_animated:
            return
        next_index = (self.document.current_frame_index + 1) % self.document.frame_count
        self.document.set_current_frame(next_index)
        self.refresh_view(recenter=False)
        duration = self.document.frame_durations[next_index]
        self.gif_timer.start(max(GIF_MIN_FRAME_MS, duration))

    def _on_gif_play_toggled(self, playing: bool) -> None:
        if self.document is None or not self.document.is_animated:
            return
        if playing:
            self._start_gif_playback()
        else:
            self._stop_gif_playback()

    def _on_gif_frame_changed(self, index: int) -> None:
        if self.document is None or not self.document.is_animated:
            return
        self._stop_gif_playback()
        self.document.set_current_frame(index)
        self.refresh_view(recenter=False)

    def _update_status(self, path: str, is_video: bool = False) -> None:
        self.path_label.setText(path)
        self.setWindowTitle(f"{Path(path).name} - {APP_NAME}")
        if is_video or self.document is None:
            self.size_label.setText("")
        else:
            w, h = self.document.size
            self.size_label.setText(f"{w} x {h}px")

    # -- thumbnail panel sync -------------------------------------------------
    def _on_thumbnail_activated(self, path: str) -> None:
        self.open_media(path, sync_thumbnail=False)

    def _on_thumbnail_current_changed(self, path: str) -> None:
        if self._suspend_thumb_sync:
            return
        self.open_media(path, sync_thumbnail=False)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def refresh_view(self, recenter: bool = True) -> None:
        if self.document is None:
            return
        pixmap: QPixmap = pil_to_qpixmap(self.document.preview_image())
        self.image_view.set_pixmap(pixmap, recenter=recenter)
        w, h = self.document.size
        self.size_label.setText(f"{w} x {h}px")
        if self.document.is_animated:
            self.gif_bar.set_frame(self.document.current_frame_index, self.document.frame_count)
        self._update_actions_enabled()

    def _on_zoom_changed(self, zoom: float) -> None:
        self.zoom_label.setText(f"{zoom * 100:.0f}%")

    # ------------------------------------------------------------------
    # Edit operations
    # ------------------------------------------------------------------
    def _guard_image(self) -> bool:
        if self.document is None or self.is_video:
            return False
        return True

    def _confirm_discard_if_dirty(self, defer_discard: bool = False) -> bool:
        """Ask before an in-memory edit is about to be replaced/discarded.
        Returns False if the caller should abort (user cancelled, or a
        chosen Save failed).

        With ``defer_discard`` a "Discard" answer leaves the dirty flag set, so
        a caller that can still bail out afterwards (e.g. a cancelled rename
        prompt) does not lose the on-screen edits silently; that caller must
        clear ``document.dirty`` itself once the operation is committed."""
        if self.document is None or not self.document.dirty:
            return True
        name = Path(self.document.path).name if self.document.path else "this image"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unsaved Changes")
        box.setText(f'"{name}" has unsaved changes.')
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        choice = box.exec()
        if choice == QMessageBox.StandardButton.Cancel:
            return False
        if choice == QMessageBox.StandardButton.Save:
            try:
                self.document.save()
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "Save failed", str(exc))
                return False
        elif not defer_discard:  # Discard
            self.document.dirty = False
        return True

    def undo(self) -> None:
        if self._guard_image() and self.document.undo():
            self.refresh_view()

    def redo(self) -> None:
        if self._guard_image() and self.document.redo():
            self.refresh_view()

    def rotate(self, clockwise: bool) -> None:
        if not self._guard_image():
            return
        self.document.rotate90(clockwise=clockwise)
        self.refresh_view()

    def flip_horizontal(self) -> None:
        if not self._guard_image():
            return
        self.document.flip_horizontal()
        self.refresh_view()

    def flip_vertical(self) -> None:
        if not self._guard_image():
            return
        self.document.flip_vertical()
        self.refresh_view()

    def auto_adjust(self) -> None:
        if not self._guard_image():
            return
        self.document.auto_adjust()
        self.refresh_view()

    def toggle_crop(self, checked: bool) -> None:
        if not self._guard_image():
            self.act_crop.setChecked(False)
            return
        if checked:
            self.cancel_quad_crop()
            self._stop_gif_playback()
            self.image_view.enter_crop_mode()
        else:
            self.image_view.exit_crop_mode()
        self.act_crop_apply.setEnabled(checked)
        self.act_crop_cancel.setEnabled(checked)

    def cancel_crop(self) -> None:
        self.act_crop.setChecked(False)
        self.image_view.exit_crop_mode()
        self.act_crop_apply.setEnabled(False)
        self.act_crop_cancel.setEnabled(False)

    def _on_crop_rect_changed(self, rect) -> None:
        pass  # reserved for a future live crop-size readout

    def _on_crop_committed(self, box: tuple[int, int, int, int]) -> None:
        if not self._guard_image():
            return
        self.document.crop(box)
        self.refresh_view()
        self.act_crop.setChecked(False)
        self.act_crop_apply.setEnabled(False)
        self.act_crop_cancel.setEnabled(False)

    def toggle_quad_crop(self, checked: bool) -> None:
        if not self._guard_image():
            self.act_quad_crop.setChecked(False)
            return
        if checked:
            self.cancel_crop()
            self._stop_gif_playback()
            self.image_view.enter_quad_crop_mode()
        else:
            self.image_view.exit_quad_crop_mode()
        self.act_quad_crop_apply.setEnabled(checked)
        self.act_quad_crop_cancel.setEnabled(checked)

    def cancel_quad_crop(self) -> None:
        self.act_quad_crop.setChecked(False)
        self.image_view.exit_quad_crop_mode()
        self.act_quad_crop_apply.setEnabled(False)
        self.act_quad_crop_cancel.setEnabled(False)

    def _on_quad_crop_committed(self, corners: tuple[tuple[float, float], ...]) -> None:
        if not self._guard_image():
            return
        self.document.perspective_crop(corners)
        self.refresh_view()
        self.act_quad_crop.setChecked(False)
        self.act_quad_crop_apply.setEnabled(False)
        self.act_quad_crop_cancel.setEnabled(False)

    def toggle_adjustments(self, checked: bool) -> None:
        self.adjust_dock.setVisible(checked)

    def _on_adjust_dock_visibility(self, visible: bool) -> None:
        self.act_adjustments.setChecked(visible)
        if visible:
            self._stop_gif_playback()
        elif self.document is not None:
            self.document.reset_adjustments()
            self.refresh_view()

    def _on_adjustment_changed(self, name: str, value: float) -> None:
        if not self._guard_image():
            return
        self.document.set_adjustments(**{name: value})
        if not self._adjust_refresh_timer.isActive():
            self._adjust_refresh_timer.start(16)

    def _on_adjustments_apply(self) -> None:
        if not self._guard_image():
            return
        self.document.commit_adjustments()
        self.adjustments_panel.set_values(brightness=0, contrast=0, saturation=0, red=0, green=0, blue=0)
        self.refresh_view()

    def _on_adjustments_reset(self) -> None:
        if not self._guard_image():
            return
        self.document.reset_adjustments()
        self.refresh_view()

    def _on_adjustments_cancel(self) -> None:
        self._on_adjustments_reset()
        self.adjust_dock.hide()

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------
    def _sync_adjustments_panel_after_save(self) -> None:
        # ImageDocument.save() bakes any live adjustments into base_image,
        # so the sliders must drop back to 0 too - otherwise the next drag
        # would apply on top of an already-baked edit while reading a stale,
        # smaller-looking value.
        self.adjustments_panel.set_values(brightness=0, contrast=0, saturation=0, red=0, green=0, blue=0)

    def _save_message(self, path: str, was_animated: bool) -> str:
        if was_animated and Path(path).suffix.lower() not in ANIMATED_SAVE_FORMATS:
            return f"Saved current frame only (animation not preserved) to {path}"
        return f"Saved {path}"

    def save_current(self) -> None:
        if not self._guard_image():
            return
        try:
            was_animated = self.document.is_animated
            self.document.save()
            self._sync_adjustments_panel_after_save()
            self.statusBar().showMessage(self._save_message(self.document.path, was_animated), 4000)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", str(exc))

    def save_current_as(self) -> None:
        if not self._guard_image():
            return
        start = self.document.path or ""
        path, selected_filter = QFileDialog.getSaveFileName(self, "Save Image As", start, SAVE_FILTERS)
        if not path:
            return
        if not Path(path).suffix and selected_filter in SAVE_EXTENSIONS:
            path += SAVE_EXTENSIONS[selected_filter]
            # The dialog checked only the original name for an overwrite.
            if os.path.lexists(path) and QMessageBox.question(
                self, "Replace file?", f"{Path(path).name} already exists. Replace it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        if Path(path).suffix.lower() not in IMAGE_EXTENSIONS:
            QMessageBox.warning(
                self, "Unsupported image format",
                f"Use one of these file extensions: {', '.join(sorted(IMAGE_EXTENSIONS))}.",
            )
            return
        try:
            was_animated = self.document.is_animated
            self.document.save(path)
            self._sync_adjustments_panel_after_save()
            self.statusBar().showMessage(self._save_message(path, was_animated), 4000)
            self.navigator.refresh()
            self.navigator.select(path)
            self._suspend_thumb_sync = True
            self.thumbnail_panel.load_folder(self.navigator.folder)
            self.thumbnail_panel.select_path(path)
            self._suspend_thumb_sync = False
            self._update_status(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", str(exc))

    def revert_current(self) -> None:
        if not self._guard_image():
            return
        if QMessageBox.question(
            self, "Revert to Original", "Discard all edits and revert to the original file?"
        ) == QMessageBox.StandardButton.Yes:
            self.document.revert_to_original()
            self.refresh_view()

    def rename_current(self) -> None:
        entry = self.navigator.current()
        if entry is None:
            return
        if not self._confirm_discard_if_dirty(defer_discard=True):
            return
        old_path = Path(entry.path)
        new_name, ok = QInputDialog.getText(self, "Rename File", "New name:", text=old_path.stem)
        if not ok or not new_name.strip():
            return
        new_name = new_name.strip()
        if os.sep in new_name or (os.altsep and os.altsep in new_name):
            QMessageBox.warning(self, "Rename failed", "The file name cannot contain a path separator.")
            return
        try:
            new_path = old_path.with_name(new_name + old_path.suffix)
        except ValueError as exc:
            QMessageBox.warning(self, "Rename failed", str(exc))
            return
        if new_path.exists():
            QMessageBox.warning(self, "Rename failed", f"{new_path.name} already exists.")
            return
        try:
            old_path.rename(new_path)
        except OSError as exc:
            QMessageBox.critical(self, "Rename failed", str(exc))
            return
        if self.document is not None:
            # Rename committed: the user's "Discard" now takes effect.
            self.document.dirty = False
            if self.document.path == str(old_path):
                self.document.path = str(new_path)
        self.navigator.refresh()
        self.thumbnail_panel.load_folder(self.navigator.folder)
        self.open_media(str(new_path), sync_thumbnail=True)

    def delete_current(self) -> None:
        entry = self.navigator.current()
        if entry is None:
            return
        if not self._confirm_discard_if_dirty(defer_discard=True):
            return
        verb = "move to the trash" if send2trash else "permanently delete"
        if QMessageBox.question(
            self, "Delete File", f"Are you sure you want to {verb}:\n{entry.name}?"
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            if send2trash:
                send2trash(entry.path)
            else:
                os.remove(entry.path)
        except OSError as exc:
            QMessageBox.critical(self, "Delete failed", str(exc))
            return

        if self.document is not None:
            # Delete committed: the user's "Discard" now takes effect.
            self.document.dirty = False
        folder = self.navigator.folder
        self.navigator.refresh()
        self.thumbnail_panel.load_folder(folder)
        next_entry = self.navigator.current()
        if next_entry:
            self.open_media(next_entry.path, sync_thumbnail=True)
        else:
            self._clear_view()

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    def go_next(self) -> None:
        entry = self.navigator.next()
        if entry:
            self.open_media(entry.path)

    def go_previous(self) -> None:
        entry = self.navigator.prev()
        if entry:
            self.open_media(entry.path)

    # ------------------------------------------------------------------
    # View
    # ------------------------------------------------------------------
    def toggle_fullscreen(self, checked: bool) -> None:
        if checked:
            self.showFullScreen()
        else:
            self.showNormal()

    def _set_slideshow_interval(self, seconds: int) -> None:
        self.slideshow_interval_s = seconds
        if self.slideshow_timer.isActive():
            self.slideshow_timer.setInterval(seconds * 1000)

    def toggle_slideshow(self, checked: bool) -> None:
        if checked:
            self.slideshow_timer.start(self.slideshow_interval_s * 1000)
            self.act_slideshow.setText("Stop Slideshow")
        else:
            self.slideshow_timer.stop()
            self.act_slideshow.setText("Start Slideshow")

    def _slideshow_step(self) -> None:
        entry = self.navigator.next()
        if entry is None:
            if not self.navigator.entries:
                self.toggle_slideshow(False)
                self.act_slideshow.setChecked(False)
                return
            self.navigator.index = -1
            entry = self.navigator.next()
        if entry:
            self.open_media(entry.path)

    # ------------------------------------------------------------------
    # Onion skin / blink comparison
    # ------------------------------------------------------------------
    def _neighbor_entry(self):
        if not self.navigator.entries:
            return None
        step = 1 if self.compare_direction == COMPARE_NEXT else -1
        idx = self.navigator.index + step
        if 0 <= idx < len(self.navigator.entries):
            return self.navigator.entries[idx]
        return None

    def _refresh_compare_reference(self) -> None:
        """(Re)load the neighbour image used as the onion/blink reference,
        and reapply it to the view in whatever mode is currently active."""
        pixmap = None
        if not self.is_video and self.document is not None:
            entry = self._neighbor_entry()
            if entry is not None and not entry.is_video:
                try:
                    pixmap = pil_to_qpixmap(load_with_orientation(entry.path))
                except Exception:
                    pixmap = None
        self.image_view.set_compare_pixmap(pixmap)
        if self.compare_mode == "onion":
            self.image_view.set_compare_opacity(self.compare_panel.opacity())
            self.image_view.set_compare_visible(True)
        elif self.compare_mode == "blink":
            self.image_view.set_compare_opacity(1.0)
            self.image_view.set_compare_visible(self._blink_showing_reference)

    def _update_blink_timer_state(self) -> None:
        should_run = self.compare_mode == "blink" and self.document is not None
        if should_run and not self.blink_timer.isActive():
            self.blink_timer.start(self.compare_panel.interval_ms())
        elif not should_run and self.blink_timer.isActive():
            self.blink_timer.stop()

    def _blink_tick(self) -> None:
        self._blink_showing_reference = not self._blink_showing_reference
        self.image_view.set_compare_visible(self._blink_showing_reference)

    def _on_onion_toggled(self, checked: bool) -> None:
        self.act_onion_skin.setChecked(checked)
        if checked:
            self.compare_mode = "onion"
            self._refresh_compare_reference()
        elif self.compare_mode == "onion":
            self.compare_mode = "off"
            self.image_view.set_compare_visible(False)
        self._update_blink_timer_state()

    def _on_blink_toggled(self, checked: bool) -> None:
        self.act_blink_mode.setChecked(checked)
        if checked:
            self.compare_mode = "blink"
            self._blink_showing_reference = False
            self._refresh_compare_reference()
        elif self.compare_mode == "blink":
            self.compare_mode = "off"
            self.image_view.set_compare_visible(False)
        self._update_blink_timer_state()

    def _on_compare_opacity_changed(self, value: float) -> None:
        if self.compare_mode == "onion":
            self.image_view.set_compare_opacity(value)

    def _on_blink_interval_changed(self, ms: int) -> None:
        if self.blink_timer.isActive():
            self.blink_timer.setInterval(ms)

    def _on_compare_direction_changed(self, direction: str) -> None:
        self.compare_direction = direction
        if self.compare_mode != "off":
            self._refresh_compare_reference()

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    def _update_actions_enabled(self) -> None:
        has_image = self._guard_image()
        has_file = self.document is not None or self.is_video
        for action in (
            self.act_save, self.act_save_as, self.act_revert,
            self.act_rotate_left, self.act_rotate_right,
            self.act_flip_h, self.act_flip_v, self.act_crop, self.act_quad_crop,
            self.act_adjustments, self.act_auto_adjust,
            self.act_onion_skin, self.act_blink_mode,
        ):
            action.setEnabled(has_image)
        self.act_undo.setEnabled(has_image and self.document.can_undo())
        self.act_redo.setEnabled(has_image and self.document.can_redo())
        self.act_delete.setEnabled(has_file)
        self.act_rename.setEnabled(has_file)
        self.act_prev.setEnabled(self.navigator.has_prev())
        self.act_next.setEnabled(self.navigator.has_next())

    # ------------------------------------------------------------------
    # Tools: batch editing / image joining
    # ------------------------------------------------------------------
    def open_batch_dialog(self) -> None:
        initial_paths = [e.path for e in self.navigator.entries] if self.navigator.entries else None
        dialog = BatchDialog(self, initial_paths=initial_paths)
        dialog.exec()
        if dialog.last_run_changed_files:
            # An empty value means the latest run has no journal on disk, so
            # Undo Last Batch must not fall back to an older run.
            path = dialog.last_journal_path
            self.settings.setValue(LAST_BATCH_JOURNAL_KEY, str(path) if path and path.exists() else "")
        self._reload_after_external_change()

    def undo_last_batch(self) -> None:
        raw = self.settings.value(LAST_BATCH_JOURNAL_KEY, "", type=str)
        journal = Path(raw) if raw else None
        if journal is None or not journal.exists():
            QMessageBox.information(self, "Undo Last Batch", "There is no batch run to undo.")
            return
        question = f"Revert the changes made by the last batch run?\n\nJournal: {journal}"
        if QMessageBox.question(self, "Undo Last Batch", question) != QMessageBox.StandardButton.Yes:
            return
        try:
            warnings = undo_journal(journal)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Undo Last Batch", f"Could not read the undo journal:\n{exc}")
            return
        if not journal.exists():
            self.settings.setValue(LAST_BATCH_JOURNAL_KEY, "")
        if warnings:
            QMessageBox.warning(self, "Undo Last Batch", "Undo finished with warnings:\n" + "\n".join(warnings))
        else:
            QMessageBox.information(self, "Undo Last Batch", "Batch changes reverted.")
        self._reload_after_external_change()

    def undo_last_triage(self) -> None:
        raw = self.settings.value(TRIAGE_JOURNAL_SETTINGS_KEY, "", type=str)
        journal = Path(raw) if raw else None
        if journal is None or not journal.exists():
            self.settings.setValue(TRIAGE_JOURNAL_SETTINGS_KEY, "")
            QMessageBox.information(self, "Undo Last Triage", "There is no Photo Triage run to undo.")
            return
        question = f"Revert the moved and renamed files from the last Photo Triage run?\n\nJournal: {journal}"
        if QMessageBox.question(self, "Undo Last Triage", question) != QMessageBox.StandardButton.Yes:
            return
        try:
            warnings = undo_triage_journal(journal)
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Undo Last Triage", f"Could not read the undo journal:\n{exc}")
            return
        if not journal.exists():
            self.settings.setValue(TRIAGE_JOURNAL_SETTINGS_KEY, "")
        if warnings:
            QMessageBox.warning(self, "Undo Last Triage", "Undo finished with warnings:\n" + "\n".join(warnings))
        else:
            QMessageBox.information(self, "Undo Last Triage", "Photo Triage changes reverted.")
        self._reload_after_external_change()

    def _set_keep_metadata(self, checked: bool) -> None:
        self.settings.setValue("save/keep_metadata", checked)
        if self.document is not None:
            self.document.keep_metadata = checked

    def open_stitch_dialog(self) -> None:
        # Unlike Batch Rename & Edit (meant to run across a whole folder),
        # Join Images is for picking out a handful of photos to combine -
        # preloading every file in the current folder here used to mean
        # opening it while browsing a folder with thousands of images (e.g.
        # Downloads) queued a decode of all of them for no reason. Start
        # empty; the user adds exactly the images they want via "Add Images...".
        dialog = StitchDialog(self)
        dialog.exec()
        self._reload_after_external_change()

    def open_triage_dialog(self) -> None:
        run_photo_triage(self, self.settings)
        self._reload_after_external_change()

    def open_autostack_dialog(self) -> None:
        # Same reasoning as Join Images: start empty rather than preloading
        # the whole current folder.
        dialog = AutoStackDialog(self)
        dialog.exec()
        self._reload_after_external_change()

    def _reload_after_external_change(self) -> None:
        """Batch operations can rename/move/delete files outside our control;
        resync the navigator, thumbnails and the currently open document."""
        if not self.navigator.folder:
            return
        current_path = self.document.path if self.document else (
            self.navigator.current().path if self.navigator.current() else None
        )
        self.navigator.refresh()
        self.thumbnail_panel.load_folder(self.navigator.folder)
        if current_path and os.path.exists(current_path):
            self.open_media(current_path, sync_thumbnail=True)
        else:
            entry = self.navigator.current()
            if entry:
                self.open_media(entry.path, sync_thumbnail=True)
            else:
                self._clear_view()

    def show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<h3>{APP_NAME}</h3>"
            "<p>A fast PyQt6 image &amp; video viewer/editor.</p>"
            "<p>Browse folders, view images and videos, rotate/flip/crop "
            "(including a 4-corner perspective crop for straightening "
            "photographed documents), and adjust brightness, contrast, "
            "saturation and RGB channels. "
            "Batch rename/convert/resize/adjust and an image-joining tool "
            "are available under Tools.</p>",
        )

    # -- drag & drop -----------------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if not urls:
            return
        local_path = urls[0].toLocalFile()
        if os.path.isdir(local_path):
            self.open_folder(local_path)
        elif os.path.isfile(local_path):
            self.open_folder(str(Path(local_path).parent), select_path=local_path)

    def closeEvent(self, event) -> None:
        if not self._confirm_discard_if_dirty():
            event.ignore()
            return
        self.slideshow_timer.stop()
        self.settings.setValue("last_folder", self.navigator.folder or "")
        self.settings.setValue("window_geometry", self.saveGeometry())
        self.settings.setValue("window_state", self.saveState())
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_ORG)
    app.setStyleSheet(APP_STYLESHEET)
    window = MainWindow()
    window.show()
    # show() alone only maps the window - plenty of window managers won't
    # also raise and focus it, so it can appear stacked behind whatever
    # window already had focus. raise_()/activateWindow() force it to front.
    window.raise_()
    window.activateWindow()

    # Opened via `pyview-editor <file>` / the desktop launcher's %f, e.g.
    # when set as the system default handler for an image type.
    args = [a for a in app.arguments()[1:] if not a.startswith("-")]

    def _open_initial() -> None:
        # Deferred until the window is already on screen: decoding the first
        # image and scanning the folder for thumbnails happens on the main
        # thread, and doing it before show() made the window itself feel
        # slow to appear - now it pops up immediately and fills in right after.
        if args:
            target = Path(args[0])
            if target.is_dir():
                window.open_folder(str(target))
            elif target.is_file():
                window.open_folder(str(target.parent), select_path=str(target))
        else:
            last_folder = window.settings.value("last_folder", "", str)
            if last_folder and os.path.isdir(last_folder):
                window.open_folder(last_folder)

    QTimer.singleShot(0, _open_initial)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
