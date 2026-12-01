# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Confirmation for deleting files from the Lens server.

Delete only becomes available after ticking the confirmation checkbox; deleting
the local copy as well is optional.
"""

from PySide import QtCore, QtWidgets

DANGER_BUTTON_STYLE = """
QPushButton {
    background-color: #c62828;
    color: white;
    border: 1px solid #c62828;
    border-radius: 4px;
    padding: 4px 16px;
    font-weight: 600;
}
QPushButton:hover { background-color: #d32f2f; }
QPushButton:disabled {
    background-color: rgba(127, 127, 127, 60);
    color: rgba(160, 160, 160, 200);
    border: 1px solid transparent;
}
"""

MAX_NAMES_SHOWN = 8


class DeleteFromLensDialog(QtWidgets.QDialog):
    def __init__(
        self,
        names,
        local_count,
        open_names=(),
        parent=None,
        contents="",
        local_text=None,
        has_folders=False,
    ):
        """
        names: the files and folders to delete from Lens
        local_count: how many of them also exist on this computer
        open_names: files that are open in FreeCAD right now
        contents: what is inside the folders, e.g. "12 files in 3 sub folders"
        local_text: text of the "also delete locally" checkbox
        has_folders: folders are deleted with everything in them
        """
        super().__init__(parent)
        self.setWindowTitle("Delete from Lens")
        self.setMinimumWidth(460)
        count = len(names)
        what = names[0] if count == 1 else f"{count} items"

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)

        title = QtWidgets.QLabel(f"Delete {what} from Lens?")
        title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        title.setWordWrap(True)
        layout.addWidget(title)

        if count > 1:
            shown = [f"• {name}" for name in names[:MAX_NAMES_SHOWN]]
            if count > MAX_NAMES_SHOWN:
                shown.append(f"… and {count - MAX_NAMES_SHOWN} more")
            listing = QtWidgets.QLabel("\n".join(shown))
            listing.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
            layout.addWidget(listing)

        if has_folders:
            folders = "this folder" if count == 1 else "these folders"
            text = (
                f"This removes {folders} and everything inside from the server, "
                "including version history, for everyone with access to this "
                "workspace. This cannot be undone."
            )
            if contents:
                text = f"Contents on Lens: {contents}.\n\n{text}"
        else:
            text = (
                "This removes the file from the server, including its version "
                "history, for everyone with access to this workspace. "
                "This cannot be undone."
            )
        explanation = QtWidgets.QLabel(text)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        if open_names:
            warning = QtWidgets.QLabel(
                "Open in FreeCAD: " + ", ".join(open_names) + ". Save it "
                "somewhere else first if you want to keep your changes."
            )
            warning.setWordWrap(True)
            warning.setStyleSheet("color: #ff9800;")
            layout.addWidget(warning)

        if local_text is None:
            local_text = (
                "Also delete the local copy on this computer"
                if count == 1
                else f"Also delete the local copies on this computer ({local_count})"
            )
        self.deleteLocalCheck = QtWidgets.QCheckBox(local_text)
        self.deleteLocalCheck.setEnabled(local_count > 0)
        if local_count == 0:
            self.deleteLocalCheck.setToolTip("There is no local copy")
        layout.addWidget(self.deleteLocalCheck)
        if has_folders and local_count:
            note = QtWidgets.QLabel(
                "Deleting a local folder also removes files in it that are only "
                "on this computer."
            )
            note.setWordWrap(True)
            note.setContentsMargins(22, 0, 0, 0)
            note.setStyleSheet("color: #ff9800;")
            layout.addWidget(note)

        self.confirmCheck = QtWidgets.QCheckBox(
            f"I understand this permanently deletes {what} from Lens"
        )
        layout.addWidget(self.confirmCheck)

        buttons = QtWidgets.QDialogButtonBox()
        self.cancelButton = buttons.addButton(QtWidgets.QDialogButtonBox.Cancel)
        self.deleteButton = buttons.addButton(
            "Delete from Lens", QtWidgets.QDialogButtonBox.DestructiveRole
        )
        self.deleteButton.setStyleSheet(DANGER_BUTTON_STYLE)
        self.deleteButton.setEnabled(False)
        self.deleteButton.setAutoDefault(False)
        self.cancelButton.setDefault(True)
        self.confirmCheck.toggled.connect(self.deleteButton.setEnabled)
        self.deleteButton.clicked.connect(self.accept)
        self.cancelButton.clicked.connect(self.reject)
        layout.addWidget(buttons)

    def deleteLocal(self):
        return self.deleteLocalCheck.isEnabled() and self.deleteLocalCheck.isChecked()
