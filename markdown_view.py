# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""View and edit Markdown files (README.md, notes, ...) inside the Lens panel.

MarkdownView shows a rendered preview; "Edit" switches to an editor with a
live preview next to it.  Saving keeps the file's line endings and warns when
the file was changed on disk in the meantime (e.g. synced by Dropbox).
"""

import os

from PySide import QtCore, QtGui, QtWidgets

import Utils
from markdown import markdown_to_html

logger = Utils.getLogger(__name__)

MARKDOWN_EXTENSIONS = (".md", ".markdown")
README_NAMES = ("readme.md", "readme.markdown")
PREVIEW_DELAY_MS = 250


def is_markdown(name):
    return name.lower().endswith(MARKDOWN_EXTENSIONS)


def find_readme(folder):
    """The README of a local folder (case insensitive), or None."""
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    by_lower = {name.lower(): name for name in names}
    for readme in README_NAMES:
        if readme in by_lower:
            path = os.path.join(folder, by_lower[readme])
            if os.path.isfile(path):
                return path
    return None


def render_markdown(browser, text, folder):
    """Render Markdown in a QTextBrowser; relative images load from folder."""
    browser.setSearchPaths([folder] if folder else [])
    document = browser.document()
    if folder:
        document.setBaseUrl(QtCore.QUrl.fromLocalFile(folder.rstrip("/") + "/"))
    if hasattr(document, "setMarkdown"):  # Qt >= 5.14: CommonMark + GitHub
        document.setMarkdown(text)
    else:
        browser.setHtml(markdown_to_html(text))


class MarkdownView(QtWidgets.QWidget):
    """Preview of a Markdown file, with in place editing.

    Signals:
    - saved(path): the file was written
    - collapsedChanged(bool): the body was collapsed/expanded (collapsible only)
    """

    saved = QtCore.Signal(str)
    collapsedChanged = QtCore.Signal(bool)

    def __init__(self, parent=None, collapsible=False, primary_style=""):
        super().__init__(parent)
        self.path = None
        self.text = ""
        self.mtime = None
        self.newline = "\n"
        self.collapsed = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QtWidgets.QHBoxLayout()
        header.setSpacing(4)
        self.toggleBtn = QtWidgets.QToolButton(self)
        self.toggleBtn.setAutoRaise(True)
        self.toggleBtn.setArrowType(QtCore.Qt.DownArrow)
        self.toggleBtn.setToolTip("Show or hide")
        self.toggleBtn.setVisible(collapsible)
        self.toggleBtn.clicked.connect(lambda: self.setCollapsed(not self.collapsed))
        self.titleLabel = QtWidgets.QLabel(self)
        self.titleLabel.setStyleSheet("font-weight: 600;")
        self.editBtn = QtWidgets.QPushButton("Edit", self)
        self.editBtn.setToolTip("Edit this file")
        self.saveBtn = QtWidgets.QPushButton("Save", self)
        self.saveBtn.setToolTip("Save (Ctrl+S)")
        if primary_style:
            self.saveBtn.setStyleSheet(primary_style)
        self.cancelBtn = QtWidgets.QPushButton("Cancel", self)
        self.cancelBtn.setToolTip("Discard the changes (Esc)")
        for button in (self.editBtn, self.saveBtn, self.cancelBtn):
            button.setCursor(QtCore.Qt.PointingHandCursor)
        self.editBtn.clicked.connect(self.startEditing)
        self.saveBtn.clicked.connect(self.save)
        self.cancelBtn.clicked.connect(self.cancelEditing)
        header.addWidget(self.toggleBtn)
        header.addWidget(self.titleLabel)
        header.addStretch(1)
        header.addWidget(self.editBtn)
        header.addWidget(self.cancelBtn)
        header.addWidget(self.saveBtn)
        layout.addLayout(header)

        self.stack = QtWidgets.QStackedWidget(self)
        self.preview = self._makeBrowser()
        self.stack.addWidget(self.preview)

        self.editSplitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, self)
        self.editor = QtWidgets.QPlainTextEdit(self.editSplitter)
        fixed = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont)
        self.editor.setFont(fixed)
        self.editor.setTabStopDistance(
            QtGui.QFontMetricsF(fixed).horizontalAdvance(" ") * 4
        )
        self.livePreview = self._makeBrowser()
        self.editSplitter.addWidget(self.editor)
        self.editSplitter.addWidget(self.livePreview)
        self.editSplitter.setChildrenCollapsible(False)
        self.stack.addWidget(self.editSplitter)
        layout.addWidget(self.stack, 1)

        self.previewTimer = QtCore.QTimer(self)
        self.previewTimer.setSingleShot(True)
        self.previewTimer.setInterval(PREVIEW_DELAY_MS)
        self.previewTimer.timeout.connect(self._updateLivePreview)
        self.editor.textChanged.connect(self.previewTimer.start)
        self.editor.installEventFilter(self)

        self._updateButtons()

    def _makeBrowser(self):
        browser = QtWidgets.QTextBrowser(self)
        browser.setOpenLinks(False)
        browser.anchorClicked.connect(self._openLink)
        browser.document().setDocumentMargin(10)
        return browser

    # ---- state

    def isEditing(self):
        return self.stack.currentWidget() is self.editSplitter

    def isModified(self):
        return self.isEditing() and self.editor.toPlainText() != self.text

    def folder(self):
        return os.path.dirname(self.path) if self.path else ""

    def _updateButtons(self):
        editing = self.isEditing()
        has_file = self.path is not None
        self.editBtn.setVisible(has_file and not editing and not self.collapsed)
        self.saveBtn.setVisible(editing)
        self.cancelBtn.setVisible(editing)

    # ---- loading

    def load(self, path, title=None):
        """Show a Markdown file.  Asks to save unsaved edits of another file."""
        if self.isEditing():
            if path == self.path:
                return  # don't throw away what the user is typing
            self.finishEditing()
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            self.showMessage(title or os.path.basename(path), "This file is missing.")
            return
        if path == self.path and mtime == self.mtime:
            return  # unchanged
        try:
            with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
                raw = f.read()
        except OSError as e:
            self.showMessage(title or os.path.basename(path), f"Cannot read: {e}")
            return
        self.newline = "\r\n" if "\r\n" in raw else "\n"
        self.text = raw.replace("\r\n", "\n")
        self.path = path
        self.mtime = mtime
        self.titleLabel.setText(title or os.path.basename(path))
        render_markdown(self.preview, self.text, self.folder())
        self.stack.setCurrentWidget(self.preview)
        self._updateButtons()

    def showMessage(self, title, message):
        """No file to show (e.g. not downloaded yet)."""
        if self.isEditing():
            self.finishEditing()
        self.path = None
        self.text = ""
        self.mtime = None
        self.titleLabel.setText(title)
        self.preview.setPlainText(message)
        self.stack.setCurrentWidget(self.preview)
        self._updateButtons()

    # ---- editing

    def startEditing(self):
        if self.path is None:
            return
        if self.collapsed:
            self.setCollapsed(False)
        self.editor.setPlainText(self.text)
        render_markdown(self.livePreview, self.text, self.folder())
        self.stack.setCurrentWidget(self.editSplitter)
        self._updateButtons()
        self.editor.setFocus()

    def _updateLivePreview(self):
        if self.isEditing():
            bar = self.livePreview.verticalScrollBar()
            position = bar.value()
            render_markdown(self.livePreview, self.editor.toPlainText(), self.folder())
            bar.setValue(position)

    def finishEditing(self):
        """Leaving the file while editing: offer to save the changes."""
        if self.isModified():
            answer = QtWidgets.QMessageBox.question(
                self,
                "Unsaved changes",
                f"Save the changes to {os.path.basename(self.path)}?",
                QtWidgets.QMessageBox.Save | QtWidgets.QMessageBox.Discard,
                QtWidgets.QMessageBox.Save,
            )
            if answer == QtWidgets.QMessageBox.Save and self.save():
                return
        self.stack.setCurrentWidget(self.preview)
        self._updateButtons()

    def cancelEditing(self):
        if self.isModified():
            answer = QtWidgets.QMessageBox.question(
                self,
                "Discard changes",
                f"Discard the changes to {os.path.basename(self.path)}?",
                QtWidgets.QMessageBox.Discard | QtWidgets.QMessageBox.Cancel,
                QtWidgets.QMessageBox.Cancel,
            )
            if answer != QtWidgets.QMessageBox.Discard:
                return
        self.stack.setCurrentWidget(self.preview)
        self._updateButtons()

    def save(self):
        """Write the editor's text.  Returns True when saved."""
        if self.path is None:
            return False
        text = self.editor.toPlainText()
        try:
            changed_on_disk = os.path.getmtime(self.path) != self.mtime
        except OSError:
            changed_on_disk = False
        if changed_on_disk:
            answer = QtWidgets.QMessageBox.warning(
                self,
                "File changed",
                f"{os.path.basename(self.path)} was changed outside the editor "
                "(for example by Dropbox) since you opened it.\n\n"
                "Overwrite it with your version?",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.No,
            )
            if answer != QtWidgets.QMessageBox.Yes:
                return False
        try:
            with open(self.path, "w", encoding="utf-8", newline=self.newline) as f:
                f.write(text)
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Save failed", str(e))
            return False
        self.text = text
        self.mtime = os.path.getmtime(self.path)
        render_markdown(self.preview, self.text, self.folder())
        self.stack.setCurrentWidget(self.preview)
        self._updateButtons()
        self.saved.emit(self.path)
        return True

    def eventFilter(self, obj, event):
        if obj is self.editor and event.type() == QtCore.QEvent.KeyPress:
            if event.matches(QtGui.QKeySequence.Save):
                self.save()
                return True
            if event.key() == QtCore.Qt.Key_Escape:
                self.cancelEditing()
                return True
        return super().eventFilter(obj, event)

    # ---- collapsing (folder README panel)

    def setCollapsed(self, collapsed):
        if collapsed and self.isEditing():
            self.finishEditing()
        self.collapsed = collapsed
        self.stack.setVisible(not collapsed)
        self.toggleBtn.setArrowType(
            QtCore.Qt.RightArrow if collapsed else QtCore.Qt.DownArrow
        )
        self._updateButtons()
        self.collapsedChanged.emit(collapsed)

    # ---- links

    def _openLink(self, url):
        """Web links open in the browser; relative .md links open here."""
        if url.isRelative() or url.scheme() == "file":
            local = url.toLocalFile() if url.scheme() == "file" else url.path()
            path = os.path.normpath(os.path.join(self.folder(), local))
            if is_markdown(path) and os.path.isfile(path):
                self.load(path)
                return
            url = QtCore.QUrl.fromLocalFile(path)
        QtGui.QDesktopServices.openUrl(url)
