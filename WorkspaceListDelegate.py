# SPDX-FileCopyrightText: 2024 Ondsel <development@ondsel.com>
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Workspaces shown as cards: a preview image, the name, the organization,
badges (Personal/Public/Private, Default), the description and when it was
last updated."""

import datetime
import html
import zlib

import Utils

from PySide import QtCore
from PySide.QtGui import (
    QStyledItemDelegate,
    QStyle,
    QColor,
    QPainter,
    QPainterPath,
    QPen,
    QFont,
    QFontMetrics,
    QPalette,
    QLinearGradient,
)

logger = Utils.getLogger(__name__)

CARD_WIDTH = 260
IMAGE_HEIGHT = 150
MARGIN = 6  # around each card (half the gap between cards)
PADDING = 12  # inside the card, around the text
RADIUS = 8

# placeholder colors (when a workspace has no images), picked by name
PLACEHOLDER_COLORS = [
    ("#3a5f8f", "#24384f"),
    ("#5b4a8b", "#2f2748"),
    ("#2f7a6b", "#1d433b"),
    ("#8a5a2b", "#4a311a"),
    ("#7a3a52", "#41212e"),
    ("#4d6b2f", "#2b3b1c"),
]

BADGE_COLORS = {
    "Personal": "#42a5f5",
    "Public": "#4caf50",
    "Private": "#9e9e9e",
    "Default": "#ff9800",
}


def is_dark(palette):
    return palette.color(QPalette.Window).lightness() < 128


def card_fonts(font):
    """Fonts of the name, the small text and the badges."""
    base_size = font.pointSizeF()
    base_size = base_size if base_size > 0 else 9
    name_font = QFont(font)
    name_font.setPointSizeF(base_size * 1.15)
    name_font.setBold(True)
    small = QFont(font)
    small.setBold(False)
    small.setPointSizeF(max(base_size * 0.95, 8))
    badge = QFont(small)
    badge.setPointSizeF(max(small.pointSizeF() * 0.9, 7))
    badge.setBold(True)
    return name_font, small, badge


def text_height(font):
    """Height of the text part of a card (below the image)."""
    name_font, small, badge = card_fonts(font)
    name_h = QFontMetrics(name_font).height()
    small_h = QFontMetrics(small).height()
    badge_h = QFontMetrics(badge).height() + 4
    # name, organization, badges, 2 lines of description, date
    return 10 + name_h + 1 + small_h + 6 + badge_h + 6 + 2 * small_h + 6 + small_h + PADDING


def muted(palette):
    color = QColor(palette.color(QPalette.Text))
    color.setAlpha(150)
    return color


def format_date(ms):
    if not ms:
        return ""
    try:
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%d %b %Y")
    except (OSError, OverflowError, ValueError, TypeError):
        return ""


def badges(workspace):
    result = []
    organization = workspace.get("organization") or {}
    if organization.get("type") == "Personal":
        result.append("Personal")
    if "open" in workspace:
        result.append("Public" if workspace.get("open") else "Private")
    if workspace.get("isUserDefaultWorkspace"):
        result.append("Default")
    return result


def wrap_lines(text, metrics, width, max_lines):
    """Word wrap text in at most max_lines lines; the last one is elided."""
    words = " ".join((text or "").split()).split(" ")
    lines, current = [], ""
    for i, word in enumerate(words):
        candidate = f"{current} {word}".strip()
        if metrics.horizontalAdvance(candidate) <= width or not current:
            current = candidate
            continue
        lines.append(current)
        current = word
        if len(lines) == max_lines - 1:
            current = " ".join(words[i:])
            break
    if current:
        lines.append(current)
    lines = lines[:max_lines]
    if lines:
        lines[-1] = metrics.elidedText(lines[-1], QtCore.Qt.ElideRight, width)
    return [line for line in lines if line]


class WorkspaceListDelegate(QStyledItemDelegate):
    """Paints a workspace card.  images: a WorkspaceImages (or None)."""

    def __init__(self, parent=None, images=None):
        super().__init__(parent)
        self.images = images

    def getOrganizationText(self, workspaceData):
        organization = workspaceData.get("organization") or {}
        return organization.get("name") or ""

    def sizeHint(self, option, index):
        height = IMAGE_HEIGHT + text_height(option.font)
        return QtCore.QSize(CARD_WIDTH + 2 * MARGIN, height + 2 * MARGIN)

    # ---- painting

    def paint(self, painter, option, index):
        workspace = index.data(QtCore.Qt.DisplayRole) or {}
        palette = option.palette
        dark = is_dark(palette)
        rect = QtCore.QRectF(option.rect).adjusted(MARGIN, MARGIN, -MARGIN, -MARGIN)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        card = QPainterPath()
        card.addRoundedRect(rect, RADIUS, RADIUS)
        # the view has a transparent background: derive from the window
        window = palette.color(QPalette.Window)
        background = window.lighter(122) if dark else window.lighter(104)
        if hovered and not selected:
            background = background.lighter(112) if dark else background.darker(103)
        painter.fillPath(card, background)

        # image (clipped to the rounded card)
        image_rect = QtCore.QRectF(rect.left(), rect.top(), rect.width(), IMAGE_HEIGHT)
        painter.save()
        painter.setClipPath(card)
        self.paintImage(painter, image_rect, workspace)
        painter.restore()

        # border: highlight when selected or hovered
        highlight = QColor(palette.color(QPalette.Highlight))
        if selected:
            pen = QPen(highlight, 2)
        elif hovered:
            highlight.setAlpha(160)
            pen = QPen(highlight, 1.5)
        else:
            border = QColor(palette.color(QPalette.Text))
            border.setAlpha(35)
            pen = QPen(border, 1)
        painter.setPen(pen)
        painter.setBrush(QtCore.Qt.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)

        self.paintText(painter, rect, workspace, palette)
        painter.restore()

    def paintImage(self, painter, rect, workspace):
        pixmap = self.images.pixmap(workspace) if self.images is not None else None
        if pixmap is not None and not pixmap.isNull():
            target = rect.toRect()
            scaled = pixmap.scaled(
                target.size(),
                QtCore.Qt.KeepAspectRatioByExpanding,
                QtCore.Qt.SmoothTransformation,
            )
            source = QtCore.QRect(
                (scaled.width() - target.width()) // 2,
                (scaled.height() - target.height()) // 2,
                target.width(),
                target.height(),
            )
            painter.drawPixmap(target, scaled, source)
            return

        # placeholder: a gradient picked by name, with the initials
        name = workspace.get("name") or "?"
        top, bottom = PLACEHOLDER_COLORS[
            zlib.crc32(name.encode("utf-8")) % len(PLACEHOLDER_COLORS)
        ]
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0, QColor(top))
        gradient.setColorAt(1, QColor(bottom))
        painter.fillRect(rect, gradient)
        initials = "".join(word[0] for word in name.split()[:2]).upper() or "?"
        font = QFont(painter.font())
        font.setPixelSize(int(IMAGE_HEIGHT * 0.36))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255, 190))
        painter.drawText(rect, QtCore.Qt.AlignCenter, initials[:2])

    def paintText(self, painter, rect, workspace, palette):
        left = rect.left() + PADDING
        width = int(rect.width() - 2 * PADDING)
        y = rect.top() + IMAGE_HEIGHT + 10
        text_color = palette.color(QPalette.Text)

        # name
        name_font, small, badge_font = card_fonts(painter.font())
        painter.setFont(name_font)
        metrics = QFontMetrics(name_font)
        name = metrics.elidedText(workspace.get("name", ""), QtCore.Qt.ElideRight, width)
        painter.setPen(text_color)
        painter.drawText(
            QtCore.QRectF(left, y, width, metrics.height()),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            name,
        )
        y += metrics.height() + 1

        # organization
        painter.setFont(small)
        metrics = QFontMetrics(small)
        organization = self.getOrganizationText(workspace)
        if organization:
            painter.setPen(muted(palette))
            painter.drawText(
                QtCore.QRectF(left, y, width, metrics.height()),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                metrics.elidedText(organization, QtCore.Qt.ElideRight, width),
            )
        y += metrics.height() + 6

        # badges
        x = left
        painter.setFont(badge_font)
        badge_metrics = QFontMetrics(badge_font)
        badge_height = badge_metrics.height() + 4
        for text in badges(workspace):
            color = QColor(BADGE_COLORS.get(text, "#9e9e9e"))
            badge_width = badge_metrics.horizontalAdvance(text) + 14
            if x + badge_width > left + width:
                break
            badge = QtCore.QRectF(x, y, badge_width, badge_height)
            fill = QColor(color)
            fill.setAlpha(45)
            painter.setPen(QPen(color, 1))
            painter.setBrush(fill)
            painter.drawRoundedRect(badge, badge_height / 2, badge_height / 2)
            painter.setPen(color.lighter(115) if is_dark(palette) else color.darker(130))
            painter.drawText(badge, QtCore.Qt.AlignCenter, text)
            x += badge_width + 6
        painter.setBrush(QtCore.Qt.NoBrush)
        y += badge_height + 6

        # description (2 lines)
        painter.setFont(small)
        painter.setPen(text_color)
        for line in wrap_lines(workspace.get("description", ""), metrics, width, 2):
            painter.drawText(
                QtCore.QRectF(left, y, width, metrics.height()),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                line,
            )
            y += metrics.height()

        # last updated, at the bottom
        updated = format_date(workspace.get("updatedAt"))
        if updated:
            painter.setPen(muted(palette))
            painter.drawText(
                QtCore.QRectF(
                    left, rect.bottom() - PADDING - metrics.height(), width,
                    metrics.height(),
                ),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                f"Updated {updated}",
            )

    def helpEvent(self, event, view, option, index):
        """Tooltip: the full name and description."""
        workspace = index.data(QtCore.Qt.DisplayRole) or {}
        from PySide.QtWidgets import QToolTip

        text = f"<b>{html.escape(workspace.get('name', ''))}</b>"
        organization = self.getOrganizationText(workspace)
        if organization:
            text += f" ({html.escape(organization)})"
        if workspace.get("description"):
            text += f"<br>{html.escape(workspace['description'])}"
        text += "<br><i>Double-click to open</i>"
        QToolTip.showText(event.globalPos(), text, view)
        return True
