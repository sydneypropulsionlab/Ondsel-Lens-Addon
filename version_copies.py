# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Open older versions of a file next to the local (active) file.

Opening an older version never overwrites the file in the workspace folder.
The version is downloaded as a separate copy, by default in the cache folder:

    <cache>/Ondsel-Lens/versions/<version id>/Part_v2024-05-12_1403.FCStd

or in a folder the user chose:

    <folder>/Part_v2024-05-12_1403.FCStd

Inside a FreeCAD document copy:
- the document label gets the same suffix, so the tab in FreeCAD shows which
  version it is (both would be called "Part" otherwise),
- relative links to other documents (assemblies) are pointed at the
  workspace folder, so the linked parts are still found.

The copies live outside the workspace, so they are never uploaded to Lens.
"""

import datetime
import os
import re
import shutil
import time
import zipfile
from xml.sax.saxutils import escape, unescape

import Utils
from DataModels import CACHE_PATH

logger = Utils.getLogger(__name__)

VERSIONS_PATH = Utils.joinPath(CACHE_PATH, "versions")
KEEP_DAYS = 30  # copies not opened for this long are removed

# The first Label property of Document.xml is the label of the document
# itself (the properties of the document come before its objects).
LABEL_RE = re.compile(
    r'(<Property name="Label" type="App::PropertyString"[^>]*>\s*<String value=")'
    r'([^"]*)(")'
)
# XLink, XLinkSub, ... elements with a file attribute
XLINK_FILE_RE = re.compile(r'(<XLink\w*\b[^>]*?\bfile=")([^"]*)(")')


def version_suffix(version):
    """_v2024-05-12_1403 for the version created on 12 May 2024 at 14:03."""
    created = datetime.datetime.fromtimestamp(version["createdAt"] / 1000)
    return created.strftime("_v%Y-%m-%d_%H%M")


def _same_folder(a, b):
    norm = lambda p: os.path.normcase(os.path.abspath(p))  # noqa: E731
    return norm(a) == norm(b)


def version_copy_path(file_name, version, folder=""):
    """Where the copy of a version goes: folder, or the cache when empty."""
    base, ext = os.path.splitext(file_name)
    name = f"{base}{version_suffix(version)}{ext}"
    if not folder or _same_folder(folder, VERSIONS_PATH):
        return Utils.joinPath(Utils.joinPath(VERSIONS_PATH, version["_id"]), name)
    return Utils.joinPath(folder, name)


def candidate_paths(file_name, version, folder=""):
    """The path of the copy, then "Part_v... (2).FCStd", ... for when a copy
    with that name was changed (it is never overwritten)."""
    path = version_copy_path(file_name, version, folder)
    yield path
    if is_version_copy(path):
        return  # the cache folder of a version is replaced instead
    base, ext = os.path.splitext(path)
    for n in range(2, 100):
        yield f"{base} ({n}){ext}"


def is_version_copy(path):
    """Whether path is a version copy (in the cache, not in a workspace)."""
    root = os.path.normcase(os.path.abspath(VERSIONS_PATH)) + os.sep
    return os.path.normcase(os.path.abspath(path)).startswith(root)


def _absolute_link(link, folder):
    """A link relative to the document becomes absolute in the workspace."""
    path = unescape(link, {"&quot;": '"'})
    if not path or os.path.isabs(path) or re.match(r"^[A-Za-z]:[\\/]", path):
        return link
    absolute = os.path.normpath(os.path.join(folder, path)).replace("\\", "/")
    return escape(absolute, {'"': "&quot;"})


def prepare_document_xml(xml, label, workspace_folder):
    """Set the document label and make relative links absolute."""
    xml = LABEL_RE.sub(
        lambda m: m.group(1) + escape(label, {'"': "&quot;"}) + m.group(3),
        xml,
        count=1,
    )
    if workspace_folder:
        xml = XLINK_FILE_RE.sub(
            lambda m: m.group(1)
            + _absolute_link(m.group(2), workspace_folder)
            + m.group(3),
            xml,
        )
    return xml


def prepare_freecad_copy(path, label, workspace_folder):
    """Rewrite Document.xml of a downloaded .FCStd (see prepare_document_xml).

    Leaves the file as it is when it can't be read as a FreeCAD document."""
    try:
        with zipfile.ZipFile(path) as zin:
            if "Document.xml" not in zin.namelist():
                return False
            entries = [(info, zin.read(info.filename)) for info in zin.infolist()]
    except (zipfile.BadZipFile, OSError) as e:
        logger.debug(f"Could not read {path}: {e}")
        return False

    temp_path = path + ".tmp"
    with zipfile.ZipFile(temp_path, "w") as zout:
        for info, data in entries:
            if info.filename == "Document.xml":
                xml = data.decode("utf-8")
                data = prepare_document_xml(xml, label, workspace_folder).encode(
                    "utf-8"
                )
            zout.writestr(info, data)
    os.replace(temp_path, path)
    return True


def is_unchanged(path, version):
    """The copy exists and was not saved over since it was downloaded."""
    from VersionModel import VersionModel

    if not os.path.isfile(path):
        return False
    updated_at, _ = VersionModel.getVersionDateTime(version)
    return Utils.getFileUpdatedAt(path) == updated_at


def download_version_copy(api, file_name, version, workspace_folder, folder=""):
    """Download a version as a separate copy (in folder, or in the cache when
    empty) and return its path.

    A copy that was downloaded before (and not changed) is reused.  In a
    folder of the user, a copy that was changed is kept and the new copy gets
    a number.  Raises an APIClientException when the download fails."""
    from VersionModel import VersionModel

    path = None
    for candidate in candidate_paths(file_name, version, folder):
        if is_unchanged(candidate, version):
            if is_version_copy(candidate):
                os.utime(os.path.dirname(candidate))  # keep it a while longer
            return candidate
        if not os.path.exists(candidate) or is_version_copy(candidate):
            path = candidate
            break
    if path is None:
        raise OSError(f"Too many copies of {file_name} in {folder}")

    if is_version_copy(path):
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    partial = path + ".download"
    api.downloadFileFromServer(version["uniqueFileName"], partial)
    if Utils.is_freecad_document(file_name):
        label = os.path.splitext(os.path.basename(path))[0]
        prepare_freecad_copy(partial, label, workspace_folder)
    os.replace(partial, path)
    updated_at, created_at = VersionModel.getVersionDateTime(version)
    Utils.setFileModificationTimes(path, updated_at, created_at)
    return path


def remove_old_copies(open_paths=(), keep_days=KEEP_DAYS):
    """Remove version copies that were not opened for keep_days, except the
    ones that are open in FreeCAD."""
    if not os.path.isdir(VERSIONS_PATH):
        return
    open_folders = {
        os.path.normcase(os.path.dirname(os.path.abspath(p))) for p in open_paths
    }
    limit = time.time() - keep_days * 24 * 3600
    for name in os.listdir(VERSIONS_PATH):
        folder = os.path.join(VERSIONS_PATH, name)
        try:
            if (
                os.path.isdir(folder)
                and os.path.getmtime(folder) < limit
                and os.path.normcase(os.path.abspath(folder)) not in open_folders
            ):
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
