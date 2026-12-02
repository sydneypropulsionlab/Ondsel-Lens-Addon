# SPDX-FileCopyrightText: 2024 Ondsel <development@ondsel.com>
#
# SPDX-License-Identifier: LGPL-2.0-or-later

from PySide.QtCore import (
    QAbstractTableModel,
    Qt,
    QModelIndex,
    Signal,
    QFileSystemWatcher,
    QThread,
)
from PySide.QtGui import QPixmap, QIcon, QColor
import Utils
import os
import datetime
import shutil
import uuid
import re
import requests
import APIClient

from enum import Enum, auto

from inspect import cleandoc

from DataModels import CACHE_PATH

from VersionModel import VersionModel

import check_links
from file_thumbnails import file_type_icon

from APIClient import fancy_handle, APICallResult

logger = Utils.getLogger(__name__)

# class WorkspaceModelFactory:
#    @staticmethod
#    def createWorkspace(workspaceDict, **kwargs):
#        if workspaceDict["type"] == "Ondsel":
#            return ServerWorkspaceModel(workspaceDict, **kwargs)
#        elif workspaceDict["type"] == "Local":
#            return LocalWorkspaceModel(workspaceDict, **kwargs)
#        elif workspaceDict["type"] == "External":
#            return None


NO_REFRESH = False


class FileStatus(Enum):
    SERVER_ONLY = auto()
    SERVER_COPY_OUTDATED = auto()
    LOCAL_COPY_OUTDATED = auto()
    SYNCED = auto()
    UNTRACKED = auto()

    def __str__(self):
        if self == FileStatus.SERVER_ONLY:
            return "Not downloaded"
        elif self == FileStatus.SERVER_COPY_OUTDATED:
            return "Local copy newer"
        elif self == FileStatus.LOCAL_COPY_OUTDATED:
            return "Lens copy newer"
        elif self == FileStatus.SYNCED:
            return "Synced"
        elif self == FileStatus.UNTRACKED:
            return "Not on Lens"
        else:
            logger.error(f"Unknown file status: {self}")
            return "Unknown"

    def color(self):
        """Color used to show this status in the UI."""
        return STATUS_COLORS.get(self)


STATUS_COLORS = {
    FileStatus.SYNCED: QColor("#4caf50"),
    FileStatus.SERVER_COPY_OUTDATED: QColor("#ff9800"),
    FileStatus.LOCAL_COPY_OUTDATED: QColor("#42a5f5"),
    FileStatus.SERVER_ONLY: QColor("#9e9e9e"),
    FileStatus.UNTRACKED: QColor("#b36ae2"),  # stands out: not backed up on Lens
}


def format_timestamp_ms(ms):
    """Format a timestamp in milliseconds as local 'YYYY-MM-DD HH:MM'."""
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


# States of a file when uploading a folder (see ServerWorkspaceModel.uploadFolder)
UPLOAD_NEW = "new"
UPLOAD_CHANGED = "changed"
UPLOAD_SYNCED = "synced"
UPLOAD_SERVER_NEWER = "server newer"


def count_local_files(path):
    """Number of files in a local folder (recursively), as uploaded."""
    count = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        count += sum(
            1
            for f in files
            if not f.startswith(".") and not f.lower().endswith(".fcbak")
        )
    return count


class TokenRefreshThread(QThread):
    token_refreshed = Signal()

    def run(self):
        while True:
            self.token_refreshed.emit()
            self.sleep(600)


def workspace_folder_name(name, workspace_id):
    """<name>-<id>: readable in the file manager, and still unique (and
    found again) when the workspace is renamed on Lens."""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip().rstrip(". ")
    return f"{safe}-{workspace_id}" if safe else workspace_id


def _documents_open_in(folder):
    try:
        import FreeCAD

        root = os.path.normcase(os.path.abspath(folder)) + os.sep
        return [
            doc.FileName
            for doc in FreeCAD.listDocuments().values()
            if getattr(doc, "FileName", "")
            and os.path.normcase(os.path.abspath(doc.FileName)).startswith(root)
        ]
    except Exception:
        return []


def _folder_with_id(folder, item_id):
    """The sub folder of folder named <id> or <anything>-<id>, or None."""
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return None
    for entry in entries:
        if (entry == item_id or entry.endswith("-" + item_id)) and os.path.isdir(
            os.path.join(folder, entry)
        ):
            return Utils.joinPath(folder, entry)
    return None


def _move_folder(old, wanted):
    """Rename (or move) old to wanted and return where the folder is: old
    when documents in it are open in FreeCAD (they would be saved in the old
    place again) or when it fails (files in use)."""
    if os.path.normcase(os.path.abspath(old)) == os.path.normcase(
        os.path.abspath(wanted)
    ):
        return old  # only the case of the name differs
    if _documents_open_in(old):
        logger.info(
            f"Not moving {old} to {wanted}: documents in it are open in FreeCAD"
        )
        return old
    try:
        os.makedirs(os.path.dirname(wanted), exist_ok=True)
        os.rename(old, wanted)
        logger.info(f"Moved the folder {old} to {wanted}")
        return wanted
    except OSError as e:
        logger.warning(f"Could not move {old} to {wanted}: {e}")
        return old


