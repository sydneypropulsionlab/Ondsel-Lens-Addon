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
- a local STEP file: rendered here (shaded, isometric view) from the shape
  read with FreeCAD's Part module, cached in <folder>/.thumbnails/local/;
- a local STL file (up to 100 MB): its mesh rendered the same way; bigger
  ones, and STL files only on Lens, get the STL icon;
- a Markdown file: the Markdown icon;
- a file only on the server: the thumbnail Lens generated, cached on disk per
  version in <folder>/.thumbnails/versions/<versionId>.png (versions never
  change, so the cache never goes stale).
"""

import math
import os
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor

import requests

from PySide.QtCore import QObject, Signal, Qt, QRect, QPointF, QBuffer, QByteArray
from PySide.QtCore import QIODevice
from PySide.QtGui import QPixmap, QIcon, QPainter, QImage, QColor, QPen, QPolygonF

import Utils

logger = Utils.getLogger(__name__)

ICON_SIZE = 256  # size of the (square) icons that are generated
MAX_WORKERS = 4

STEP_EXTENSIONS = (".step", ".stp")
MARKDOWN_EXTENSIONS = (".md", ".markdown")
STEP_RENDER_SIZE = 512
STEP_MAX_BYTES = 200 * 1024 * 1024  # bigger STEP files are not rendered
STEP_COLOR = (196, 202, 210)  # light steel grey
STL_EXTENSIONS = (".stl",)
STL_MAX_BYTES = 100 * 1024 * 1024  # bigger STL files get the STL icon
TRIANGLE_CHUNK = 250_000  # triangles rendered at once (bounds the memory)


def is_step(name):
    return name.lower().endswith(STEP_EXTENSIONS)


def is_stl(name):
    return name.lower().endswith(STL_EXTENSIONS)


def is_rendered(name):
    """Files whose thumbnail is rendered here from the 3D data."""
    return is_step(name) or is_stl(name)


def stl_icon():
    if "stl" not in _type_icons:
        _type_icons["stl"] = QIcon(
            Utils.joinPath(Utils.mod_path, "Resources/icons/stl.svg")
        )
    return _type_icons["stl"]


_type_icons = {}


def file_type_icon(name):
    """The icon of a file type without thumbnails (Markdown), or None."""
    if not name.lower().endswith(MARKDOWN_EXTENSIONS):
        return None
    if "markdown" not in _type_icons:
        _type_icons["markdown"] = QIcon(
            Utils.joinPath(Utils.mod_path, "Resources/icons/markdown.svg")
        )
    return _type_icons["markdown"]


# ---- STEP thumbnails


def tessellate_step(path):
    """Points [(x, y, z)] and triangles [(i, j, k)] of a STEP file, or None.

    Uses FreeCAD's Part module (OpenCASCADE); safe in a worker thread as it
    doesn't touch any document or the GUI."""
    import Part

    shape = Part.Shape()
    shape.read(path)
    if shape.isNull():
        return None
    diagonal = shape.BoundBox.DiagonalLength
    if not diagonal or diagonal <= 0:
        return None
    points, triangles = shape.tessellate(diagonal * 0.003)
    if not triangles:
        return None
    return [(p.x, p.y, p.z) for p in points], triangles


# ---- STL meshes

_ASCII_VERTEX = re.compile(
    rb"vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)"
)


