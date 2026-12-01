# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Choose where the copy of an older version is saved before opening it."""

import os

from PySide import QtCore, QtWidgets

import version_copies


def _inside(path, folder):
    norm = lambda p: os.path.normcase(os.path.abspath(p))  # noqa: E731
    path, folder = norm(path), norm(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


class OpenVersionDialog(QtWidgets.QDialog):
    def __init__(
        self,
        file_name,
        version,
        version_date,
        folder="",
        workspace_root="",
        ask=True,
        parent=None,
    ):
        """
        file_name: the name of the file on Lens (Bracket.FCStd)
        version: the version dict (for the name of the copy)
        version_date: the date of the version as shown to the user
        folder: the folder used last time, "" for the default cache folder
        workspace_root: the local workspace folder (copies there would show
            up in the workspace and could be uploaded)
        ask: state of the "ask every time" checkbox
        """
        super().__init__(parent)
        self.setWindowTitle("Open older version")
        self.setMinimumWidth(520)
        self.file_name = file_name
        self.version = version
        self.workspace_root = workspace_root

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)

        title = QtWidgets.QLabel(f"Open {file_name} from {version_date}")
        title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        title.setWordWrap(True)
        layout.addWidget(title)

        explanation = QtWidgets.QLabel(
            "The version is saved as a separate copy and opened next to your "
            "local file. Your local file is not changed."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        layout.addWidget(QtWidgets.QLabel("Save the copy in:"))
        row = QtWidgets.QHBoxLayout()
        self.folderEdit = QtWidgets.QLineEdit(folder or version_copies.VERSIONS_PATH)
        self.folderEdit.setClearButtonEnabled(True)
        self.folderEdit.setPlaceholderText("Default: the Lens cache folder")
        self.browseButton = QtWidgets.QPushButton("Browse…")
        self.browseButton.clicked.connect(self.browse)
        self.defaultButton = QtWidgets.QPushButton("Default")
        self.defaultButton.setToolTip(
            "The Lens cache folder: copies not opened for "
            f"{version_copies.KEEP_DAYS} days are removed automatically"
        )
        self.defaultButton.clicked.connect(
            lambda: self.folderEdit.setText(version_copies.VERSIONS_PATH)
        )
        row.addWidget(self.folderEdit, 1)
        row.addWidget(self.browseButton)
        row.addWidget(self.defaultButton)
        layout.addLayout(row)

        self.pathLabel = QtWidgets.QLabel()
        self.pathLabel.setWordWrap(True)
        self.pathLabel.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.pathLabel.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.pathLabel)

        self.warningLabel = QtWidgets.QLabel(
            "This folder is inside your workspace: the copy shows up in the "
            "file list and could be uploaded to Lens as a new file."
        )
        self.warningLabel.setWordWrap(True)
        self.warningLabel.setStyleSheet("color: #ff9800;")
        layout.addWidget(self.warningLabel)

        self.askCheck = QtWidgets.QCheckBox(
            "Ask every time (otherwise use this folder without asking)"
        )
        self.askCheck.setChecked(ask)
        self.askCheck.setToolTip(
            "You can always choose another folder with the arrow next to "
            "'Open selected version' or by right-clicking a version"
        )
        layout.addWidget(self.askCheck)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Open | QtWidgets.QDialogButtonBox.Cancel
        )
        self.openButton = buttons.button(QtWidgets.QDialogButtonBox.Open)
        self.openButton.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.folderEdit.textChanged.connect(self.updatePreview)
        self.updatePreview()

    def isDefault(self):
        folder = self.folderEdit.text().strip()
        return not folder or os.path.normcase(
            os.path.abspath(folder)
        ) == os.path.normcase(os.path.abspath(version_copies.VERSIONS_PATH))

    def folder(self):
        """The chosen folder, "" for the default cache folder."""
        return "" if self.isDefault() else self.folderEdit.text().strip()

    def askEveryTime(self):
        return self.askCheck.isChecked()

    def browse(self):
        start = self.folderEdit.text().strip() or version_copies.VERSIONS_PATH
        while start and not os.path.isdir(start):
            parent = os.path.dirname(start)
            if parent == start:
                break
            start = parent
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Save older versions in", start
        )
        if folder:
            self.folderEdit.setText(os.path.normpath(folder))

    def updatePreview(self):
        path = version_copies.version_copy_path(
            self.file_name, self.version, self.folder()
        )
        self.pathLabel.setText(f"File name: {os.path.basename(path)}")
        self.pathLabel.setToolTip(os.path.normpath(path))
        folder = self.folder()
        self.warningLabel.setVisible(
            bool(folder and self.workspace_root)
            and _inside(folder, self.workspace_root)
        )
        self.openButton.setEnabled(not folder or not os.path.isfile(folder))
