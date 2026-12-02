# SPDX-FileCopyrightText: 2023 Ondsel <development@ondsel.com>
#
# SPDX-License-Identifier: LGPL-2.0-or-later

import os
import io
import html
import threading
import zipfile
from datetime import datetime

import shutil
import requests
import uuid
import base64
import webbrowser
import random
import math

from inspect import cleandoc

import jwt
from jwt.exceptions import ExpiredSignatureError

import handlers
from PySide import QtCore, QtGui, QtWidgets
from PySide.QtGui import QStandardItemModel

import FreeCAD
import FreeCADGui
import AddonManager

import Utils
import check_links
import folder_rename
import version_copies

from DataModels import (
    CACHE_PATH,
    WorkspaceListModel,
    getBookmarkModel,
    ROLE_TYPE,
    TYPE_ORG,
    TYPE_BOOKMARK,
    ROLE_SHARE_MODEL_ID,
)
from VersionModel import OndselVersionModel
from LinkModel import ShareLinkModel
from APIClient import (
    APIClient,
    APIClientException,
    APIClientAuthenticationException,
    ConnStatus,
    APICallResult,
    fancy_handle,
)
from file_thumbnails import FileThumbnailProvider, is_rendered, is_stl
from markdown_view import MarkdownView, find_readme, is_markdown
from file_search import (
    WorkspaceSearchIndexer,
    SearchResultsModel,
    search as search_entries,
    MAX_RESULTS as SEARCH_MAX_RESULTS,
)
from Workspace import (
    WorkspaceModel,
    ServerWorkspaceModel,
    FileStatus,
    format_timestamp_ms,
    count_local_files,
    UPLOAD_NEW,
    UPLOAD_CHANGED,
    UPLOAD_SYNCED,
    UPLOAD_SERVER_NEWER,
)
from markdown import markdown_to_html
from views.admin_promotions_view import AdminPromotionsView
from views.public_shares_view import PublicSharesView

from views.search_results_view import SearchResultsView

from components.choose_download_action_dialog import ChooseDownloadActionDialog
from components.manage_profiles_dialog import ManageProfilesDialog
from components.login_dialog import LoginDialog
from components.delete_from_lens_dialog import DeleteFromLensDialog
from components.open_version_dialog import OpenVersionDialog
from components.make_active_dialog import MakeActiveDialog
from components.rename_folder_dialog import RenameFolderDialog

from models.profile import ProfileManager, Profile, get_files_path

import lens_command

from PySide.QtGui import (
    QStyledItemDelegate,
    QStyle,
    QMessageBox,
    QApplication,
    QIcon,
    QAction,
    QActionGroup,
    QMenu,
    QSizePolicy,
    QPixmap,
)

from PySide.QtCore import QByteArray

from PySide.QtWidgets import QTreeView

from WorkspaceListDelegate import WorkspaceListDelegate
from workspace_images import WorkspaceImages

from Utils import wait_cursor


logger = Utils.getLogger(__name__)

MAX_LENGTH_BASE_FILENAME = 30
MAX_LENGTH_WORKSPACE_NAME = 80
MARGIN_HEADER = 8
# Where copies of older versions are saved ("" is the Lens cache folder) and
# whether to ask every time
VERSION_FOLDER_PARAM = "versionCopiesFolder"
VERSION_ASK_PARAM = "versionCopiesAsk"
ELLIPSES = "..."
MAX_INT32 = (1 << 31) - 1
SPLITTER_HANDLE_WIDTH = 8
# Make the draggable bars between panes visible, and highlight them on hover
SPLITTER_STYLE = """
QSplitter::handle {
    background-color: rgba(140, 140, 140, 95);
    border-radius: 3px;
}
QSplitter::handle:horizontal { margin: 0px 2px; }
QSplitter::handle:vertical { margin: 2px 0px; }
QSplitter::handle:hover, QSplitter::handle:pressed {
    background-color: palette(highlight);
}
"""


# The thumbnail is shown as a card; THUMBNAIL_INSET = 2 * (padding + border)
THUMBNAIL_STYLE = """
QLabel#thumbnail_label {
    background-color: rgba(127, 127, 127, 22);
    border: 1px solid rgba(127, 127, 127, 80);
    border-radius: 6px;
    padding: 6px;
}
QLabel#thumbnail_label:hover {
    border: 1px solid palette(highlight);
}
"""
THUMBNAIL_INSET = 14
THUMBNAIL_MIN_HEIGHT = 110  # smallest height of the preview pane (px)
TABLES_MIN_HEIGHT = 150  # space always kept for the versions/links tabs (px)
DETAILS_PLACEHOLDER = "Select a file to see its preview, versions and share links"

# The one obvious action for a file that is not in sync: (button, kind, hint)
SYNC_ACTIONS = {
    FileStatus.UNTRACKED: (
        "Upload to Lens",
        "upload",
        "This file is only on your computer. Upload it to Lens to keep its "
        "version history and to share it.",
    ),
    FileStatus.SERVER_COPY_OUTDATED: (
        "Upload changes",
        "upload",
        "Your local copy has changes that are not on Lens yet.",
    ),
    FileStatus.LOCAL_COPY_OUTDATED: (
        "Download latest",
        "download",
        "A newer version of this file is available on Lens.",
    ),
    FileStatus.SERVER_ONLY: (
        "Download",
        "download",
        "This file is on Lens but not downloaded to this computer yet.",
    ),
}

def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


class UploadCancelled(Exception):
    pass


# Primary (call to action) button
PRIMARY_BUTTON_STYLE = """
QPushButton {
    background-color: palette(highlight);
    color: palette(highlighted-text);
    border: 1px solid palette(highlight);
    border-radius: 4px;
    padding: 4px 14px;
    font-weight: 600;
}
QPushButton:hover { border: 1px solid palette(highlighted-text); }
QPushButton:pressed { padding-top: 5px; padding-bottom: 3px; }
"""


def muted_color(widget):
    """A secondary text color that is readable in light and dark themes."""
    palette = widget.palette()
    text = palette.color(QtGui.QPalette.WindowText)
    window = palette.color(QtGui.QPalette.Window)
    mix = 0.62
    return QtGui.QColor(
        int(text.red() * mix + window.red() * (1 - mix)),
        int(text.green() * mix + window.green() * (1 - mix)),
        int(text.blue() * mix + window.blue() * (1 - mix)),
    )


def badge_style(color):
    """Style sheet for a small rounded status pill in the given color."""
    r, g, b = color.red(), color.green(), color.blue()
    return (
        f"QLabel {{ color: rgb({r},{g},{b}); "
        f"background-color: rgba({r},{g},{b},38); "
        f"border: 1px solid rgba({r},{g},{b},120); "
        "border-radius: 9px; padding: 1px 9px; font-weight: 600; }"
    )


def event_global_y(event):
    """Global y position of a mouse event (PySide2 and PySide6)."""
    if hasattr(event, "globalPosition"):
        return int(event.globalPosition().y())
    return event.globalPos().y()


def fetch_version_thumbnail(api, version, is_fcstd):
    """Return the PNG bytes of the thumbnail of a server version, or None.

    Runs in a background thread: no Qt GUI objects here.  First tries the
    thumbnail Lens generated for the version, otherwise downloads the version
    and reads the thumbnail that FreeCAD embeds in every .FCStd file.
    """
    url = version.get("thumbnailUrlCache")
    if url:
        try:
            response = requests.get(url, timeout=30)
            if response.status_code == 200 and response.content:
                return response.content
        except requests.exceptions.RequestException as e:
            logger.debug(f"Version thumbnail url failed: {e}")

    unique_name = version.get("uniqueFileName")
    if is_fcstd and unique_name:
        buffer = io.BytesIO()
        api.downloadFileFromServerUsingHandle(unique_name, buffer)
        try:
            with zipfile.ZipFile(buffer) as archive:
                return archive.read("thumbnails/Thumbnail.png")
        except (zipfile.BadZipFile, KeyError):
            return None
    return None


class VersionThumbnailLoader(QtCore.QObject):
    """Loads version thumbnails in background threads.

    `loaded(version_id, png_bytes)` is emitted in the GUI thread; png_bytes is
    empty when the version has no thumbnail.
    """

    loaded = QtCore.Signal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pending = set()

    def load(self, api, version, is_fcstd):
        version_id = version["_id"]
        if version_id in self.pending:
            return
        self.pending.add(version_id)
        thread = threading.Thread(
            target=self._run, args=(api, dict(version), is_fcstd), daemon=True
        )
        thread.start()

    def _run(self, api, version, is_fcstd):
        data = b""
        try:
            data = fetch_version_thumbnail(api, version, is_fcstd) or b""
        except Exception as e:  # never let a preview break the UI
            logger.debug(f"Could not load the thumbnail of a version: {e}")
        self.pending.discard(version["_id"])
        self.loaded.emit(version["_id"], data)


class EventHandlerFilter(QtCore.QObject):
    """Forwards the events of a widget to a handler(obj, event) -> bool."""

    def __init__(self, handler, parent=None):
        super().__init__(parent)
        self.handler = handler

    def eventFilter(self, obj, event):
        return bool(self.handler(obj, event))


class ResizeWatcher(QtCore.QObject):
    """Calls a function whenever the watched widget is resized."""

    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.callback = callback

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Resize:
            self.callback()
        return False
CONFIG_PATH = FreeCAD.getUserConfigDir()
FILENAME_USER_CFG = "user.cfg"
FILENAME_SYS_CFG = "system.cfg"
PREFIX_PARAM_ROOT = "/Root/"

IDX_TAB_WORKSPACES = 0
IDX_TAB_ONDSEL_START = 1
IDX_TAB_BOOKMARKS = 2
IDX_TAB_SEARCH = 3
IDX_TAB_PUBLIC_SHARES = 4

INTERVAL_TIMER_MS = 60000
INTERVAL_TOOLBAR_TIMER_MS = 500

p = Utils.get_param_group()

remote_changelog_url = (
    "https://github.com/Ondsel-Development/Ondsel-Lens-Addon/blob/main/changeLog.md"
)

remote_package_url = (
    "https://raw.githubusercontent.com/Ondsel-Development/"
    "Ondsel-Lens-Addon/main/package.xml"
)

consumed_args_main_app = False


class ParseException(Exception):
    def __init__(self, message):
        super().__init__(message)


class UpdateManager:
    def storePreferences(self):
        pref = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Addons")
        self.autocheck = pref.GetBool("AutoCheck")
        self.statusSelection = pref.GetInt("StatusSelection")
        self.packageTypeSelection = pref.GetInt("PackageTypeSelection")
        self.searchString = pref.GetString("SearchString")

    def setCustomPreferences(self):
        pref = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Addons")
        pref.SetBool("AutoCheck", True)
        pref.SetInt("StatusSelection", 3)
        pref.SetInt("PackageTypeSelection", 1)
        pref.SetString("SearchString", "Ondsel Lens")

    def restorePreferences(self):
        pref = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Addons")
        pref.SetBool("AutoCheck", self.autocheck)
        pref.SetInt("StatusSelection", self.statusSelection)
        pref.SetInt("PackageTypeSelection", self.packageTypeSelection)
        pref.SetString("SearchString", self.searchString)

    def openAddonManager(self, finishFunction):
        """Open the addon manager with custom preferences."""

        self.storePreferences()
        self.setCustomPreferences()

        addonManager = AddonManager.CommandAddonManager()
        addonManager.finished.connect(finishFunction)
        addonManager.Activated()


def renderFileName(fileName):
    base, extension = os.path.splitext(fileName)
    if len(base) > MAX_LENGTH_BASE_FILENAME:
        lengthSuffix = 5
        lengthEllipses = len(ELLIPSES)
        lengthPrefix = MAX_LENGTH_BASE_FILENAME - lengthSuffix - lengthEllipses
        return base[:lengthPrefix] + ELLIPSES + base[-lengthSuffix:] + extension
    else:
        return fileName


FILE_VIEW_LIST = "list"
FILE_VIEW_GRID = "grid"
# Thumbnail sizes (px) per view: (minimum, default, maximum), set with the slider
THUMB_SIZES = {
    "list": (20, 28, 96),
    "grid": (64, 112, 256),
}


SEARCH_INDEX_MAX_AGE = 30  # seconds before a new search rebuilds the index
SEARCH_DELAY_MS = 150  # wait for the user to stop typing


def make_search_icon(color):
    """A magnifier icon in the theme's text color."""
    pixmap = QPixmap(32, 32)
    pixmap.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.Antialiasing)
    pen = QtGui.QPen(color, 3)
    pen.setCapStyle(QtCore.Qt.RoundCap)
    painter.setPen(pen)
    painter.drawEllipse(QtCore.QRectF(5, 5, 15, 15))
    painter.drawLine(QtCore.QPointF(18.5, 18.5), QtCore.QPointF(26, 26))
    painter.end()
    return QIcon(pixmap)


def make_back_icon(color):
    """A chevron pointing left in the theme's text color."""
    pixmap = QPixmap(32, 32)
    pixmap.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.Antialiasing)
    pen = QtGui.QPen(color, 3.5)
    pen.setCapStyle(QtCore.Qt.RoundCap)
    pen.setJoinStyle(QtCore.Qt.RoundJoin)
    painter.setPen(pen)
    painter.drawPolyline(
        QtGui.QPolygonF(
            [QtCore.QPointF(20, 6), QtCore.QPointF(10, 16), QtCore.QPointF(20, 26)]
        )
    )
    painter.end()
    return QIcon(pixmap)


BACK_BUTTON_STYLE = """
QToolButton {
    border: 1px solid rgba(127, 127, 127, 90);
    border-radius: 6px;
    padding: 4px 14px 4px 8px;
    background-color: rgba(127, 127, 127, 25);
    font-weight: 600;
}
QToolButton:hover {
    background-color: rgba(127, 127, 127, 60);
    border-color: rgba(127, 127, 127, 150);
}
QToolButton:pressed { background-color: rgba(127, 127, 127, 95); }
"""


def make_view_icon(kind, color):
    """Draw the list/grid toggle icons in the theme's text color."""
    pixmap = QPixmap(32, 32)
    pixmap.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.Antialiasing)
    painter.setPen(QtCore.Qt.NoPen)
    painter.setBrush(color)
    if kind == FILE_VIEW_LIST:
        for i in range(3):
            y = 6 + i * 8
            painter.drawRoundedRect(QtCore.QRectF(4, y, 6, 5), 1, 1)
            painter.drawRoundedRect(QtCore.QRectF(13, y + 1, 15, 3), 1, 1)
    else:
        for x in (4, 18):
            for y in (4, 18):
                painter.drawRoundedRect(QtCore.QRectF(x, y, 10, 10), 2, 2)
    painter.end()
    return QIcon(pixmap)


class FileListRowDelegate(QStyledItemDelegate):
    """Rows of the list view are tall enough for the small thumbnails."""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        icon_height = self.parent().iconSize().height()
        size.setHeight(max(size.height(), icon_height + 4))
        return size


class FileGridDelegate(QStyledItemDelegate):
    """Draws a file as a card: square thumbnail, name and colored status.

    show_folder: also show the folder of the file (for search results).
    Works with any model that has COL_STATUS (and COL_FOLDER) and StatusRole.
    """

    def __init__(self, parent=None, show_folder=False):
        super().__init__(parent)
        self.show_folder = show_folder
        self.setIconSize(THUMB_SIZES["grid"][1])

    def setIconSize(self, icon):
        """Size of the square thumbnail; the card grows with it."""
        self.ICON = icon
        extra = 16 if self.show_folder else 0
        self.CELL = QtCore.QSize(icon + 36, icon + 60 + extra)

    def sizeHint(self, option, index):
        return self.CELL

    def paint(self, painter, option, index):
        if not index.isValid():
            return
        painter.save()
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        palette = option.palette
        rect = option.rect.adjusted(4, 4, -4, -4)
        card = QtCore.QRectF(rect)

        if option.state & QStyle.State_Selected:
            highlight = palette.color(QtGui.QPalette.Highlight)
            fill = QtGui.QColor(highlight)
            fill.setAlpha(70)
            painter.setBrush(fill)
            painter.setPen(highlight)
            painter.drawRoundedRect(card, 6, 6)
        elif option.state & QStyle.State_MouseOver:
            painter.setBrush(QtGui.QColor(127, 127, 127, 40))
            painter.setPen(QtCore.Qt.NoPen)
            painter.drawRoundedRect(card, 6, 6)

        icon_rect = QtCore.QRect(
            rect.center().x() - self.ICON // 2, rect.top() + 6, self.ICON, self.ICON
        )
        icon = index.data(QtCore.Qt.DecorationRole)
        if isinstance(icon, QIcon):
            icon.paint(painter, icon_rect)

        # a dot in the status color on files that are not in sync
        model = index.model()
        status_role = getattr(model, "StatusRole", WorkspaceModel.StatusRole)
        file_status = index.data(status_role)
        if isinstance(file_status, FileStatus) and file_status != FileStatus.SYNCED:
            radius = 7
            center = QtCore.QPointF(
                icon_rect.right() - radius - 2, icon_rect.top() + radius + 2
            )
            painter.setPen(QtGui.QPen(QtGui.QColor(0, 0, 0, 170), 2))
            painter.setBrush(file_status.color())
            painter.drawEllipse(center, radius, radius)

        metrics = option.fontMetrics
        name_rect = QtCore.QRect(
            rect.left() + 6, icon_rect.bottom() + 6, rect.width() - 12, metrics.height()
        )
        name = index.data(QtCore.Qt.DisplayRole) or ""
        painter.setPen(palette.color(QtGui.QPalette.Text))
        painter.drawText(
            name_rect,
            QtCore.Qt.AlignCenter,
            metrics.elidedText(name, QtCore.Qt.ElideMiddle, name_rect.width()),
        )

        small = QtGui.QFont(option.font)
        if small.pointSizeF() > 0:
            small.setPointSizeF(max(small.pointSizeF() * 0.88, 7))
        painter.setFont(small)
        small_metrics = QtGui.QFontMetrics(small)
        line_rect = name_rect.translated(0, metrics.height() + 2)

        if self.show_folder and hasattr(model, "COL_FOLDER"):
            folder = model.index(index.row(), model.COL_FOLDER).data() or ""
            muted = QtGui.QColor(palette.color(QtGui.QPalette.Text))
            muted.setAlpha(150)
            painter.setPen(muted)
            painter.drawText(
                line_rect,
                QtCore.Qt.AlignCenter,
                small_metrics.elidedText(
                    folder, QtCore.Qt.ElideLeft, line_rect.width()
                ),
            )
            line_rect = line_rect.translated(0, small_metrics.height() + 2)

        status_column = getattr(model, "COL_STATUS", WorkspaceModel.COL_STATUS)
        status_index = model.index(index.row(), status_column)
        status = status_index.data(QtCore.Qt.DisplayRole)
        if status:
            color = status_index.data(QtCore.Qt.ForegroundRole)
            if isinstance(color, QtGui.QColor):
                painter.setPen(color)
            painter.drawText(line_rect, QtCore.Qt.AlignCenter, status)
        painter.restore()


class LinkListDelegate(QStyledItemDelegate):
    iconShareClicked = QtCore.Signal(QtCore.QModelIndex)
    iconEditClicked = QtCore.Signal(QtCore.QModelIndex)
    iconDeleteClicked = QtCore.Signal(QtCore.QModelIndex)

    def paint(self, painter, option, index):
        if not index.isValid():
            return
        name = index.data(QtCore.Qt.DisplayRole)

        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        icon_copy_rect = QtCore.QRect(
            option.rect.right() - 60, option.rect.top(), 16, 16
        )
        icon_edit_rect = QtCore.QRect(
            option.rect.right() - 40, option.rect.top(), 16, 16
        )
        icon_delete_rect = QtCore.QRect(
            option.rect.right() - 20, option.rect.top(), 16, 16
        )
        text_rect = QtCore.QRect(
            option.rect.left() + 4,
            option.rect.top(),
            option.rect.width() - 60,
            option.rect.height(),
        )

        icon_copy = QtGui.QIcon.fromTheme("back", QtGui.QIcon(":/icons/edit-copy.svg"))
        icon_edit = QtGui.QIcon.fromTheme(
            "back", QtGui.QIcon(":/icons/Std_DlgParameter.svg")
        )
        icon_delete = QtGui.QIcon.fromTheme(
            "back", QtGui.QIcon(":/icons/edit_Cancel.svg")
        )

        icon_copy.paint(painter, icon_copy_rect)
        icon_edit.paint(painter, icon_edit_rect)
        icon_delete.paint(painter, icon_delete_rect)
        painter.drawText(text_rect, QtCore.Qt.AlignLeft, name)

    def editorEvent(self, event, model, option, index):
        if not index.isValid():
            return False
        if (
            event.type() == QtCore.QEvent.MouseButtonPress
            and event.button() == QtCore.Qt.LeftButton
        ):
            icon_share_rect = QtCore.QRect(
                option.rect.right() - 60, option.rect.top(), 16, 16
            )
            icon_edit_rect = QtCore.QRect(
                option.rect.right() - 40, option.rect.top(), 16, 16
            )
            icon_delete_rect = QtCore.QRect(
                option.rect.right() - 20, option.rect.top(), 16, 16
            )

            if icon_share_rect.contains(event.pos()):
                self.iconShareClicked.emit(index)
                return True
            elif icon_edit_rect.contains(event.pos()):
                self.iconEditClicked.emit(index)
                return True
            elif icon_delete_rect.contains(event.pos()):
                self.iconDeleteClicked.emit(index)
                return True
        # If the click wasn't on any icon, select the item as normal
        return super().editorEvent(event, model, option, index)


class BookmarkView(QTreeView):
    def drawBranches(self, painter, rect, index):
        pass


class BookmarkDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)

    def createEditor(self, parent, option, index):
        return None

    def paint(self, painter, option, index):
        type = index.data(ROLE_TYPE)
        if type == TYPE_ORG:
            name = index.data(QtCore.Qt.DisplayRole)

            # Mimic the workspaces list for consistency
            name_font = painter.font()
            name_font.setBold(True)

            # Draw the name
            name_rect = QtCore.QRect(
                option.rect.left() + 20,
                option.rect.top() + 10,
                option.rect.width() - 20,
                option.rect.height() // 2,
            )
            painter.setFont(name_font)
            painter.drawText(
                name_rect,
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                name,
            )
        else:
            super().paint(painter, option, index)

    def sizeHint(self, option, index):
        type = index.data(ROLE_TYPE)
        if type == TYPE_ORG:
            return QtCore.QSize(100, 40)  # Adjust the desired width and height
        else:
            return super().sizeHint(option, index)


