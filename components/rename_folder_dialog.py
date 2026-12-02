# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Enter a new name for a folder of a workspace."""

from PySide import QtWidgets


class RenameFolderDialog(QtWidgets.QDialog):
    def __init__(self, old_name, check, on_lens=True, parent=None):
        """
        old_name: the current name of the folder
        check: check(name) -> (error, warning); an error disables Rename
        on_lens: the folder is on Lens (it is renamed there too)
        """
        super().__init__(parent)
        self.setWindowTitle("Rename folder")
        self.setMinimumWidth(480)
        self.old_name = old_name
        self.check = check

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)

        title = QtWidgets.QLabel(f"Rename {old_name}")
        title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        title.setWordWrap(True)
        layout.addWidget(title)

        self.nameEdit = QtWidgets.QLineEdit(old_name)
        self.nameEdit.selectAll()
        layout.addWidget(self.nameEdit)

        self.problemLabel = QtWidgets.QLabel()
        self.problemLabel.setWordWrap(True)
        layout.addWidget(self.problemLabel)

        points = []
        if on_lens:
            points.append(
                "On Lens the files are moved to the renamed folder. They keep "
                "their versions, history and share links."
            )
        points.append(
            "Links in FreeCAD documents that point into this folder are updated. "
            "Documents that were in sync with Lens are uploaded as a new version."
        )
        if on_lens:
            points.append(
                "Others see the new name the next time they open the workspace. "
                "Their local copy of the old folder is left as it is."
            )
        explanation = QtWidgets.QLabel("\n\n".join(points))
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Cancel)
        self.renameButton = buttons.addButton(
            "Rename", QtWidgets.QDialogButtonBox.AcceptRole
        )
        self.renameButton.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.nameEdit.textChanged.connect(self.validate)
        self.validate()

    def name(self):
        return self.nameEdit.text()

    def validate(self):
        name = self.name()
        if name == self.old_name:
            error, warning = None, None
            self.renameButton.setEnabled(False)
        else:
            error, warning = self.check(name)
            self.renameButton.setEnabled(error is None)
        text = error or warning or ""
        self.problemLabel.setText(text)
        self.problemLabel.setStyleSheet(
            "color: #e53935;" if error else "color: #ff9800;"
        )
        self.problemLabel.setVisible(bool(text))
