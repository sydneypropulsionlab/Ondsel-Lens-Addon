# SPDX-FileCopyrightText: 2023 Ondsel <development@ondsel.com>
#
# SPDX-License-Identifier: LGPL-2.0-or-later

from PySide.QtCore import Qt, QAbstractTableModel, QModelIndex, QFileSystemWatcher
from PySide.QtGui import QColor, QFont
from tzlocal import get_localzone
import datetime
import os
import xml.etree.ElementTree as ET
import zipfile

import Utils

logger = Utils.getLogger(__name__)


CONVERT_TO_LOCAL_TZ = True


class VersionModel(QAbstractTableModel):
    COLUMN_TITLES = ["Version"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.versions = []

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

    @staticmethod
    def getVersionDateTime(version):
        """
        Return the updated and created date given a server version

        The updatedDate may not be available in which case the createdDate is
        used.
        """
        createdDate = version["createdAt"]
        updatedDate = version["additionalData"].get("fileUpdatedAt", createdDate)
        return updatedDate, createdDate

    def refreshModel(self):
        pass  # Implemented in subclasses

    def clearModel(self):
        self.beginResetModel()
        self.beginRemoveRows(QModelIndex(), 0, self.rowCount() - 1)
        self.versions = []
        self.endResetModel()

    def data(self, index, role):
        pass  # Implemented in subclasses

    def convertTime(self, time, convertToLocalTZ=False):
        """
        This converts a time string to the user's local timezone using tzlocal
        and outputs it in a friendly format
        """
        # Get the user's local timezone
        user_timezone = get_localzone()

        try:
            # Convert the time string to a datetime object
            if isinstance(time, int):
                time_obj = datetime.datetime.fromtimestamp(time)
            else:
                time_obj = datetime.datetime.strptime(time, "%Y-%m-%dT%H:%M:%SZ")

            if convertToLocalTZ:
                # Convert the time to the user's local timezone
                time_obj = time_obj.replace(tzinfo=datetime.timezone.utc).astimezone(
                    user_timezone
                )

            # Format the local time as a friendly string
            time_str = time_obj.strftime("%Y-%m-%d %H:%M:%S")

            return time_str
        except ValueError:
            # Handle invalid time string format
            return "Invalid time format"

    def dump(self):
        """
        useful for debugging.  This will return the contents in a printable form
        """
        data = []

        for row in range(self.rowCount()):
            index = self.index(row, QModelIndex())
            value = self.data(index, Qt.DisplayRole)

            data.append(value)
            print(data)

    def addNewVersion(self, filename):
        pass  # Implemented in subclasses

    def rowCount(self, index=QModelIndex()):
        if index is not None and index.isValid():
            return 0
        return len(self.versions)


class LocalVersionModel(VersionModel):
    def __init__(self, filename, parent=None):
        """
        expects a filename ending in .FCStd.
        """

        super().__init__(parent)
        if not os.path.isfile(filename):
            raise FileNotFoundError(f"The specified file: {filename} doesn't exist")

        self.filename = filename
        self.path = os.path.dirname(self.filename)
        file = os.path.basename(self.filename)
        base, extension = os.path.splitext(file)

        self.watcher = QFileSystemWatcher()
        self.watcher.fileChanged.connect(self.refreshModel)
        self.watcher.directoryChanged.connect(self.refreshModel)
        self.watcher.addPath(self.path)

        self.refreshModel()

    def refreshModel(self):
        self.clearModel()

        for fname in os.listdir(self.path):
            self.addNewVersion(fname)

    def _getFCFileInfo(self, filename):
        """
        Extracts the CreationDate from the Document.xml so we aren't
        relying on filesystem.
        Also returns the FreeCAD version used to create the file.
        """
        result = {}

        # Open the ZIP file
        with zipfile.ZipFile(filename, "r") as zip_ref:
            # Extract the Document.xml file from the ZIP
            with zip_ref.open("Document.xml") as xml_file:
                # Read the XML content
                xml_content = xml_file.read()

                # Parse the XML
                root = ET.fromstring(xml_content)

                # Extract CreationDate and ProgramVersion values
                lastModifiedDate = root.find(
                    ".//Property[@name='LastModifiedDate']/String"
                ).get("value")
                program_version = root.get("ProgramVersion")

                # Add the values to the result dictionary
                result["CreationDate"] = self.convertTime(
                    lastModifiedDate, CONVERT_TO_LOCAL_TZ
                )
                result["ProgramVersion"] = program_version

        return result

    def _isBackupFile(self, candidate):
        """
        returns a boolean whether the filename represents a backup of the model
        filename
        """

        base, extension = os.path.splitext(os.path.basename(self.filename))
        candidatebase, candidateext = os.path.splitext(os.path.basename(candidate))

        if base not in candidatebase:
            return False
        if not (
            ("FCBak" in candidateext)
            or ("FCStd" in candidateext and candidateext[-1].isdigit())
        ):
            return False

        return True

    def addNewVersion(self, filename):
        """
        evaluates a filename.  Adds a version if it's a backup file to the
        document file
        """

        if not self._isBackupFile(filename) and filename != os.path.basename(
            self.filename
        ):
            return

        resource = f"{self.path}/{filename}"
        fileInfo = self._getFCFileInfo(resource)
        version = {
            "created": fileInfo["CreationDate"],
            "uniqueName": filename,
            "resource": resource,
        }

        row = len(self.versions)

        # Add the new item to the versions list
        self.beginInsertRows(QModelIndex(), row, row)
        self.versions.insert(0, version)
        self.endInsertRows()

    def data(self, index, role):
        row = index.row()
        version = self.versions[row]

        if role == Qt.DisplayRole:
            return version["created"]
            # return version["uniqueName"]

        # Additional role for accessing the full filename
        if role == Qt.UserRole:
            return version["resource"]

        return None


class OndselVersionModel(VersionModel):
    # Message is last so it takes up the remaining width of the table
    COL_DATE = 0
    COL_AUTHOR = 1
    COL_STATUS = 2
    COL_MESSAGE = 3
    COLUMN_TITLES = ["Date", "Author", "Status", "Message"]

    COLOR_ACTIVE = QColor("#4caf50")
    COLOR_ON_DISK = QColor("#42a5f5")

    def __init__(self, model_id, apiClient, fileItem, parent=None):
        super().__init__(parent)
        self.model_id = model_id
        self.apiClient = apiClient
        # The version model belongs to a specific fileId
        self.fileItem = fileItem

        # the version that is on disk
        self.onDiskVersionId = None

        self.refreshModel(fileItem)

    # def sortVersions(self, fileDict):
    #     """Sort the versions"

    #     The versions acquired from the API are reversed and the currentVersion
    #     (the active one is set to be the top one.
    #     """
    #     currentVersionId = fileDict['currentVersionId']
    #     versions = fileDict["versions"][::-1]
    #     indexCurrentVersionId = [v["_id"] for v in versions].index(currentVersionId)
    #     versions[indexCurrentVersionId], versions[0] = \
    #         versions[0], versions[indexCurrentVersionId]
    #     return versions

    def getOnDiskVersionId(self, fileItem):
        """Retrieve the id of a version of a file if it is on disk.

        This code checks whether a file on disk is a specific version by
        checking the updated times.  If a file on disk is indeed a specific
        version on the server we return the versionId, otherwise None.
        """
        path = fileItem.getPath()
        if os.path.isfile(path):
            updatedAtDisk = Utils.getFileUpdatedAt(path)
            for version in self.versions:
                updatedAt, createdAt = VersionModel.getVersionDateTime(version)
                if updatedAt == updatedAtDisk or createdAt == updatedAtDisk:
                    return version["_id"]
        return None

    def refreshModel(self, fileItem):
        # raises an APIClientException
        self.clearModel()
        model = self.apiClient.getModel(self.model_id)
        fileDict = model["file"]

        self.beginResetModel()
        self.versions = fileDict["versions"][::-1]
        self.namesUsers = {
            user["_id"]: user["name"] for user in fileDict["relatedUserDetails"]
        }

        # The version that is active on the server
        self.currentVersionId = fileDict["currentVersionId"]

        self.onDiskVersionId = self.getOnDiskVersionId(fileItem)
        self.endResetModel()

    def canBeMadeActive(self):
        """Whether the version on disk can be made active"""
        return (
            self.onDiskVersionId is not None
            and self.onDiskVersionId != self.currentVersionId
        )

    def getCurrentVersionId(self):
        """Get the current version.

        In this context, the current version is the one on disk and if there is
        no file on disk, it is the active version on the server.
        """
        versionId = self.currentVersionId
        if self.onDiskVersionId:
            versionId = self.onDiskVersionId
        return versionId

    def getCurrentIndex(self):
        """Get the index of the current version.

        In this context, the current version is the one on disk and if there is
        no file on disk, it is the active version on the server.
        """
        versionId = self.getCurrentVersionId()
        return [v["_id"] for v in self.versions].index(versionId)

    def getFileId(self):
        "Get the file id of the versions"
        return self.fileItem.serverFileDict["_id"]

    # Helpers to describe a version, also used by the details panel

    def versionDate(self, version):
        return self.convertTime(version["createdAt"] // 1000)

    def versionAuthor(self, version):
        return self.namesUsers.get(version.get("userId"), "")

    def versionMessage(self, version):
        return (version.get("message") or "").strip()

    def isActive(self, version):
        return version["_id"] == self.currentVersionId

    def isOnDisk(self, version):
        return version["_id"] == self.onDiskVersionId

    def versionStatus(self, version):
        labels = []
        if self.isActive(version):
            labels.append("Active")
        if self.isOnDisk(version):
            labels.append("On disk")
        return " · ".join(labels)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        version = self.versions[row]
        column = index.column()

        if role == Qt.DisplayRole:
            if column == self.COL_DATE:
                return self.versionDate(version)
            elif column == self.COL_AUTHOR:
                return self.versionAuthor(version) or "—"
            elif column == self.COL_MESSAGE:
                # Only the first line, the full message is shown below the table
                return self.versionMessage(version).split("\n", 1)[0]
            elif column == self.COL_STATUS:
                return self.versionStatus(version)
        elif role == Qt.ToolTipRole:
            nameUser = self.versionAuthor(version)
            nameUser = f" - {nameUser}" if nameUser else ""
            return f"{self.versionMessage(version)}{nameUser}"
        elif role == Qt.ForegroundRole and column == self.COL_STATUS:
            if self.isActive(version):
                return self.COLOR_ACTIVE
            if self.isOnDisk(version):
                return self.COLOR_ON_DISK
        elif role == Qt.FontRole and self.isOnDisk(version):
            # The version that is currently on disk is shown in bold
            font = QFont()
            font.setBold(True)
            return font
        elif role == Qt.UserRole:
            # Additional role for accessing the unique filename and the version Id
            return version

        return None