def organization_folder(files_path, name, organization_id):
    """The local folder of an organization: <files_path>/<name>-<id>.  A
    folder of the organization with another name (renamed on Lens) is
    renamed."""
    wanted = Utils.joinPath(
        files_path, workspace_folder_name(name, organization_id)
    )
    if os.path.isdir(wanted):
        return wanted
    old = _folder_with_id(files_path, organization_id)
    return _move_folder(old, wanted) if old else wanted


def workspace_folder(
    files_path, name, workspace_id, organization_name=None, organization_id=None
):
    """The local folder of a workspace:

        <files_path>/<organization name>-<id>/<workspace name>-<id>

    (<files_path>/<workspace name>-<id> without an organization).

    A folder of the same workspace somewhere else is moved there: one with
    another name (the old <id> naming, or <old name>-<id> after a rename on
    Lens), or directly in files_path (before there were organization
    folders).  When that is not possible (documents in it are open in
    FreeCAD, files in use), the existing folder is used as it is."""
    parent = (
        organization_folder(files_path, organization_name, organization_id)
        if organization_id
        else files_path
    )
    wanted = Utils.joinPath(parent, workspace_folder_name(name, workspace_id))
    if os.path.isdir(wanted):
        return wanted
    old = _folder_with_id(parent, workspace_id)
    if old is None and parent != files_path:
        old = _folder_with_id(files_path, workspace_id)
    return _move_folder(old, wanted) if old else wanted


