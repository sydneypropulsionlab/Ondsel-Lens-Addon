# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Search a whole workspace: the local folder and the folders on Lens.

The index is built in a background thread:
1. the local folder is walked (fast) and published first,
2. then the folder tree on Lens is walked (one request per folder) so that
   files that are only on Lens are found as well.
Both are merged per relative path, so every entry knows whether it exists
locally, on Lens, or both, and gets the same status as in the file list.
"""

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from PySide.QtCore import QObject, Signal, Qt, QAbstractTableModel, QModelIndex
from PySide.QtGui import QIcon

import Utils
from Workspace import FileItem, FileStatus
from file_thumbnails import file_type_icon
from VersionModel import VersionModel

logger = Utils.getLogger(__name__)

MAX_SERVER_FOLDERS = 1000  # safety limit for very large workspaces
MAX_RESULTS = 500


@dataclass
class SearchEntry:
    name: str
    folder: str  # relative folder, "" is the top level, "/" separated
    is_folder: bool
    local_mtime: Optional[int] = None  # ms, None if not on this computer
    server: Optional[dict] = field(default=None, repr=False)

    @property
    def path(self):
        return f"{self.folder}/{self.name}" if self.folder else self.name

    @property
    def local(self):
        return self.local_mtime is not None or (self.is_folder and self.server is None)

    def status(self, server_checked):
        """The FileStatus of a file, or "" (folders, or unknown when offline)."""
        if self.is_folder:
            return ""
        if self.server is not None and self.local_mtime is not None:
            server_date, _ = VersionModel.getVersionDateTime(
                self.server["currentVersion"]
            )
            if self.local_mtime > server_date:
                return FileStatus.SERVER_COPY_OUTDATED
            if self.local_mtime < server_date:
                return FileStatus.LOCAL_COPY_OUTDATED
            return FileStatus.SYNCED
        if self.server is not None:
            return FileStatus.SERVER_ONLY
        return FileStatus.UNTRACKED if server_checked else ""


def walk_local(root):
    """Entries for everything in a local workspace folder (recursively)."""
    entries = {}
    if not os.path.isdir(root):
        return entries
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        rel = os.path.relpath(dirpath, root).replace("\\", "/")
        folder = "" if rel == "." else rel
        for d in dirs:
            entry = SearchEntry(d, folder, True)
            entries[entry.path] = entry
        for f in files:
            if f.startswith(".") or f.lower().endswith(".fcbak"):
                continue
            try:
                mtime = Utils.getFileUpdatedAt(os.path.join(dirpath, f))
            except OSError:
                continue
            entry = SearchEntry(f, folder, False, local_mtime=mtime)
            entries[entry.path] = entry
    return entries


def walk_server(api, root_dir, entries):
    """Add the files and folders on Lens to entries (merging by path)."""
    queue = [("", root_dir)]
    visited = 0
    while queue and visited < MAX_SERVER_FOLDERS:
        folder, directory = queue.pop(0)
        visited += 1
        listing = api.getDirectory(directory["_id"])
        for file_dict in listing.get("files", []):
            name = file_dict["custFileName"]
            path = f"{folder}/{name}" if folder else name
            entry = entries.get(path)
            if entry is None:
                entry = SearchEntry(name, folder, False)
                entries[path] = entry
            entry.server = file_dict
        for dir_dict in listing.get("directories", []):
            name = dir_dict["name"]
            path = f"{folder}/{name}" if folder else name
            entry = entries.get(path)
            if entry is None:
                entry = SearchEntry(name, folder, True)
                entries[path] = entry
            entry.server = dir_dict
            queue.append((path, dir_dict))


def search(entries, query, limit=MAX_RESULTS):
    """Entries matching all words of the query (in name or folder), best first.

    Matches on the name rank above matches on the folder only."""
    terms = query.lower().split()
    if not terms:
        return []
    results = []
    for entry in entries:
        path = entry.path.lower()
        if all(term in path for term in terms):
            name = entry.name.lower()
            in_name = all(term in name for term in terms)
            starts = name.startswith(terms[0])
            rank = (0 if in_name else 1, 0 if starts else 1, entry.path.count("/"))
            results.append((rank, name, entry))
    results.sort(key=lambda r: (r[0], r[1]))
    return [entry for _, _, entry in results[:limit]]


class WorkspaceSearchIndexer(QObject):
    """Builds the search index of a workspace in a background thread.

    updated(generation, entries, server_checked, done) is emitted in the GUI
    thread, first with the local files, then with the files on Lens merged in.
    """

    updated = Signal(int, object, bool, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.generation = 0
        self.entries = []
        self.server_checked = False
        self.building = False
        self.built_at = 0.0

    def invalidate(self):
        """Forget the index (another workspace, or files were changed)."""
        self.generation += 1
        self.entries = []
        self.server_checked = False
        self.building = False
        self.built_at = 0.0

    def is_stale(self, max_age):
        return not self.building and time.time() - self.built_at > max_age

    def build(self, local_root, api, root_dir):
        self.generation += 1
        self.building = True
        generation = self.generation
        thread = threading.Thread(
            target=self._run, args=(generation, local_root, api, root_dir), daemon=True
        )
        thread.start()

    def _run(self, generation, local_root, api, root_dir):
        entries = {}
        try:
            entries = walk_local(local_root)
        except Exception as e:
            logger.debug(f"Search: could not read the local folder: {e}")
        self.updated.emit(generation, list(entries.values()), False, False)
        server_checked = False
        if api is not None and root_dir and root_dir.get("_id"):
            try:
                walk_server(api, root_dir, entries)
                server_checked = True
            except Exception as e:  # offline or an API error: local results only
                logger.debug(f"Search: could not read the folders on Lens: {e}")
        self.updated.emit(generation, list(entries.values()), server_checked, True)

    def accept(self, generation, entries, server_checked, done):
        """Called in the GUI thread for each update; False if it is stale."""
        if generation != self.generation:
            return False
        self.entries = entries
        self.server_checked = server_checked
        if done:
            self.building = False
            self.built_at = time.time()
        return True


class SearchResultsModel(QAbstractTableModel):
    COL_NAME = 0
    COL_FOLDER = 1
    COL_STATUS = 2
    COLUMN_TITLES = ["Name", "Folder", "Status"]
    StatusRole = Qt.UserRole + 5  # same role as WorkspaceModel.StatusRole

    def __init__(self, parent=None):
        super().__init__(parent)
        self.results = []
        self.server_checked = False
        self.root = ""
        self.thumbnailProvider = None

    def setResults(self, results, server_checked, root):
        self.beginResetModel()
        self.results = results
        self.server_checked = server_checked
        self.root = root
        self.endResetModel()

    def entry(self, row):
        return self.results[row] if 0 <= row < len(self.results) else None

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.results)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.COLUMN_TITLES)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLUMN_TITLES[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        entry = self.results[index.row()]
        column = index.column()
        status = entry.status(self.server_checked)
        if role == Qt.DisplayRole:
            if column == self.COL_NAME:
                return entry.name
            if column == self.COL_FOLDER:
                return entry.folder or "(top level)"
            if column == self.COL_STATUS:
                return str(status) if status else ""
        elif role == Qt.ToolTipRole:
            return entry.path
        elif role == self.StatusRole:
            return status
        elif role == Qt.ForegroundRole and column == self.COL_STATUS:
            if isinstance(status, FileStatus):
                return status.color()
        elif role == Qt.DecorationRole and column == self.COL_NAME:
            if entry.is_folder:
                return QIcon(":/icons/folder.svg")
            type_icon = file_type_icon(entry.name)
            if type_icon is not None:
                return type_icon
            if self.thumbnailProvider is not None:
                folder = self.root
                if entry.folder:
                    folder = Utils.joinPath(self.root, entry.folder)
                item = FileItem(
                    entry.name,
                    os.path.splitext(entry.name)[1].lower(),
                    folder,
                    False,
                    [entry.name],
                    entry.name,
                    entry.local_mtime,
                    entry.local_mtime,
                    status or FileStatus.UNTRACKED,
                    entry.server,
                )
                icon = self.thumbnailProvider.icon(item, folder)
                if icon is not None:
                    return icon
            return QIcon(":/icons/document-new.svg")
        return None