class WorkspaceView(QtWidgets.QScrollArea):

    def __init__(self, mw):
        super(WorkspaceView, self).__init__(mw)

        self.current_workspace = None
        self.currentWorkspaceModel = None
        self.toolBarItemAction = None
        self.fileToolBar = None
        self.api = None
        self.workspacesModel = None
        self.login_out_action = None

        self.setObjectName("workspaceView")
        self.form = FreeCADGui.PySideUic.loadUi(f"{Utils.mod_path}/WorkspaceView.ui")

        self.initialize_tabs()

        self.setWidget(self.form)
        self.setWindowTitle("Ondsel Lens")

        self.create_ondsel_button()

        self.initialize_anonymous_api()

        self.setup_gui_for_anonymous()

        self.load_tabs()

        # Set a timer to check regularly the server
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.timerTick)
        self.timer.setInterval(INTERVAL_TIMER_MS)
        self.timer.start()

        self.handle_request(self.check_for_update)

    def load_tabs(self):
        with wait_cursor():
            self.initializeOndselStart()
            self.initializeBookmarks()

            self.form.searchResultScrollArea = SearchResultsView(self)
            self.form.searchResultFrame.layout().addWidget(
                self.form.searchResultScrollArea
            )

            # initialize public-shares tab
            # We are only loading the public shares if the user clicks on the
            # tab.  In that case we initialize it only once.
            self.initialized_public_shares = False

            self.initializeUpdateLens()

            # Try to login to load the list of workspaces
            self.try_login()
            self.switch_view()

            if self.workspacesModel:
                self.workspacesModel.refreshModel()

    def setup_workspaces_list(self):
        profile = self.profile_manager.get_current_profile()
        self.workspacesModel = WorkspaceListModel(
            api=self.api, profile_name=profile.name if profile else None
        )
        self.form.workspaceListView.setModel(self.workspacesModel)
        self.workspacesModel.rowsInserted.connect(self.switch_view)
        self.workspacesModel.rowsRemoved.connect(self.switch_view)
        self.workspacesModel.modelReset.connect(self.workspaceListChanged)
        self.workspaceListChanged()

    def workspaceListChanged(self):
        """The list of workspaces (or the profile / login) changed."""
        model = self.workspacesModel
        # the model has no list yet before its first refresh
        count = len(getattr(model, "workspaces", None) or []) if model is not None else 0
        if hasattr(self, "workspaceCountLabel"):
            self.workspaceCountLabel.setText(
                f"{count} workspace{'s' if count != 1 else ''}" if count else ""
            )
        if hasattr(self, "workspaceImages"):
            profile = self.profile_manager.get_current_profile()
            cache_dir = (
                Utils.joinPath(Utils.joinPath(CACHE_PATH, profile.name), "workspace-images")
                if profile
                else None
            )
            self.workspaceImages.setProfile(cache_dir, getattr(self, "api", None))
            self.form.workspaceListView.viewport().update()

    def setupWorkspaceCards(self):
        """Workspaces as a grid of cards with a preview image."""
        view = self.form.workspaceListView
        self.workspaceImages = WorkspaceImages(self)
        self.workspaceImages.updated.connect(view.viewport().update)
        view.setViewMode(QtWidgets.QListView.IconMode)
        view.setFlow(QtWidgets.QListView.LeftToRight)
        view.setWrapping(True)
        view.setResizeMode(QtWidgets.QListView.Adjust)
        view.setMovement(QtWidgets.QListView.Static)
        view.setUniformItemSizes(True)
        view.setSpacing(0)
        view.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        view.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollPerPixel)
        view.verticalScrollBar().setSingleStep(24)
        view.setMouseTracking(True)
        view.viewport().setAttribute(QtCore.Qt.WA_Hover, True)
        view.setFrameShape(QtWidgets.QFrame.NoFrame)
        view.setStyleSheet(
            "QListView { background: transparent; }"
            "QListView::item, QListView::item:selected, QListView::item:hover"
            " { background: transparent; border: none; }"
        )
        view.setContentsMargins(0, 0, 0, 0)

        # header: title and count
        header = QtWidgets.QWidget()
        header.setObjectName("workspaceListHeader")
        layout = QtWidgets.QHBoxLayout(header)
        layout.setContentsMargins(MARGIN_HEADER, 4, MARGIN_HEADER, 0)
        title = QtWidgets.QLabel("Workspaces")
        title.setStyleSheet("font-size: 14pt; font-weight: 600;")
        self.workspaceCountLabel = QtWidgets.QLabel()
        self.workspaceCountLabel.setStyleSheet(f"color: {muted_color(self).name()};")
        hint = QtWidgets.QLabel("Double-click a workspace to open it")
        hint.setStyleSheet(f"color: {muted_color(self).name()};")
        layout.addWidget(title)
        layout.addSpacing(8)
        layout.addWidget(self.workspaceCountLabel, 0, QtCore.Qt.AlignBottom)
        layout.addStretch(1)
        layout.addWidget(hint, 0, QtCore.Qt.AlignBottom)
        self.workspaceListHeader = header
        parent_layout = view.parentWidget().layout()
        position = parent_layout.indexOf(view) if parent_layout is not None else -1
        if position >= 0:
            parent_layout.insertWidget(position, header)
        else:
            header.setParent(view.parentWidget())

    def setup_gui_for_anonymous(self):
        self.setupWorkspaceCards()
        self.workspacesDelegate = WorkspaceListDelegate(self, self.workspaceImages)
        self.form.workspaceListView.setItemDelegate(self.workspacesDelegate)
        self.form.workspaceListView.doubleClicked.connect(self.enterWorkspace)
        self.form.workspaceListView.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.form.workspaceListView.customContextMenuRequested.connect(
            self.showWorkspaceContextMenu
        )
        self.setup_workspaces_list()

        self.form.fileList.doubleClicked.connect(self.fileListDoubleClicked)
        self.form.fileList.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.form.fileList.customContextMenuRequested.connect(self.showFileContextMenu)
        self.form.fileList.clicked.connect(self.fileListClicked)

        self.form.fileGrid.doubleClicked.connect(self.fileListDoubleClicked)
        self.form.fileGrid.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.form.fileGrid.customContextMenuRequested.connect(self.showFileContextMenu)
        self.form.fileGrid.clicked.connect(self.fileListClicked)

        self.form.versionsView.doubleClicked.connect(
            lambda index: self.versionClicked(index.row())
        )
        self.form.versionsView.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.form.versionsView.customContextMenuRequested.connect(
            self.showVersionContextMenu
        )
        self.setupWorkspaceLayout()

        self.linksDelegate = LinkListDelegate(self)
        self.linksDelegate.iconShareClicked.connect(self.shareShareLinkClicked)
        self.linksDelegate.iconEditClicked.connect(self.editShareLinkClicked)
        self.linksDelegate.iconDeleteClicked.connect(self.deleteShareLinkClicked)
        self.form.linksView.setItemDelegate(self.linksDelegate)
        self.form.linksView.doubleClicked.connect(self.linksListDoubleClicked)
        self.form.linksView.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.form.linksView.customContextMenuRequested.connect(
            self.showLinksContextMenu
        )

        self.form.addLinkBtn.clicked.connect(self.addShareLink)

        addFileMenu = QtGui.QMenu(self.form.addFileBtn)
        addFileAction = QtGui.QAction("Add current file", self.form.addFileBtn)
        addFileAction.triggered.connect(self.addCurrentFile)
        addFileMenu.addAction(addFileAction)
        addFileAction2 = QtGui.QAction("Select files...", self.form.addFileBtn)
        addFileAction2.triggered.connect(self.addSelectedFiles)
        addFileMenu.addAction(addFileAction2)
        addFileAction3 = QtGui.QAction("Add a directory", self.form.addFileBtn)
        addFileAction3.triggered.connect(self.addDir)
        addFileMenu.addAction(addFileAction3)
        self.form.addFileBtn.setMenu(addFileMenu)

        self.form.viewOnlineBtn.clicked.connect(self.openModelOnline)
        self.form.makeActiveBtn.clicked.connect(self.makeActive)

        self.showDetailsPlaceholder()

        try:  # copies of older versions that were not opened for a while
            version_copies.remove_old_copies(
                [d.FileName for d in FreeCAD.listDocuments().values()]
            )
        except Exception as e:
            logger.debug(f"Could not clean up old version copies: {e}")

        explainText = cleandoc(
            """
            <h1 style="text-align:center; font-weight:bold;">Welcome</h1>

            <p>You're not currently logged in to the Ondsel service. Use the button
               above to log in or create an account. When you log in, this space will
               show your workspaces.
            </p>

            <p>You can enter the workspaces by double-clicking them.</p>

            <p>Each workspace is a collection of files. Think of it like a project.</p>
            """
        )

        self.form.txtExplain.setHtml(explainText)
        self.form.txtExplain.setReadOnly(True)
        self.form.txtExplain.hide()

    def create_ondsel_button_menus(self):
        self.ondsel_menu = QMenu(self.form.userBtn)
        actions = QActionGroup(self.ondsel_menu)

        self.visit_ondsel_action = QAction("Visit Ondsel Lens", actions)
        self.visit_ondsel_action.triggered.connect(self.visit_ondsel)
        self.ondsel_menu.addAction(self.visit_ondsel_action)
        self.visit_ondsel_action.setEnabled(False)

        # self.synchronizeAction = QAction("Synchronize", userActions)
        # self.synchronizeAction.setVisible(False)
        # self.userMenu.addAction(self.synchronizeAction)

        # Prefer to do this in the dashboard
        # self.newWorkspaceAction = QAction("Add new workspace", userActions)
        # self.newWorkspaceAction.triggered.connect(self.newWorkspaceBtnClicked)
        # self.userMenu.addAction(self.newWorkspaceAction)

        # Settings
        # submenuSettings = QMenu("Settings", self.userMenu)
        # clearCacheAction = QAction("Clear Cache on logout", submenuSettings)
        # clearCacheAction.setCheckable(True)
        # clearCacheAction.setChecked(p.GetBool("clearCache", False))
        # clearCacheAction.triggered.connect(lambda state: p.SetBool("clearCache", state))
        # submenuSettings.addAction(clearCacheAction)
        # self.userMenu.addMenu(submenuSettings)

        # submenuPrefs = QMenu("Preferences", self.userMenu)
        # downloadOnselPrefsAction = QAction(
        #     "Download Ondsel ES default preferences", submenuPrefs
        # )
        # downloadOnselPrefsAction.setEnabled(FreeCAD.ConfigGet("ExeVendor") == "Ondsel")
        # downloadOnselPrefsAction.triggered.connect(self.downloadOndselDefaultPrefs)
        # submenuPrefs.addAction(downloadOnselPrefsAction)
        # self.userMenu.addMenu(submenuPrefs)

        # a4 = QAction("Log out", actions)
        # a4.triggered.connect(self.logout)
        # self.ondsel_menu.addAction(a4)

        # Ondsel Button's menu when user not logged in
        self.login_out_action = QAction("Log in", actions)
        self.login_out_action.triggered.connect(self.login_out_triggered)
        self.login_out_action.setEnabled(False)
        self.initialize_profiles(self.ondsel_menu, actions)
        self.ondsel_menu.addAction(self.login_out_action)
        self.form.userBtn.setMenu(self.ondsel_menu)

    def create_ondsel_button(self):
        self.create_ondsel_button_menus()

        self.ondselIcon = QIcon(Utils.icon_path + "OndselWorkbench.svg")
        self.ondselIconDisconnected = QIcon(
            Utils.icon_path + "OndselWorkbench-disconnected.svg"
        )
        self.ondselIconLoggedOut = QIcon(
            Utils.icon_path + "OndselWorkbench-loggedout.svg"
        )
        self.form.userBtn.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.form.userBtn.clicked.connect(self.form.userBtn.showMenu)
        self.form.backToStartBtn.hide()
        self.moveUserButtonToTabBar()

        self.form.buttonBack.clicked.connect(self.backClicked)
        self.setupBackButton()

    def moveUserButtonToTabBar(self):
        """The profile/user menu sits in the row of the tabs (left of them)
        instead of in a row of its own: more room for the workspace."""
        tabs = self.form.tabWidget
        corner = QtWidgets.QWidget(tabs)
        layout = QtWidgets.QHBoxLayout(corner)
        layout.setContentsMargins(0, 0, 12, 0)
        layout.setSpacing(0)
        self.form.userBtn.setParent(corner)
        self.form.userBtn.setIconSize(QtCore.QSize(20, 20))
        self.form.userBtn.setAutoRaise(True)
        layout.addWidget(self.form.userBtn, 0, QtCore.Qt.AlignVCenter)
        tabs.setCornerWidget(corner, QtCore.Qt.TopLeftCorner)
        corner.show()
        self.form.UserDetails.hide()

    def initialize_tabs(self):
        tabWidget = self.form.tabWidget
        tabBar = tabWidget.tabBar()

        # workspaces
        wsIcon = QtGui.QIcon(Utils.icon_path + "folder-multiple-outline.svg")
        tabBar.setTabIcon(IDX_TAB_WORKSPACES, wsIcon)
        tabWidget.setTabToolTip(
            IDX_TAB_WORKSPACES,
            "Explore and create 3D CAD designs in your Lens workspaces",
        )

        # Ondsel start
        wsIcon = QtGui.QIcon(Utils.icon_path + "play-outline.svg")
        tabBar.setTabIcon(IDX_TAB_ONDSEL_START, wsIcon)
        tabWidget.setTabToolTip(
            IDX_TAB_ONDSEL_START,
            "Explore users, workspaces, and share links curated by Ondsel",
        )

        # Bookmarks
        bookmarkIcon = QtGui.QIcon(Utils.icon_path + "bookmark-outline.svg")
        tabBar.setTabIcon(IDX_TAB_BOOKMARKS, bookmarkIcon)
        tabWidget.setTabToolTip(IDX_TAB_BOOKMARKS, "Explore your Lens bookmarks")

        searchIcon = QtGui.QIcon(Utils.icon_path + "search.svg")
        tabBar.setTabIcon(IDX_TAB_SEARCH, searchIcon)
        tabWidget.setTabToolTip(
            IDX_TAB_SEARCH,
            "Search for users, workspaces, organizations, and share links",
        )

        publicIcon = QtGui.QIcon(Utils.icon_path + "dots-square.svg")
        tabBar.setTabIcon(IDX_TAB_PUBLIC_SHARES, publicIcon)
        tabWidget.setTabToolTip(IDX_TAB_PUBLIC_SHARES, "Explore public share links")

    def initializeOndselStart(self):
        self.form.ondselStartStatusLabel.setText("loading content...")
        self.form.ondselPromotionsScrollArea = AdminPromotionsView(self)
        html = "unable to retrieve"
        org = self.form.ondselPromotionsScrollArea.admin_org
        if org is not None:
            markdown = org["curation"]["longDescriptionMd"]
            html = markdown_to_html(markdown)
        self.form.ondselHomePageTextBrowser.setHtml(html)
        self.form.ondselPromotionsFrame.layout().addWidget(
            self.form.ondselPromotionsScrollArea
        )

    def initializeBookmarks(self):
        tabWidget = self.form.tabWidget
        self.form.bookmarkStatusLabel = QtGui.QLabel("No bookmarks")
        self.form.tabBookmarks.layout().addWidget(self.form.bookmarkStatusLabel)
        self.form.viewBookmarks = BookmarkView(tabWidget)
        bookmarkView = self.form.viewBookmarks
        self.form.tabBookmarks.layout().addWidget(bookmarkView)

        tabWidget.currentChanged.connect(self.onTabChanged)
        bookmarkView.setRootIsDecorated(False)
        bookmarkView.setToolTip("Bookmarks per organization")
        bookmarkView.setExpandsOnDoubleClick(False)
        bookmarkView.header().hide()
        bookmarkView.setItemDelegate(BookmarkDelegate())
        bookmarkView.doubleClicked.connect(self.bookmarkDoubleClicked)
        bookmarkView.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)

    def initializePublicShares(self):
        if not self.initialized_public_shares:
            self.form.publicSharesStatusLabel.setText("loading content...")
            self.form.publicSharesScrollArea = PublicSharesView(self)
            self.form.publicSharesFrame.layout().addWidget(
                self.form.publicSharesScrollArea
            )
            self.initialized_public_shares = True

    def initializeUpdateLens(self):
        self.form.frameUpdate.hide()
        self.form.updateBtn.clicked.connect(self.openAddonManager)

    def openAddonManager(self):
        self.updateManager = UpdateManager()
        self.updateManager.openAddonManager(self.addonManagerFinished)

    def addonManagerFinished(self):
        self.updateManager.restorePreferences()
        self.UpdateManager = None

    # def generate_expired_token(self):
    #     # generate an expired token for testing
    #     # Set expiration time to 5 minutes ago
    #     expiration_time = datetime.now() - timedelta(minutes=5)
    #     payload = {
    #         "exp": expiration_time.timestamp(),
    #         # Add other claims as needed
    #     }
    #     secret_key = "your_secret_key"  # Replace with your secret key
    #     token = jwt.encode(payload, secret_key, algorithm="HS256")
    #     return token

    # ####
    # Profiles
    # ####

    def initialize_profiles(self, menu, actions):
        self.profile_manager = ProfileManager()
        profile_name = p.GetString("profile", "")
        self.profile_manager.set_current_profile(profile_name)

        manage_profiles_action = QAction("Manage Profiles", actions)
        manage_profiles_action.triggered.connect(self.manage_profile_btn_clicked)
        menu.addAction(manage_profiles_action)

        self.profile_menu = QMenu("Profile", menu)
        menu.addMenu(self.profile_menu)
        self.build_profile_menu()

    def build_profile_menu(self):
        self.profile_menu.clear()

        profiles = self.profile_manager.get_profiles()
        if not profiles:
            self.to_no_profile_selected()
            self.profile_menu.menuAction().setEnabled(False)
            self.visit_ondsel_action.setEnabled(False)
            return

        self.profile_menu.menuAction().setEnabled(True)

        self.profile_actions = QActionGroup(self.profile_menu)
        self.profile_actions.setExclusive(True)

        self.profile_actions.triggered.connect(self.profile_selected)

        for profile in profiles:
            profile_action = QAction(profile.name, self.profile_actions)
            profile_action.setCheckable(True)
            profile_action.setData(profile.name)
            if self.profile_manager.get_current_profile() == profile:
                self.visit_ondsel_action.setEnabled(True)
                profile_action.setChecked(True)
                self.login_out_action.setEnabled(True)
            self.profile_menu.addAction(profile_action)

    def handle_changed_profile(self):
        p.SetString("profile", self.profile_manager.get_current_profile().name)
        self.initialize_anonymous_api()
        self.setup_workspaces_list()
        self.try_login()
        self.switch_view()
        self.leaveWorkspace()
        self.workspacesModel.refreshModel()
        self.set_ui_connection_status()

    def profile_selected(self, action):
        profile_name = action.data()
        previous_profile = self.profile_manager.get_current_profile()
        if previous_profile and profile_name == previous_profile.name:
            return

        self.to_no_profile_selected()
        self.profile_manager.set_current_profile(profile_name)
        if self.profile_manager.get_current_profile() is None:
            return

        self.handle_changed_profile()
        self.build_profile_menu()

    def manage_profile_btn_clicked(self):
        profiles_dialog = ManageProfilesDialog(self.profile_manager)
        profiles_dialog.exec()
        if self.profile_manager.get_current_profile() is None:
            self.to_no_profile_selected()
        self.build_profile_menu()

    # ####
    # Authentication
    # ####

    def is_logged_in(self):
        """Whether a user is logged in.

        The user may be disconnected.
        """
        return self.api is not None and self.api.is_logged_in()

    def is_connected(self):
        """Whether a user is connected.

        This implies that the user is logged in.
        """
        return self.api is not None and self.api.is_connected()

    def initialize_anonymous_api(self):
        profile = self.profile_manager.get_current_profile()
        if profile is not None:
            api_url = profile.api_url
            lens_url = profile.lens_url
        else:
            api_url = ""
            lens_url = ""
        Utils.set_lens_url(lens_url)
        self.api = APIClient(
            self,
            "",
            "",
            api_url,
            lens_url,
            Utils.get_source_api_request(),
            Utils.get_version_source_api_request(),
            None,
            None,
        )

    def try_login(self):
        profile = self.profile_manager.get_current_profile()
        if profile is None:
            self.to_no_profile_selected()
            self.set_ui_connection_status()
            return

        if not profile.logged_in:
            self.set_ui_connection_status()
            return

        access_token = profile.access_token
        if access_token == "":
            self.set_ui_connection_status()
            return

        api_url = profile.api_url
        lens_url = profile.lens_url
        Utils.set_lens_url(lens_url)

        if self.is_token_expired(access_token):
            self.logout()
            self.set_ui_connection_status()
            return

        user = profile.user
        self.api = APIClient(
            self,
            "",
            "",
            api_url,
            lens_url,
            Utils.get_source_api_request(),
            Utils.get_version_source_api_request(),
            access_token,
            user,
        )
        self.after_login()

    def after_login(self):
        # do not forget to set the API for the workspacesModel
        profile = self.profile_manager.get_current_profile()
        self.workspacesModel.set_api(self.api)
        self.workspacesModel.set_profile(profile.name)

        # Set a timer to logout when token expires.
        # we know that the token is not expired
        self.set_token_expiration_timer(profile.access_token)

        # verify the status
        self.api.getStatus()
        self.set_ui_connection_status()
        self.leaveWorkspace()
        self.workspacesModel.refreshModel()
        self.switch_view()

    def finish_authentication(self, profile: Profile):
        profile.access_token = self.api.access_token
        profile.user = self.api.user
        self.profile_manager.update_profile(profile)
        self.after_login()

    def attempt_authenticate(self, profile: Profile, password: str):
        try:
            self.api = APIClient(
                self,
                profile.email,
                password,
                profile.api_url,
                profile.lens_url,
                Utils.get_source_api_request(),
                Utils.get_version_source_api_request(),
            )
            self.set_ui_connection_status()
            # do not forget to set the API for the workspacesModel
            self.workspacesModel.set_api(self.api)
            self.workspacesModel.set_profile(profile.name)
            self.api.authenticate()
        except APIClientAuthenticationException as e:
            logger.warn(e)
            return True  # try again
        except APIClientException as e:
            logger.error(e)
            self.initialize_anonymous_api()
            self.workspacesModel.set_api(None)
            return False  # Do not try again

        # Check if the request was successful (201 status code)
        if self.api.access_token is None:
            logger.warn("Authentication failed")
            return False  # Do not try again

        self.finish_authentication(profile)
        return False

    def prompt_for_login(self):
        profile = self.profile_manager.get_current_profile()
        if profile is None:
            self.to_no_profile_selected()
            return False

        dialog = LoginDialog(
            profile.name,
            profile.lens_url,
            profile.api_url,
            profile.email,
            parent=self,
        )
        result = dialog.exec()

        if result == QtGui.QDialog.Rejected:
            return False

        return self.attempt_authenticate(profile, dialog.get_password())

    def login_out_triggered(self):
        if self.is_logged_in():
            self.profile_manager.set_current_profile_logged_in(False)
            self.logout()
            self.set_ui_connection_status()
        else:
            self.profile_manager.set_current_profile_logged_in(True)
            self.try_login()
            if not self.is_logged_in():
                self.login()
                if self.is_logged_in():
                    self.after_login()

    def login(self):
        try_login = True
        while try_login:
            try_login = self.prompt_for_login()

    def disconnect(self):
        self.api.disconnect()
        self.set_ui_connection_status()
        if self.currentWorkspaceModel:
            self.setWorkspaceModel()

        self.hideFileDetails()

    def clear_workspace_view_data(self):
        self.current_workspace = None
        self.currentWorkspaceModel = None
        self.form.fileList.setModel(None)
        self.form.fileGrid.setModel(None)
        if self.workspacesModel:
            self.workspacesModel.removeWorkspaces()
        self.workspacesModel = None
        self.form.workspaceListView.setModel(self.workspacesModel)
        self.workspaceListChanged()
        self.switch_view()
        self.form.workspaceNameLabel.setText("")
        self.showDetailsPlaceholder()

    def to_no_profile_selected(self):
        self.clear_workspace_view_data()
        if self.api:
            self.api.setStatus(ConnStatus.NO_SERVER_SELECTED)
        self.profile_manager.set_current_profile(None)
        if self.login_out_action:
            self.login_out_action.setEnabled(False)

    def logout(self):
        if self.api:
            self.api.logout()
            self.set_ui_connection_status()

        if self.currentWorkspaceModel:
            self.setWorkspaceModel()

        self.hideFileDetails()
        if hasattr(self.form, "bookmarkStatusLabel"):
            self.hideBookmarks()
        self.set_ui_connection_status()
        self.leaveWorkspace()
        self.workspacesModel.refreshModel()
        self.switch_view()

    def is_token_expired(self, token):
        try:
            expiration_time = self.get_token_expiration_time(token)
        except ExpiredSignatureError:
            return True
        current_time = datetime.now()
        return current_time > expiration_time

    def set_token_expiration_timer(self, token):
        # Should be called when there is no risk for an expired signature
        # However, the code still handles the error gracefully.
        try:
            expiration_time = self.get_token_expiration_time(token)
            current_time = datetime.now()

            time_difference = expiration_time - current_time
            interval_milliseconds = max(0, time_difference.total_seconds() * 1000)
            if interval_milliseconds < MAX_INT32:
                # Create a QTimer that triggers only once when the token is expired
                self.token_timer = QtCore.QTimer()
                self.token_timer.setSingleShot(True)
                self.token_timer.timeout.connect(self.token_expired_handler)
                self.token_timer.start(interval_milliseconds)
        except ExpiredSignatureError as e:
            # unexpected
            self.logout()
            self.set_ui_connection_status()
            logger.error(e)

    def token_expired_handler(self):
        QMessageBox.information(
            None,
            "Token Expired",
            "Your authentication token has expired, you have been logged out.",
        )

        self.logout()

    def get_token_expiration_time(self, token):
        """Get a token expiration time.

        Should be called only when we assume that the token is not expired.

        Otherwise we log out and raise the exception again.  In case another
        exception happens, we do the same.
        """

        try:
            decoded_token = jwt.decode(
                token,
                audience="lens.ondsel.com",
                options={"verify_signature": False, "verify_aud": False},
            )
        except ExpiredSignatureError as e:
            raise e
        except Exception as e:
            self.logout()
            self.set_ui_connection_status()
            logger.error(e)
            raise e
        return datetime.fromtimestamp(decoded_token["exp"])

    def get_status_logged_in(self, status):
        profile = self.profile_manager.get_current_profile()
        user = profile.user
        users_name = user.get("name", "?")
        users_username = user.get("username", "?")
        if status == ConnStatus.CONNECTED:
            icon = self.ondselIcon
            status_txt = f"Logged in as {users_name} [<code>{users_username}</code>]"
        elif status == ConnStatus.DISCONNECTED:
            status_txt = "No network service"
            icon = self.ondselIconDisconnected

        return status_txt, icon

    def get_status_for_gui(self):
        status = self.api.status
        status_txt = "Starting Up"
        profile = self.profile_manager.get_current_profile()
        profile_name = f"({profile.name})" if profile else ""
        name = f"{self.api.getNameUser()} {profile_name}"
        icon = self.ondselIconDisconnected

        if self.toolBarItemAction is None:
            self.find_our_toolbaritem_action()

        if status == ConnStatus.CONNECTED or status == ConnStatus.DISCONNECTED:
            status_txt, icon = self.get_status_logged_in(status)
        elif status == ConnStatus.NO_SERVER_SELECTED:
            icon = self.ondselIconDisconnected
            status_txt = "No profile selected"
        elif status == ConnStatus.LOGGED_OUT:
            icon = self.ondselIconLoggedOut
            status_txt = "Logged out"

        return status, status_txt, name, icon

    def set_ui_connection_status(self):
        status, status_txt, name, icon = self.get_status_for_gui()
        if self.toolBarItemAction is not None:
            tool_tip = (
                "<p style='white-space:pre; margin-bottom:0.5em;'>"
                "  <b>Ondsel Lens Addon</b> (Ctrl+L)</p>"
                "<p style='white-space:pre; margin:0;'>"
                "  Show the Ondsel Lens Addon in an MDI view.</p>"
                f"<p>{status_txt}</p><p style='white-space:pre; margin-top:0.5em;'>"
                "  <i>OndselLens_OndselLens</i></p>"
            )
            self.toolBarItemAction.setToolTip(tool_tip)
            self.toolBarItemAction.setIcon(icon)
        if status is None:
            self.form.userBtn.setText("(starting)")
            self.login_out_action.setEnabled(False)
            self.login_out_action.setText("Log in")
        elif status == ConnStatus.LOGGED_OUT:
            self.form.userBtn.setText(name)  # api says "Local" when logged out
            self.login_out_action.setEnabled(True)
            self.login_out_action.setText("Log in")
        elif status == ConnStatus.CONNECTED:
            self.form.userBtn.setText(name)
            self.login_out_action.setEnabled(True)
            self.login_out_action.setText("Log out")
        elif status == ConnStatus.NO_SERVER_SELECTED:
            self.form.userBtn.setText("(no profile selected)")
            self.login_out_action.setEnabled(False)
            self.login_out_action.setText("Log in")
        else:  # DISCONNECTED
            self.form.userBtn.setText(name + " (disconnected)")
            self.login_out_action.setEnabled(True)
            self.login_out_action.setText("Log out")
        self.form.userBtn.setIcon(icon)

    def enterWorkspace(self, index):
        with wait_cursor():
            self.current_workspace = self.workspacesModel.data(index)
            self.setWorkspaceModel()

    def releaseWorkspaceModel(self):
        """The previous workspace no longer watches its folder (a watched
        folder can't be moved, e.g. into its organization folder)."""
        model = getattr(self, "currentWorkspaceModel", None)
        if model is not None and hasattr(model, "stopWatching"):
            model.stopWatching()

    def setWorkspaceModel(self):
        profile = self.profile_manager.get_current_profile()
        self.releaseWorkspaceModel()
        self.currentWorkspaceModel = ServerWorkspaceModel(
            self.current_workspace,
            apiClient=self.api,
            profile_name=profile.name,
            files_path=get_files_path(profile),
        )
        self.setWorkspaceNameLabel()
        self.currentWorkspaceModel.thumbnailProvider = self.fileThumbnails
        self.form.fileList.setModel(self.currentWorkspaceModel)
        self.form.fileGrid.setModel(self.currentWorkspaceModel)
        self.currentWorkspaceModel.modelReset.connect(self.updateFolderReadme)
        self.resetSearch()
        for view in (self.form.fileList, self.form.fileGrid):
            view.selectionModel().selectionChanged.connect(self.fileSelectionChanged)
        self.configureFileListColumns()
        self.switch_view()

    def leaveWorkspace(self):
        if self.current_workspace is None:
            return
        # self.newWorkspaceAction.setVisible(True)
        # self.synchronizeAction.setVisible(False)
        # self.synchronizeAction.triggered.disconnect()
        self.current_workspace = None
        self.releaseWorkspaceModel()
        self.currentWorkspaceModel = None
        self.form.fileList.setModel(None)
        self.form.fileGrid.setModel(None)
        self.resetSearch()
        self.workspacesModel.refreshModel()
        self.switch_view()
        self.form.workspaceNameLabel.setText("")
        self.showDetailsPlaceholder()

    def switch_view(self):
        isFileView = self.current_workspace is not None
        self.form.txtExplain.setVisible(False)

        header = getattr(self, "workspaceListHeader", None)
        if isFileView:
            self.form.workspaceListView.setVisible(False)
            if header is not None:
                header.setVisible(False)
            self.form.WorkspaceDetails.setVisible(True)
            self.form.workspaceSplitter.setVisible(True)
        else:
            self.form.WorkspaceDetails.setVisible(False)
            self.form.workspaceSplitter.setVisible(False)
            self.form.workspaceListView.setVisible(True)
            if header is not None:
                header.setVisible(True)

    def backClicked(self):
        with wait_cursor():
            if self.current_workspace is None:
                return
            subPath = self.currentWorkspaceModel.subPath

            if subPath == "":
                self.leaveWorkspace()
            else:
                self.currentWorkspaceModel.openParentFolder()
                self.setWorkspaceNameLabel()
                self.hideFileDetails()

    def handle_request(self, func):
        """Handle a function that raises an exception from requests."""
        try:
            func()
        except requests.exceptions.RequestException as e:
            logger.debug(e)

    def handle(self, func):
        """Handle a function that raises an APICLientException.

        Issue warning/errors and possibly log out the user, making
        it still possible to use the addon.

        If the user is disconnected before the call, we simply try the call but
        ignore any warning if it doesn't succeed.  If the call succeeds but we
        were not connected, it means we are connected again, so we set the UI
        to be connected.

        Returns true if the user is disconnected

        """
        func()
        self.set_ui_connection_status()
        # connected_before_call = self.is_connected()
        # try:
        #     func()
        #     if not connected_before_call:
        #         # since the call succeeds, it may mean we are connected again
        #         if self.is_connected():
        #             # check if we are connected right now
        #             logger.info("The connection to the Lens service is restored.")
        #     return False
        # except APIClientConnectionError as e:
        #     if connected_before_call:
        #         if logger.level <= logging.DEBUG:
        #             logger.warn(e)
        #         else:
        #             logger.warn("Disconnected from the Lens service.")
        # except APIClientRequestException as e:
        #     if connected_before_call:
        #         if logger.level <= logging.DEBUG:
        #             logger.warn(e)
        #         else:
        #             logger.warn("Error encountered from the Lens service.")
        # except APIClientAuthenticationException as e:
        #     logger.warn(e)
        #     logger.warn("Logging out")
        #     self.logout()
        # except APIClientTierException as e:
        #     self.show_tier_dialog(str(e))
        # except APIClientException as e:
        #     logger.error("Uncaught exception:")
        #     logger.error(e)
        #     logger.warn("Logging out")
        #     self.logout()
        # self.set_ui_connectionStatus()
        # return True

    def show_tier_dialog(self, message):
        dialog = QMessageBox()
        dialog.setWindowTitle("Please upgrade your tier")
        dialog.setTextFormat(QtCore.Qt.RichText)
        dialog.setText(f"{message} Please upgrade your tier:")
        dialog.setInformativeText(
            "<a href='https://ondsel.com/pricing'>Ondsel Pricing</a>"
        )
        dialog.setStandardButtons(QMessageBox.Ok)

        dialog.exec()

    def tryOpenPathFile(self, pathFile):
        warning = f"FreeCAD cannot open {pathFile}"
        if Utils.isOpenableByFreeCAD(pathFile):
            if not self.restoreFile(pathFile):
                if os.path.exists(pathFile):
                    logger.debug(f"Opening file: {pathFile}")
                    FreeCAD.loadFile(pathFile)
                else:
                    logger.warn(warning)
        else:
            logger.warn(warning)

    def openFile(self, index):
        """Open a file

        throws an APIClientException
        """
        wsm = self.currentWorkspaceModel
        fileItem = wsm.data(index, WorkspaceModel.FileItemRole)
        if fileItem.is_folder:
            wsm.openDirectory(index)
        else:
            pathFile = Utils.joinPath(wsm.getFullPath(), fileItem.name)
            if not os.path.isfile(pathFile):
                wsm.downloadFile(fileItem)
                # wsm has refreshed
            self.tryOpenPathFile(pathFile)

    def setupBackButton(self):
        """A clear "Back" button; Alt+Left and the mouse's back button work
        too."""
        button = self.form.buttonBack
        button.setText("Back")
        button.setIcon(make_back_icon(self.palette().color(QtGui.QPalette.ButtonText)))
        button.setIconSize(QtCore.QSize(16, 16))
        button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        button.setMinimumHeight(32)
        button.setCursor(QtCore.Qt.PointingHandCursor)
        button.setStyleSheet(BACK_BUTTON_STYLE)

        QShortcut = getattr(QtWidgets, "QShortcut", None) or QtGui.QShortcut
        self.backShortcut = QShortcut(QtGui.QKeySequence("Alt+Left"), self.form)
        self.backShortcut.activated.connect(self.backClicked)

        def mouseBack(obj, event):
            if (
                event.type() == QtCore.QEvent.MouseButtonPress
                and event.button() == QtCore.Qt.BackButton
                and self.current_workspace is not None
            ):
                self.backClicked()
                return True
            return False

        self.mouseBackFilter = EventHandlerFilter(mouseBack, self)
        for name in ("fileList", "fileGrid", "searchResults", "searchGrid"):
            view = getattr(self.form, name, None)
            if view is not None:
                view.viewport().installEventFilter(self.mouseBackFilter)

        # a bit bigger than the rest of the UI (style sheet: FreeCAD's theme
        # overrides fonts set with setFont)
        size = QtWidgets.QApplication.font().pointSizeF()
        size = round((size if size > 0 else 9) * 1.2, 1)
        self.form.workspaceNameLabel.setStyleSheet(
            f"font-size: {size}pt; font-weight: 600;"
        )
        self.form.workspaceNameLabel.setContentsMargins(6, 0, 0, 0)

    def setWorkspaceNameLabel(self):
        wsm = self.currentWorkspaceModel
        workspacePath = wsm.getWorkspacePath()
        if len(workspacePath) > MAX_LENGTH_WORKSPACE_NAME:
            lengthPrefix = (MAX_LENGTH_WORKSPACE_NAME - len(ELLIPSES)) // 2
            lengthSuffix = lengthPrefix
            workspacePath = (
                workspacePath[:lengthPrefix] + ELLIPSES + workspacePath[-lengthSuffix:]
            )
        self.form.workspaceNameLabel.setText(workspacePath.replace("/", "  ›  "))
        self.form.workspaceNameLabel.setToolTip(wsm.getWorkspacePath())
        parent = os.path.dirname(wsm.subPath) if wsm.subPath else None
        if parent is None:
            where = "all workspaces"
        else:
            where = os.path.basename(parent) or wsm.getWorkspacePath().split("/")[0]
        self.form.buttonBack.setToolTip(f"Back to {where} (Alt+Left)")

    def fileListDoubleClicked(self, index):
        with wait_cursor():
            self.openFile(index)
            self.setWorkspaceNameLabel()

    # ####
    # Downloading files
    # ####

    def confirmFileTransfer(self, message, transferMessage):
        msg_box = QMessageBox()
        msg_box.setWindowTitle("Confirmation")
        msg_box.setText(
            f"{message} {transferMessage}\nAre you sure you want to proceed?"
        )
        msg_box.setIcon(QMessageBox.Warning)
        msg_box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        msg_box.setDefaultButton(QMessageBox.No)

        return msg_box.exec_() == QMessageBox.Yes

    def confirmDownload(self, message):
        return self.confirmFileTransfer(
            message, "Downloading will override this local version."
        )

    def downloadFileIndex(self, index):
        wsm = self.currentWorkspaceModel
        file_item = wsm.files[index.row()]
        self.downloadFileFileItem(file_item)

    def downloadVersionConfirm(self, fileItem, version):
        """Download a version after asking confirmation.

        Refreshes the workspace model in any case.
        """
        wsm = self.currentWorkspaceModel
        if fileItem.status == FileStatus.LOCAL_COPY_OUTDATED:
            msg = "The local copy is outdated compared to the active version."
            if not self.confirmDownload(msg):
                wsm.refreshModel()
                return False
        elif fileItem.status == FileStatus.UNTRACKED:
            # should not happen as the menu should not be enabled
            logger.error("It is not possible to download an untracked file")
            return False
        elif fileItem.status == FileStatus.SERVER_COPY_OUTDATED:
            msg = "The local copy is newer than the active version."
            if not self.confirmDownload(msg):
                wsm.refreshModel()
                return False

        return wsm.downloadVersion(fileItem, version)

    def downloadVersion(self, fileItem, version):
        """Download a version.

        Refreshes the workspace model in any case.
        """
        versionModel = self.form.versionsView.model()
        wsm = self.currentWorkspaceModel

        # if the current file is already a version, then simply download
        if versionModel.getOnDiskVersionId(fileItem):
            return wsm.downloadVersion(fileItem, version)
        else:
            return self.downloadVersionConfirm(fileItem, version)

    def downloadFileFileItem(self, fileItem):
        """Download a file based on a fileItem.

        Refreshes the wsm in any case.
        """
        wsm = self.currentWorkspaceModel
        if fileItem.status == FileStatus.LOCAL_COPY_OUTDATED:
            msg = "The local copy is outdated compared to the active version."
            if not self.confirmDownload(msg):
                wsm.refreshModel()
                return
        elif fileItem.status == FileStatus.UNTRACKED:
            # should not happen as the menu should not be enabled
            logger.error("It is not possible to download an untracked file")
            return
        elif fileItem.status == FileStatus.SERVER_COPY_OUTDATED:
            msg = "The local copy is newer than the active version."
            if not self.confirmDownload(msg):
                wsm.refreshModel()
                return
        elif fileItem.status == FileStatus.SYNCED:
            logger.info("This file is already in sync")
            wsm.refreshModel()
            return
        wsm.downloadFile(fileItem)
        if Utils.isOpenableByFreeCAD(fileItem.getPath()):
            self.updateThumbnail(fileItem)

    def restoreFile(self, pathFile):
        # iterate over the files
        for doc in FreeCAD.listDocuments().values():
            if doc.FileName == pathFile:
                doc.restore()
                return True
        return False

    def handle_api_call(self, func, message):
        """Handle an API call.

        We assume here that the user is logged in or disconnected.  With a
        connection, we should get status ok and we shouldn't do anything.
        Otherwise, we report the error and refresh the model (workspace model
        or the workspacesmodel)
        """
        api_result = fancy_handle(func)
        if api_result == APICallResult.OK:
            pass
        elif api_result == APICallResult.DISCONNECTED:
            self.refreshModel()
            logger.warning(f"Disconnected from server. {message}")
        elif api_result == APICallResult.NOT_LOGGED_IN:
            # this should not happen as the user should not have access to
            # the share links while logged out.
            self.refreshModel()
            logger.error(f"Not logged in. {message}")
        else:
            # this should really not happen
            self.refreshModel()
            logger.error(f"Unknown error: {message}")

    def versionClicked(self, row, chooseFolder=False):
        """Open a version in FreeCAD without overwriting the local file.

        - the version that is on disk opens the local file,
        - the active version is downloaded into the workspace only when there
          is no local file yet,
        - any other version opens as a separate copy in the cache folder
          (Part_v2024-05-12_1403.FCStd, see version_copies), next to the
          local file.  A dialog asks where to save it (unless the user turned
          that off); chooseFolder always shows the dialog.
        """
        versionModel = self.form.versionsView.model()
        if not isinstance(versionModel, OndselVersionModel):
            return
        version = versionModel.data(versionModel.index(row, 0), QtCore.Qt.UserRole)
        if version is None:
            return
        fileItem = versionModel.fileItem
        wsm = self.currentWorkspaceModel
        localPath = fileItem.getPath()
        localExists = os.path.isfile(localPath)

        if localExists and versionModel.isOnDisk(version):
            self.openOrActivate(localPath)
            return

        if not localExists and versionModel.isActive(version):

            def tryDownload():
                wsm.downloadFile(fileItem)  # refreshes wsm
                self.refreshVersionDetails(versionModel, fileItem)
                self.openOrActivate(localPath)

            with wait_cursor():
                self.handle_api_call(tryDownload, "Failed to download the file.")
            return

        p = Utils.get_param_group()
        folder = p.GetString(VERSION_FOLDER_PARAM, "")

        def openCopyIfOpen(folder):
            """A copy that is open already is shown as it is (it may have
            changes)."""
            copyPath = version_copies.version_copy_path(fileItem.name, version, folder)
            if self.findOpenDocument(copyPath) is None:
                return False
            self.openOrActivate(copyPath)
            return True

        if not chooseFolder and (openCopyIfOpen("") or openCopyIfOpen(folder)):
            return

        if chooseFolder or p.GetBool(VERSION_ASK_PARAM, True):
            dialog = OpenVersionDialog(
                fileItem.name,
                version,
                versionModel.versionDate(version),
                folder,
                getattr(wsm, "path", ""),
                p.GetBool(VERSION_ASK_PARAM, True),
                self,
            )
            if dialog.exec_() != QtWidgets.QDialog.Accepted:
                return
            folder = dialog.folder()
            p.SetString(VERSION_FOLDER_PARAM, folder)
            p.SetBool(VERSION_ASK_PARAM, dialog.askEveryTime())
            if openCopyIfOpen(folder):
                return

        def tryOpenCopy():
            try:
                path = version_copies.download_version_copy(
                    self.api,
                    fileItem.name,
                    version,
                    os.path.dirname(localPath),
                    folder,
                )
            except OSError as e:
                QMessageBox.warning(
                    self, "Open version", f"Could not save the version: {e}"
                )
                return
            self.openOrActivate(path)

        with wait_cursor():
            self.handle_api_call(tryOpenCopy, "Failed to download the version.")

    def refreshVersionDetails(self, versionModel, fileItem):
        """After the file changed on disk or on Lens (wsm has refreshed)."""
        wsm = self.currentWorkspaceModel
        newFileItem = wsm.getFileItemFileId(fileItem.serverFileDict["_id"])
        if newFileItem is None:
            return None
        versionModel.fileItem = newFileItem
        versionModel.refreshModel(newFileItem)
        self.currentDetailsFileItem = newFileItem
        self.selectVersionRow(versionModel.getCurrentIndex())
        self.updateFileStatusLabel(newFileItem)
        self.updateThumbnail(newFileItem)
        return newFileItem

    def findOpenDocument(self, path):
        """The FreeCAD document that has path as its file, or None."""
        wanted = os.path.normcase(os.path.abspath(path))
        for doc in FreeCAD.listDocuments().values():
            file_name = getattr(doc, "FileName", "")
            if file_name and os.path.normcase(os.path.abspath(file_name)) == wanted:
                return doc
        return None

    def openOrActivate(self, path):
        """Open a file in FreeCAD, or bring its tab to the front when it is
        open already (keeping unsaved changes)."""
        doc = self.findOpenDocument(path)
        if doc is None:
            self.tryOpenPathFile(path)
            return
        FreeCAD.setActiveDocument(doc.Name)
        try:
            mdi = FreeCADGui.getMainWindow().findChild(QtWidgets.QMdiArea)
            for window in mdi.subWindowList() if mdi else []:
                widget = window.widget() or window
                title = widget.windowTitle().replace("[*]", "")
                if title == doc.Label or title.startswith(doc.Label + " : "):
                    mdi.setActiveSubWindow(window)
                    break
        except Exception as e:  # best effort, the document is active anyway
            logger.debug(f"Could not show the tab of {path}: {e}")

    def get_local_pixmap(self, path, file_name) -> QPixmap:
        return Utils.extract_thumbnail(f"{path}/{file_name}")

    def get_server_pixmap(self, fileItem) -> QPixmap:
        modelId = fileItem.getModelId()
        if not modelId:
            return None

        fileName = fileItem.name
        path = self.currentWorkspaceModel.getFullPath()
        return self.getServerThumbnail(fileName, path, modelId)

    def get_default_pixmap(self) -> QPixmap:
        return QPixmap(f"{Utils.mod_path}/Resources/thumbTest.png")

    def get_pixmap(self, fileItem) -> QPixmap:
        file_name = fileItem.name
        path = self.currentWorkspaceModel.getFullPath()
        pixmap = self.get_local_pixmap(path, file_name)
        # A local STEP/STL file is rendered in the background; until then the
        # thumbnail of Lens (if any) is shown.  Big or Lens only STL files get
        # the STL icon.
        self.detailsThumbnailPending = None
        provider = getattr(self, "fileThumbnails", None)
        is_local = os.path.isfile(Utils.joinPath(path, file_name))
        if (
            pixmap is None
            and provider is not None
            and is_rendered(file_name)
            and (is_local or is_stl(file_name))
        ):
            pixmap = provider.pixmap(fileItem, path)
            if pixmap is None and is_local:
                self.detailsThumbnailPending = (path, file_name)
        if pixmap is None:
            pixmap = self.get_server_pixmap(fileItem)

        if pixmap is None:
            pixmap = self.get_default_pixmap()

        return pixmap

    def setThumbnail(self, pixmap, overlay=False):
        """Show a thumbnail; it is scaled to the space the user gives it.

        overlay: the pixmap is a loading/unavailable state, not a real thumbnail.
        """
        if pixmap is None or pixmap.isNull():
            pixmap = self.get_default_pixmap()
        self.thumbnailPixmap = pixmap
        if not overlay:
            self.realThumbnailPixmap = pixmap
        self.rescaleThumbnail()

    def rescaleThumbnail(self):
        """Fit the thumbnail to the header pane: as tall as the pane, at most
        half of its width (the share the layout gives it).  Only a maximum width
        is set on the label so it never stops the user from shrinking the pane."""
        label = self.form.thumbnail_label
        header = self.form.fileHeader
        pixmap = getattr(self, "thumbnailPixmap", None)
        if pixmap is None or pixmap.isNull():
            return
        # Without the versions/links tabs (e.g. a file not on Lens) the header
        # gets the whole pane: keep the preview at the height the user chose.
        markdown = getattr(self, "markdownDetailsMode", False)
        if self.form.detailsTabs.isVisible() and not markdown:
            self.previewHeight = header.height()
        height = header.height()
        if not self.form.detailsTabs.isVisible():
            height = min(height, getattr(self, "previewHeight", 260))
        width = int(header.width() * 0.5) - THUMBNAIL_INSET
        height -= THUMBNAIL_INSET
        if width < 2 or height < 2:
            return
        scaled = pixmap.scaled(
            width, height, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
        )
        # the card hugs the image (maximum sizes never block shrinking the pane)
        label.setMaximumWidth(
            max(scaled.width() + THUMBNAIL_INSET, label.minimumWidth())
        )
        label.setMaximumHeight(
            max(scaled.height() + THUMBNAIL_INSET, label.minimumHeight())
        )
        label.setPixmap(scaled)

    def thumbnailEvent(self, obj, event):
        """Drag the thumbnail up/down to resize it, double-click to enlarge."""
        QEvent = QtCore.QEvent
        etype = event.type()
        splitter = self.form.detailsSplitter
        if etype == QEvent.MouseButtonDblClick:
            self.thumbnailDrag = None
            self.showThumbnailPreview()
            return True
        if etype == QEvent.MouseButtonPress and event.button() == QtCore.Qt.LeftButton:
            self.thumbnailDrag = (event_global_y(event), splitter.sizes())
            return True
        drag = getattr(self, "thumbnailDrag", None)
        if etype == QEvent.MouseMove and drag:
            start_y, sizes = drag
            total = sum(sizes)
            top = sizes[0] + event_global_y(event) - start_y
            top = max(THUMBNAIL_MIN_HEIGHT, min(top, total - TABLES_MIN_HEIGHT))
            splitter.setSizes([top, total - top])
            return True
        if etype == QEvent.MouseButtonRelease and drag:
            self.thumbnailDrag = None
            self.saveSplitterState(splitter, "detailsSplitterState")
            return True
        return False

    def showThumbnailPreview(self):
        """Show the thumbnail in a larger window."""
        pixmap = getattr(self, "thumbnailPixmap", None)
        if pixmap is None or pixmap.isNull():
            return
        screen = QApplication.primaryScreen().availableGeometry()
        max_side = int(min(screen.width(), screen.height()) * 0.7)
        # enlarge small thumbnails, but not beyond 4x (it would only get blurry)
        side = min(max_side, max(pixmap.width(), pixmap.height()) * 4)
        scaled = pixmap.scaled(
            side, side, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
        )

        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(self.form.fileNameLabel.text() or "Preview")
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.setContentsMargins(8, 8, 8, 8)
        image = QtWidgets.QLabel(dialog)
        image.setPixmap(scaled)
        image.setAlignment(QtCore.Qt.AlignCenter)
        image.setToolTip("Click to close")
        image.mousePressEvent = lambda event: dialog.accept()
        layout.addWidget(image)
        dialog.exec_()

    def updateThumbnail(self, fileItem):
        """Show the thumbnail of the file itself (not of a selected version)."""
        self.thumbnailVersionId = None  # ignore version thumbnails still loading
        self.form.thumbnail_label.setToolTip(
            "Drag up or down to resize the preview. Double-click to enlarge."
        )
        self.setThumbnail(self.get_pixmap(fileItem))

    def hideLinkVersionDetails(self):
        self.form.viewOnlineBtn.setVisible(False)
        self.form.makeActiveBtn.setVisible(False)
        self.form.linkDetails.setVisible(False)
        self.showFileDetailsPanel()
        self.form.linksView.setModel(None)
        self.setVersionListModel(None)

    def fileListClickedConnected(self, file_item):
        self.leaveMarkdownDetails()
        self.currentDetailsFileItem = file_item
        fileName = file_item.name
        modelId = file_item.getModelId()
        # if file_item.serverFileDict and "modelId" in file_item.serverFileDict:
        #     # currentModelId is used for the server model and is necessary to
        #     # open models online
        #     self.currentModelId = file_item.serverFileDict["modelId"]
        self.updateThumbnail(file_item)
        self.form.fileNameLabel.setText(fileName)
        self.updateFileStatusLabel(file_item)

        version_model = None
        self.links_model = None

        self.form.thumbnail_label.show()
        self.form.fileNameLabel.show()
        self.showFileDetailsPanel()

        # It seems an idea to have the values below as default to then set them when
        # initializing the models succeeds.  However, this leads to a jumping file list,
        # so the nested function below is a better option, using it wherever we need to
        # turn it off.
        def hideDetails():
            self.form.viewOnlineBtn.setVisible(False)
            self.form.linkDetails.setVisible(False)
            self.form.makeActiveBtn.setVisible(False)

        if modelId is not None:

            def tryInitModels():
                self.links_model = ShareLinkModel(modelId, self.api)
                nonlocal version_model
                version_model = OndselVersionModel(modelId, self.api, file_item)
                self.form.viewOnlineBtn.setVisible(True)
                self.form.linkDetails.setVisible(True)
                # the Make active button follows the selected version

            self.handle_api_call(tryInitModels, "")
        else:
            hideDetails()

        self.form.linksView.setModel(self.links_model)
        if self.links_model is not None:
            for signal in (
                self.links_model.rowsInserted,
                self.links_model.rowsRemoved,
                self.links_model.modelReset,
            ):
                signal.connect(self.updateDetailsTabTitles)
        self.setVersionListModel(version_model)
        self.updateDetailsTabTitles()

    def updateDetailsTabTitles(self, *args):
        """Show the number of versions and share links in the tab titles."""
        tabs = self.form.detailsTabs
        for widget, title, model in (
            (self.form.versionsTab, "Versions", self.form.versionsView.model()),
            (self.form.linksTab, "Share links", self.form.linksView.model()),
        ):
            count = model.rowCount() if model is not None else 0
            text = f"{title} ({count})" if count else title
            tabs.setTabText(tabs.indexOf(widget), text)

    def hideFileDetails(self, message=DETAILS_PLACEHOLDER):
        """Hide all the links/thumbnails/etc and show a hint instead"""
        self.currentDetailsFileItem = None
        self.form.viewOnlineBtn.setVisible(False)
        self.form.makeActiveBtn.setVisible(False)
        self.form.linkDetails.setVisible(False)
        self.showDetailsPlaceholder(message)

    def fileListClickedDisconnected(self, file_name):
        self.leaveMarkdownDetails()
        path = self.currentWorkspaceModel.getFullPath()
        pixmap = self.get_local_pixmap(path, file_name)
        self.form.thumbnail_label.show()
        self.thumbnailVersionId = None
        self.setThumbnail(pixmap)
        self.form.fileNameLabel.setText(file_name)
        self.form.fileNameLabel.show()
        self.currentDetailsFileItem = None
        self.setStatusBadge("Offline", muted_color(self.form.fileStatusLabel))
        self.form.fileStatusLabel.setText("Not connected to Lens")
        self.updateSyncAction(None)
        self.hideLinkVersionDetails()

    def fileListClicked(self, index):
        # This function is also executed once in case of a double click. It is best to
        # do as little modifications to the state as possible.
        with wait_cursor():
            selected = self.selectedFileItems()
            if len(selected) > 1:
                self.showSelectionPanel(selected)
                return
            if len(selected) == 1:
                # with Ctrl+click the clicked item may just have been deselected
                file_item = selected[0]
            elif self.activeFileView().selectionModel() is not None:
                self.showDetailsPlaceholder()
                return
            else:
                file_item = self.currentWorkspaceModel.data(
                    index, WorkspaceModel.FileItemRole
                )
            fileName = file_item.name
            self.shownDetailsKey = self.detailsKey(file_item)
            # self.currentModelId = None
            if file_item.is_folder:
                self.showSelectionPanel([file_item])
            elif is_markdown(file_item.name):
                self.showMarkdownDetails(file_item)
            elif Utils.isOpenableByFreeCAD(file_item.getPath()):
                if self.is_connected():
                    self.fileListClickedConnected(file_item)
                else:
                    self.fileListClickedDisconnected(fileName)
            else:
                self.hideFileDetails(
                    f"{file_item.name}\n\nNo preview available for this file type"
                )

    def getServerThumbnail(self, fileName, path, fileId):
        # check if we have stored the thumbnail locally already.
        if not os.path.exists(f"{path}/.thumbnails"):
            os.makedirs(f"{path}/.thumbnails")
        localThumbPath = f"{path}/.thumbnails/{fileName}.png"
        if os.path.exists(localThumbPath):
            pixmap = QPixmap(localThumbPath)
        else:
            pixmap = self.currentWorkspaceModel.getServerThumbnail(fileId)
            if pixmap is not None:
                pixmap.save(localThumbPath, "PNG")
        return pixmap

    def setVersionListModel(self, model):
        view = self.form.versionsView
        if model is None:
            view.setModel(None)
            self.form.versionMessage.clear()
            self.form.openVersionBtn.setEnabled(False)
            self.form.detailsTabs.setVisible(False)
        else:
            view.setModel(model)
            # Message is the last column and takes the remaining width
            if not self.prepareResizableColumns(view, "versionsHeaderState"):
                for column in (
                    OndselVersionModel.COL_DATE,
                    OndselVersionModel.COL_AUTHOR,
                    OndselVersionModel.COL_STATUS,
                ):
                    view.resizeColumnToContents(column)
            view.selectionModel().currentRowChanged.connect(
                self.versionSelectionChanged
            )
            self.form.detailsTabs.setVisible(True)
            self.selectVersionRow(model.getCurrentIndex())

    def selectVersionRow(self, row):
        view = self.form.versionsView
        model = view.model()
        if model is None or not (0 <= row < model.rowCount()):
            return
        index = model.index(row, 0)
        # A selection made by the code (not by the user) keeps showing the
        # thumbnail of the file itself
        self.programmaticVersionSelection = True
        try:
            view.setCurrentIndex(index)
            view.scrollTo(index)
            # setCurrentIndex doesn't emit when the row is unchanged, so update
            # the details explicitly
            self.versionSelectionChanged(index, None)
        finally:
            self.programmaticVersionSelection = False

    def versionSelectionChanged(self, current, previous=None):
        model = self.form.versionsView.model()
        if (
            not isinstance(model, OndselVersionModel)
            or current is None
            or not current.isValid()
        ):
            self.form.versionMessage.clear()
            self.form.openVersionBtn.setEnabled(False)
            self.form.makeActiveBtn.setVisible(False)
            return

        version = model.data(model.index(current.row(), 0), QtCore.Qt.UserRole)
        date = html.escape(model.versionDate(version))
        author = html.escape(model.versionAuthor(version))
        status = html.escape(model.versionStatus(version))
        message = model.versionMessage(version) or "(no message)"
        message = html.escape(message).replace("\n", "<br>")

        header = f"<b>{date}</b>"
        if author:
            header += f" &nbsp;·&nbsp; {author}"
        if status:
            header += f" &nbsp;·&nbsp; <i>{status}</i>"
        self.form.versionMessage.setHtml(f"<p>{header}</p><p>{message}</p>")

        # Any version can be opened: the one on disk opens the local file,
        # others open as a separate copy
        self.form.openVersionBtn.setEnabled(True)
        self.form.makeActiveBtn.setVisible(not model.isActive(version))
        self.form.makeActiveBtn.setToolTip(
            f"Make the selected version ({model.versionDate(version)}) the "
            "active version on Lens"
        )

        if not getattr(self, "programmaticVersionSelection", False):
            self.showVersionThumbnail(model, version)

    # ####
    # Version thumbnails
    # ####

    def versionThumbnailCachePath(self, version_id):
        wsm = self.currentWorkspaceModel
        if wsm is None:
            return None
        cache_dir = Utils.joinPath(wsm.getFullPath(), ".thumbnails/versions")
        return Utils.joinPath(cache_dir, f"{version_id}.png")

    def showVersionThumbnail(self, model, version):
        """Show the thumbnail of the version the user selected."""
        version_id = version["_id"]
        self.thumbnailVersionId = version_id
        date = model.versionDate(version)
        self.form.thumbnail_label.setToolTip(
            f"Preview of the version of {date}\n"
            "Drag up or down to resize the preview. Double-click to enlarge."
        )

        # 1. The version on disk: the thumbnail of the local file
        if model.isOnDisk(version):
            self.updateThumbnail(model.fileItem)
            return

        # 2. Thumbnails of server versions never change, so they are cached
        cache_path = self.versionThumbnailCachePath(version_id)
        if cache_path and os.path.isfile(cache_path):
            pixmap = QPixmap(cache_path)
            if not pixmap.isNull():
                self.setThumbnail(pixmap)
                return

        # 3. Load it in the background, meanwhile show a loading state
        base = getattr(self, "realThumbnailPixmap", None)
        self.setThumbnail(self.loadingPixmap(base), overlay=True)
        is_fcstd = Utils.is_freecad_document(model.fileItem.name)
        self.versionThumbnailLoader.load(self.api, version, is_fcstd)

    def versionThumbnailLoaded(self, version_id, data):
        pixmap = QPixmap()
        if data:
            pixmap.loadFromData(data)
        if not pixmap.isNull():
            cache_path = self.versionThumbnailCachePath(version_id)
            if cache_path:
                try:
                    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                    with open(cache_path, "wb") as f:
                        f.write(data)
                except OSError as e:
                    logger.debug(f"Could not cache the version thumbnail: {e}")
        # The user may have selected another version in the meantime
        if version_id != getattr(self, "thumbnailVersionId", None):
            return
        if pixmap.isNull():
            self.setThumbnail(self.unavailablePixmap(), overlay=True)
        else:
            self.setThumbnail(pixmap)

    def loadingPixmap(self, base):
        return self.overlayPixmap(base, "Loading preview\u2026")

    def unavailablePixmap(self):
        return self.overlayPixmap(
            self.get_default_pixmap(), "No preview for this version"
        )

    def overlayPixmap(self, base, text):
        """A dimmed copy of a pixmap with a centered text."""
        if base is None or base.isNull():
            base = self.get_default_pixmap()
        # work at a decent size so the text stays readable when scaled
        side = 256
        result = base.scaled(
            side, side, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation
        )
        painter = QtGui.QPainter(result)
        painter.fillRect(result.rect(), QtGui.QColor(0, 0, 0, 140))
        painter.setPen(QtGui.QColor(235, 235, 235))
        font = painter.font()
        font.setPointSizeF(max(font.pointSizeF(), 9) * 1.3)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(
            result.rect().adjusted(8, 8, -8, -8),
            QtCore.Qt.AlignCenter | QtCore.Qt.TextWordWrap,
            text,
        )
        painter.end()
        return result

    def openSelectedVersion(self, chooseFolder=False):
        index = self.form.versionsView.currentIndex()
        if index.isValid():
            self.versionClicked(index.row(), chooseFolder)

    def showVersionContextMenu(self, pos):
        view = self.form.versionsView
        model = view.model()
        index = view.indexAt(pos)
        if not isinstance(model, OndselVersionModel) or not index.isValid():
            return
        view.setCurrentIndex(index)
        version = model.data(model.index(index.row(), 0), QtCore.Qt.UserRole)
        menu = QtWidgets.QMenu(view)
        menu.addAction("Open", lambda: self.openSelectedVersion())
        chooseAction = menu.addAction(
            "Open in…", lambda: self.openSelectedVersion(chooseFolder=True)
        )
        # the version on disk opens the local file, there is nothing to save
        chooseAction.setEnabled(
            not (model.isOnDisk(version) and os.path.isfile(model.fileItem.getPath()))
        )
        menu.addSeparator()
        activeAction = menu.addAction("Make active", self.makeActive)
        activeAction.setEnabled(not model.isActive(version))
        menu.exec_(view.viewport().mapToGlobal(pos))

    def updateFileStatusLabel(self, file_item):
        """Show the sync status and modified date under the file name."""
        wsm = self.currentWorkspaceModel
        status = wsm.fileStatus(file_item) if wsm and file_item else ""
        color = status.color() if isinstance(status, FileStatus) else None
        self.setStatusBadge(
            str(status) if status else "",
            color or muted_color(self.form.fileStatusLabel),
        )
        modified = ""
        if file_item is not None and not file_item.is_folder:
            modified = format_timestamp_ms(file_item.updatedAt)
        self.form.fileStatusLabel.setText(f"Modified {modified}" if modified else "")
        self.updateSyncAction(file_item)

    def updateSyncAction(self, file_item):
        """Show the upload/download button and hint that fit the file status."""
        wsm = self.currentWorkspaceModel
        status = wsm.fileStatus(file_item) if wsm and file_item else ""
        action = SYNC_ACTIONS.get(status) if isinstance(status, FileStatus) else None
        if action is None or not self.is_connected():
            self.form.syncBtn.setVisible(False)
            self.form.fileHintLabel.setVisible(False)
            return
        text, _, hint = action
        self.form.syncBtn.setText(text)
        self.form.syncBtn.setToolTip(hint)
        self.form.syncBtn.setVisible(True)
        self.form.fileHintLabel.setText(hint)
        self.form.fileHintLabel.setVisible(True)

    def syncCurrentFile(self):
        """Upload or download the file shown in the details, then show its
        new state."""
        file_item = getattr(self, "currentDetailsFileItem", None)
        wsm = self.currentWorkspaceModel
        if file_item is None or wsm is None:
            return
        action = SYNC_ACTIONS.get(wsm.fileStatus(file_item))
        if action is None:
            return
        kind = action[1]
        if kind == "upload" and self.offerLinkedUploads(file_item):
            self.reselectFile(file_item.name)
            return

        def trySync():
            if kind == "upload":
                self.upload(None, file_item)
            else:
                self.downloadFileFileItem(file_item)

        with wait_cursor():
            self.handle_api_call(trySync, "Synchronizing the file with Lens failed.")
        self.refreshSearchIndex()
        self.reselectFile(file_item.name)

    def missingLinkedFiles(self, file_item):
        """Files in the same folder that file_item links to and that are not
        (up to date) on Lens."""
        wsm = self.currentWorkspaceModel
        if wsm is None:
            return []
        links = check_links.find_links_safe(file_item.getPath())
        names = {
            link.replace("\\", "/")
            for link in links
            if "/" not in link.replace("\\", "/")
        }
        return [
            item
            for item in wsm.files
            if item.name in names
            and wsm.fileStatus(item)
            in (FileStatus.UNTRACKED, FileStatus.SERVER_COPY_OUTDATED)
        ]

    def offerLinkedUploads(self, file_item):
        """Before uploading an assembly, offer to upload what it links to.

        Returns True when handled here (uploaded together, or cancelled)."""
        missing = self.missingLinkedFiles(file_item)
        if not missing:
            return False
        names = "\n".join(f"  \u2022 {item.name}" for item in missing)
        answer = QMessageBox.question(
            self,
            "Linked files",
            f"{file_item.name} links to files that are not (up to date) on Lens:"
            f"\n\n{names}\n\nLens needs them to render the assembly. "
            "Upload them as well?",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if answer == QMessageBox.Yes:
            self.uploadItems(missing + [file_item])
            return True
        return answer != QMessageBox.No

    @staticmethod
    def serverFileId(file_item):
        """The id of a file on Lens, or None (folders and local-only files)."""
        if file_item.is_folder:
            return None
        return (file_item.serverFileDict or {}).get("_id")

    @staticmethod
    def serverFolderId(file_item):
        """The id of a folder on Lens, or None (files and local-only folders)."""
        if not file_item.is_folder:
            return None
        return (file_item.serverFileDict or {}).get("_id")

    def openInFreeCAD(self, paths, folders=()):
        """The names of open documents that are one of paths or inside one of
        folders."""
        norm = lambda path: os.path.normcase(os.path.abspath(path))  # noqa: E731
        wanted = {norm(path) for path in paths}
        roots = [norm(folder) + os.sep for folder in folders]
        names = []
        for doc in FreeCAD.listDocuments().values():
            file_name = getattr(doc, "FileName", "")
            if not file_name:
                continue
            path = norm(file_name)
            if path in wanted or any(path.startswith(root) for root in roots):
                names.append(os.path.basename(file_name))
        return names

    def deleteFromLens(self, items):
        """Delete files from the server after an explicit confirmation, and
        optionally the local copies too."""
        wsm = self.currentWorkspaceModel
        files = [item for item in items if self.serverFileId(item)]
        folders = [item for item in items if self.serverFolderId(item)]
        if wsm is None or not (files or folders):
            return
        base = wsm.getFullPath()
        folder_path = lambda item: Utils.joinPath(base, item.name)  # noqa: E731
        local_files = [item for item in files if os.path.isfile(item.getPath())]
        local_folders = [item for item in folders if os.path.isdir(folder_path(item))]

        # what the folders contain on Lens and on this computer
        contents = ""
        if folders:
            with wait_cursor():
                try:
                    counts = [
                        wsm.scanServerFolder(self.serverFolderId(folder))
                        for folder in folders
                    ]
                    n_files = sum(c[0] for c in counts)
                    n_folders = sum(c[1] for c in counts)
                    contents = plural(n_files, "file")
                    if n_folders:
                        contents += f" in {plural(n_folders, 'sub folder')}"
                except Exception as e:
                    logger.warn(f"Could not list the folder on Lens: {e}")
        local_text = None
        if local_folders:
            inside = sum(count_local_files(folder_path(f)) for f in local_folders)
            local_text = (
                "Also delete the local "
                + ("folder" if len(local_folders) == 1 else "folders")
                + f" on this computer ({plural(inside, 'file')})"
            )

        dialog = DeleteFromLensDialog(
            [item.name + ("/" if item.is_folder else "") for item in files + folders],
            len(local_files) + len(local_folders),
            self.openInFreeCAD(
                [item.getPath() for item in local_files],
                [folder_path(item) for item in local_folders],
            ),
            self,
            contents=contents,
            local_text=local_text,
            has_folders=bool(folders),
        )
        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            return
        delete_local = dialog.deleteLocal()

        failed = []
        deleted = 0
        with wait_cursor():
            for folder in folders:
                problems = []
                deleted += wsm.deleteServerFolder(
                    self.serverFolderId(folder), folder.name, problems
                )
                failed.extend(f"{path}: {error}" for path, error in problems)
                if not problems and delete_local and os.path.isdir(folder_path(folder)):
                    try:
                        shutil.rmtree(folder_path(folder))
                    except OSError as e:
                        failed.append(f"{folder.name}/ (local folder): {e}")
            for item in files:
                try:
                    wsm.apiClient.deleteFile(self.serverFileId(item))
                    deleted += 1
                except Exception as e:
                    logger.warn(f"Could not delete {item.name} from Lens: {e}")
                    failed.append(f"{item.name}: {e}")
                    continue
                if delete_local and os.path.isfile(item.getPath()):
                    try:
                        os.remove(item.getPath())
                    except OSError as e:
                        failed.append(f"{item.name} (local copy): {e}")
            self.handle_api_call(wsm.refreshModel, "")
        self.refreshSearchIndex()
        self.showDetailsPlaceholder()
        if failed:
            QMessageBox.warning(
                self,
                "Delete from Lens",
                f"Deleted {plural(deleted, 'file')} from Lens.\n\n"
                "These could not be deleted:\n" + "\n".join(failed),
            )

    def rerenderOnLens(self, file_item):
        model_id = file_item.getModelId()
        file_id = (file_item.serverFileDict or {}).get("_id")
        if not model_id or not file_id:
            return

        def tryRerender():
            self.api.regenerateModelObj(model_id, file_id)
            QMessageBox.information(
                self,
                "Re-render on Lens",
                f"Lens is rendering {file_item.name} again. Reload the page in "
                "Lens in a minute to see the result.",
            )

        with wait_cursor():
            self.handle_api_call(tryRerender, "Re-rendering on Lens failed.")

    def reselectFile(self, name):
        """Select a file by name again (the model is rebuilt on refresh) and
        show its details."""
        wsm = self.currentWorkspaceModel
        if wsm is None:
            return
        for row, item in enumerate(wsm.files):
            if item.name == name:
                index = wsm.index(row, 0)
                view = self.activeFileView()
                view.setCurrentIndex(index)
                view.scrollTo(index)
                self.fileListClicked(index)
                return

    def setStatusBadge(self, text, color):
        badge = self.form.fileStatusBadge
        badge.setText(text)
        badge.setStyleSheet(badge_style(color))
        badge.setVisible(bool(text))

    # ####
    # Workspace layout (resizable split view)
    # ####

    def setupWorkspaceLayout(self):
        """Fonts, initial sizes and remembered sizes of the split view."""
        self.createOpenVersionButton()
        # Style sheets (not setFont) so FreeCAD's theme doesn't override them
        self.form.fileNameLabel.setStyleSheet("font-size: 14pt; font-weight: 600;")
        muted = muted_color(self.form.fileStatusLabel).name()
        self.form.fileStatusLabel.setStyleSheet(f"color: {muted};")
        self.form.detailsPlaceholder.setStyleSheet(
            f"color: {muted}; font-size: 11pt;"
        )
        self.form.thumbnail_label.setStyleSheet(THUMBNAIL_STYLE)
        self.form.thumbnail_label.setCursor(QtCore.Qt.SizeVerCursor)
        self.thumbnailDrag = None
        self.thumbnailVersionId = None
        self.programmaticVersionSelection = False
        self.versionThumbnailLoader = VersionThumbnailLoader(self)
        self.versionThumbnailLoader.loaded.connect(self.versionThumbnailLoaded)
        self.thumbnailEventFilter = EventHandlerFilter(self.thumbnailEvent, self)
        self.form.thumbnail_label.installEventFilter(self.thumbnailEventFilter)
        self.form.fileStatusBadge.setVisible(False)
        self.form.syncBtn.setStyleSheet(PRIMARY_BUTTON_STYLE)
        self.form.syncBtn.setCursor(QtCore.Qt.PointingHandCursor)
        self.form.syncBtn.setVisible(False)
        self.form.syncBtn.clicked.connect(self.syncCurrentFile)
        self.form.fileHintLabel.setStyleSheet(f"color: {muted};")
        self.form.fileHintLabel.setVisible(False)
        self.currentDetailsFileItem = None
        self.setupFileViews()
        self.form.fileHeaderLayout.setContentsMargins(0, 4, 0, 4)

        # Thumbnail follows the size of its pane
        self.form.fileHeaderLayout.setAlignment(
            self.form.thumbnail_label, QtCore.Qt.AlignTop
        )
        self.thumbnailResizeWatcher = ResizeWatcher(self.rescaleThumbnail, self)
        self.form.fileHeader.installEventFilter(self.thumbnailResizeWatcher)

        self.form.workspaceSplitter.setStretchFactor(0, 2)
        self.form.workspaceSplitter.setStretchFactor(1, 3)
        self.form.detailsSplitter.setStretchFactor(0, 0)
        self.form.detailsSplitter.setStretchFactor(1, 1)
        self.form.detailsSplitter.setSizes([260, 600])
        self.form.versionsSplitter.setStretchFactor(0, 3)
        self.form.versionsSplitter.setStretchFactor(1, 1)

        # Remember column widths when the user drags a column border
        for view, key in (
            (self.form.fileList, "fileListColumnsState"),
            (self.form.versionsView, "versionsHeaderState"),
        ):
            view.header().sectionResized.connect(
                lambda *args, view=view, key=key: self.saveHeaderState(view, key)
            )

        self.fileSortColumn = p.GetInt("fileListSortColumn", WorkspaceModel.COL_NAME)
        # stored as 0 = ascending, 1 = descending (works for PySide2 and 6 enums)
        self.fileSortOrder = (
            QtCore.Qt.DescendingOrder
            if p.GetInt("fileListSortOrder", 0) == 1
            else QtCore.Qt.AscendingOrder
        )
        self.form.fileList.header().sortIndicatorChanged.connect(
            self.fileListSortChanged
        )

        for splitter, key in self.layoutSplitters():
            splitter.setHandleWidth(SPLITTER_HANDLE_WIDTH)
            splitter.setStyleSheet(SPLITTER_STYLE)
            for i in range(1, splitter.count()):
                splitter.handle(i).setToolTip("Drag to resize")
            self.restoreSplitterState(splitter, key)
            splitter.splitterMoved.connect(
                lambda pos, idx, splitter=splitter, key=key: self.saveSplitterState(
                    splitter, key
                )
            )

        self.form.detailsTabs.setVisible(False)
        self.form.openVersionBtn.setEnabled(False)

    def setupFileViews(self):
        """List view (table with small thumbnails) and thumbnail grid view."""
        self.fileThumbnails = FileThumbnailProvider(self)
        self.fileThumbnails.updated.connect(self.fileThumbnailsUpdated)

        # keyboard: arrows update the details, Enter opens, Backspace goes back
        self.shownDetailsKey = None
        self.keyboardDetailsTimer = QtCore.QTimer(self)
        self.keyboardDetailsTimer.setSingleShot(True)
        self.keyboardDetailsTimer.setInterval(150)
        self.keyboardDetailsTimer.timeout.connect(self.showSelectedFileDetails)
        self.fileKeyFilter = EventHandlerFilter(self.fileViewKeyPress, self)
        for view in (self.form.fileList, self.form.fileGrid):
            view.installEventFilter(self.fileKeyFilter)

        self.fileListRowDelegate = FileListRowDelegate(self.form.fileList)
        self.form.fileList.setItemDelegate(self.fileListRowDelegate)

        # Ctrl/Shift+click to select several files or folders
        for view in (self.form.fileList, self.form.fileGrid):
            view.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.createSelectionPanel()
        self.fileViewMode = FILE_VIEW_LIST

        grid = self.form.fileGrid
        self.fileGridDelegate = FileGridDelegate(grid)
        grid.setItemDelegate(self.fileGridDelegate)
        grid.setMouseTracking(True)  # hover highlight on the cards

        # restore the remembered thumbnail sizes of both views
        for mode in (FILE_VIEW_LIST, FILE_VIEW_GRID):
            self.applyThumbnailSize(mode, self.thumbnailSize(mode))
        slider = self.form.thumbSizeSlider
        slider.setSingleStep(4)
        slider.setPageStep(16)
        slider.setCursor(QtCore.Qt.PointingHandCursor)
        slider.valueChanged.connect(self.thumbnailSliderChanged)

        color = self.form.listViewBtn.palette().color(QtGui.QPalette.ButtonText)
        self.form.listViewBtn.setIcon(make_view_icon(FILE_VIEW_LIST, color))
        self.form.gridViewBtn.setIcon(make_view_icon(FILE_VIEW_GRID, color))
        for button in (self.form.listViewBtn, self.form.gridViewBtn):
            button.setIconSize(QtCore.QSize(18, 18))
            button.setCursor(QtCore.Qt.PointingHandCursor)
        self.fileViewButtons = QtWidgets.QButtonGroup(self)
        self.fileViewButtons.setExclusive(True)
        self.fileViewButtons.addButton(self.form.listViewBtn)
        self.fileViewButtons.addButton(self.form.gridViewBtn)
        self.form.listViewBtn.clicked.connect(
            lambda: self.setFileViewMode(FILE_VIEW_LIST)
        )
        self.form.gridViewBtn.clicked.connect(
            lambda: self.setFileViewMode(FILE_VIEW_GRID)
        )
        self.setupSearch()
        self.setupMarkdown()
        self.setFileViewMode(p.GetString("fileViewMode", FILE_VIEW_LIST))

    def setFileViewMode(self, mode):
        """Switch between the list and the thumbnail grid, keeping the
        selected file."""
        if mode not in (FILE_VIEW_LIST, FILE_VIEW_GRID):
            mode = FILE_VIEW_LIST
        previous = self.activeFileView()
        new = self.form.fileGrid if mode == FILE_VIEW_GRID else self.form.fileList
        current = previous.currentIndex()
        self.fileViewMode = mode
        if self.isSearching():
            self.form.fileViews.setCurrentWidget(self.searchResultsView())
        else:
            self.form.fileViews.setCurrentWidget(new)
        if new is not previous and current.isValid() and new.model() is not None:
            index = new.model().index(current.row(), 0)
            new.setCurrentIndex(index)
            new.scrollTo(index)
        self.form.listViewBtn.setChecked(mode == FILE_VIEW_LIST)
        self.form.gridViewBtn.setChecked(mode == FILE_VIEW_GRID)
        p.SetString("fileViewMode", mode)

        # the slider controls the thumbnails of the view that is shown
        minimum, _, maximum = THUMB_SIZES[mode]
        slider = self.form.thumbSizeSlider
        slider.blockSignals(True)
        slider.setRange(minimum, maximum)
        slider.setValue(self.thumbnailSize(mode))
        slider.blockSignals(False)

    def currentFileViewMode(self):
        return getattr(self, "fileViewMode", FILE_VIEW_LIST)

    def thumbnailSize(self, mode):
        minimum, default, maximum = THUMB_SIZES[mode]
        size = p.GetInt(f"{mode}ThumbnailSize", default)
        return max(minimum, min(size, maximum))

    def thumbnailSliderChanged(self, value):
        mode = self.currentFileViewMode()
        p.SetInt(f"{mode}ThumbnailSize", value)
        self.applyThumbnailSize(mode, value)

    def applyThumbnailSize(self, mode, size):
        if mode == FILE_VIEW_GRID:
            grids = [(self.form.fileGrid, self.fileGridDelegate)]
            if getattr(self, "searchGridDelegate", None) is not None:
                grids.append((self.form.searchGrid, self.searchGridDelegate))
            for grid, delegate in grids:
                delegate.setIconSize(size)
                grid.setIconSize(QtCore.QSize(size, size))
                grid.setGridSize(delegate.CELL)
        else:
            self.form.fileList.setIconSize(QtCore.QSize(size, size))
            self.form.searchResults.setIconSize(QtCore.QSize(size, size))
        self.form.thumbSizeSlider.setToolTip(f"Thumbnail size: {size} px")

    def activeFileView(self):
        """The file view (list or grid) of the current folder."""
        if self.currentFileViewMode() == FILE_VIEW_GRID:
            return self.form.fileGrid
        return self.form.fileList

    def fileThumbnailsUpdated(self):
        """New thumbnails were loaded: repaint the file views, and show the
        rendered STEP thumbnail in the details panel once it is ready."""
        pending = getattr(self, "detailsThumbnailPending", None)
        item = getattr(self, "currentDetailsFileItem", None)
        if (
            pending
            and item is not None
            and getattr(self, "thumbnailVersionId", None) is None
            and self.currentWorkspaceModel is not None
            and pending == (self.currentWorkspaceModel.getFullPath(), item.name)
            and self.fileThumbnails.pixmap(item, pending[0]) is not None
        ):
            self.updateThumbnail(item)
        for view in (
            self.form.fileList,
            self.form.fileGrid,
            self.form.searchResults,
            self.form.searchGrid,
        ):
            view.viewport().update()

    # ####
    # Searching the whole workspace
    # ####

    def setupSearch(self):
        edit = self.form.fileSearchEdit
        color = edit.palette().color(QtGui.QPalette.Text)
        edit.addAction(make_search_icon(color), QtWidgets.QLineEdit.LeadingPosition)

        self.searchIndexer = WorkspaceSearchIndexer(self)
        self.searchIndexer.updated.connect(self.searchIndexUpdated)
        self.searchModel = SearchResultsModel(self)
        self.searchModel.thumbnailProvider = self.fileThumbnails

        view = self.form.searchResults
        view.setModel(self.searchModel)
        self.searchRowDelegate = FileListRowDelegate(view)
        view.setItemDelegate(self.searchRowDelegate)
        header = view.header()
        header.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
        header.setStretchLastSection(True)
        view.setColumnWidth(SearchResultsModel.COL_NAME, 300)
        view.setColumnWidth(SearchResultsModel.COL_FOLDER, 220)
        grid = self.form.searchGrid
        grid.setModel(self.searchModel)
        self.searchGridDelegate = FileGridDelegate(grid, show_folder=True)
        grid.setItemDelegate(self.searchGridDelegate)
        grid.setMouseTracking(True)
        # results use the same view sizes as the folder views
        for mode in (FILE_VIEW_LIST, FILE_VIEW_GRID):
            self.applyThumbnailSize(mode, self.thumbnailSize(mode))

        for results in (view, grid):
            results.clicked.connect(lambda index: self.openSearchResult(index, False))
            results.doubleClicked.connect(
                lambda index: self.openSearchResult(index, True)
            )

        self.searchTimer = QtCore.QTimer(self)
        self.searchTimer.setSingleShot(True)
        self.searchTimer.setInterval(SEARCH_DELAY_MS)
        self.searchTimer.timeout.connect(self.runSearch)
        edit.textChanged.connect(lambda text: self.searchTimer.start())

        self.searchKeyFilter = EventHandlerFilter(self.searchKeyEvent, self)
        edit.installEventFilter(self.searchKeyFilter)
        view.installEventFilter(self.searchKeyFilter)
        grid.installEventFilter(self.searchKeyFilter)

        # QShortcut is in QtWidgets (Qt5) or QtGui (Qt6)
        QShortcut = getattr(QtWidgets, "QShortcut", None) or QtGui.QShortcut
        shortcut = QShortcut(QtGui.QKeySequence.Find, self.form)
        shortcut.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.focusSearch)

        muted = muted_color(self.form.fileStatusLabel).name()
        self.form.searchCountLabel.setStyleSheet(f"color: {muted};")
        self.form.searchCountLabel.setVisible(False)

    # ####
    # README / Markdown files
    # ####

    def setupMarkdown(self):
        """The folder README under the file list, and a Preview tab in the
        details for Markdown files."""
        self.markdownDetailsMode = False

        # file views and README in a vertical splitter (left pane)
        views = self.form.fileViews
        splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical, self.form.fileBrowser)
        splitter.setChildrenCollapsible(False)
        self.form.fileBrowserLayout.replaceWidget(views, splitter)
        splitter.addWidget(views)
        self.folderReadme = MarkdownView(
            splitter, collapsible=True, primary_style=PRIMARY_BUTTON_STYLE
        )
        splitter.addWidget(self.folderReadme)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.form.browserSplitter = splitter
        self.folderReadme.setVisible(False)
        self.folderReadme.saved.connect(self.markdownSaved)
        self.folderReadme.collapsedChanged.connect(self.folderReadmeCollapsed)
        self.folderReadme.setCollapsed(p.GetBool("readmeCollapsed", False))

        # Preview tab in the details (only shown for Markdown files)
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setContentsMargins(0, 6, 0, 0)
        self.detailsMarkdown = MarkdownView(tab, primary_style=PRIMARY_BUTTON_STYLE)
        self.detailsMarkdown.saved.connect(self.markdownSaved)
        self.detailsMarkdown.titleLabel.setVisible(False)  # name is in the header
        layout.addWidget(self.detailsMarkdown)
        self.form.markdownTab = tab
        tabs = self.form.detailsTabs
        tabs.insertTab(0, tab, "Preview")
        tabs.setTabVisible(tabs.indexOf(tab), False)
        tabs.setCurrentWidget(self.form.versionsTab)

    def folderReadmeCollapsed(self, collapsed):
        p.SetBool("readmeCollapsed", collapsed)
        readme = self.folderReadme
        if collapsed:
            # only the header row stays, the file list gets the space
            readme.setMaximumHeight(readme.sizeHint().height())
        else:
            readme.setMaximumHeight(16777215)
            self.restoreSplitterState(self.form.browserSplitter, "browserSplitterState")

    def updateFolderReadme(self, *args):
        """Show the README of the current folder under the file list."""
        readme = getattr(self, "folderReadme", None)
        if readme is None:
            return
        wsm = self.currentWorkspaceModel
        path = None
        if wsm is not None and not self.isSearching():
            path = find_readme(wsm.getFullPath())
        if path is None:
            if readme.isEditing():
                readme.finishEditing()
            readme.setVisible(False)
            return
        readme.load(path)
        readme.setVisible(True)

    def setDetailsTabsForMarkdown(self, markdown):
        tabs = self.form.detailsTabs
        tabs.setTabVisible(tabs.indexOf(self.form.markdownTab), markdown)
        tabs.setTabVisible(tabs.indexOf(self.form.versionsTab), not markdown)
        tabs.setTabVisible(tabs.indexOf(self.form.linksTab), not markdown)
        tabs.setCurrentWidget(
            self.form.markdownTab if markdown else self.form.versionsTab
        )

    def showMarkdownDetails(self, file_item):
        """A Markdown file: its status and actions, and a preview to edit."""
        self.currentDetailsFileItem = file_item
        self.showFileDetailsPanel()
        self.form.thumbnail_label.hide()
        self.form.fileNameLabel.setText(file_item.name)
        self.form.viewOnlineBtn.setVisible(False)
        self.form.makeActiveBtn.setVisible(False)
        self.form.linkDetails.setVisible(False)
        self.updateFileStatusLabel(file_item)
        self.setVersionListModel(None)

        if not self.markdownDetailsMode:
            self.markdownDetailsMode = True
            header = max(self.form.fileHeader.minimumSizeHint().height(), 110)
            self.form.detailsSplitter.setSizes([header, 10000])
        self.setDetailsTabsForMarkdown(True)
        self.form.detailsTabs.setVisible(True)

        path = file_item.getPath()
        if os.path.isfile(path):
            self.detailsMarkdown.load(path)
        else:
            self.detailsMarkdown.showMessage(
                file_item.name,
                "This file is on Lens but not downloaded yet.\n\n"
                "Use Download above to view and edit it.",
            )

    def leaveMarkdownDetails(self):
        """Back to the normal details (thumbnail, versions, share links)."""
        if not getattr(self, "markdownDetailsMode", False):
            return
        if self.detailsMarkdown.isEditing():
            self.detailsMarkdown.finishEditing()
        self.markdownDetailsMode = False
        self.setDetailsTabsForMarkdown(False)
        self.form.thumbnail_label.show()
        self.restoreSplitterState(self.form.detailsSplitter, "detailsSplitterState")

    def markdownSaved(self, path):
        """A Markdown file was edited: update its status (now newer than on
        Lens, so it can be uploaded) and the other view of the same file."""
        for view in (self.folderReadme, self.detailsMarkdown):
            if view.path and os.path.normcase(view.path) == os.path.normcase(path):
                view.load(path)
        wsm = self.currentWorkspaceModel
        if wsm is None:
            return
        with wait_cursor():
            self.handle_api_call(wsm.refreshModel, "")
        self.refreshSearchIndex()
        item = getattr(self, "currentDetailsFileItem", None)
        if self.markdownDetailsMode and item is not None:
            self.reselectFile(item.name)

    def searchResultsView(self):
        """The results view matching the selected view (list or thumbnails)."""
        if self.currentFileViewMode() == FILE_VIEW_GRID:
            return self.form.searchGrid
        return self.form.searchResults

    def focusSearch(self):
        self.form.fileSearchEdit.setFocus()
        self.form.fileSearchEdit.selectAll()

    def isSearching(self):
        edit = getattr(self.form, "fileSearchEdit", None)
        return bool(edit and edit.text().strip())

    def searchKeyEvent(self, obj, event):
        """Esc clears, Down goes to the results, Enter opens a result."""
        if event.type() != QtCore.QEvent.KeyPress:
            return False
        key = event.key()
        edit = self.form.fileSearchEdit
        view = self.searchResultsView()
        enter = key in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter)
        if key == QtCore.Qt.Key_Escape and edit.text():
            self.clearSearch()
            self.activeFileView().setFocus()
            return True
        if obj is edit:
            if key == QtCore.Qt.Key_Down and self.searchModel.rowCount():
                view.setFocus()
                view.setCurrentIndex(self.searchModel.index(0, 0))
                return True
            if enter and self.searchModel.rowCount():
                self.searchTimer.stop()
                self.runSearch()
                index = view.currentIndex()
                if not index.isValid():
                    index = self.searchModel.index(0, 0)
                self.openSearchResult(index, leave=True)
                return True
        elif obj is view and enter and view.currentIndex().isValid():
            self.openSearchResult(view.currentIndex(), leave=True)
            return True
        return False

    def runSearch(self):
        wsm = self.currentWorkspaceModel
        query = self.form.fileSearchEdit.text().strip()
        if not query or wsm is None:
            self.exitSearchView()
            return
        indexer = self.searchIndexer
        if indexer.is_stale(SEARCH_INDEX_MAX_AGE):
            directories = getattr(wsm, "currentDirectory", None)
            api = wsm.apiClient if self.is_connected() else None
            indexer.build(wsm.path, api, directories[0] if directories else None)

        results = search_entries(indexer.entries, query)
        self.searchModel.setResults(results, indexer.server_checked, wsm.path)
        self.folderReadme.setVisible(False)  # results span the whole workspace
        self.form.fileViews.setCurrentWidget(self.searchResultsView())

        if indexer.building and not indexer.entries:
            text = "Searching\u2026"
        elif not results:
            text = "No matches"
        else:
            text = plural(len(results), "result")
            if len(results) >= SEARCH_MAX_RESULTS:
                text = f"first {len(results)} results"
        if indexer.building and indexer.entries:
            text += " \u00b7 searching Lens\u2026"
        self.form.searchCountLabel.setText(text)
        self.form.searchCountLabel.setVisible(True)

    def searchIndexUpdated(self, generation, entries, server_checked, done):
        if self.searchIndexer.accept(generation, entries, server_checked, done):
            if self.isSearching():
                self.runSearch()

    def exitSearchView(self):
        self.form.fileViews.setCurrentWidget(self.activeFileView())
        self.form.searchCountLabel.setVisible(False)
        self.updateFolderReadme()

    def clearSearch(self):
        edit = self.form.fileSearchEdit
        edit.blockSignals(True)
        edit.clear()
        edit.blockSignals(False)
        self.searchTimer.stop()
        self.exitSearchView()

    def resetSearch(self):
        """Another workspace: forget the index and clear the search."""
        if getattr(self, "searchIndexer", None) is None:
            return
        self.searchIndexer.invalidate()
        self.searchModel.setResults([], False, "")
        self.clearSearch()

    def refreshSearchIndex(self):
        """Files changed (e.g. uploaded): rebuild the index when needed."""
        if getattr(self, "searchIndexer", None) is None:
            return
        self.searchIndexer.invalidate()
        if self.isSearching():
            self.runSearch()

    def openSearchResult(self, index, leave):
        """Go to the folder of a result and show it.  leave: close the search."""
        entry = self.searchModel.entry(index.row()) if index.isValid() else None
        if entry is None:
            return
        folder = entry.path if entry.is_folder else entry.folder
        with wait_cursor():
            found = self.navigateToFolder(folder)
        if not found:
            QMessageBox.information(
                self, "Search", f"The folder '{folder}' could not be opened."
            )
            return
        if entry.is_folder:
            leave = True
        else:
            self.reselectFile(entry.name)
        if leave:
            self.clearSearch()
            self.activeFileView().setFocus()

    def navigateToFolder(self, folder):
        """Open a folder of the workspace, given relative to its top level."""
        wsm = self.currentWorkspaceModel
        if wsm is None:
            return False
        target = [part for part in folder.split("/") if part]
        current = [part for part in wsm.subPath.replace("\\", "/").split("/") if part]
        if current == target:
            return True
        if current != target[: len(current)]:
            # back to the top level of the workspace
            if hasattr(wsm, "currentDirectory"):
                wsm.currentDirectory = wsm.currentDirectory[:1]
            wsm.subPath = ""
            wsm.refreshModel()
            current = []
        for name in target[len(current) :]:
            row = next(
                (
                    row
                    for row, item in enumerate(wsm.files)
                    if item.is_folder and item.name == name
                ),
                None,
            )
            if row is None:
                self.setWorkspaceNameLabel()
                return False
            wsm.openDirectory(wsm.index(row, 0))
        self.setWorkspaceNameLabel()
        self.showDetailsPlaceholder()
        return True

    def createOpenVersionButton(self):
        """'Open selected version' sits in the corner of the tab bar, so the
        message box can reach the bottom, level with the file list."""
        tabs = self.form.detailsTabs
        button = QtWidgets.QToolButton(tabs)
        button.setText("Open selected version")
        button.setToolButtonStyle(QtCore.Qt.ToolButtonTextOnly)
        button.setPopupMode(QtWidgets.QToolButton.MenuButtonPopup)
        button.setToolTip(
            "Open the selected version in FreeCAD (same as double-clicking it).\n"
            "Versions other than your local file open as a separate copy, "
            "so your local file is not replaced.\n"
            "Use the arrow to choose where the copy is saved."
        )
        menu = QtWidgets.QMenu(button)
        menu.addAction(
            "Open selected version in…",
            lambda: self.openSelectedVersion(chooseFolder=True),
        )
        button.setMenu(menu)
        button.clicked.connect(lambda: self.openSelectedVersion())
        self.form.openVersionBtn = button
        tabs.setCornerWidget(button, QtCore.Qt.TopRightCorner)
        # only meaningful on the Versions tab
        tabs.currentChanged.connect(
            lambda index: button.setVisible(
                tabs.widget(index) is self.form.versionsTab
            )
        )
        button.setVisible(tabs.currentWidget() is self.form.versionsTab)

    # ####
    # Multiple selection / folders and uploading them
    # ####

    def selectedFileItems(self):
        """The file items selected in the visible file view."""
        wsm = self.currentWorkspaceModel
        selection = self.activeFileView().selectionModel()
        if wsm is None or selection is None:
            return []
        rows = sorted({index.row() for index in selection.selectedIndexes()})
        return [wsm.files[row] for row in rows if row < len(wsm.files)]

    def fileSelectionChanged(self, *args):
        items = self.selectedFileItems()
        if len(items) > 1:
            self.showSelectionPanel(items)
        elif len(items) == 1:
            # A click shows it right away; moving with the arrow keys shows it
            # once the selection rests (no request to Lens for every key)
            self.keyboardDetailsTimer.start()

    def showSelectedFileDetails(self):
        """Show the details of the selected file (keyboard navigation)."""
        items = self.selectedFileItems()
        if len(items) != 1 or self.detailsKey(items[0]) == self.shownDetailsKey:
            return
        self.fileListClicked(self.activeFileView().currentIndex())

    @staticmethod
    def detailsKey(file_item):
        return (file_item.path, file_item.name)

    def fileViewKeyPress(self, obj, event):
        """Enter opens the selected file or folder, Backspace goes back."""
        if event.type() != QtCore.QEvent.KeyPress or event.modifiers() not in (
            QtCore.Qt.NoModifier,
            QtCore.Qt.KeypadModifier,
        ):
            return False
        view = self.activeFileView()
        if event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
            index = view.currentIndex()
            if index.isValid() and len(self.selectedFileItems()) == 1:
                self.keyboardDetailsTimer.stop()
                self.fileListDoubleClicked(index)
                return True
        elif event.key() == QtCore.Qt.Key_Backspace:
            if self.current_workspace is not None:
                self.backClicked()
                return True
        elif event.key() == QtCore.Qt.Key_F2:
            items = self.selectedFileItems()
            if len(items) == 1 and items[0].is_folder:
                self.keyboardDetailsTimer.stop()
                self.renameFolder(items[0])
                return True
        return False

    def createSelectionPanel(self):
        """Panel shown for several selected items or a folder."""
        panel = QtWidgets.QWidget(self.form.fileDetails)
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(8)
        muted = muted_color(self.form.fileStatusLabel).name()

        self.selectionTitle = QtWidgets.QLabel(panel)
        self.selectionTitle.setStyleSheet("font-size: 14pt; font-weight: 600;")
        self.selectionTitle.setWordWrap(True)
        self.selectionSummary = QtWidgets.QLabel(panel)
        self.selectionSummary.setWordWrap(True)
        self.selectionUploadBtn = QtWidgets.QPushButton(panel)
        self.selectionUploadBtn.setStyleSheet(PRIMARY_BUTTON_STYLE)
        self.selectionUploadBtn.setCursor(QtCore.Qt.PointingHandCursor)
        self.selectionUploadBtn.clicked.connect(
            lambda: self.uploadItems(self.selectionItems)
        )
        self.selectionHint = QtWidgets.QLabel(panel)
        self.selectionHint.setWordWrap(True)
        self.selectionHint.setStyleSheet(f"color: {muted};")

        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self.selectionUploadBtn)
        buttons.addStretch(1)
        layout.addWidget(self.selectionTitle)
        layout.addWidget(self.selectionSummary)
        layout.addLayout(buttons)
        layout.addWidget(self.selectionHint)
        layout.addStretch(1)

        self.form.fileDetailsLayout.insertWidget(1, panel)
        panel.setVisible(False)
        self.selectionPanel = panel
        self.selectionItems = []

    def hideSelectionPanel(self):
        panel = getattr(self, "selectionPanel", None)
        if panel is not None:
            panel.setVisible(False)

    def uploadCandidates(self, items):
        """Selected items that may have something to upload."""
        wsm = self.currentWorkspaceModel
        result = []
        for item in items:
            if item.is_folder:
                result.append(item)
            elif wsm and wsm.fileStatus(item) in (
                FileStatus.UNTRACKED,
                FileStatus.SERVER_COPY_OUTDATED,
            ):
                result.append(item)
        return result

    def showSelectionPanel(self, items):
        self.leaveMarkdownDetails()
        self.selectionItems = list(items)
        self.currentDetailsFileItem = None
        self.ensureDetailsPaneShown()
        self.form.detailsSplitter.setVisible(False)
        self.form.detailsPlaceholder.setVisible(False)
        self.selectionPanel.setVisible(True)

        wsm = self.currentWorkspaceModel
        folders = [i for i in items if i.is_folder]
        statuses = [wsm.fileStatus(i) for i in items if not i.is_folder]
        parts = []
        for status, text in (
            (FileStatus.UNTRACKED, "not on Lens"),
            (FileStatus.SERVER_COPY_OUTDATED, "with local changes"),
            (FileStatus.LOCAL_COPY_OUTDATED, "newer on Lens"),
            (FileStatus.SERVER_ONLY, "not downloaded"),
            (FileStatus.SYNCED, "synced"),
        ):
            count = statuses.count(status)
            if count:
                color = status.color().name()
                parts.append(f'<span style="color:{color}">{count} {text}</span>')
        if folders:
            inside = sum(
                count_local_files(Utils.joinPath(wsm.getFullPath(), f.name))
                for f in folders
            )
            parts.append(
                f"{plural(len(folders), 'folder')} ({plural(inside, 'file')} inside)"
            )
        self.selectionSummary.setText(" &nbsp;·&nbsp; ".join(parts))

        single_folder = len(items) == 1 and folders
        self.selectionTitle.setText(
            items[0].name if single_folder else f"{len(items)} items selected"
        )
        candidates = self.uploadCandidates(items)
        connected = self.is_connected()
        if single_folder:
            self.selectionUploadBtn.setText("Upload folder to Lens")
        else:
            self.selectionUploadBtn.setText(
                f"Upload {plural(len(candidates), 'item')} to Lens"
            )
        self.selectionUploadBtn.setVisible(bool(candidates) and connected)

        hints = []
        if not connected:
            hints.append("Connect to Lens to upload.")
        elif not candidates:
            hints.append("Everything selected is already on Lens.")
        else:
            if folders:
                hints.append(
                    "Everything inside is uploaded, including sub folders; "
                    "files that are already up to date are skipped."
                )
            hints.append(
                "Files that are newer on Lens are skipped, so nothing on Lens is "
                "overwritten. You are asked once for a commit message for files "
                "with local changes."
            )
        if single_folder:
            hints.append("Double-click the folder to open it.")
        self.selectionHint.setText("\n\n".join(hints))

    def uploadItems(self, items):
        """Upload files and folders (recursively), with progress and a summary."""
        wsm = self.currentWorkspaceModel
        if wsm is None or not items:
            return
        files = [i for i in items if not i.is_folder]
        folders = [i for i in items if i.is_folder]
        total = len(files) + sum(
            count_local_files(Utils.joinPath(wsm.getFullPath(), f.name))
            for f in folders
        )

        progress = QtWidgets.QProgressDialog(
            "Uploading to Lens\u2026", "Cancel", 0, max(total, 1), self
        )
        progress.setWindowTitle("Upload to Lens")
        progress.setWindowModality(QtCore.Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        # documents that link to others last: what they link to goes first
        files.sort(
            key=lambda item: 1
            if check_links.find_links_safe(
                Utils.joinPath(wsm.getFullPath(), item.name)
            )
            else 0
        )
        linked_uploads = []  # (relative path, modelId, fileId) to re-render

        result = {
            "rerendered": 0,
            "new": [],
            "updated": [],
            "synced": 0,
            "server newer": [],
            "no message": [],
            "failed": [],
        }
        commit = {"asked": False, "message": None}
        start_path = wsm.subPath

        def commit_message():
            if not commit["asked"]:
                commit["asked"] = True
                commit["message"] = self.enterCommitMessage()
            return commit["message"]

        def upload_one(model, name, file_id, state):
            if progress.wasCanceled():
                raise UploadCancelled()
            relative = os.path.relpath(
                Utils.joinPath(model.subPath, name), start_path or "."
            ).replace("\\", "/")
            progress.setLabelText(f"Uploading {relative}")
            QApplication.processEvents()
            def remember_links(uploaded):
                path = Utils.joinPath(model.getFullPath(), name)
                ids = uploaded if isinstance(uploaded, dict) else {}
                if ids.get("modelId") and check_links.find_links_safe(path):
                    linked_uploads.append((relative, ids["modelId"], ids["fileId"]))

            try:
                if state == UPLOAD_NEW:
                    remember_links(model.upload(name))
                    result["new"].append(relative)
                elif state == UPLOAD_CHANGED:
                    message = commit_message()
                    if message:
                        remember_links(model.upload(name, file_id, message))
                        result["updated"].append(relative)
                    else:
                        result["no message"].append(relative)
                elif state == UPLOAD_SERVER_NEWER:
                    result["server newer"].append(relative)
                else:
                    result["synced"] += 1
            except Exception as e:  # one bad file must not stop the whole batch
                logger.warn(f"Failed to upload {relative}: {e}")
                result["failed"].append((relative, str(e)))
            finally:
                progress.setValue(min(progress.value() + 1, progress.maximum()))

        state_of = {
            FileStatus.UNTRACKED: UPLOAD_NEW,
            FileStatus.SERVER_COPY_OUTDATED: UPLOAD_CHANGED,
            FileStatus.LOCAL_COPY_OUTDATED: UPLOAD_SERVER_NEWER,
        }
        cancelled = False
        try:
            for item in files:
                status = wsm.fileStatus(item)
                file_id = (item.serverFileDict or {}).get("_id")
                upload_one(wsm, item.name, file_id, state_of.get(status, UPLOAD_SYNCED))
            for folder in folders:
                try:
                    wsm.uploadFolder(folder.name, upload_one)
                except UploadCancelled:
                    raise
                except Exception as e:
                    logger.warn(f"Failed to upload folder {folder.name}: {e}")
                    result["failed"].append((folder.name + "/", str(e)))
            # Now that everything is on Lens, render the assemblies again so
            # they find the documents they link to (avoids error 101)
            for relative, model_id, file_id in linked_uploads:
                progress.setLabelText(f"Re-rendering {relative}")
                QApplication.processEvents()
                try:
                    self.api.regenerateModelObj(model_id, file_id)
                    result["rerendered"] += 1
                except Exception as e:
                    result["failed"].append((f"re-render {relative}", str(e)))
        except UploadCancelled:
            cancelled = True
        finally:
            progress.close()

        with wait_cursor():
            self.handle_api_call(wsm.refreshModel, "")
        self.showDetailsPlaceholder()
        self.showUploadSummary(result, cancelled)
        self.refreshSearchIndex()

    def showUploadSummary(self, result, cancelled):
        def listing(names):
            shown = [f"  \u2022 {n}" for n in names[:6]]
            if len(names) > 6:
                shown.append(f"  \u2026 and {len(names) - 6} more")
            return "\n".join(shown)

        lines = []
        if cancelled:
            lines.append("The upload was cancelled.")
        if result["new"]:
            lines.append(f"Uploaded {plural(len(result['new']), 'new file')}.")
        if result["updated"]:
            lines.append(
                f"Uploaded new versions of {plural(len(result['updated']), 'file')}."
            )
        if result["synced"]:
            lines.append(f"{plural(result['synced'], 'file')} already up to date.")
        if result["rerendered"]:
            count = result["rerendered"]
            what = "1 assembly that links" if count == 1 else (
                f"{count} assemblies that link"
            )
            lines.append(f"Asked Lens to re-render {what} to other files.")
        if result["server newer"]:
            count = len(result["server newer"])
            verb = "is" if count == 1 else "are"
            lines.append(
                f"Skipped {plural(count, 'file')} that {verb} newer on Lens "
                "(open them to review the changes):\n"
                + listing(result["server newer"])
            )
        if result["no message"]:
            lines.append(
                f"Skipped {plural(len(result['no message']), 'changed file')} "
                "(no commit message given)."
            )
        if result["failed"]:
            names = [f"{name}: {error}" for name, error in result["failed"]]
            lines.append(
                f"Failed to upload {plural(len(names), 'item')}:\n" + listing(names)
            )
        if not lines:
            lines.append("There was nothing to upload.")

        box = QMessageBox.warning if result["failed"] else QMessageBox.information
        box(self, "Upload to Lens", "\n\n".join(lines))

    def layoutSplitters(self):
        return [
            (self.form.workspaceSplitter, "workspaceSplitterState"),
            (self.form.detailsSplitter, "detailsSplitterState"),
            (self.form.browserSplitter, "browserSplitterState"),
            (self.form.versionsSplitter, "versionsSplitterState"),
        ]

    def saveHeaderState(self, view, key):
        if view.model() is None or view.header().count() == 0:
            return
        state = view.header().saveState().toBase64().data().decode("ascii")
        p.SetString(key, state)

    def prepareResizableColumns(self, view, key):
        """Make all column borders draggable, with the last column filling the
        remaining width.  Restores the user's widths; returns False if there
        were none saved yet (so the caller can set initial widths)."""
        header = view.header()
        header.setSectionsMovable(False)
        header.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
        header.setStretchLastSection(True)
        header.setMinimumSectionSize(50)
        state = p.GetString(key, "")
        if state:
            return header.restoreState(QByteArray.fromBase64(state.encode("ascii")))
        return False

    def saveSplitterState(self, splitter, key):
        markdown = getattr(self, "markdownDetailsMode", False)
        if splitter is self.form.detailsSplitter and markdown:
            return  # compact header for Markdown files, not the preview size
        state = splitter.saveState().toBase64().data().decode("ascii")
        p.SetString(key, state)

    def restoreSplitterState(self, splitter, key):
        state = p.GetString(key, "")
        if state:
            splitter.restoreState(QByteArray.fromBase64(state.encode("ascii")))

    def ensureDetailsPaneShown(self):
        """Show the right-hand pane, keeping the size the user gave it."""
        if self.form.fileDetails.isHidden():
            self.form.fileDetails.setVisible(True)
            self.restoreSplitterState(
                self.form.workspaceSplitter, "workspaceSplitterState"
            )

    def showFileDetailsPanel(self):
        """Show the details of the selected file."""
        self.ensureDetailsPaneShown()
        self.hideSelectionPanel()
        self.form.detailsPlaceholder.setVisible(False)
        self.form.detailsSplitter.setVisible(True)
        self.form.thumbnail_label.show()
        self.form.fileNameLabel.show()

    def showDetailsPlaceholder(self, message=DETAILS_PLACEHOLDER):
        """Keep the details pane in place (no jumping layout), with a hint."""
        self.shownDetailsKey = None
        self.leaveMarkdownDetails()
        self.ensureDetailsPaneShown()
        self.hideSelectionPanel()
        self.form.detailsSplitter.setVisible(False)
        self.form.detailsPlaceholder.setText(message)
        self.form.detailsPlaceholder.setVisible(True)

    def configureFileListColumns(self):
        view = self.form.fileList
        if not self.prepareResizableColumns(view, "fileListColumnsState"):
            metrics = view.fontMetrics()
            view.resizeColumnToContents(WorkspaceModel.COL_NAME)
            view.setColumnWidth(
                WorkspaceModel.COL_NAME,
                min(max(view.columnWidth(WorkspaceModel.COL_NAME) + 24, 260), 480),
            )
            view.setColumnWidth(
                WorkspaceModel.COL_STATUS,
                metrics.horizontalAdvance("Local copy newer") + 28,
            )
        view.sortByColumn(self.fileSortColumn, self.fileSortOrder)

    def fileListSortChanged(self, column, order):
        self.fileSortColumn = column
        self.fileSortOrder = order
        p.SetInt("fileListSortColumn", column)
        p.SetInt("fileListSortOrder", 1 if order == QtCore.Qt.DescendingOrder else 0)

    # workspace add and delete is preferred to do in the Dashboard
    # def showWorkspaceContextMenu(self, pos):
    #     index = self.form.workspaceListView.indexAt(pos)

    #     if index.isValid():
    #         menu = QtGui.QMenu()

    #         deleteAction = menu.addAction("Delete")
    #         deleteAction.setEnabled(self.api is not None)

    #         action = menu.exec_(
    #             self.form.workspaceListView.viewport().mapToGlobal(pos)
    #         )

    #         if action == deleteAction:
    #             result = QtGui.QMessageBox.question(
    #                 self,
    #                 "Delete Workspace",
    #                 "Are you sure you want to delete this workspace?",
    #                 QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
    #             )
    #             if result == QtGui.QMessageBox.Yes:
    #                 self.api.deleteWorkspace(
    #                     self.workspacesModel.data(index)["_id"]
    #                 )
    #                 self.workspacesModel.refreshModel()
    #     else:
    #         menu = QtGui.QMenu()
    #         addAction = menu.addAction("Add workspace")
    #         addAction.setEnabled(self.api is not None)

    #         action = menu.exec_(
    #             self.form.workspaceListView.viewport().mapToGlobal(pos)
    #         )

    #         if action == addAction:
    #             self.newWorkspaceBtnClicked()

    # ####
    # Managing preferences
    # ####

    def showWorkspaceContextMenu(self, pos):
        def getOrganizationName(index):
            workspaceData = self.workspacesModel.data(index)
            organizationData = workspaceData.get("organization")
            if organizationData:
                return organizationData.get("name")

        index = self.form.workspaceListView.indexAt(pos)

        if index.isValid():
            menu = QtGui.QMenu()

            nameOrganization = getOrganizationName(index)

            if nameOrganization:
                labelMenuBase = f"preferences for {nameOrganization}"

                storePrefAction = menu.addAction(f"Upload {labelMenuBase}")
                storePrefAction.setEnabled(self.is_connected())

                loadPrefAction = menu.addAction(f"Download {labelMenuBase}")
                loadPrefAction.setEnabled(self.is_connected())

                action = menu.exec_(
                    self.form.workspaceListView.viewport().mapToGlobal(pos)
                )

                if action == storePrefAction:
                    self.storePrefs(index)
                elif action == loadPrefAction:
                    self.loadPrefsOrg(index)

    def uploadPrefs(self, pathConfig):
        base, extension = os.path.splitext(pathConfig)
        uniqueName = f"{str(uuid.uuid4())}{extension}"

        self.api.uploadFileToServer(uniqueName, pathConfig)

        return uniqueName

    def storePrefs(self, index):
        workspaceData = self.workspacesModel.data(index)
        orgData = workspaceData.get("organization")
        orgId = orgData["_id"]

        pathUserConfig = Utils.joinPath(CONFIG_PATH, FILENAME_USER_CFG)
        pathSysConfig = Utils.joinPath(CONFIG_PATH, FILENAME_SYS_CFG)

        def tryStorePrefs():
            uniqueNameUserConfig = self.uploadPrefs(pathUserConfig)
            uniqueNameSysConfig = self.uploadPrefs(pathSysConfig)

            self.api.uploadPrefs(
                orgId,
                uniqueNameUserConfig,
                FILENAME_USER_CFG,
                uniqueNameSysConfig,
                FILENAME_SYS_CFG,
            )

        with wait_cursor():
            self.handle_api_call(tryStorePrefs, "No preferences stored.")

    def convertParam(self, type, paramGroup, value):
        if type == "FCBool":
            return paramGroup.GetBool, paramGroup.SetBool, bool(int(value))
        elif type == "FCUInt":
            return paramGroup.GetUnsigned, paramGroup.SetUnsigned, int(value)
        elif type == "FCInt":
            return paramGroup.GetInt, paramGroup.SetInt, int(value)
        elif type == "FCFloat":
            return paramGroup.GetFloat, paramGroup.SetFloat, float(value)
        elif type == "FCText":
            return paramGroup.GetString, paramGroup.SetString, value
        else:
            logger.error("Unknown parameter type")
            return None, None, None

    def getRemoveFunc(self, type, paramGroup):
        if type == "Boolean":
            return paramGroup.RemBool
        elif type == "Unsigned Long":
            return paramGroup.RemUnsigned
        elif type == "Integer":
            return paramGroup.RemInt
        elif type == "Float":
            return paramGroup.RemFloat
        elif type == "String":
            return paramGroup.RemString
        else:
            logger.error("Unknown parameter type")
            return None

    def getTypeParamGroup(self, group, param):
        contents = group.GetContents()
        if contents:
            filtered_tuples = filter(
                lambda tup: len(tup) > 1 and tup[1] == param, contents
            )
            result = list(filtered_tuples)
            if result:
                return result[0][0]

        return None

    def removeParam(self, group, param, path):
        type = self.getTypeParamGroup(group, param)
        if type:
            removeFunc = self.getRemoveFunc(type, group)
            removeFunc(param)
            logger.info(f"Removing parameter '{param}' in group '{path}'")

    def setPreference(self, param, path, value, setFunc):
        logger.info(f"Setting parameter '{param}' " f"in group '{path}' to '{value}'")
        setFunc(param, value)
        # The code below does not succeed in getting the task panel at the
        # right location.
        # if (
        #     param == "MainWindowState"
        #     and path == "User parameter:BaseApp/Preferences/MainWindow"
        # ):
        #     logger.debug("Restoring the window state")
        #     mw.restoreState(QByteArray(base64.b64decode(value)))

    def setPrefPath(self, path, param, type, value):
        paramGroup = FreeCAD.ParamGet(path)

        if type == "KeyNotFound":
            self.removeParam(paramGroup, param, path)
        else:
            getFunc, setFunc, convertedValue = self.convertParam(
                type, paramGroup, value
            )
            currentValue = getFunc(param)
            if currentValue != convertedValue:
                self.setPreference(param, path, convertedValue, setFunc)

    def setPrefsFile(self, prefsFile):
        fileName = prefsFile["fileName"]
        if fileName == FILENAME_USER_CFG:
            prefix = "User parameter:"
        elif fileName == FILENAME_SYS_CFG:
            prefix = "System parameter:"
        else:
            logger.error("Unknown preference file")
            return

        for prefData in prefsFile["data"]:
            key, type, value = prefData["key"], prefData["type"], prefData["value"]
            # discard the prefix '/Root/' and split into path values
            pathValues = key[len(PREFIX_PARAM_ROOT) :].split("/")
            # the last path value is the parameter of interest
            param = pathValues[-1]
            # the path is the prefix and the rest of the pathvalues joined together
            path = prefix + "/".join(pathValues[:-1])
            self.setPrefPath(path, param, type, value)

    def setPrefs(self, prefs):
        for filePrefs in prefs["currentVersion"]["files"]:
            self.setPrefsFile(filePrefs)

    def restartFreecad(self, mainWindowState):
        """Shuts down and restarts FreeCAD"""

        # Very similar to how the Addon Manager restarts FreeCAD

        args = QtWidgets.QApplication.arguments()[1:]
        # delay restoring the window state as much as possible to make sure
        # that the panels are at the right location
        mw = FreeCADGui.getMainWindow()
        mw.restoreState(mainWindowState)
        if mw.close():
            QtCore.QProcess.startDetached(
                QtWidgets.QApplication.applicationFilePath(), args
            )

    def askRestart(self, backupFiles, windowState):
        # similar to the question from the Addon Manager
        m = QtWidgets.QMessageBox()
        m.setWindowTitle("Ondsel Lens")
        m.setWindowIcon(QtGui.QIcon(":/icons/OndselWorkbench.svg"))
        m.setWindowIcon(self.ondselIcon)
        m.setTextFormat(QtCore.Qt.RichText)
        restartMessage = "You must restart FreeCAD for changes to take effect."
        if backupFiles:
            m.setText(
                "The current preferences have been backed up in:"
                "<ul>"
                f"<li>{backupFiles[0]}</li>"
                f"<li>{backupFiles[1]}</li>"
                "</ul>"
                "<br>"
                f"{restartMessage}"
            )
        else:
            m.setText(restartMessage)
        m.setIcon(m.Warning)
        m.setStandardButtons(m.Ok | m.Cancel)
        m.setDefaultButton(m.Cancel)
        okBtn = m.button(QtWidgets.QMessageBox.StandardButton.Ok)
        cancelBtn = m.button(QtWidgets.QMessageBox.StandardButton.Cancel)
        okBtn.setText("Restart now")
        cancelBtn.setText("Restart later")
        ret = m.exec_()
        if ret == m.Ok:
            # restart FreeCAD after a delay to give time to this dialog to close
            QtCore.QTimer.singleShot(2000, lambda: self.restartFreecad(windowState))

    def backupPrefFile(self, pathFile):
        try:
            return Utils.createBackup(pathFile)
        except FileNotFoundError as e:
            logger.error(f"Failed to create a backup of {pathFile}")
            logger.error(str(e))
            return None

    def backupPrefs(self):
        # This is the correct way to obtain the used configuration files that
        # may have been overridden with the command line user-cfg and
        # system-cfg flags
        userConfigFile = FreeCAD.ConfigGet("UserParameter")
        sysConfigFile = FreeCAD.ConfigGet("SystemParameter")

        backupFiles = []
        userConfigFileBak = self.backupPrefFile(userConfigFile)
        sysConfigFileBak = self.backupPrefFile(sysConfigFile)
        if userConfigFileBak:
            backupFiles.append(userConfigFileBak)
        if sysConfigFileBak:
            backupFiles.append(sysConfigFileBak)
        return backupFiles

    def getWindowStatePreferences(self):
        paramGroup = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/MainWindow")
        return QByteArray(base64.b64decode(paramGroup.GetString("MainWindowState")))

    def loadPrefs(self, prefsId):
        # throws APIClientException
        with wait_cursor():
            result = self.api.downloadPrefs(prefsId)
        if result:
            backupFiles = self.backupPrefs()
            self.setPrefs(result)
            # Get the windows state we would like at this time to restore it as
            # late as possible.
            windowState = self.getWindowStatePreferences()
            FreeCAD.saveParameter("User parameter")
            FreeCAD.saveParameter("System parameter")
            self.askRestart(backupFiles, windowState)

        return result

    def loadPrefsOrg(self, index):
        workspaceData = self.workspacesModel.data(index)
        orgDataWorkspace = workspaceData.get("organization")
        orgId = orgDataWorkspace["_id"]
        nameOrg = orgDataWorkspace["name"]

        def tryLoadPrefs():
            orgData = self.api.getOrganization(orgId)
            prefsId = orgData.get("preferencesId")
            result = self.loadPrefs(prefsId)
            if not result:
                logger.info(f"Organization {nameOrg} has no preferences stored.")

        self.handle_api_call(tryLoadPrefs, "No preferences downloaded.")

    def downloadOndselDefaultPrefs(self):
        def tryLoadPrefs():
            result = self.loadPrefs("000000000000000000000000")
            if not result:
                logger.error("No default preferences stored")

        self.handle_api_call(tryLoadPrefs, "No preferences downloaded.")

    # ####
    # Directory deletion
    # ####

    def deleteEmptyDir(self, fileItem, index):
        # throws an APICLientException
        result = QtGui.QMessageBox.question(
            self.activeFileView(),
            "Delete Directory",
            f"Are you sure you want to delete directory <b>{fileItem.name}</b>?",
            QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
        )
        if result == QtGui.QMessageBox.Yes:
            self.currentWorkspaceModel.deleteDirectory(index)

    def deleteDirectory(self, fileItem, index):
        wsm = self.currentWorkspaceModel

        def tryDelete():
            if wsm.isEmptyDirectory(index):
                self.deleteEmptyDir(fileItem, index)
            else:
                logger.warn(f"Directory {fileItem.name} is not empty")

        tryDelete()

    # ####
    # File deletion
    # ####

    def confirmDelete(self, fileName, where, additionalInfo=""):
        return QtGui.QMessageBox.question(
            self.activeFileView(),
            "Delete File",
            "Are you sure you want to delete file "
            f"<b>{fileName}</b> from {where}?{additionalInfo}",
            QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
        )

    def confirmDeleteLens(self, fileName):
        additionalInfo = """<br><br>Deleting this file also deletes:
        <ul>
          <li>All file revisions</li>
          <li>Any 3D models of the file (current or past)</li>
          <li>All share links to any of the file's revisions</li>
        </ul>
        """
        return self.confirmDelete(fileName, "Lens", additionalInfo)

    def confirmDeleteLocally(self, fileName):
        return self.confirmDelete(fileName, "the local file system")

    def deleteFile(self, fileItem, index):
        fileName = fileItem.name
        if fileItem.status == FileStatus.SERVER_ONLY:
            if self.confirmDeleteLens(fileName) == QtGui.QMessageBox.Yes:
                self.handle_api_call(
                    lambda: self.currentWorkspaceModel.deleteFile(index),
                    "File not deleted.",
                )
        elif fileItem.status in [
            FileStatus.UNTRACKED,
            FileStatus.LOCAL_COPY_OUTDATED,
            FileStatus.SERVER_COPY_OUTDATED,
            FileStatus.SYNCED,
        ]:
            if self.confirmDeleteLocally(fileName) == QtGui.QMessageBox.Yes:
                self.currentWorkspaceModel.deleteFileLocally(index)

    def showFileContextMenuFile(self, file_item, pos, index):
        menu = QtGui.QMenu()
        revealAction = menu.addAction(Utils.reveal_label())
        revealAction.setEnabled(os.path.exists(file_item.getPath()))
        menu.addSeparator()
        openOnlineAction = menu.addAction("View in Lens")
        uploadAction = menu.addAction("Upload to Lens")
        downloadAction = menu.addAction("Download from Lens")
        rerenderAction = menu.addAction("Re-render on Lens")
        rerenderAction.setToolTip(
            "Let Lens render the model again, e.g. after uploading the files an "
            "assembly links to"
        )
        rerenderAction.setEnabled(
            self.is_connected() and file_item.getModelId() is not None
        )
        menu.addSeparator()
        deleteAction = menu.addAction("Delete Local Copy")
        deleteAction.setEnabled(os.path.exists(file_item.getPath()))
        deleteLensAction = menu.addAction("Delete from Lens\u2026")
        deleteLensAction.setEnabled(
            self.is_connected() and bool(self.serverFileId(file_item))
        )
        if self.is_connected():
            if file_item.status == FileStatus.SERVER_ONLY:
                uploadAction.setEnabled(False)
            if file_item.status == FileStatus.UNTRACKED:
                downloadAction.setEnabled(False)
            if file_item.ext not in [".fcstd", ".obj"]:
                openOnlineAction.setEnabled(False)
        else:
            uploadAction.setEnabled(False)
            downloadAction.setEnabled(False)
            openOnlineAction.setEnabled(False)

        action = menu.exec_(self.activeFileView().viewport().mapToGlobal(pos))

        if action == deleteAction:
            self.deleteFile(file_item, index)
        if action == openOnlineAction:
            self.openModelOnline(file_item.getModelId())
        elif action == downloadAction:
            self.downloadFileIndex(index)
        elif action == uploadAction:
            if not self.offerLinkedUploads(file_item):
                self.upload(index, file_item)
        elif action == rerenderAction:
            self.rerenderOnLens(file_item)
        elif action == revealAction:
            Utils.reveal_in_file_manager(file_item.getPath())
        elif action == deleteLensAction:
            self.deleteFromLens([file_item])

    # ####
    # Uploading files (initial commit or updating a version
    # ####

    def uploadFile(
        self,
        fileItem,
        fileName,
        fileId=None,
        message="Update from the Ondsel Lens addon",
    ):
        """Upload a file via the workspace model.

        Interacts with the API.
        """

        wsm = self.currentWorkspaceModel
        if fileId:
            # updating an existing version
            wsm.upload(fileName, fileId, message)
        else:
            # initial commit
            wsm.upload(fileName)
        wsm.refreshModel()
        model = self.form.versionsView.model()
        if isinstance(model, OndselVersionModel):
            model.refreshModel(fileItem)
            self.selectVersionRow(model.getCurrentIndex())

    def enterCommitMessage(self):
        dialog = EnterCommitMessageDialog()
        if dialog.exec_() == QtGui.QDialog.Accepted:
            return dialog.getCommitMessage()
        else:
            return None

    def uploadWithCommitMessage(self, fileItem, debugMessage):
        commitMessage = self.enterCommitMessage()
        if commitMessage:
            logger.debug(f"Upload a file {fileItem.name} {debugMessage}")
            self.uploadFile(
                fileItem, fileItem.name, fileItem.serverFileDict["_id"], commitMessage
            )

    def confirmUpload(self, message):
        return self.confirmFileTransfer(
            message, "Uploading will override the server version."
        )

    def upload(self, index, fileItem):
        """Upload a file.

        First perform various checks / ask confirmation.
        """
        if fileItem.is_folder:
            logger.info("Upload of folders not supported.")
        else:
            # TODO: in a shared setting refreshing is dangerous, suppose
            # another user pushes a file, then the index does not point to the
            # correct file any longer.
            # First we refresh to make sure the file status have not changed.
            # self.refreshModel()

            # Check if the file is not newer on the server first.
            if fileItem.status == FileStatus.LOCAL_COPY_OUTDATED:
                msg = "The local copy is outdated compared to the active version."
                if not self.confirmUpload(msg):
                    return
                else:
                    self.uploadWithCommitMessage(fileItem, "with local copy outdated")
            elif fileItem.status is FileStatus.UNTRACKED:
                logger.debug(f"Upload untracked file {fileItem.name}")
                # Initial commit
                self.uploadFile(fileItem, fileItem.name)
            elif fileItem.status is FileStatus.SERVER_COPY_OUTDATED:
                self.uploadWithCommitMessage(fileItem, "that is outdated on the server")
            elif fileItem.status is FileStatus.SYNCED:
                logger.info(f"File {fileItem.name} is already in sync")
            else:
                logger.error(f"Unknown file status: {fileItem.status}")

    def showFileContextMenuDir(self, fileItem, pos, index):
        menu = QtGui.QMenu()
        folderPath = Utils.joinPath(
            self.currentWorkspaceModel.getFullPath(), fileItem.name
        )
        revealAction = menu.addAction(Utils.reveal_label())
        revealAction.setEnabled(os.path.isdir(folderPath))
        menu.addSeparator()
        uploadAction = menu.addAction("Upload Folder to Lens")
        uploadAction.setEnabled(self.is_connected())
        menu.addSeparator()
        renameAction = menu.addAction("Rename\u2026")
        renameAction.setShortcut(QtGui.QKeySequence("F2"))
        renameAction.setEnabled(self.canRenameFolder(fileItem))
        deleteAction = menu.addAction("Delete Empty Folder")
        deleteLensAction = menu.addAction("Delete Folder from Lens\u2026")
        deleteLensAction.setEnabled(
            self.is_connected() and bool(self.serverFolderId(fileItem))
        )

        action = menu.exec_(self.activeFileView().viewport().mapToGlobal(pos))
        if action == deleteAction:
            self.deleteDirectory(fileItem, index)
        elif action == uploadAction:
            self.uploadItems([fileItem])
        elif action == revealAction:
            Utils.reveal_in_file_manager(folderPath)
        elif action == deleteLensAction:
            self.deleteFromLens([fileItem])
        elif action == renameAction:
            self.renameFolder(fileItem)

    # ####
    # Renaming folders
    # ####

    def renameOnline(self):
        wsm = self.currentWorkspaceModel
        return (
            wsm is not None
            and hasattr(wsm, "apiClient")
            and self.is_connected()
            and bool(getattr(wsm, "serverAvailable", False))
        )

    def canRenameFolder(self, fileItem):
        """A folder on Lens can only be renamed when connected (it must be
        renamed there too)."""
        return not self.serverFolderId(fileItem) or self.renameOnline()

    def renameFolderCheck(self, fileItem):
        """check(name) -> (error, warning) for the rename dialog."""
        wsm = self.currentWorkspaceModel
        base = wsm.getFullPath()
        local = os.listdir(base) if os.path.isdir(base) else []

        def check(name):
            problem = folder_rename.name_problem(name)
            if problem:
                return problem, None
            key = name.lower()  # Windows: names differing in case are the same
            if key == fileItem.name.lower():
                return None, None
            for other in local:
                if other.lower() == key:
                    kind = "folder" if os.path.isdir(Utils.joinPath(base, other)) else "file"
                    return f"There is already a {kind} named {other} here.", None
            for item in wsm.files:
                if item is fileItem or item.name.lower() != key:
                    continue
                if item.is_folder and self.serverFolderId(item):
                    return None, (
                        f"There is already a folder named {item.name} on Lens "
                        "(not on this computer). Everything is moved into it."
                    )
                kind = "folder" if item.is_folder else "file"
                return f"There is already a {kind} named {item.name} here.", None
            return None, None

        return check

    def closeDocumentsForRename(self, paths):
        """Close the documents among paths that are open in FreeCAD (they are
        renamed or rewritten).  False when that isn't possible or wanted."""
        norm = lambda path: os.path.normcase(os.path.abspath(path))  # noqa: E731
        wanted = {norm(path) for path in paths}
        docs = [
            doc
            for doc in FreeCAD.listDocuments().values()
            if getattr(doc, "FileName", "") and norm(doc.FileName) in wanted
        ]
        if not docs:
            return True

        def modified(doc):
            gui_doc = FreeCADGui.getDocument(doc.Name) if FreeCADGui else None
            return bool(getattr(gui_doc, "Modified", False))

        names = "\n".join(f"  \u2022 {os.path.basename(d.FileName)}" for d in docs)
        unsaved = [d for d in docs if modified(d)]
        if unsaved:
            QMessageBox.warning(
                self,
                "Rename folder",
                "These documents are in the folder or link to it, and are open "
                "in FreeCAD:\n" + names + "\n\n"
                + plural(len(unsaved), "document")
                + " has unsaved changes. Save or close them first.",
            )
            return False
        answer = QMessageBox.question(
            self,
            "Rename folder",
            "These documents are in the folder or link to it, and are open in "
            "FreeCAD:\n" + names + "\n\nThey have to be closed to rename the "
            "folder. Close them and continue?",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return False
        for doc in docs:
            FreeCAD.closeDocument(doc.Name)
        return True

    def renameFolder(self, fileItem):
        """Rename a folder on Lens and on this computer, and update the links
        to it in FreeCAD documents (see folder_rename.py)."""
        wsm = self.currentWorkspaceModel
        if wsm is None or not fileItem.is_folder:
            return
        server_id = self.serverFolderId(fileItem)
        online = self.renameOnline()
        if server_id and not online:
            QMessageBox.information(
                self,
                "Rename folder",
                f"{fileItem.name} is on Lens. Connect to Lens to rename it, so "
                "it is renamed there as well.",
            )
            return
        dialog = RenameFolderDialog(
            fileItem.name, self.renameFolderCheck(fileItem), bool(server_id), self
        )
        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            return
        new_name = dialog.name()
        old_folder = Utils.joinPath(wsm.getFullPath(), fileItem.name)

        with wait_cursor():
            affected = (
                folder_rename.affected_local_documents(wsm.path, old_folder)
                if os.path.isdir(wsm.path)
                else []
            )
        if not self.closeDocumentsForRename(affected):
            return

        progress = QtWidgets.QProgressDialog(
            f"Renaming {fileItem.name}\u2026", "", 0, 0, self
        )
        progress.setWindowTitle("Rename folder")
        progress.setCancelButton(None)
        progress.setWindowModality(QtCore.Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setMinimumWidth(420)

        def step(text):
            progress.setLabelText(text)
            QApplication.processEvents()

        result = None
        error = None
        watcher = getattr(wsm, "watcher", None)
        if watcher is not None:
            watcher.blockSignals(True)
        try:
            with wait_cursor():
                result = folder_rename.rename_folder(
                    wsm, fileItem.name, new_name, server_id, online, step
                )
        except Exception as e:
            logger.error(f"Renaming {fileItem.name} failed: {e}")
            error = str(e)
        finally:
            progress.close()
            if watcher is not None:
                watcher.blockSignals(False)

        with wait_cursor():
            self.handle_api_call(wsm.refreshModel, "")
        self.refreshSearchIndex()
        self.showDetailsPlaceholder()
        if result and (result["renamed on lens"] or result["renamed locally"]):
            self.reselectFile(new_name)
        if error is not None:
            QMessageBox.warning(
                self, "Rename folder", f"Renaming {fileItem.name} failed: {error}"
            )
        else:
            self.showRenameSummary(fileItem.name, new_name, result)

    def showRenameSummary(self, old_name, new_name, result):
        def listing(names):
            shown = [f"  \u2022 {n}" for n in names[:8]]
            if len(names) > 8:
                shown.append(f"  \u2026 and {len(names) - 8} more")
            return "\n".join(shown)

        if result["lens failures"]:
            problems = [f"{path}: {error}" for path, error in result["lens failures"]]
            QMessageBox.warning(
                self,
                "Rename folder",
                f"{old_name} could not be completely renamed on Lens:\n"
                + listing(problems)
                + "\n\nNothing was changed on this computer. Rename "
                f"{old_name} to {new_name} again to finish: what was already "
                f"moved on Lens is in the folder {new_name}.",
            )
            return
        if result["local error"]:
            error = result["local error"]
            if result["renamed on lens"]:
                text = (
                    f"Renamed {old_name} to {new_name} on Lens, but the folder "
                    f"on this computer could not be renamed:\n{error}\n\n"
                    "Close programs that use files in it (an Explorer window, "
                    f"a document), then rename it to {new_name} yourself. Links "
                    "in documents that use it were not updated."
                )
            else:
                text = f"{old_name} could not be renamed:\n{error}"
            QMessageBox.warning(self, "Rename folder", text)
            return

        lines = [f"Renamed {old_name} to {new_name}."]
        if result["rewritten"]:
            lines.append(
                f"Updated the links in {plural(len(result['rewritten']), 'document')}:\n"
                + listing(result["rewritten"])
            )
        else:
            lines.append("No documents link to files in this folder.")
        if result["uploaded"]:
            lines.append(
                f"Uploaded {plural(len(result['uploaded']), 'document')} with "
                "updated links to Lens as a new version."
            )
        if result["not uploaded"]:
            lines.append(
                "These documents have changes that are not on Lens, so they were "
                "updated only on this computer. Upload them when you are ready:\n"
                + listing(result["not uploaded"])
            )
        if result["failed"]:
            problems = [f"{name}: {error}" for name, error in result["failed"]]
            lines.append("These could not be updated:\n" + listing(problems))
        box = QMessageBox.warning if result["failed"] else QMessageBox.information
        box(self, "Rename folder", "\n\n".join(lines))

    def showMultiSelectionContextMenu(self, items, pos):
        menu = QtGui.QMenu()
        count = len(self.uploadCandidates(items))
        uploadAction = menu.addAction(
            f"Upload {plural(count, 'item')} to Lens" if count else "Nothing to upload"
        )
        uploadAction.setEnabled(bool(count) and self.is_connected())
        menu.addSeparator()
        on_lens = [
            item
            for item in items
            if self.serverFileId(item) or self.serverFolderId(item)
        ]
        deleteLensAction = menu.addAction(
            f"Delete {plural(len(on_lens), 'item')} from Lens\u2026"
        )
        deleteLensAction.setEnabled(bool(on_lens) and self.is_connected())
        action = menu.exec_(self.activeFileView().viewport().mapToGlobal(pos))
        if action == uploadAction:
            self.uploadItems(items)
        elif action == deleteLensAction:
            self.deleteFromLens(on_lens)

    def showFileContextMenu(self, pos):
        index = self.activeFileView().indexAt(pos)
        file_item = self.currentWorkspaceModel.data(index, WorkspaceModel.FileItemRole)
        if file_item is None:
            return
        selected = self.selectedFileItems()
        if len(selected) > 1 and file_item in selected:
            self.showMultiSelectionContextMenu(selected, pos)
            return

        if file_item.is_folder:
            self.showFileContextMenuDir(file_item, pos, index)
        else:
            self.showFileContextMenuFile(file_item, pos, index)

    # ####
    # Sharelinks
    # ####

    def handle_update_sharelink(self, func):
        self.handle_api_call(func, "Share link has not been updated.")

    def showShareLinkDialog(self, link_data, func):
        dialog = SharingLinkEditDialog(link_data, self)

        if dialog.exec_() == QtGui.QDialog.Accepted:
            with wait_cursor():
                link_properties = dialog.getLinkProperties()
                self.handle_update_sharelink(lambda: func(link_properties))

    def linksListDoubleClicked(self, index):
        self.editShareLinkClicked(index)

    def editShareLinkClicked(self, index):
        model = self.form.linksView.model()
        link_data = model.data(index, ShareLinkModel.EditLinkRole)

        self.showShareLinkDialog(
            link_data, lambda link_props: model.update_link(index, link_props)
        )

    def addShareLink(self):
        self.showShareLinkDialog(
            None,
            lambda link_props: self.form.linksView.model().add_new_link(link_props),
        )

    def deleteShareLinkClicked(self, index):
        model = self.form.linksView.model()
        linkId = model.data(index, ShareLinkModel.UrlRole)
        result = QtGui.QMessageBox.question(
            None,
            "Delete Link",
            "Are you sure you want to delete this link?",
            QtGui.QMessageBox.Yes | QtGui.QMessageBox.No,
        )
        if result == QtGui.QMessageBox.Yes:
            with wait_cursor():
                self.handle_update_sharelink(lambda: model.delete_link(linkId))

    def showLinksContextMenu(self, pos):
        index = self.form.linksView.indexAt(pos)

        if index.isValid():
            menu = QtGui.QMenu()
            shareLinkAction = menu.addAction("Share link")
            editLinkAction = menu.addAction("Edit")
            deleteAction = menu.addAction("Delete")

            action = menu.exec_(self.form.linksView.viewport().mapToGlobal(pos))

            if action == shareLinkAction:
                self.shareShareLinkClicked(index)
            elif action == editLinkAction:
                self.editShareLinkClicked(index)
            elif action == deleteAction:
                self.deleteShareLinkClicked(index)
        else:
            menu = QtGui.QMenu()
            addLinkAction = menu.addAction("add link")

            action = menu.exec_(self.form.linksView.viewport().mapToGlobal(pos))

            if action == addLinkAction:
                self.addShareLink()

    def shareShareLinkClicked(self, index):
        model = self.form.linksView.model()
        shareLinkId = model.data(index, ShareLinkModel.UrlRole)

        direct_link = model.compute_direct_link(shareLinkId)
        forum_shortcode = model.compute_forum_shortcode(shareLinkId)
        iframe = model.compute_iframe(shareLinkId)

        # Create a custom dialog
        dialog = QtGui.QDialog(
            self.form, QtCore.Qt.Popup | QtCore.Qt.FramelessWindowHint
        )  # Set dialog as a popup without title bar
        dialog.setWindowTitle("Share Options")
        dialog.setWindowModality(QtCore.Qt.NonModal)  # Set dialog to non-modal

        layout = QtGui.QVBoxLayout()

        label = QtGui.QLabel("Share Model")
        layout.addWidget(label)

        direct_link_button = QtGui.QPushButton("Direct link")
        direct_link_button.setToolTip(
            "Copy to the clipboard the link with which "
            "anyone can visit this model on Ondsel Lens."
        )

        forum_button = QtGui.QPushButton("Share in FreeCAD forum")
        forum_button.setToolTip(
            "Copy to the clipboard a shortcode "
            "that you can paste in FreeCAD forum posts "
            "to embed a view of your model."
        )

        embed_button = QtGui.QPushButton("Embed")
        embed_button.setToolTip(
            "Copy to the clipboard the HTML with which you can "
            "embed a view of your model in a website."
        )

        # Add buttons to the layout
        layout.addWidget(direct_link_button)
        layout.addWidget(forum_button)
        layout.addWidget(embed_button)

        def closeWithAction(contents, message):
            self.copyToClipboard(contents, message)
            dialog.close()

        # Connect button actions
        direct_link_button.clicked.connect(
            lambda: closeWithAction(direct_link, "Link to the model on Ondsel Lens")
        )
        forum_button.clicked.connect(
            lambda: closeWithAction(forum_shortcode, "Forum shortcode")
        )
        embed_button.clicked.connect(
            lambda: closeWithAction(iframe, "HTML to embed the model")
        )

        # Set the layout for the dialog
        dialog.setLayout(layout)

        # Calculate the position near the mouse cursor
        dialog.show()  # Need to show the dialog so geometry is computed
        cursor_pos = QtGui.QCursor.pos()
        screen_geometry = QApplication.desktop().availableGeometry(dialog)
        dialog_geometry = dialog.geometry()
        x_min = screen_geometry.x() + 10
        y_min = screen_geometry.y() + 10
        x_max = (
            screen_geometry.x() + screen_geometry.width() - dialog_geometry.width() - 10
        )
        y_max = (
            screen_geometry.y()
            + screen_geometry.height()
            - dialog_geometry.height()
            - 10
        )

        x = max(min(cursor_pos.x(), x_max), x_min)
        y = max(min(cursor_pos.y(), y_max), y_min)

        # Set the adjusted position
        dialog.move(x, y)

        # Show the dialog
        dialog.exec_()

    def copyToClipboard(self, text, message):
        clipboard = QApplication.clipboard()
        clipboard.setText(text)
        logger.info(f"{message} copied to the clipboard.")

    def open_url(self, url):
        # doesn't work on platforms without `gio-launch-desktop` while Qt
        # tries to use this.
        # ret = QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))
        logger.debug(f"Attempting to open {url}")
        if not webbrowser.open(url):
            logger.warn(f"Failed to open {url} in the browser")

    def openModelOnline(self, modelId=None):
        url = Utils.env.about_url

        if not modelId:
            versionModel = self.form.versionsView.model()
            modelId = getattr(versionModel, "model_id", None)

        logger.debug(f"modelId: {modelId}")
        if not Utils.env.lens_url:
            logger.warn("No Lens URL is set for this profile (Manage Profiles)")
            return
        if modelId is not None:
            url = f"{Utils.env.lens_url}model/{modelId}"
            logger.debug(f"Opening {url}")
        self.open_url(url)

    def selectedVersion(self):
        model = self.form.versionsView.model()
        index = self.form.versionsView.currentIndex()
        if not isinstance(model, OndselVersionModel) or not index.isValid():
            return None
        return model.data(model.index(index.row(), 0), QtCore.Qt.UserRole)

    def askReplaceLocalWithVersion(self, versionModel, version):
        """Making another version active replaces the local file with that
        version.  Returns True to go ahead, None when cancelled."""
        fileItem = versionModel.fileItem
        dialog = MakeActiveDialog(
            fileItem.name,
            versionModel.versionDate(version),
            local_changes=versionModel.onDiskVersionId is None,
            is_open=self.findOpenDocument(fileItem.getPath()) is not None,
            parent=self,
        )
        return True if dialog.exec_() == QtWidgets.QDialog.Accepted else None

    def makeActive(self):
        """Make the selected version the active version on Lens."""
        versionModel = self.form.versionsView.model()
        version = self.selectedVersion()
        if version is None or versionModel.isActive(version):
            return
        fileItem = versionModel.fileItem
        fileId = fileItem.serverFileDict["_id"]
        wsm = self.currentWorkspaceModel
        localPath = fileItem.getPath()

        replaceLocal = False
        if os.path.isfile(localPath) and not versionModel.isOnDisk(version):
            replaceLocal = self.askReplaceLocalWithVersion(versionModel, version)
            if replaceLocal is None:
                return

        def trySetVersion():
            self.api.setVersionActive(fileId, version["_id"])
            if replaceLocal:
                wsm.downloadVersion(fileItem, version)  # refreshes wsm
                self.restoreFile(localPath)
            else:
                wsm.refreshModel()
            self.refreshVersionDetails(versionModel, fileItem)

        with wait_cursor():
            self.handle_api_call(trySetVersion, "Setting active version failed.")

    def visit_ondsel(self):
        url = f"{self.profile_manager.get_current_profile().lens_url}/login"
        self.open_url(url)

    def refreshModel(self):
        if self.current_workspace is not None:
            self.currentWorkspaceModel.refreshModel()
            if not self.is_connected() and lens_command.is_window_open():
                self.hideLinkVersionDetails()
        elif self.workspacesModel is not None:
            self.workspacesModel.refreshModel()
        else:
            pass

    def timerTick(self):
        self.refreshModel()

    # ####
    # Adding files and directories
    # ####

    def addCurrentFile(self):
        # Save current file on the server.
        doc = FreeCAD.ActiveDocument
        gui_doc = FreeCADGui.ActiveDocument

        if doc is None:
            QMessageBox.information(
                self,
                "No FreeCAD File Opened",
                "You don't have any FreeCAD file opened now.",
            )
            return
        wsm = self.currentWorkspaceModel
        # Get the default name of the file from the document
        default_name = doc.Label + ".FCStd"
        default_path = wsm.getFullPath()
        default_file_path = Utils.joinPath(default_path, default_name)

        old_file_name = doc.FileName
        doc.FileName = default_file_path

        # Note: it is not possible to use our own QFileDialog because that
        # doesn't update the MDI tab (the file remains marked as unsaved).  To
        # also update the GUI with which the MDI tab is marked as saved, we
        # have to make use of the FreeCAD Gui API.
        if gui_doc.saveAs():
            # pressed ok, file has been saved, continue
            file_name = os.path.basename(doc.FileName)

            def tryUpload():
                wsm.upload(file_name)
                wsm.refreshModel()

            self.handle_api_call(tryUpload, "File not uploaded.")
        else:
            # canceled, file has not been saved, restore
            doc.FileName = old_file_name

        self.switch_view()

    def addSelectedFiles(self):
        # open file browser dialog to select files to copy
        selectedFiles, _ = QtGui.QFileDialog.getOpenFileNames(
            None,
            "Select Files",
            os.path.expanduser("~"),
            "All Files (*);;Text Files (*.txt)",
        )

        wsm = self.currentWorkspaceModel

        # copy selected files to destination folder
        for fileUrl in selectedFiles:
            fileName = os.path.basename(fileUrl)
            destFileUrl = Utils.joinPath(wsm.getFullPath(), fileName)

            try:
                shutil.copy(fileUrl, destFileUrl)
            except (shutil.SameFileError, OSError):
                QtGui.QMessageBox.warning(
                    None, "Error", "Failed to copy file " + fileName
                )

        # after copying try the upload
        def tryUpload():
            for fileUrl in selectedFiles:
                fileName = os.path.basename(fileUrl)
                destFileUrl = Utils.joinPath(wsm.getFullPath(), fileName)
                if os.path.isfile(destFileUrl):
                    wsm.upload(fileName)
                else:
                    logger.warning(f"Not a file: {fileName}")
            wsm.refreshModel()

        self.handle_api_call(tryUpload, "Failed to upload (some of) the files.")

        self.switch_view()

    def addDir(self):
        existingFileNames = self.currentWorkspaceModel.getFileNames()
        dialog = CreateDirDialog(existingFileNames)

        def tryCreateDir():
            if dialog.exec_() == QtGui.QDialog.Accepted:
                dir = dialog.getDir()
                self.currentWorkspaceModel.createDir(dir)
            self.currentWorkspaceModel.refreshModel()

        self.handle_api_call(tryCreateDir, "Failed to create the directory.")

        self.switch_view()

    # def newWorkspaceBtnClicked(self):
    #     if self.api is None and self.access_token is None:
    #         logger.debug("You need to login first")
    #         self.login_btn_clicked()
    #         return
    #     if self.api is None and self.access_token is not None:
    #         self.api = APIClient(
    #             "", "", baseUrl, lensUrl, self.access_token, self.user
    #         )

    #     dialog = NewWorkspaceDialog()
    #     # Show the dialog and wait for the user to close it
    #     if dialog.exec_() == QtGui.QDialog.Accepted:
    #         workspaceName = dialog.nameEdit.text()
    #         workspaceDesc = dialog.descEdit.toPlainText()

    #         personal_organisation = None
    #         for organization in self.user["organizations"]:
    #             if organization.get("name") == "Personal":
    #                 personal_organisation = organization.get("_id")
    #                 break

    #         if personal_organisation is None:
    #             return

    #         self.api.createWorkspace(
    #             workspaceName, workspaceDesc, personal_organisation
    #         )

    #         # workspaceType = "Ondsel"
    #         # workspaceId = result["_id"]
    #         # workspaceUrl = cachePath + workspaceId #workspace id.
    #         # workspaceRootDir = result["rootDirectory"]

    #         self.workspacesModel.refreshModel()

    #         # # Determine workspace type and get corresponding values
    #         # if dialog.localRadio.isChecked():
    #         #     workspaceType = "Local"
    #         #     workspaceUrl = dialog.localFolderLabel.text()
    #         # elif dialog.ondselRadio.isChecked():
    #         #     workspaceType = "Ondsel"
    #         #     workspaceUrl = cachePath + dialog.nameEdit.text()
    #         # else:
    #         #     workspaceType = "External"
    #         #     workspaceUrl = dialog.externalServerEdit.text()
    #         # Update workspaceListWidget with new workspace

    def openDownloadPage(self):
        url = f"{self.api.get_base_url()}download-and-explore"
        self.open_url(url)

    def check_for_update_ondsel_es(self):
        # raises a RequestException
        currentVersion = Utils.get_current_version_number_ondsel_es()
        if currentVersion:
            latestVersion = Utils.get_latest_version_ondsel_es()
            if latestVersion and Utils.version_greater_than(
                latestVersion, currentVersion
            ):
                self.set_frame_update("Ondsel ES", latestVersion, self.openDownloadPage)

    def set_frame_update(self, name, version, function):
        self.form.labelUpdateAvailable.setText(f"{name} v{version} available!")
        self.form.updateBtn.clicked.disconnect()
        self.form.updateBtn.clicked.connect(function)
        self.form.frameUpdate.show()

    def check_for_update(self):
        # raises a RequestException
        local_version = Utils.get_version_from_package_file(
            Utils.get_local_package_file()
        )
        remote_version = Utils.get_version_from_package_file(
            Utils.get_server_package_file()
        )

        if local_version and remote_version and local_version != remote_version:
            self.set_frame_update("Ondsel Lens", remote_version, self.openAddonManager)
        else:
            self.check_for_update_ondsel_es()

    # ####
    # Bookmarks / tabs
    # ####

    def onTabChanged(self, index):
        if index == IDX_TAB_ONDSEL_START:
            if hasattr(self.form, "ondselPromotionsScrollArea"):
                opv = self.form.ondselPromotionsScrollArea
                if opv.admin_org is None:
                    # attempt to load the ondsel org descr/msg and promoted items
                    opv.get_ondsel_and_promotions()
        elif index == IDX_TAB_BOOKMARKS:

            def tryRefresh():
                bookmarkModel = getBookmarkModel(self.api)
                viewBookmarks = self.form.viewBookmarks
                viewBookmarks.setModel(bookmarkModel)
                viewBookmarks.expandAll()

            with wait_cursor():
                api_result = fancy_handle(tryRefresh)
                if api_result == APICallResult.OK:
                    self.form.bookmarkStatusLabel.setText("")
                elif api_result == APICallResult.DISCONNECTED:
                    self.form.bookmarkStatusLabel.setText("Disconnected")
                elif api_result == APICallResult.NOT_LOGGED_IN:
                    self.hideBookmarks()
                else:
                    self.hideBookmarks("See report log.")
        elif index == IDX_TAB_PUBLIC_SHARES:
            with wait_cursor():
                self.initializePublicShares()

    def hideBookmarks(self, message="You must be logged in to see bookmarks."):
        self.form.bookmarkStatusLabel.setText(message)
        self.form.viewBookmarks.setModel(QStandardItemModel())

    def bookmarkDoubleClicked(self, index):
        viewBookmarks = self.form.viewBookmarks
        bookmarkModel = viewBookmarks.model()
        typeItem = bookmarkModel.data(index, ROLE_TYPE)
        if typeItem == TYPE_BOOKMARK:
            idShareModel = bookmarkModel.data(index, ROLE_SHARE_MODEL_ID)
            nameShareModel = bookmarkModel.data(index)
            dlg = ChooseDownloadActionDialog(nameShareModel, self.api)
            overall_response = dlg.exec()
            if overall_response != 0:
                if dlg.answer == ChooseDownloadActionDialog.OPEN_ON_WEB:
                    self.openShareLinkOnline(idShareModel)
                elif dlg.answer == ChooseDownloadActionDialog.DL_TO_MEM:
                    self.download_to_mem_sharelink(idShareModel)

    def download_to_mem_sharelink(self, idShareModel):
        with wait_cursor():
            try:
                name_file = handlers.download_shared_model_to_memory(
                    self.api, idShareModel
                )
                handlers.warn_downloaded_file(name_file)
            except handlers.HandlerException as e:
                logger.warn(e)
                logger.warn("Unable to download; opening in browser instead.")
                self.openShareLinkOnline(idShareModel)

    def openShareLinkOnline(self, idShareModel):
        url = f"{self.api.get_base_url()}share/{idShareModel}"
        self.open_url(url)

    def find_our_toolbaritem_action(self):
        # first try to find and set the toolbar
        if self.fileToolBar is None:
            main_window = FreeCADGui.getMainWindow()
            self.fileToolBar = main_window.findChild(QtWidgets.QToolBar, "File")

        if self.fileToolBar:
            if self.toolBarItemAction:
                return True
            else:
                # didn't find the action yet, try to find it in the toolbar
                allButtons = self.fileToolBar.findChildren(QtWidgets.QToolButton)
                if allButtons:
                    for button in allButtons:
                        allActions = button.actions()
                        if len(allActions) > 0:
                            if allActions[0].text() == Utils.LENS_TOOLBARITEM_TEXT:
                                self.toolBarItemAction = allActions[0]
                                return True
        return False

    def select_correct_default_tab_at_startup(self):
        status = self.api.status
        tabWidget = self.form.findChildren(QtGui.QTabWidget)[0]
        if status == ConnStatus.CONNECTED:
            # set tab to workspaces
            tabWidget.setCurrentIndex(IDX_TAB_WORKSPACES)

        elif (
            status == ConnStatus.DISCONNECTED or status == ConnStatus.NO_SERVER_SELECTED
        ):
            # set tab to workspaces just in case cached. ondsel-start won't work anyway
            # NOTE: currently there is no way to test this as connection is not tested
            # on startup
            tabWidget.setCurrentIndex(IDX_TAB_WORKSPACES)

        elif status == ConnStatus.LOGGED_OUT:
            # set tab to ondsel-start
            tabWidget.setCurrentIndex(IDX_TAB_ONDSEL_START)

    def check_for_toolbar_item(self):
        if self.find_our_toolbaritem_action():
            self.toolbar_timer.stop()
            self.select_correct_default_tab_at_startup()
            self.set_ui_connection_status()

    def init_toolbar_icon(self):
        if self.toolBarItemAction is None:
            self.toolbar_timer = QtCore.QTimer(self)
            self.toolbar_timer.timeout.connect(self.check_for_toolbar_item)
            self.toolbar_timer.start(INTERVAL_TOOLBAR_TIMER_MS)

    def parse_url(self, url):
        prefix = Utils.URL_SCHEME + ":"
        sub_scheme = None
        id1 = None
        mod_scheme = None
        id2 = None
        try:
            if url.startswith(prefix):
                stripped_url = url[len(prefix) :]
                result = stripped_url.split("/")
                sub_scheme = result[0]
                if len(result) > 1:
                    id1 = result[1]
                if len(result) > 2:
                    mod_scheme = result[2]
                if len(result) > 3:
                    id2 = result[3]
                logger.debug(f"stripped_url: {stripped_url}")
                logger.debug(f"sub_scheme: {sub_scheme}")
                logger.debug(f"ids: {id1}, {id2}")
                if sub_scheme not in ["share", "file"]:
                    raise ParseException(
                        f"Unrecognized subscheme {sub_scheme} in URL {url}"
                    )
                if sub_scheme == "file":
                    if mod_scheme != "version":
                        raise ParseException(
                            f"Unrecognized var {mod_scheme} in URL {url}"
                        )
            else:
                raise ParseException(f"Unrecognized URL scheme: {url}")
        except ParseException as e:
            logger.warning(e)
        return sub_scheme, id1, id2

    def get_lens_url(self):
        main_window = FreeCADGui.getMainWindow()
        args_script = main_window.consumeReceivedScriptArgs()

        global consumed_args_main_app

        if args_script:
            return args_script
        elif not consumed_args_main_app:
            args = FreeCAD.ConfigGet("ScriptArgs")
            consumed_args_main_app = True
            return args
        else:
            return None

    def handle_download(self, func):
        with wait_cursor():
            try:
                name_file = func()
                handlers.warn_downloaded_file(name_file)
            except handlers.HandlerException as e:
                logger.warning(e)

    def handle_lens_url(self, url):
        sub_scheme, id1, id2 = self.parse_url(url)
        if sub_scheme == "share":
            self.handle_download(
                lambda: handlers.download_shared_model_to_memory(self.api, id1)
            )
        else:
            self.handle_download(
                lambda: handlers.download_file_version_to_memory(
                    self.api, id1, id2, True
                )
            )


# class NewWorkspaceDialog(QtGui.QDialog):
#     def __init__(self, parent=None):
#         super(NewWorkspaceDialog, self).__init__(parent)
#         self.setWindowTitle("Add Workspace")
#         self.setModal(True)

#         layout = QtGui.QVBoxLayout()

#         # Radio buttons for selecting workspace type
#         # self.localRadio = QtGui.QRadioButton("Local")
#         # self.ondselRadio = QtGui.QRadioButton("Ondsel Server")
#         # self.ondselRadio.setToolTip(
#         #     "Ondsel currently supports only one workspace "
#         #     "that is added automatically on login."
#         # )
#         # self.ondselRadio.setEnabled(False)
#         # self.externalRadio = QtGui.QRadioButton("External Server")
#         # self.externalRadio.setToolTip(
#         #     "Currently external servers support is not implemented."
#         # )
#         # self.externalRadio.setEnabled(False)

#         # button_group = QtGui.QButtonGroup()
#         # button_group.addButton(self.localRadio)
#         # button_group.addButton(self.ondselRadio)
#         # button_group.addButton(self.externalRadio)

#         # group_box = QtGui.QGroupBox("type")
#         # group_box_layout = QtGui.QHBoxLayout()
#         # group_box_layout.addWidget(self.localRadio)
#         # group_box_layout.addWidget(self.ondselRadio)
#         # group_box_layout.addWidget(self.externalRadio)
#         # group_box.setLayout(group_box_layout)

#         # Workspace Name
#         self.nameLabel = QtGui.QLabel("Name")
#         self.nameEdit = QtGui.QLineEdit()
#         nameHlayout = QtGui.QHBoxLayout()
#         nameHlayout.addWidget(self.nameLabel)
#         nameHlayout.addWidget(self.nameEdit)

#         # Workspace description
#         self.descLabel = QtGui.QLabel("Description")
#         self.descEdit = QtGui.QTextEdit()

#         # # Widgets for local workspace type
#         # self.localFolderLabel = QtGui.QLineEdit("")
#         # self.localFolderEdit = QtGui.QPushButton("Select folder")
#         # self.localFolderEdit.clicked.connect(self.show_folder_picker)
#         # h_layout = QtGui.QHBoxLayout()
#         # h_layout.addWidget(self.localFolderLabel)
#         # h_layout.addWidget(self.localFolderEdit)

#         # # Widgets for external server workspace type
#         # self.externalServerLabel = QtGui.QLabel("Server URL")
#         # self.externalServerEdit = QtGui.QLineEdit()

#         # Add widgets to layout
#         # layout.addWidget(group_box)
#         layout.addLayout(nameHlayout)
#         layout.addWidget(self.descLabel)
#         layout.addWidget(self.descEdit)
#         # layout.addLayout(h_layout)
#         # layout.addWidget(self.externalServerLabel)
#         # layout.addWidget(self.externalServerEdit)

#         # Connect radio buttons to updateDialog function
#         # self.localRadio.toggled.connect(self.updateDialog)
#         # self.ondselRadio.toggled.connect(self.updateDialog)
#         # self.externalRadio.toggled.connect(self.updateDialog)
#         # self.localRadio.setChecked(True)

#         # Add OK and Cancel buttons
#         buttonBox = QtGui.QDialogButtonBox(
#             QtGui.QDialogButtonBox.Ok | QtGui.QDialogButtonBox.Cancel
#         )
#         buttonBox.accepted.connect(self.accept)
#         buttonBox.rejected.connect(self.reject)

#         # Add layout and buttons to dialog
#         self.setLayout(layout)
#         layout.addWidget(buttonBox)

#     # Function to update the dialog when the workspace type is changed
#     def updateDialog(self):
#         pass
#         # if self.ondselRadio.isChecked():
#         #     self.nameLabel.setText("ondsel.com/")
#         # else:
#         #     self.nameLabel.setText("Name")
#         # self.localFolderLabel.setVisible(self.localRadio.isChecked())
#         # self.localFolderEdit.setVisible(self.localRadio.isChecked())

#         # self.externalServerLabel.setVisible(self.externalRadio.isChecked())
#         # self.externalServerEdit.setVisible(self.externalRadio.isChecked())

#     # def show_folder_picker(self):
#     #     options = QtGui.QFileDialog.Options()
#     #     options |= QtGui.QFileDialog.ShowDirsOnly
#     #     folder_url = QtGui.QFileDialog.getExistingDirectory(
#     #         self, "Select Folder", options=options
#     #     )
#     #     if folder_url:
#     #         self.localFolderLabel.setText(folder_url)

#     # def okClicked(self):
#     #    pass
#     # if self.localRadio.isChecked():
#     #    if os.path.isdir(self.localFolderLabel.text()):
#     #        self.accept()
#     #    else:
#     #        result = QtGui.QMessageBox.question(
#     #            self,
#     #            "Wrong URL",
#     #            "The URL you entered is not correct.",
#     #            QtGui.QMessageBox.Ok,
#     #        )

PROTECTION_COMBO_BOX_LISTED = 0
PROTECTION_COMBO_BOX_UNLISTED = 1
PROTECTION_COMBO_BOX_PIN = 2
VERSION_FOLLOWING_COMBO_BOX_LOCKED = 0
VERSION_FOLLOWING_COMBO_BOX_ACTIVE = 1


class SharingLinkEditDialog(QtGui.QDialog):
    def __init__(self, linkProperties=None, parent=None):
        super(SharingLinkEditDialog, self).__init__(parent)

        # Load the UI from the .ui file
        self.dialog = FreeCADGui.PySideUic.loadUi(
            Utils.mod_path + "/SharingLinkEditDialog.ui"
        )

        layout = QtGui.QVBoxLayout()
        layout.addWidget(self.dialog)
        self.setLayout(layout)

        self.dialog.okBtn.clicked.connect(self.accept)
        self.dialog.cancelBtn.clicked.connect(self.reject)
        self.dialog.protectionComboBox.currentIndexChanged.connect(
            self.protection_changed
        )
        self.dialog.versionFollowingComboBox.currentIndexChanged.connect(
            self.version_following_changed
        )

        if linkProperties is None:
            self.linkProperties = {
                "isActive": True,
                "isSystemGenerated": False,
                "title": "",
                "description": "",
                "protection": "Listed",
                "pin": "",
                "versionFollowing": "Locked",
                "canViewModelAttributes": True,
                "canUpdateModel": True,
                "canExportFCStd": True,
                "canExportSTEP": True,
                "canExportSTL": True,
                "canExportOBJ": True,
                "isActive": True,
                "canViewModel": True,
                "canDownloadDefaultModel": True,
            }
            self.creationAction = True  # we are creating a new share link
        else:
            self.linkProperties = linkProperties
            self.creationAction = False  # we are editing an existing share link

        if self.creationAction:
            self.setWindowTitle("Create ShareLink")
            self.dialog.enabledCheckBox.setVisible(False)
        else:
            self.setWindowTitle("Edit ShareLink")
            # once created, you can NEVER change versionFollowing or protection
            self.dialog.versionFollowingComboBox.setEnabled(False)
            self.dialog.protectionComboBox.setEnabled(False)
        if self.linkProperties["isSystemGenerated"]:
            # cannot enable/disable a sys generated link
            self.dialog.enabledCheckBox.setEnabled(False)
        self.setLinkProperties()
        self.protection_changed()  # do this to set initial PIN edit visibility
        self.version_following_changed()

    def protection_changed(self):
        protectionIndex = self.dialog.protectionComboBox.currentIndex()
        if protectionIndex == PROTECTION_COMBO_BOX_PIN:
            if self.dialog.pinLineEdit.text() == "":
                random_str = ""
                for i in range(6):
                    new_digit = math.floor(random.random() * 10)
                    random_str += str(new_digit)
                self.dialog.pinLineEdit.setText(random_str)
            self.dialog.pinLabel.setVisible(True)
            self.dialog.pinLineEdit.setVisible(True)
        else:
            self.dialog.pinLabel.setVisible(False)
            self.dialog.pinLineEdit.setVisible(False)

    def version_following_changed(self):
        vfIndex = self.dialog.versionFollowingComboBox.currentIndex()
        if vfIndex == VERSION_FOLLOWING_COMBO_BOX_ACTIVE:
            self.dialog.canExportFCStdCheckBox.setChecked(False)
            self.dialog.canExportFCStdCheckBox.setEnabled(False)
            self.dialog.canExportSTEPCheckBox.setChecked(False)
            self.dialog.canExportSTEPCheckBox.setEnabled(False)
            self.dialog.canExportSTLCheckBox.setChecked(False)
            self.dialog.canExportSTLCheckBox.setEnabled(False)
            self.dialog.canExportOBJCheckBox.setChecked(False)
            self.dialog.canExportOBJCheckBox.setEnabled(False)
            self.dialog.canUpdateModelAttributesCheckBox.setChecked(False)
            self.dialog.canUpdateModelAttributesCheckBox.setEnabled(False)
        else:
            self.dialog.canExportFCStdCheckBox.setEnabled(True)
            self.dialog.canExportSTEPCheckBox.setEnabled(True)
            self.dialog.canExportSTLCheckBox.setEnabled(True)
            self.dialog.canExportOBJCheckBox.setEnabled(True)
            self.dialog.canUpdateModelAttributesCheckBox.setEnabled(True)

    def setLinkProperties(self):
        self.dialog.linkTitle.setText(self.linkProperties["title"])
        self.dialog.linkName.setText(self.linkProperties["description"])
        if self.linkProperties["protection"] == "Listed":
            self.dialog.protectionComboBox.setCurrentIndex(PROTECTION_COMBO_BOX_LISTED)
        elif self.linkProperties["protection"] == "Unlisted":
            self.dialog.protectionComboBox.setCurrentIndex(
                PROTECTION_COMBO_BOX_UNLISTED
            )
        elif self.linkProperties["protection"] == "Pin":
            self.dialog.protectionComboBox.setCurrentIndex(PROTECTION_COMBO_BOX_PIN)
        self.dialog.pinLineEdit.setText(self.linkProperties["pin"])
        if self.linkProperties["versionFollowing"] == "Locked":
            self.dialog.versionFollowingComboBox.setCurrentIndex(
                VERSION_FOLLOWING_COMBO_BOX_LOCKED
            )
        elif self.linkProperties["versionFollowing"] == "Active":
            self.dialog.versionFollowingComboBox.setCurrentIndex(
                VERSION_FOLLOWING_COMBO_BOX_ACTIVE
            )
        self.dialog.canViewModelCheckBox.setChecked(self.linkProperties["canViewModel"])
        self.dialog.canViewModelAttributesCheckBox.setChecked(
            self.linkProperties["canViewModelAttributes"]
        )
        self.dialog.canUpdateModelAttributesCheckBox.setChecked(
            self.linkProperties["canUpdateModel"]
        )
        self.dialog.canDownloadOriginalCheckBox.setChecked(
            self.linkProperties["canDownloadDefaultModel"]
        )
        self.dialog.canExportFCStdCheckBox.setChecked(
            self.linkProperties["canExportFCStd"]
        )
        self.dialog.canExportSTEPCheckBox.setChecked(
            self.linkProperties["canExportSTEP"]
        )
        self.dialog.canExportSTLCheckBox.setChecked(self.linkProperties["canExportSTL"])
        self.dialog.canExportOBJCheckBox.setChecked(self.linkProperties["canExportOBJ"])
        self.dialog.enabledCheckBox.setChecked(self.linkProperties["isActive"])

    def getLinkProperties(self):
        self.linkProperties["title"] = self.dialog.linkTitle.text()
        self.linkProperties["description"] = self.dialog.linkName.text()
        protectionIndex = self.dialog.protectionComboBox.currentIndex()
        if protectionIndex == PROTECTION_COMBO_BOX_UNLISTED:
            self.linkProperties["protection"] = "Unlisted"
            self.linkProperties["pin"] = ""
        elif protectionIndex == PROTECTION_COMBO_BOX_PIN:
            self.linkProperties["protection"] = "Pin"
            self.linkProperties["pin"] = self.dialog.pinLineEdit.text()
        else:
            self.linkProperties["protection"] = "Listed"  # the default
            self.linkProperties["pin"] = ""
        versionFollowingIndex = self.dialog.versionFollowingComboBox.currentIndex()
        if versionFollowingIndex == VERSION_FOLLOWING_COMBO_BOX_ACTIVE:
            self.linkProperties["versionFollowing"] = "Active"
        else:
            self.linkProperties["versionFollowing"] = "Locked"  # the default
        self.linkProperties["canViewModel"] = (
            self.dialog.canViewModelCheckBox.isChecked()
        )
        self.linkProperties["canViewModelAttributes"] = (
            self.dialog.canViewModelAttributesCheckBox.isChecked()
        )
        self.linkProperties["canUpdateModel"] = (
            self.dialog.canUpdateModelAttributesCheckBox.isChecked()
        )
        self.linkProperties["canExportFCStd"] = (
            self.dialog.canExportFCStdCheckBox.isChecked()
        )
        self.linkProperties["canExportSTEP"] = (
            self.dialog.canExportSTEPCheckBox.isChecked()
        )
        self.linkProperties["canExportSTL"] = (
            self.dialog.canExportSTLCheckBox.isChecked()
        )
        self.linkProperties["canExportOBJ"] = (
            self.dialog.canExportOBJCheckBox.isChecked()
        )
        self.linkProperties["canDownloadDefaultModel"] = (
            self.dialog.canDownloadOriginalCheckBox.isChecked()
        )
        self.linkProperties["isActive"] = self.dialog.enabledCheckBox.isChecked()

        return self.linkProperties


class EnterCommitMessageDialog(QtGui.QDialog):
    MAX_LENGTH_COMMIT_MESSAGE = 50

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Commit Message")

        self.label = QtGui.QLabel("Please provide a commit message:")
        self.commit_message_input = QtGui.QLineEdit()
        self.commit_message_input.setMaxLength(
            EnterCommitMessageDialog.MAX_LENGTH_COMMIT_MESSAGE
        )

        self.upload_button = QtGui.QPushButton("Upload")
        self.upload_button.clicked.connect(self.accept)

        self.cancel_button = QtGui.QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)

        self.upload_button.setEnabled(False)

        layout = QtGui.QVBoxLayout()
        layout.addWidget(self.label)
        layout.addWidget(self.commit_message_input)

        buttons_layout = QtGui.QHBoxLayout()
        buttons_layout.addWidget(self.upload_button)
        buttons_layout.addWidget(self.cancel_button)

        layout.addLayout(buttons_layout)

        self.setLayout(layout)

        # Connect textChanged signals to enable/disable the create button
        self.commit_message_input.textChanged.connect(self.check_commit_message)

    def check_commit_message(self):
        commit_message = self.commit_message_input.text()
        enabled = len(commit_message) > 0
        self.upload_button.setEnabled(enabled)

    def getCommitMessage(self):
        return self.commit_message_input.text()


class CreateDirDialog(QtGui.QDialog):
    def __init__(self, filenames):
        super().__init__()
        self.setWindowTitle("Create Directory")

        self.filenames = filenames
        self.label = QtGui.QLabel("Directory name:")
        self.directory_input = QtGui.QLineEdit()

        self.create_button = QtGui.QPushButton("Create")
        self.create_button.clicked.connect(self.accept)

        self.cancel_button = QtGui.QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.reject)

        self.create_button.setEnabled(False)

        layout = QtGui.QVBoxLayout()
        layout.addWidget(self.label)
        layout.addWidget(self.directory_input)

        buttons_layout = QtGui.QHBoxLayout()
        buttons_layout.addWidget(self.create_button)
        buttons_layout.addWidget(self.cancel_button)

        layout.addLayout(buttons_layout)

        self.setLayout(layout)

        # Connect textChanged signals to enable/disable the create button
        self.directory_input.textChanged.connect(self.check_dir)

    def check_dir(self):
        dir = self.directory_input.text()
        enabled = not (dir in self.filenames or dir == "")
        self.create_button.setEnabled(enabled)

    def getDir(self):
        return self.directory_input.text()


wsv = None