class WorkspaceModel(QAbstractTableModel):
    NameRole = Qt.UserRole + 1
    NameAndIsFolderRole = Qt.UserRole + 2
    IdRole = Qt.UserRole + 3
    NameStatusAndIsFolderRole = Qt.UserRole + 4
    StatusRole = Qt.UserRole + 5
    FileItemRole = Qt.UserRole + 6
    subPath = ""

    # Columns of the file table
    COL_NAME = 0
    COL_STATUS = 1
    COL_MODIFIED = 2
    COLUMN_TITLES = ["Name", "Status", "Modified"]

    # Current sort, set by the view through sort()
    sortColumn = COL_NAME
    sortOrder = Qt.AscendingOrder

    # Set by the view: provides thumbnail icons (file_thumbnails.py)
    thumbnailProvider = None

    # Whether the last refresh could compare the files with the server
    serverAvailable = False

    def __init__(self, workspaceDict, **kwargs):
        parent = kwargs.get("parent", None)
        super().__init__(parent)

        self.workspace = workspaceDict

        self.organizationId = workspaceDict["organizationId"]
        self._id = workspaceDict["_id"]

        self.name = workspaceDict["name"]
        # files_path: per-profile (server instance) root for workspace files.
        # Falls back to the original Lens location CACHE_PATH/<profile_name>.
        files_path = kwargs.get("files_path") or Utils.joinPath(
            CACHE_PATH, kwargs.get("profile_name", "")
        )
        organization = workspaceDict.get("organization") or {}
        self.path = workspace_folder(
            files_path,
            self.name,
            self._id,
            organization.get("name"),
            self.organizationId or organization.get("_id"),
        )
        self.subPath = kwargs.get("subPath", "")
        self.files = []

        self.watcher = QFileSystemWatcher()
        self.watcher.fileChanged.connect(self.refreshModel)
        self.watcher.directoryChanged.connect(self.refreshModel)
        self.watcher.addPath(self.path)

    def stopWatching(self):
        """Stop watching the workspace folder.  On Windows a watched folder
        (and the folders around it) can't be renamed or moved, so do this
        when the model is no longer used."""
        paths = list(self.watcher.directories()) + list(self.watcher.files())
        if paths:
            self.watcher.removePaths(paths)

    def clearModel(self):
        self.beginResetModel()
        self.beginRemoveRows(QModelIndex(), 0, self.rowCount() - 1)
        self.endResetModel()

    def refreshModel(self):
        self.clearModel()
        if not os.path.isdir(self.path):
            self.files = []
            return
        localDirs, localFiles = self.getLocalFiles()
        self.beginResetModel()
        self.files = self.sortFiles(localDirs, localFiles)
        self.endResetModel()

    def getLocalFiles(self):
        if not os.path.exists(self.getFullPath()):
            os.makedirs(self.getFullPath())
        files = os.listdir(self.getFullPath())
        local_dirs = []
        local_files = []

        for basename in files:
            # First we filter the dirs
            if os.path.isdir(
                Utils.joinPath(self.getFullPath(), basename)
            ) and not basename.startswith("."):
                file_item = FileItem(
                    basename,
                    "",
                    self.getFullPath(),
                    True,
                    [],
                    "",
                    "",
                    "",
                    "",
                    {"name": basename},
                )
                local_dirs.append(file_item)

        for basename in files:
            # Then we add the files
            file_path = Utils.joinPath(self.getFullPath(), basename)
            if not os.path.isdir(file_path):
                created_time = Utils.getFileCreatedAt(file_path)
                modified_time = Utils.getFileUpdatedAt(file_path)
                base, extension = os.path.splitext(basename)
                if extension.lower() != ".fcbak":
                    file_item = FileItem(
                        basename,
                        extension.lower(),
                        self.getFullPath(),
                        False,
                        [basename],
                        basename,
                        created_time,
                        modified_time,
                        FileStatus.UNTRACKED,
                    )
                    local_files.append(file_item)
        return local_dirs, local_files

    def rowCount(self, parent=QModelIndex()):
        if parent is not None and parent.isValid():
            return 0
        return len(self.files)

    def columnCount(self, parent=QModelIndex()):
        if parent is not None and parent.isValid():
            return 0
        return len(self.COLUMN_TITLES)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if (
            orientation == Qt.Horizontal
            and role == Qt.DisplayRole
            and 0 <= section < len(self.COLUMN_TITLES)
        ):
            return self.COLUMN_TITLES[section]
        return None

    def fileStatus(self, file_item):
        """The status shown for a file item ('' if there is none)."""
        return ""

    def fileId(self, file_item):
        return 0

    def data(self, index, role=Qt.DisplayRole):
        # logger.debug("WorkspaceModel.data()")
        if not index.isValid():
            return None
        file_item = self.files[index.row()]
        status = self.fileStatus(file_item)
        column = index.column()

        if role == self.FileItemRole:
            return file_item
        elif role == Qt.DisplayRole:
            if column == self.COL_NAME:
                return file_item.name
            elif column == self.COL_STATUS:
                return str(status) if status else ""
            elif column == self.COL_MODIFIED:
                return "" if file_item.is_folder else format_timestamp_ms(
                    file_item.updatedAt
                )
        elif role == Qt.DecorationRole and column == self.COL_NAME:
            if file_item.is_folder:
                return QIcon(":/icons/folder.svg")
            type_icon = file_type_icon(file_item.name)
            if type_icon is not None:
                return type_icon
            if self.thumbnailProvider is not None:
                icon = self.thumbnailProvider.icon(file_item, self.getFullPath())
                if icon is not None:
                    return icon
            return QIcon(":/icons/document-new.svg")
        elif role == Qt.ForegroundRole and column == self.COL_STATUS:
            if isinstance(status, FileStatus):
                return status.color()
        elif role == Qt.ToolTipRole:
            tip = file_item.name
            if status:
                tip += f"\n{status}"
            return tip
        elif role == self.NameRole:
            return file_item.name
        elif role == self.NameAndIsFolderRole:
            return file_item.name, file_item.is_folder
        elif role == self.IdRole:
            return self.fileId(file_item)
        elif role == self.StatusRole:
            return status
        elif role == self.NameStatusAndIsFolderRole:
            return file_item.name, status if status else None, file_item.is_folder
        return None

    def sort(self, column, order=Qt.AscendingOrder):
        """Called by the view when a column header is clicked."""
        self.sortColumn = column
        self.sortOrder = order
        self.beginResetModel()
        dirs = [fi for fi in self.files if fi.is_folder]
        files = [fi for fi in self.files if not fi.is_folder]
        self.files = self.sortFiles(dirs, files)
        self.endResetModel()

    def getWorkspacePath(self):
        """Returns the path of the workspace including subpath"""
        if self.subPath == "":
            return self.name
        else:
            return Utils.joinPath(self.name, self.subPath)

    def getFullPath(self):
        if self.subPath == "":
            return self.path
        else:
            return Utils.joinPath(self.path, self.subPath)

    def openDirectory(self, index):
        logger.debug("WorkspaceModel.openDirectory()")
        file_item = self.files[index.row()]
        if file_item.is_folder:
            self.subPath = Utils.joinPath(self.subPath, file_item.name)
            self.refreshModel()
        else:
            logger.error(f"{file_item.name} is not a directory")

    def openParentFolder(self):
        logger.debug("WorkspaceModel.openParentFolder()")
        self.subPath = os.path.dirname(self.subPath)
        self.refreshModel()

    def roleNames(self):
        return {
            Qt.DisplayRole: b"display",
            self.NameRole: b"name",
            self.NameAndIsFolderRole: b"nameAndIsFolder",
            self.IdRole: b"id",
            self.NameStatusAndIsFolderRole: b"nameStatusAndIsFolderRole",
            self.StatusRole: b"statusRole",
        }

    def upload(self, fileName, fileId=None, message=""):
        # Default action is to not upload anything
        pass

    def isEmptyDirectory(self, index):
        dirName = self.data(index, WorkspaceModel.NameRole)
        pathDir = Utils.joinPath(self.getFullPath(), dirName)
        if os.path.isdir(pathDir):
            files = os.listdir(pathDir)
            return not files or (
                len(files) == 1
                and files[0] == ".thumbnails"
                and os.path.isdir(Utils.joinPath(pathDir, files[0]))
            )
        elif os.path.isfile(pathDir):
            raise ValueError(f"{dirName} is not a directory but a file")
        else:
            # The file may be represented only on the server in which case it
            # is empty from the filesystem perspective.
            logger.debug(f"Dir {dirName} is not present locally")
            return True

    def _delete(self, index, deleteFunc, checkFunc, kind, refresh):
        # do not call refreshModel() as it may be part of a call from a subclass
        fileName = self.data(index, WorkspaceModel.NameRole)

        fileName = Utils.joinPath(self.getFullPath(), fileName)
        if os.path.exists(fileName):
            if checkFunc(fileName):
                deleteFunc(fileName)
            else:
                logger.error(f"{fileName} is not a {kind}")
        else:
            # apparently it was only represented on the server
            logger.debug(f"{fileName} is not present locally")
        if refresh:
            self.refreshModel()

    def deleteDirectory(self, index, refresh=True):
        """Delete a directory given an index."""
        self._delete(index, shutil.rmtree, os.path.isdir, "directory", refresh)

    def deleteFile(self, index, refresh=True):
        """Delete a file given an index.

        The method should not call refreshModel() as it may be combined with a
        method from a subclass.
        """
        self._delete(index, os.remove, os.path.isfile, "file", refresh)

    def sortKey(self, file_item):
        if self.sortColumn == self.COL_STATUS:
            return (str(self.fileStatus(file_item)), file_item.name.lower())
        elif self.sortColumn == self.COL_MODIFIED:
            updated = file_item.updatedAt
            return (updated if isinstance(updated, (int, float)) else 0,)
        return (file_item.name.lower(),)

    def sortFiles(self, dirs, files, key=None):
        """Folders always come first, then files, each sorted by the
        current sort column and order."""
        if key is None:
            key = self.sortKey
        reverse = self.sortOrder == Qt.DescendingOrder
        return sorted(dirs, key=key, reverse=reverse) + sorted(
            files, key=key, reverse=reverse
        )

    def getFileNames(self):
        """
        Get the filenames of the currentdirectory.
        """
        localDirs, localFiles = self.getLocalFiles()
        return [fi.name for fi in localDirs + localFiles]

    def createDir(self, dir):
        fullPath = Utils.joinPath(self.getFullPath(), dir)
        if not os.path.exists(fullPath):
            os.makedirs(fullPath)

    def dump(self):
        """
        useful for debugging.  This will return the contents in a printable form
        """

        for file in self.files:
            print(file)