def read_stl(path):
    """Points (3 per triangle) and triangles of a binary or ASCII STL file,
    as numpy arrays, or None."""
    import numpy as np

    size = os.path.getsize(path)
    with open(path, "rb") as f:
        header = f.read(84)
        if len(header) < 84:
            return None
        count = int.from_bytes(header[80:84], "little")
        if size == 84 + 50 * count:  # binary (even if it starts with "solid")
            record = np.dtype(
                [("normal", "<f4", 3), ("vertices", "<f4", (3, 3)), ("attr", "<u2")]
            )
            data = np.fromfile(f, dtype=record, count=count)
            points = data["vertices"].reshape(-1, 3)
        else:
            text = header + f.read()
            values = _ASCII_VERTEX.findall(text)
            if len(values) < 3:
                return None
            points = np.array(values, dtype=np.float32)
            points = points[: len(points) // 3 * 3]
    if not len(points):
        return None
    points = points[np.isfinite(points).all(axis=1)]
    points = points[: len(points) // 3 * 3]
    if not len(points):
        return None
    triangles = np.arange(len(points), dtype=np.int64).reshape(-1, 3)
    return points, triangles


def render_stl_png(path):
    """PNG bytes of a rendered STL file, or None (too big, unreadable)."""
    if os.path.getsize(path) > STL_MAX_BYTES:
        return None
    mesh = read_stl(path)
    if mesh is None:
        return None
    return image_png_bytes(render_mesh_image(*mesh))


# Isometric view like FreeCAD's: X to the lower left, Y to the lower right,
# Z up.  right/up/toward the viewer:
_S2, _S3, _S6 = math.sqrt(2), math.sqrt(3), math.sqrt(6)
_RIGHT = (-1 / _S2, 1 / _S2, 0.0)
_UP = (-1 / _S6, -1 / _S6, 2 / _S6)
_TOWARD = (1 / _S3, 1 / _S3, 1 / _S3)
# light from the upper left, a bit in front (view coordinates)
_LIGHT = (-0.35, 0.6, 0.72)
# Triangles are split until their edges are this short (in pixels), so that
# sorting them by depth gets the overlaps right (flat faces are often a few
# long thin triangles)
MAX_EDGE_PX = 12
MAX_FACES = 60000


def _split(a, b, c, shade, out, budget):
    """Split a screen triangle (x, y, depth) into small ones."""
    stack = [(a, b, c)]
    limit = MAX_EDGE_PX * MAX_EDGE_PX
    while stack:
        a, b, c = stack.pop()
        ab = (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
        bc = (b[0] - c[0]) ** 2 + (b[1] - c[1]) ** 2
        ca = (c[0] - a[0]) ** 2 + (c[1] - a[1]) ** 2
        if max(ab, bc, ca) <= limit or len(out) + len(stack) >= budget:
            out.append((a[2] + b[2] + c[2], shade, a, b, c))
            continue
        mab = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2)
        mbc = ((b[0] + c[0]) / 2, (b[1] + c[1]) / 2, (b[2] + c[2]) / 2)
        mca = ((c[0] + a[0]) / 2, (c[1] + a[1]) / 2, (c[2] + a[2]) / 2)
        stack.extend([(a, mab, mca), (mab, b, mbc), (mca, mbc, c), (mab, mbc, mca)])


SUPERSAMPLE = 2  # rendered larger and scaled down: smooth edges


def render_mesh_image(points, triangles, size=STEP_RENDER_SIZE, color=STEP_COLOR):
    """A shaded isometric image of a triangle mesh (transparent background).

    Works in a worker thread (QImage, no widgets).  Uses a depth buffer with
    numpy (exact overlaps, fast); without numpy the triangles are painted back
    to front."""
    try:
        import numpy  # noqa: F401
    except ImportError:
        return render_mesh_image_painter(
            [tuple(p) for p in points], [tuple(t) for t in triangles], size, color
        )
    return render_mesh_image_zbuffer(points, triangles, size, color)


def _view_coordinates(points):
    return [
        (
            x * _RIGHT[0] + y * _RIGHT[1] + z * _RIGHT[2],
            x * _UP[0] + y * _UP[1] + z * _UP[2],
            x * _TOWARD[0] + y * _TOWARD[1] + z * _TOWARD[2],
        )
        for x, y, z in points
    ]


def render_mesh_image_zbuffer(points, triangles, size, color):
    import numpy as np

    n = size * SUPERSAMPLE
    # Points may be float32 (STL, saves memory), but everything is computed
    # in float64 per chunk: float32 screen coordinates give stray slivers
    points = np.asarray(points).reshape(-1, 3)
    tris = np.asarray(triangles, dtype=np.int64).reshape(-1, 3)
    axes = np.array([_RIGHT, _UP, _TOWARD], dtype=np.float64).T
    lo = np.full(2, np.inf)
    hi = np.full(2, -np.inf)
    for start in range(0, len(points), 3 * TRIANGLE_CHUNK):
        view = points[start : start + 3 * TRIANGLE_CHUNK].astype(np.float64) @ axes
        lo = np.minimum(lo, view[:, :2].min(axis=0))
        hi = np.maximum(hi, view[:, :2].max(axis=0))
    scale = n * 0.9 / max(float((hi - lo).max()), 1e-9)
    center = (lo + hi) / 2

    zbuffer = np.full(n * n, -np.inf)
    shadebuffer = np.zeros(n * n)
    light = np.array(_LIGHT) / np.linalg.norm(_LIGHT)
    for start in range(0, len(tris), TRIANGLE_CHUNK):
        chunk = tris[start : start + TRIANGLE_CHUNK]
        view = points[chunk.ravel()].astype(np.float64) @ axes  # 3 per triangle
        screen = np.empty_like(view)
        screen[:, 0] = (view[:, 0] - center[0]) * scale + n / 2
        screen[:, 1] = n / 2 - (view[:, 1] - center[1]) * scale
        screen[:, 2] = view[:, 2] * scale
        local = np.arange(len(view), dtype=np.int64).reshape(-1, 3)
        _rasterize(np, view, screen, local, light, n, zbuffer, shadebuffer)

    covered = np.isfinite(zbuffer)
    factor = np.where(covered, 0.3 + 0.7 * shadebuffer, 0)
    pixels = np.zeros((n * n, 4), dtype=np.uint8)  # B, G, R, A
    for channel, value in zip((2, 1, 0), color):
        pixels[:, channel] = np.clip(value * factor + 20 * covered, 0, 255)
    pixels[:, 3] = np.where(covered, 255, 0)
    data = pixels.tobytes()
    image = QImage(data, n, n, n * 4, QImage.Format_ARGB32).copy()
    if SUPERSAMPLE > 1:
        image = image.scaled(size, size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return image


def _rasterize(np, view, screen, tris, light, n, zbuffer, shadebuffer):
    """Draw triangles into the depth and shade buffers."""
    # flat shading per triangle, lit on both sides
    a, b, c = view[tris[:, 0]], view[tris[:, 1]], view[tris[:, 2]]
    normals = np.cross(b - a, c - a)
    lengths = np.linalg.norm(normals, axis=1)
    valid = lengths > 0
    shades = np.abs(normals[valid] @ light) / lengths[valid]
    corners = screen[tris[valid]]  # (m, corners, x/y/depth)

    # depth as a plane over the screen: z = gx * x + gy * y + g0
    p0, p1, p2 = corners[:, 0], corners[:, 1], corners[:, 2]
    e1, e2 = p1 - p0, p2 - p0
    det = e1[:, 0] * e2[:, 1] - e2[:, 0] * e1[:, 1]
    keep = np.abs(det) > 1e-9  # edge-on triangles cover no pixels
    corners, shades = corners[keep], shades[keep]
    p0, e1, e2, det = p0[keep], e1[keep], e2[keep], det[keep]
    gx = (e1[:, 2] * e2[:, 1] - e2[:, 2] * e1[:, 1]) / det
    gy = (e2[:, 2] * e1[:, 0] - e1[:, 2] * e2[:, 0]) / det
    g0 = p0[:, 2] - gx * p0[:, 0] - gy * p0[:, 1]

    # rows (pixel centers y + 0.5) each triangle covers
    ys = corners[:, :, 1]
    row0 = np.clip(np.ceil(ys.min(axis=1) - 0.5), 0, n).astype(np.int64)
    row1 = np.clip(np.floor(ys.max(axis=1) - 0.5), -1, n - 1).astype(np.int64)
    rows = np.maximum(row1 - row0 + 1, 0)

    tri_ids = np.nonzero(rows)[0]
    for chunk in np.array_split(tri_ids, max(1, int(rows.sum() // 400_000) + 1)):
        if not len(chunk):
            continue
        # one entry per (triangle, row): the span of x the triangle covers
        per = rows[chunk]
        t = np.repeat(chunk, per)
        y = row0[t] + np.arange(len(t)) - np.repeat(np.cumsum(per) - per, per) + 0.5
        xl = np.full(len(t), np.inf)
        xr = np.full(len(t), -np.inf)
        for i, j in ((0, 1), (1, 2), (2, 0)):
            yi, yj = corners[t, i, 1], corners[t, j, 1]
            xi, xj = corners[t, i, 0], corners[t, j, 0]
            crosses = (np.minimum(yi, yj) <= y) & (y <= np.maximum(yi, yj)) & (yi != yj)
            with np.errstate(invalid="ignore", divide="ignore"):
                x = xi + (y - yi) * (xj - xi) / (yj - yi)
            xl = np.where(crosses, np.minimum(xl, x), xl)
            xr = np.where(crosses, np.maximum(xr, x), xr)
        c0 = np.clip(np.ceil(xl - 0.5), 0, n).astype(np.int64)
        c1 = np.clip(np.floor(xr - 0.5), -1, n - 1).astype(np.int64)
        count = np.maximum(c1 - c0 + 1, 0)
        span = np.nonzero(count)[0]
        if not len(span):
            continue
        count = count[span]
        pt = np.repeat(t[span], count)
        py = np.repeat(y[span] - 0.5, count).astype(np.int64)
        px = np.repeat(c0[span], count) + (
            np.arange(len(pt)) - np.repeat(np.cumsum(count) - count, count)
        )
        z = gx[pt] * (px + 0.5) + gy[pt] * (py + 0.5) + g0[pt]
        flat = py * n + px
        # the nearest triangle per pixel (largest depth: toward the viewer)
        np.maximum.at(zbuffer, flat, z)
        winner = z >= zbuffer[flat]
        shadebuffer[flat[winner]] = shades[pt[winner]]


def render_mesh_image_painter(points, triangles, size, color):
    """Painter's algorithm: (split) triangles drawn back to front."""
    view = _view_coordinates(points)
    xs = [v[0] for v in view]
    ys = [v[1] for v in view]
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    scale = size * 0.9 / max(width, height, 1e-9)
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    screen = [
        ((x - cx) * scale + size / 2, size / 2 - (y - cy) * scale, d * scale)
        for x, y, d in view
    ]
    length = math.sqrt(sum(c * c for c in _LIGHT))
    lx, ly, lz = (c / length for c in _LIGHT)

    faces = []
    for i, j, k in triangles:
        a, b, c = view[i], view[j], view[k]
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        norm = math.sqrt(nx * nx + ny * ny + nz * nz)
        if norm == 0:
            continue
        # the orientation of the triangles isn't reliable: light both sides
        shade = abs(nx * lx + ny * ly + nz * lz) / norm
        _split(screen[i], screen[j], screen[k], shade, faces, MAX_FACES)
    faces.sort(key=lambda face: face[0])  # far away first

    image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    levels = {}
    for _, shade, a, b, c in faces:
        level = int((0.3 + 0.7 * shade) * 63)
        style = levels.get(level)
        if style is None:
            f = level / 63
            qcolor = QColor(*(min(255, int(c * f + 20)) for c in color))
            style = (QPen(qcolor, 0.8), qcolor)
            levels[level] = style
        painter.setPen(style[0])
        painter.setBrush(style[1])
        painter.drawPolygon(
            QPolygonF(
                [QPointF(a[0], a[1]), QPointF(b[0], b[1]), QPointF(c[0], c[1])]
            )
        )
    painter.end()
    return image


def image_png_bytes(image):
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


def render_step_png(path):
    """PNG bytes of a rendered STEP file, or None."""
    if os.path.getsize(path) > STEP_MAX_BYTES:
        return None
    mesh = tessellate_step(path)
    if mesh is None:
        return None
    return image_png_bytes(render_mesh_image(*mesh))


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
        # STEP/STL files are rendered one at a time (CPU and memory heavy)
        self.stepExecutor = ThreadPoolExecutor(max_workers=1)
        self._loaded.connect(self._onLoaded)

    def source(self, file_item, folder):
        """Where the thumbnail of a file comes from, or None."""
        if file_item.is_folder:
            return None
        server_info = self.serverSource(file_item, folder)
        local_path = Utils.joinPath(folder, file_item.name)
        is_fcstd = Utils.is_freecad_document(file_item.name)
        stl = is_stl(file_item.name)
        if (is_fcstd or is_rendered(file_item.name)) and os.path.isfile(local_path):
            try:
                mtime = os.path.getmtime(local_path)
                size = os.path.getsize(local_path)
            except OSError:
                return None
            # the modified time in the key reloads the thumbnail on changes
            key = ("local", local_path, mtime)
            if is_fcstd:
                return {"key": key, "path": local_path}
            if stl and size > STL_MAX_BYTES:
                return {"key": ("type", "stl"), "type_icon": "stl"}
            cache = Utils.joinPath(folder, f".thumbnails/local/{file_item.name}.png")
            return {
                "key": key,
                "path": local_path,
                "render": "stl" if stl else "step",
                "cache": cache,
                "cache_valid_after": mtime,
                # Lens' thumbnail when this computer can't render the file
                "fallback": server_info,
                "type_icon_on_failure": "stl" if stl else None,
            }
        if stl and not (server_info and server_info.get("url")):
            return {"key": ("type", "stl"), "type_icon": "stl"}
        return server_info

    def serverSource(self, file_item, folder):
        server = file_item.serverFileDict or {}
        version = server.get("currentVersion") or {}
        version_id = version.get("_id")
        if not version_id:
            return None
        cache = Utils.joinPath(folder, f".thumbnails/versions/{version_id}.png")
        url = version.get("thumbnailUrlCache") or server.get("thumbnailUrlCache")
        return {"key": ("version", version_id), "cache": cache, "url": url}

    @staticmethod
    def _cacheValid(info):
        cache = info.get("cache")
        if not cache or not os.path.isfile(cache):
            return False
        try:
            return os.path.getmtime(cache) >= info.get("cache_valid_after", 0)
        except OSError:
            return False

    def pixmap(self, file_item, folder):
        """The full size thumbnail (for the details panel) if it is available
        right away, otherwise None (it is loaded, `updated` follows)."""
        info = self.source(file_item, folder)
        if info is None:
            return None
        if info.get("type_icon") or (
            info.get("type_icon_on_failure")
            and self.icons.get(info["key"]) is stl_icon()
        ):
            return stl_icon().pixmap(STEP_RENDER_SIZE, STEP_RENDER_SIZE)
        if self._cacheValid(info):
            pixmap = QPixmap(info["cache"])
            if not pixmap.isNull():
                return pixmap
        if self.icon(file_item, folder) is not None and self._cacheValid(info):
            return QPixmap(info["cache"])
        return None

    def icon(self, file_item, folder):
        """The thumbnail icon of a file, or None (not available or loading)."""
        info = self.source(file_item, folder)
        if info is None:
            return None
        if info.get("type_icon"):
            return stl_icon()
        key = info["key"]
        if key in self.icons:
            return self.icons[key]
        if key in self.pending:
            return None

        if self._cacheValid(info):
            pixmap = QPixmap(info["cache"])
            if not pixmap.isNull():
                self.icons[key] = square_icon(pixmap)
                return self.icons[key]
        if not info.get("path") and not info.get("url"):
            self.icons[key] = None
            return None

        self.pending.add(key)
        executor = self.stepExecutor if info.get("render") else self.executor
        executor.submit(self._load, info)
        return None

    def _load(self, info):
        """Runs in a worker thread: only produces bytes."""
        data = None
        try:
            if info.get("render") == "step":
                data = render_step_png(info["path"])
            elif info.get("render") == "stl":
                data = render_stl_png(info["path"])
            elif info.get("path"):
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
            fallback = info.get("fallback")
            if fallback and (fallback.get("url") or self._cacheValid(fallback)):
                # couldn't render it here: Lens' thumbnail, under the same key
                fallback = dict(fallback, key=key, fallback=None)
                if self._cacheValid(fallback):
                    self.icons[key] = square_icon(QPixmap(fallback["cache"]))
                    self.updated.emit()
                else:
                    self.pending.add(key)
                    self.executor.submit(self._load, fallback)
                return
            self.icons[key] = stl_icon() if info.get("type_icon_on_failure") else None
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
