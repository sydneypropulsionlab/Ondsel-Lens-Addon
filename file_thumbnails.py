# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Thumbnails for the files in the workspace file list and grid.

Thumbnails are loaded in background threads so that big workspaces do not
freeze the UI.  The threads only produce bytes; QPixmap/QIcon objects are
created in the GUI thread.

Sources:
- a local FreeCAD document: the thumbnail FreeCAD embeds in every .FCStd file
  (reloaded whenever the file changes);
- a file only on the server: the thumbnail Lens generated, cached on disk per
  version in <folder>/.thumbnails/versions/<versionId>.png (versions never
  change, so the cache never goes stale).
"""

import os
import zipfile
from concurrent.futures import ThreadPoolExecutor

import requests

from PySide.QtCore import QObject, Signal, Qt, QRect
from PySide.QtGui import QPixmap, QIcon, QPainter

import Utils

logger = Utils.getLogger(__name__)

ICON_SIZE = 256  # size of the (square) icons that are generated
MAX_WORKERS = 4


def read_embedded_thumbnail(path):
    """PNG bytes of the thumbnail inside a .FCStd file, or None."""
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.read("thumbnails/Thumbnail.png")
    except (OSError, zipfile.BadZipFile, KeyError):
        return None


def square_icon(pixmap):
    """A square icon: the center of the image, scaled to ICON_SIZE."""
    side = min(pixmap.width(), pixmap.height())
    cropped = pixmap.copy(
        (pixmap.width() - side) // 2, (pixmap.height() - side) // 2, side, side
    )
    scaled = cropped.scaled(
        ICON_SIZE, ICON_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation
    )
    canvas = QPixmap(ICON_SIZE, ICON_SIZE)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.drawPixmap(
        QRect(
            (ICON_SIZE - scaled.width()) // 2,
            (ICON_SIZE - scaled.height()) // 2,
            scaled.width(),
            scaled.height(),
        ),
        scaled,
    )
    painter.end()
    return QIcon(canvas)


class FileThumbnailProvider(QObject):
    """Provides (and lazily loads) thumbnail icons for FileItems.

    `updated` is emitted whenever new thumbnails are available, so views can
    repaint.
    """

    updated = Signal()
    _loaded = Signal(object, object)  # source info, PNG bytes

    def __init__(self, parent=None):
        super().__init__(parent)
        self.icons = {}  # key -> QIcon, or None if there is no thumbnail
        self.pending = set()
        self.executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        self._loaded.connect(self._onLoaded)

    def source(self, file_item, folder):
        """Where the thumbnail of a file comes from, or None."""
        if file_item.is_folder:
            return None
        local_path = Utils.joinPath(folder, file_item.name)
        if Utils.is_freecad_document(file_item.name) and os.path.isfile(local_path):
            try:
                mtime = os.path.getmtime(local_path)
            except OSError:
                return None
            # the modified time in the key reloads the thumbnail on changes
            return {"key": ("local", local_path, mtime), "path": local_path}

        server = file_item.serverFileDict or {}
        version = server.get("currentVersion") or {}
        version_id = version.get("_id")
        if not version_id:
            return None
        cache = Utils.joinPath(folder, f".thumbnails/versions/{version_id}.png")
        url = version.get("thumbnailUrlCache") or server.get("thumbnailUrlCache")
        return {"key": ("version", version_id), "cache": cache, "url": url}

    def icon(self, file_item, folder):
        """The thumbnail icon of a file, or None (not available or loading)."""
        info = self.source(file_item, folder)
        if info is None:
            return None
        key = info["key"]
        if key in self.icons:
            return self.icons[key]
        if key in self.pending:
            return None

        cache = info.get("cache")
        if cache and os.path.isfile(cache):
            pixmap = QPixmap(cache)
            if not pixmap.isNull():
                self.icons[key] = square_icon(pixmap)
                return self.icons[key]
        if not info.get("path") and not info.get("url"):
            self.icons[key] = None
            return None

        self.pending.add(key)
        self.executor.submit(self._load, info)
        return None

    def _load(self, info):
        """Runs in a worker thread: only produces bytes."""
        data = None
        try:
            if info.get("path"):
                data = read_embedded_thumbnail(info["path"])
            elif info.get("url"):
                response = requests.get(info["url"], timeout=30)
                if response.status_code == 200:
                    data = response.content
        except Exception as e:  # a missing thumbnail must never break the UI
            logger.debug(f"Could not load a file thumbnail: {e}")
        self._loaded.emit(info, data or b"")

    def _onLoaded(self, info, data):
        key = info["key"]
        self.pending.discard(key)
        pixmap = QPixmap()
        if data:
            pixmap.loadFromData(data)
        if pixmap.isNull():
            self.icons[key] = None
        else:
            self.icons[key] = square_icon(pixmap)
            cache = info.get("cache")
            if cache:
                try:
                    os.makedirs(os.path.dirname(cache), exist_ok=True)
                    with open(cache, "wb") as f:
                        f.write(data)
                except OSError as e:
                    logger.debug(f"Could not cache a file thumbnail: {e}")
        self.updated.emit()
