# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Confirmation for making another version active when the local file is a
different version: the local file is replaced by that version.

"Replace local file" only becomes available after ticking the confirmation
checkbox (like deleting from Lens).
"""

from PySide import QtWidgets

from components.delete_from_lens_dialog import DANGER_BUTTON_STYLE


class MakeActiveDialog(QtWidgets.QDialog):
    def __init__(
        self, file_name, version_date, local_changes=False, is_open=False, parent=None
    ):
        """
        file_name: the local file that gets replaced
        version_date: the date of the version that becomes active
        local_changes: the local file has changes that are not on Lens
        is_open: the file is open in FreeCAD (it is reloaded)
        """
        super().__init__(parent)
        self.setWindowTitle("Make version active")
        self.setMinimumWidth(460)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)

        title = QtWidgets.QLabel(
            f"Make the version of {version_date} the active version on Lens?"
        )
        title.setStyleSheet("font-size: 13pt; font-weight: 600;")
        title.setWordWrap(True)
        layout.addWidget(title)

        explanation = QtWidgets.QLabel(
            f"Your local {file_name} is a different version. It is replaced by "
            "this version, so it matches the active version on Lens."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        warnings = []
        if local_changes:
            warnings.append(
                "Your local file has changes that are not on Lens. They will "
                "be lost."
            )
        if is_open:
            warnings.append(
                f"{file_name} is open in FreeCAD and will be reloaded. Unsaved "
                "changes will be lost."
            )
        if warnings:
            warning = QtWidgets.QLabel("\n".join(warnings))
            warning.setWordWrap(True)
            warning.setStyleSheet("color: #ff9800;")
            layout.addWidget(warning)

        self.confirmCheck = QtWidgets.QCheckBox(
            f"I understand this replaces my local {file_name}"
        )
        layout.addWidget(self.confirmCheck)

        buttons = QtWidgets.QDialogButtonBox()
        self.cancelButton = buttons.addButton(QtWidgets.QDialogButtonBox.Cancel)
        self.replaceButton = buttons.addButton(
            "Replace local file", QtWidgets.QDialogButtonBox.DestructiveRole
        )
        self.replaceButton.setStyleSheet(DANGER_BUTTON_STYLE)
        self.replaceButton.setEnabled(False)
        self.replaceButton.setAutoDefault(False)
        self.cancelButton.setDefault(True)
        self.confirmCheck.toggled.connect(self.replaceButton.setEnabled)
        self.replaceButton.clicked.connect(self.accept)
        self.cancelButton.clicked.connect(self.reject)
        layout.addWidget(buttons)
