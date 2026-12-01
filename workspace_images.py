# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Preview images of workspaces for the workspace cards.

- the image chosen on Lens for the workspace (its "representative file"),
- otherwise a mosaic of the thumbnails of the most recent files in it.

Images are made in a background thread (bytes and QImage only) and cached on
disk per profile, so they show right away next time and offline; they are
refreshed once per session.
"""

import os
import threading

import requests

from PySide.QtCore import QObject, Signal, Qt, QRect, QBuffer, QByteArray
from PySide.QtCore import QIODevice
from PySide.QtGui import QImage, QPainter, QPixmap, QColor

import Utils

logger = Utils.getLogger(__name__)

IMAGE_WIDTH, IMAGE_HEIGHT = 640, 400
MAX_TILES = 4
MAX_FOLDERS = 6  # folders looked into for files with thumbnails
GAP = 4


def representative_url(workspace):
    curation = workspace.get("curation") or {}
    representative = curation.get("representativeFile") or {}
    return representative.get("thumbnailUrlCache")


def recent_thumbnail_urls(api, workspace, limit=MAX_TILES):
    """Thumbnail URLs of the most recent files (root folder first)."""
    root = (workspace.get("rootDirectory") or {}).get("_id")
    if not root or api is None:
        return []
    found = []
    pending, visited = [root], 0
    while pending and visited < MAX_FOLDERS and len(found) < limit * 3:
        listing = api.getDirectory(pending.pop(0))
        visited += 1
        for file_dict in listing.get("files", []):
            url = file_dict.get("thumbnailUrlCache")
            if url:
                version = file_dict.get("currentVersion") or {}
                found.append((version.get("createdAt") or 0, url))
        pending.extend(d["_id"] for d in listing.get("directories", []))
    found.sort(key=lambda item: item[0], reverse=True)
    return [url for _, url in found[:limit]]


def download_image(url):
    try:
        response = requests.get(url, timeout=30)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    image = QImage()
    image.loadFromData(response.content)
    return None if image.isNull() else image


def _draw_cover(painter, image, rect):
    """Draw image filling rect (cropped, not stretched)."""
    scaled = image.scaled(
        rect.width(), rect.height(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
    )
    x = (scaled.width() - rect.width()) // 2
    y = (scaled.height() - rect.height()) // 2
    painter.drawImage(rect, scaled, QRect(x, y, rect.width(), rect.height()))


def compose(images, width=IMAGE_WIDTH, height=IMAGE_HEIGHT):
    """One image, or a mosaic: 2 side by side, 3 = one big and two small,
    4 = a 2x2 grid."""
    canvas = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    canvas.fill(QColor(38, 41, 46))
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    w2, h2 = (width - GAP) // 2, (height - GAP) // 2
    n = len(images)
    if n == 1:
        rects = [QRect(0, 0, width, height)]
    elif n == 2:
        rects = [QRect(0, 0, w2, height), QRect(w2 + GAP, 0, width - w2 - GAP, height)]
    elif n == 3:
        rects = [
            QRect(0, 0, w2, height),
            QRect(w2 + GAP, 0, width - w2 - GAP, h2),
            QRect(w2 + GAP, h2 + GAP, width - w2 - GAP, height - h2 - GAP),
        ]
    else:
        rects = [
            QRect(0, 0, w2, h2),
            QRect(w2 + GAP, 0, width - w2 - GAP, h2),
            QRect(0, h2 + GAP, w2, height - h2 - GAP),
            QRect(w2 + GAP, h2 + GAP, width - w2 - GAP, height - h2 - GAP),
        ]
    for image, rect in zip(images, rects):
        _draw_cover(painter, image, rect)
    painter.end()
    return canvas


def png_bytes(image):
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


def make_workspace_image(api, workspace):
    """PNG bytes of the preview of a workspace, b"" when it has no images."""
    url = representative_url(workspace)
    if url:
        image = download_image(url)
        if image is not None:
            return png_bytes(compose([image]))
    images = [download_image(u) for u in recent_thumbnail_urls(api, workspace)]
    images = [image for image in images if image is not None]
    return png_bytes(compose(images)) if images else b""


class WorkspaceImages(QObject):
    """Preview images of workspaces; `updated` is emitted when one changed."""

    updated = Signal()
    _loaded = Signal(str, str, bytes)  # cache folder, workspace id, PNG

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cache_dir = None
        self.api = None
        self.pixmaps = {}  # workspace id -> QPixmap or None (no image)
        self.refreshed = set()  # workspace ids refreshed this session
        self._loaded.connect(self._onLoaded)

    def setProfile(self, cache_dir, api):
        """Another profile (or a new login): forget what was loaded."""
        if cache_dir != self.cache_dir:
            self.pixmaps = {}
            self.refreshed = set()
        self.cache_dir = cache_dir
        self.api = api

    def cachePath(self, workspace_id):
        return Utils.joinPath(self.cache_dir, f"{workspace_id}.png")

    def pixmap(self, workspace):
        """The preview of a workspace, or None (none, or not loaded yet)."""
        workspace_id = workspace.get("_id")
        if not workspace_id or not self.cache_dir:
            return None
        if workspace_id not in self.pixmaps:
            path = self.cachePath(workspace_id)
            pixmap = QPixmap(path) if os.path.isfile(path) else QPixmap()
            self.pixmaps[workspace_id] = None if pixmap.isNull() else pixmap
        if workspace_id not in self.refreshed and self.api is not None:
            self.refreshed.add(workspace_id)
            threading.Thread(
                target=self._load,
                args=(self.cache_dir, self.api, dict(workspace)),
                daemon=True,
            ).start()
        return self.pixmaps[workspace_id]

    def _load(self, cache_dir, api, workspace):
        try:
            data = make_workspace_image(api, workspace)
        except Exception as e:  # offline, no access, ...: keep the cached one
            logger.debug(f"No preview for workspace {workspace.get('name')}: {e}")
            return
        self._loaded.emit(cache_dir, workspace["_id"], data)

    def _onLoaded(self, cache_dir, workspace_id, data):
        if cache_dir != self.cache_dir:
            return  # the profile changed meanwhile
        path = self.cachePath(workspace_id)
        pixmap = QPixmap()
        if data:
            pixmap.loadFromData(data)
        try:
            if pixmap.isNull():
                if os.path.isfile(path):
                    os.remove(path)
            else:
                os.makedirs(cache_dir, exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)
        except OSError as e:
            logger.debug(f"Could not cache a workspace preview: {e}")
        self.pixmaps[workspace_id] = None if pixmap.isNull() else pixmap
        self.updated.emit()