class ServerWorkspaceModel(WorkspaceModel):
    def __init__(self, workspaceDict, **kwargs):
        super().__init__(workspaceDict, **kwargs)

        # a stack of directories, the current directory is currentDirectory[-1]
        # (pushing is 'append()', popping is 'pop()')
        self.currentDirectory = [workspaceDict["rootDirectory"]]

        self.apiClient = kwargs["apiClient"]
        self.refreshModel()

        # if the folder doesn't exist, create it
        if not os.path.exists(self.path):
            os.makedirs(self.path)
        # Create an instance of the token refresh thread
        self.refresh_thread = TokenRefreshThread()
        self.refresh_thread.token_refreshed.connect(self.refreshModel)
        self.refresh_thread.start()

    def getServerDirs(self, serverDirDicts):
        currentDir = self.currentDirectory[-1]
        serverDirs = []
        for dirDict in serverDirDicts:
            nameDir = dirDict["name"]

            file_item = FileItem(
                nameDir,
                "",
                currentDir["name"],
                True,
                "",
                "",
                "",
                "",
                "",
                dirDict,
            )
            serverDirs.append(file_item)
        return serverDirs

    def getServerDates(self, currentVersion):
        """
        Return the updated and created date given a server version

        The updatedDate may not be available in which case the createdDate is
        used.
        """
        createdDate = currentVersion["createdAt"]
        hasFileUpdatedAt = "fileUpdatedAt" in currentVersion["additionalData"]
        logger.debug(f"has fileUpdatedAt? {hasFileUpdatedAt}")
        updatedDate = currentVersion["additionalData"].get("fileUpdatedAt", createdDate)
        return updatedDate, createdDate

    def getServerFiles(self, serverFileDicts):
        serverFiles = []
        for serverFileDict in serverFileDicts:
            currentVersion = serverFileDict["currentVersion"]

            updatedDate, createdDate = VersionModel.getVersionDateTime(currentVersion)
            custFileName = serverFileDict["custFileName"]
            _, extension = os.path.splitext(custFileName)
            file_item = FileItem(
                custFileName,
                extension.lower(),
                self.getFullPath(),
                False,
                [custFileName],
                custFileName,
                createdDate,
                updatedDate,
                FileStatus.SERVER_ONLY,
                serverFileDict,
            )
            serverFiles.append(file_item)
        return serverFiles

    def mergeFiles(self, serverFiles, localFiles, funcUpdateFound, funcUpdateNotFound):
        filesToAdd = []

        # O(n^2) can be made more efficient with sorting and parallel iteration
        # for now it suffices
        for localFile in localFiles:
            # logger.debug(f'serverFile: {localFile.name}')
            for serverFile in serverFiles:
                # logger.debug(f'localFile: {serverFile.name}')
                if serverFile.name == localFile.name:
                    # logger.debug(f'found {serverFile.name} locally')
                    funcUpdateFound(serverFile, localFile)
                    break
            else:  # the server does not have this file
                # Note that this 'else' is part of the 'for and not of the 'if'
                # inside the 'for'
                funcUpdateNotFound(localFile)
                filesToAdd.append(localFile)

        return serverFiles + filesToAdd

    def refreshModel(self, firstCall=True):
        """Refresh the model in terms of file items.

        We retrieve the server files and directories, the local files and
        directories, compare them and update the model with FileItem instances
        that reflect the status of the server and local file system.

        """

        self.clearModel()

        currentDir = self.currentDirectory[-1]

        # retrieve the dirs and files from the server
        # the directories are shown first and then the files
        serverDirDict = None
        serverDirs = None
        serverFiles = None

        def tryGetServerInfo():
            nonlocal serverDirDict
            nonlocal serverDirs
            nonlocal serverFiles
            serverDirDict = self.apiClient.getDirectory(currentDir["_id"])
            serverDirs = self.getServerDirs(serverDirDict["directories"])
            serverFiles = self.getServerFiles(serverDirDict["files"])

        api_result = fancy_handle(tryGetServerInfo)
        if api_result != APICallResult.OK:
            # offline: we only know the local files, not what is on the server
            self.serverAvailable = False
            super().refreshModel()
            return
        self.serverAvailable = True

        def updateDirFound(serverFileItem, localFileItem):
            pass

        def updateDirNotFound(fileItem):
            pass

        def updateFileFound(serverFileItem, localFileItem):
            serverDate = serverFileItem.updatedAt
            localDate = localFileItem.updatedAt
            if serverDate < localDate:
                # logger.debug(f"serverDate updated: {serverDate}")
                # logger.debug(f"serverCreated: {serverFileItem.createdAt}")
                # logger.debug(f"localDate updated: {localDate}")
                # logger.debug(f"localCreated: {localFileItem.createdAt}")
                serverFileItem.status = FileStatus.SERVER_COPY_OUTDATED
            elif serverDate > localDate:
                # logger.debug(f"serverDate updated: {serverDate}")
                # logger.debug(f"serverCreated: {serverFileItem.createdAt}")
                # logger.debug(f"localDate updated: {localDate}")
                # logger.debug(f"localCreated: {localFileItem.createdAt}")
                serverFileItem.status = FileStatus.LOCAL_COPY_OUTDATED
            else:
                serverFileItem.status = FileStatus.SYNCED

        def updateFileNotFound(localFileItem):
            localFileItem.status = FileStatus.UNTRACKED

        localDirs, localFiles = self.getLocalFiles()
        dirs = self.mergeFiles(serverDirs, localDirs, updateDirFound, updateDirNotFound)
        files = self.mergeFiles(
            serverFiles, localFiles, updateFileFound, updateFileNotFound
        )

        self.beginResetModel()
        self.files = self.sortFiles(dirs, files)
        self.endResetModel()

        # This needs to be disabled unless we maintain our own file administration.
        # If a file is deleted on the server, the addon will automatically add it to
        # the server again by means of this call.
        # if firstCall:
        #     self.uploadUntrackedFiles()

    def fileStatus(self, file_item):
        if file_item.is_folder:
            return ""
        if file_item.serverFileDict:
            return file_item.status
        # A local file the server doesn't know about: only certain when we could
        # actually check with the server
        if file_item.status == FileStatus.UNTRACKED and self.serverAvailable:
            return file_item.status
        return ""

    def fileId(self, file_item):
        return file_item.serverFileDict["_id"]

    def getServerThumbnail(self, fileId):
        for file_item in self.files:
            if (
                file_item.serverFileDict is not None
                and "modelId" in file_item.serverFileDict
                and file_item.serverFileDict["modelId"] == fileId
                and "thumbnailUrlCache" in file_item.serverFileDict
            ):
                thumbnailUrl = file_item.serverFileDict["thumbnailUrlCache"]
                try:
                    response = requests.get(thumbnailUrl)
                    image_data = response.content
                    pixmap = QPixmap()
                    pixmap.loadFromData(image_data)

                    # Crop the image to a square
                    width = pixmap.width()
                    height = pixmap.height()
                    size = min(width, height)
                    diff = abs(width - height)
                    left = diff // 2
                    pixmap = pixmap.copy(left, 0, size, size)

                    # Keep a decent resolution, the UI scales it down to fit.
                    if size > 512:
                        pixmap = pixmap.scaled(
                            512,
                            512,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    return pixmap
                except requests.exceptions.RequestException:
                    pass  # no thumbnail online.
        return None

    def openDirectory(self, index):
        file_item = self.files[index.row()]
        self.subPath = Utils.joinPath(self.subPath, file_item.name)
        # push the directory to the stack
        if file_item.serverFileDict.get("_id"):
            # the server knows about this directory
            self.currentDirectory.append(file_item.serverFileDict)
        else:
            # the server needs to know about this directory
            id = None
            fancy_handle(lambda: self.createDir(file_item.name))
            # ignore the result
            self.currentDirectory.append({"_id": id, "name": file_item.name})
        self.refreshModel()

    def _isEmptyDirectoryOnServer(self, index):
        # throws an APIClientException
        fileItem = self.files[index.row()]
        if fileItem.serverFileDict and "_id" in fileItem.serverFileDict:
            dirDict = self.apiClient.getDirectory(fileItem.serverFileDict["_id"])
            return (not dirDict["files"]) and (not dirDict["directories"])
        else:
            # It may be the case that the file is only represented locally in
            # which case it is empty from the server perspective
            logger.debug(f"Dir {fileItem.name} is not present on the server")
            return True

    def isEmptyDirectory(self, index):
        empty_on_server = None

        def tryServer():
            nonlocal empty_on_server
            empty_on_server = self._isEmptyDirectoryOnServer(index)

        api_result = fancy_handle(tryServer)
        if api_result == APICallResult.OK:
            return super().isEmptyDirectory(index) and empty_on_server
        elif api_result == APICallResult.DISCONNECTED:
            return super().isEmptyDirectory(index)
        elif api_result == APICallResult.NOT_LOGGED_IN:
            return super().isEmptyDirectory(index)
        else:
            raise Exception("Unknown API result")

    def deleteDirectory(self, index):
        """Delete a directory on the server and on the local filesystem.

        It assumes that the directory is empty.  It should not call
        refreshModel because it is combined with a call to super().
        """
        super().deleteDirectory(index, NO_REFRESH)
        fileItem = self.files[index.row()]
        if fileItem.serverFileDict and "_id" in fileItem.serverFileDict:
            logger.debug(f"doing an API delete on {fileItem.name}")
            api_result = fancy_handle(
                lambda: self.apiClient.deleteDirectory(fileItem.serverFileDict["_id"])
            )
            if api_result == APICallResult.OK:
                pass
            elif api_result == APICallResult.DISCONNECTED:
                logger.warn("Disconnected. Could not delete directory on the server.")
            elif api_result == APICallResult.NOT_LOGGED_IN:
                logger.warn("Not logged in. Could not delete directory on the server.")
                pass
            else:
                raise Exception("Unknown API result")
        else:
            logger.debug(f"Dir {fileItem.name} is not on the server.")
        self.refreshModel()

    def deleteFileLocally(self, index):
        """Delete a file on the local filesystem."""
        super().deleteFile(index)

    def deleteFile(self, index):
        """Delete a file from the server.

        This function assumes that the files have been removed locally.
        """
        file_item = self.files[index.row()]

        id = file_item.serverFileDict["_id"]
        modelId = file_item.serverFileDict["modelId"]
        logger.debug(f"Doing a delete on file {id} with modelId {modelId}")

        self.apiClient.deleteFile(file_item.serverFileDict["_id"])
        self.refreshModel()

    def getFileItemFileId(self, fileId):
        for fi in self.files:
            if (
                fi.serverFileDict
                and "_id" in fi.serverFileDict
                and fi.serverFileDict["_id"] == fileId
            ):
                return fi
        # we may be disconnected
        return None

    def downloadFile(self, fileItem):
        # This will download the current (active) version.
        # Throws an APIClientException
        currentVersion = fileItem.serverFileDict["currentVersion"]
        self.downloadVersion(fileItem, currentVersion)

    def downloadVersion(self, fileItem, version):
        # This will download a specific version
        if fileItem.is_folder:
            logger.warn("Download of folders not supported yet.")
            self.refreshModel()
            return False
        else:
            logger.info(f"Downloading file {fileItem.name}")
            file_path = fileItem.getPath()

            def tryDownload():
                self.apiClient.downloadFileFromServer(
                    version["uniqueFileName"], file_path
                )
                updatedAt, createdAt = VersionModel.getVersionDateTime(version)
                Utils.setFileModificationTimes(file_path, updatedAt, createdAt)

            fancy_handle(tryDownload)
            # discard the result
            self.refreshModel()
            return True

    def uploadUntrackedFiles(self):
        # This function upload untracked files automatically to Server.
        # It is called in refreshModel (and not only into addCurrentFile and addFiles)
        # in order to also catch when user add file manually to the folder.
        # A parameter to refreshModel is added to prevent infinite loops just in case.
        refreshRequired = False
        for file_item in self.files:
            if file_item.status == FileStatus.UNTRACKED:
                logger.debug(
                    f"Upload untracked file {file_item.name} "
                    "from uploadUntrackedFiles()"
                )
                self.upload(file_item.name)
                refreshRequired = True
        if refreshRequired:
            self.refreshModel(False)

    def upload(
        self, fileName, fileId=None, message="Update from the Ondsel Lens addon"
    ):
        # unique file name is always generated even if file is already on the
        # server under another uniqueFileName.  fileId is only used for updates

        # raises APIClientException

        file_path = Utils.joinPath(self.getFullPath(), fileName)
        return self.uploadPath(
            file_path, fileName, self.currentDirectory[-1], fileId, message
        )

    def uploadPath(
        self,
        file_path,
        fileName,
        directory,
        fileId=None,
        message="Update from the Ondsel Lens addon",
    ):
        """Upload the file at file_path as fileName in a server folder
        (directory: {"_id", "name"}).  A new version when fileId is given.

        raises APIClientException
        """
        # Only FreeCAD documents can link to other documents (STEP, STL, ... can't
        # be read by the link check)
        if (
            Utils.is_freecad_document(fileName)
            and check_links.find_paths_links_file(file_path)
            and self.apiClient.is_user_solo()
        ):
            raise APIClient.APIClientTierException(
                "This document contains links to parts in another document. Only "
                "single-document files are supported in your current lens account. "
            )

        logger.info(f"Uploading file {fileName}")
        base, extension = os.path.splitext(fileName)
        # Lens decides how to show a file from the extension of its unique
        # name: a STEP file named .fcstd was sent to the FreeCAD worker as a
        # FreeCAD document, which fails (no 3D view, no thumbnail).
        uniqueName = f"{str(uuid.uuid4())}{extension.lower() or '.fcstd'}"

        fileUpdateDate = Utils.getFileUpdatedAt(file_path)

        self.apiClient.uploadFileToServer(uniqueName, file_path)

        currentDir = directory
        workspace = self.summarizeWorkspace()

        modelId = None
        if fileId:
            result = self.apiClient.updateFileObj(
                fileId, fileUpdateDate, uniqueName, currentDir, workspace, message
            )
            modelId = (result or {}).get("modelId")
            # no longer needed
            # if extension.lower() in [".fcstd", ".obj"]:
            #     self.apiClient.regenerateModelObj(result["modelId"], fileId)
        else:
            result = self.apiClient.createFile(
                fileName,
                fileUpdateDate,
                uniqueName,
                currentDir,
                workspace,
            )
            fileId = result["_id"]
            if extension.lower() in [".fcstd", ".obj", ".step", ".stp"]:
                # TODO: This creates a file in the root directory as well
                model = self.apiClient.createModel(fileId)
                modelId = (model or {}).get("_id")
        return {"fileId": fileId, "modelId": modelId}

    def openParentFolder(self):
        self.subPath = os.path.dirname(self.subPath)
        self.currentDirectory.pop()
        self.refreshModel()

    def getFileNames(self):
        # raises an APIClientException
        currentDir = self.currentDirectory[-1]
        serverDirDict = self.apiClient.getDirectory(currentDir["_id"])
        return (
            super().getFileNames()
            + [itemDict["custFileName"] for itemDict in serverDirDict["files"]]
            + [itemDict["name"] for itemDict in serverDirDict["directories"]]
        )

    def summarizeWorkspace(self):
        return {k: self.workspace[k] for k in ("_id", "name", "refName", "open")}

    # ####
    # Deleting folders on the server (recursively)
    # ####

    def scanServerFolder(self, directoryId):
        """(files, sub folders) in a server folder, counted recursively.

        raises APIClientException
        """
        files = folders = 0
        pending = [directoryId]
        while pending:
            listing = self.apiClient.getDirectory(pending.pop())
            files += len(listing.get("files", []))
            subfolders = listing.get("directories", [])
            folders += len(subfolders)
            pending.extend(d["_id"] for d in subfolders)
        return files, folders

    def deleteServerFolder(self, directoryId, name, failures):
        """Delete a server folder with everything in it: files first, then the
        deepest folders, then the folder itself.  A folder is only deleted when
        everything inside could be deleted.  Failures are appended to failures as
        (path, error).  Returns the number of files deleted.
        """
        deleted = 0
        complete = True
        try:
            listing = self.apiClient.getDirectory(directoryId)
        except Exception as e:
            failures.append((name + "/", str(e)))
            return 0
        for fileDict in listing.get("files", []):
            try:
                self.apiClient.deleteFile(fileDict["_id"])
                deleted += 1
            except Exception as e:
                failures.append((f"{name}/{fileDict.get('custFileName')}", str(e)))
                complete = False
        for dirDict in listing.get("directories", []):
            before = len(failures)
            deleted += self.deleteServerFolder(
                dirDict["_id"], f"{name}/{dirDict['name']}", failures
            )
            if len(failures) > before:
                complete = False
        if complete:
            try:
                self.apiClient.deleteDirectory(directoryId)
            except Exception as e:
                failures.append((name + "/", str(e)))
        return deleted

    # ####
    # Uploading folders (recursively)
    # ####

    def uploadFolder(self, folderName, uploadFile):
        """Upload the contents of a local sub folder of the current folder.

        The folder is created on the server if needed.  For every file
        uploadFile(model, fileName, fileId, state) is called, with the model
        temporarily "inside" that folder (so model.upload() targets the right
        server folder).  state is one of:
        - UPLOAD_NEW: not on the server yet (fileId is None)
        - UPLOAD_CHANGED: the local copy is newer than the server version
        - UPLOAD_SYNCED: same as the server version
        - UPLOAD_SERVER_NEWER: the server version is newer (do not overwrite)

        raises APIClientException
        """
        currentDir = self.currentDirectory[-1]
        listing = self.apiClient.getDirectory(currentDir["_id"])
        serverDir = next(
            (d for d in listing["directories"] if d["name"] == folderName), None
        )
        if serverDir is None:
            serverDir = {"_id": self.createDir(folderName), "name": folderName}

        previousSubPath = self.subPath
        self.currentDirectory.append(serverDir)
        self.subPath = Utils.joinPath(self.subPath, folderName)
        try:
            self._uploadCurrentFolder(uploadFile)
        finally:
            self.currentDirectory.pop()
            self.subPath = previousSubPath

    def _uploadCurrentFolder(self, uploadFile):
        currentDir = self.currentDirectory[-1]
        listing = self.apiClient.getDirectory(currentDir["_id"])
        serverFiles = {f["custFileName"]: f for f in listing["files"]}
        folder = self.getFullPath()

        # Upload documents that link to other documents last, so that what they
        # link to is on the server when Lens renders them.
        def order(name):
            links = check_links.find_links_safe(Utils.joinPath(folder, name))
            return (1 if links else 0, name.lower())

        for name in sorted(os.listdir(folder), key=order):
            if name.startswith(".") or name.lower().endswith(".fcbak"):
                continue
            path = Utils.joinPath(folder, name)
            if os.path.isdir(path):
                self.uploadFolder(name, uploadFile)
                continue
            serverFile = serverFiles.get(name)
            if serverFile is None:
                uploadFile(self, name, None, UPLOAD_NEW)
                continue
            serverDate, _ = VersionModel.getVersionDateTime(
                serverFile["currentVersion"]
            )
            localDate = Utils.getFileUpdatedAt(path)
            if localDate > serverDate:
                state = UPLOAD_CHANGED
            elif localDate < serverDate:
                state = UPLOAD_SERVER_NEWER
            else:
                state = UPLOAD_SYNCED
            uploadFile(self, name, serverFile["_id"], state)

    def createDir(self, nameDirectory):
        # raises an APIClientException
        currentDir = self.currentDirectory[-1]
        workspace = self.summarizeWorkspace()
        result = self.apiClient.createDirectory(
            nameDirectory,
            currentDir["_id"],
            currentDir["name"],
            workspace,
        )

        return result["_id"]


class FileItem:
    def __init__(
        self,
        name,
        ext,
        path,
        is_folder,
        versions,
        current_version,
        createdAt,
        updatedAt,
        status=FileStatus.UNTRACKED,
        serverFileDict=None,
    ):
        self.name = name
        self.ext = ext
        self.path = path
        self.is_folder = is_folder
        self.versions = versions
        self.current_version = current_version
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.status = status
        self.serverFileDict = serverFileDict

    def getPath(self):
        return Utils.joinPath(self.path, self.name)

    def getModelId(self):
        if self.serverFileDict and "modelId" in self.serverFileDict:
            return self.serverFileDict["modelId"]
        else:
            return None

    def dump(self):
        print(
            cleandoc(
                f"""
                name: {self.name}
                 ext: {self.ext}
                 path: {self.path}
                 is_folder: {self.is_folder}
                 versions: {self.versions}
                 current_version: {self.current_version}
                       createdAt: {self.createdAt}
                 updatedAt: {self.updatedAt}
                 status: {self.status}
                 serverFileDict: {self.serverFileDict}"""
            )
        )
