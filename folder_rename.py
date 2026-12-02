# SPDX-FileCopyrightText: 2026 Ondsel Lens Addon contributors
#
# SPDX-License-Identifier: LGPL-2.0-or-later

"""Rename a folder of a workspace, on Lens and on this computer, without
breaking links.

On Lens the name of a folder is also stored in its parent folder and in its
files, and the server only updates the folder itself when it is renamed (the
parent would keep listing the old name).  So the folder is renamed by creating
a folder with the new name next to it, moving everything into it and removing
the old, empty folder.  Files are moved, not copied: they keep their id,
versions, history and share links.

FreeCAD documents link to other documents by path, relative to the document.
Links that point into the renamed folder are rewritten in every FreeCAD
document of the workspace:
- local documents are rewritten in place.  When they were in sync with Lens
  the result is uploaded as a new version,
- documents that are only on Lens, or newer on Lens, are downloaded to a
  temporary folder, rewritten and uploaded as a new version (the local copy is
  left alone),
- local documents with changes that are not on Lens are rewritten but not
  uploaded (that would upload those changes as well).
"""

import os
import re
import shutil
import tempfile
import time
import zipfile
from xml.sax.saxutils import escape, unescape

import Utils

logger = Utils.getLogger(__name__)

# XLink, XLinkSub, ... elements with a file attribute
XLINK_FILE_RE = re.compile(r'(<XLink\w*\b[^>]*?\bfile=")([^"]*)(")')
INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{device}{i}" for device in ("COM", "LPT") for i in range(1, 10)
}


# ####
# Names and paths
# ####


def name_problem(name):
    """Why name can't be used for a folder, or None."""
    if not name.strip():
        return "Enter a name."
    if name != name.strip():
        return "The name can't start or end with a space."
    if name.startswith("."):
        return "The name can't start with a dot (such folders are hidden)."
    if name.endswith("."):
        return "The name can't end with a dot."
    if INVALID_CHARS_RE.search(name):
        return 'The name can\'t contain any of  < > : " / \\ | ? *'
    if name.split(".")[0].upper() in RESERVED_NAMES:
        return f"{name} is a reserved name in Windows."
    return None


def _norm(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def is_inside(path, folder):
    """Whether path is folder or inside it."""
    path, folder = _norm(path), _norm(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _is_absolute(path):
    return os.path.isabs(path) or bool(re.match(r"^[A-Za-z]:[\\/]", path))


def moved_path(path, old_folder, new_folder):
    """Where path is after old_folder was renamed to new_folder."""
    if not is_inside(path, old_folder):
        return os.path.normpath(path)
    relative = os.path.relpath(
        os.path.normpath(os.path.abspath(path)),
        os.path.normpath(os.path.abspath(old_folder)),
    )
    if relative == ".":
        return os.path.normpath(new_folder)
    return os.path.normpath(os.path.join(new_folder, relative))


def rewrite_link(link, doc_dir_old, doc_dir_new, old_folder, new_folder):
    """The file attribute of an XLink after renaming old_folder.

    link: the attribute as in Document.xml (XML escaped)
    doc_dir_old/doc_dir_new: the folder of the document before/after
    Links that don't point into old_folder are returned unchanged.  Relative
    links stay relative, absolute links stay absolute."""
    path = unescape(link, {"&quot;": '"'})
    if not path:
        return link
    absolute = _is_absolute(path)
    target = os.path.normpath(path if absolute else os.path.join(doc_dir_old, path))
    if not is_inside(target, old_folder):
        return link
    new_target = moved_path(target, old_folder, new_folder)
    new = new_target
    if not absolute:
        try:
            new = os.path.relpath(new_target, doc_dir_new)
        except ValueError:  # another drive
            pass
    return escape(new.replace("\\", "/"), {'"': "&quot;"})


def rewrite_document_xml(xml, doc_dir_old, doc_dir_new, old_folder, new_folder):
    """(new xml, number of links rewritten)"""
    count = 0

    def replace(match):
        nonlocal count
        link = match.group(2)
        new = rewrite_link(link, doc_dir_old, doc_dir_new, old_folder, new_folder)
        if new != link:
            count += 1
        return match.group(1) + new + match.group(3)

    return XLINK_FILE_RE.sub(replace, xml), count


def _read_entries(path):
    """The entries of a FreeCAD document, None when it isn't one."""
    try:
        with zipfile.ZipFile(path) as z:
            if "Document.xml" not in z.namelist():
                return None
            return [(info, z.read(info.filename)) for info in z.infolist()]
    except (zipfile.BadZipFile, OSError) as e:
        logger.debug(f"Could not read {path}: {e}")
        return None


def rewrite_freecad_file(path, doc_dir_old, doc_dir_new, old_folder, new_folder):
    """Rewrite the links into old_folder in a FreeCAD document.

    Returns the number of links rewritten; the file is only written when
    there are any."""
    entries = _read_entries(path)
    if entries is None:
        return 0
    count = 0
    new_entries = []
    for info, data in entries:
        if info.filename == "Document.xml":
            xml, count = rewrite_document_xml(
                data.decode("utf-8"), doc_dir_old, doc_dir_new, old_folder, new_folder
            )
            data = xml.encode("utf-8")
        new_entries.append((info, data))
    if not count:
        return 0
    temp_path = path + ".rename-tmp"
    with zipfile.ZipFile(temp_path, "w") as z:
        for info, data in new_entries:
            z.writestr(info, data)
    os.replace(temp_path, path)
    return count


def links_into(path, folder):
    """Whether the FreeCAD document at path links into folder."""
    entries = _read_entries(path)
    if entries is None:
        return False
    xml = next(data for info, data in entries if info.filename == "Document.xml")
    doc_dir = os.path.dirname(path)
    _, count = rewrite_document_xml(
        xml.decode("utf-8", "replace"), doc_dir, doc_dir, folder, folder + "~"
    )
    return count > 0


def freecad_documents(root):
    """Paths of the FreeCAD documents in root (recursively, not in hidden
    folders such as .thumbnails)."""
    for folder, folders, files in os.walk(root):
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in files:
            if Utils.is_freecad_document(name):
                yield os.path.normpath(os.path.join(folder, name))


def affected_local_documents(root, folder):
    """The local documents that are in folder or link into it: they are
    renamed or rewritten, so they must not be open in FreeCAD."""
    return [
        path
        for path in freecad_documents(root)
        if is_inside(path, folder) or links_into(path, folder)
    ]


def rename_local_folder(old_folder, new_folder, attempts=5):
    """os.rename with a few retries: Dropbox, a virus scanner or the
    Explorer may briefly hold a file in the folder."""
    for attempt in range(attempts):
        try:
            os.rename(old_folder, new_folder)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5)


# ####
# Lens
# ####


def _named(items, name):
    return next((item for item in items if item.get("name") == name), None)


def _find_or_create(wsm, parent, name):
    listing = wsm.apiClient.getDirectory(parent["_id"])
    existing = _named(listing.get("directories", []), name)
    if existing is not None:
        return {"_id": existing["_id"], "name": existing["name"]}
    created = wsm.apiClient.createDirectory(
        name, parent["_id"], parent["name"], wsm.summarizeWorkspace()
    )
    return {"_id": created["_id"], "name": name}


def move_files(api, source_id, target_id, file_ids):
    """Move files to another folder on Lens.  A file can only be in one
    folder: it is taken out of the old one first."""
    api.removeFilesFromDirectory(source_id, file_ids)
    try:
        api.addFilesToDirectory(target_id, file_ids)
    except Exception:
        try:  # put them back
            api.addFilesToDirectory(source_id, file_ids)
        except Exception as e:
            logger.error(f"Could not put files back in folder {source_id}: {e}")
        raise


def _move_contents(wsm, source_id, target, label, failures):
    api = wsm.apiClient
    try:
        source = api.getDirectory(source_id)
        existing = api.getDirectory(target["_id"])
    except Exception as e:
        failures.append((label + "/", str(e)))
        return
    taken = {f.get("custFileName") for f in existing.get("files", [])}
    file_ids = []
    for file_dict in source.get("files", []):
        name = file_dict.get("custFileName")
        if name in taken:
            failures.append(
                (f"{label}/{name}", "the folder with the new name has this file too")
            )
        else:
            file_ids.append(file_dict["_id"])
    if file_ids:
        try:
            move_files(api, source_id, target["_id"], file_ids)
        except Exception as e:
            failures.append((label + "/", f"could not move the files: {e}"))
            return
    for sub in source.get("directories", []):
        sub_label = f"{label}/{sub['name']}"
        try:
            sub_target = _find_or_create(wsm, target, sub["name"])
        except Exception as e:
            failures.append((sub_label + "/", str(e)))
            continue
        before = len(failures)
        _move_contents(wsm, sub["_id"], sub_target, sub_label, failures)
        if len(failures) == before:
            _remove_folder(api, sub["_id"], sub_label, failures)


def _remove_folder(api, folder_id, label, failures):
    try:
        api.deleteDirectory(folder_id)
    except Exception as e:
        failures.append((label + "/", f"could not remove the old folder: {e}"))


def rename_server_folder(wsm, parent, folder_id, old_name, new_name, failures):
    """Rename folder folder_id in parent on Lens (see the module docstring).

    A folder with the new name that is already there (from an interrupted
    rename) is completed.  Problems are appended to failures as (path,
    error); the old folder is only removed when everything was moved."""
    try:
        target = _find_or_create(wsm, parent, new_name)
    except Exception as e:
        failures.append((new_name + "/", f"could not create the folder: {e}"))
        return None
    _move_contents(wsm, folder_id, target, old_name, failures)
    if not failures:
        _remove_folder(wsm.apiClient, folder_id, old_name, failures)
    return target


def server_freecad_documents(api, root_directory):
    """{relative path: (file dict, folder)} of the FreeCAD documents on Lens.
    The relative path uses "/"."""
    result = {}
    pending = [(root_directory, "")]
    while pending:
        directory, relative = pending.pop()
        listing = api.getDirectory(directory["_id"])
        summary = {"_id": directory["_id"], "name": directory.get("name", "")}
        for file_dict in listing.get("files", []):
            name = file_dict.get("custFileName", "")
            if Utils.is_freecad_document(name) and file_dict.get("currentVersion"):
                path = f"{relative}/{name}" if relative else name
                result[path] = (file_dict, summary)
        for sub in listing.get("directories", []):
            path = f"{relative}/{sub['name']}" if relative else sub["name"]
            pending.append(({"_id": sub["_id"], "name": sub["name"]}, path))
    return result


# ####
# Renaming
# ####


def _sync_state(path, on_lens):
    from VersionModel import VersionModel

    if on_lens is None:
        return "untracked"
    server_date, _ = VersionModel.getVersionDateTime(on_lens[0]["currentVersion"])
    local_date = Utils.getFileUpdatedAt(path)
    if local_date == server_date:
        return "synced"
    return "local newer" if local_date > server_date else "server newer"


def fix_links(wsm, old_folder, new_folder, message, online, progress):
    """Rewrite the links into old_folder (now new_folder) in the documents of
    the workspace, locally and on Lens (see the module docstring)."""
    result = {
        "rewritten": [],  # documents with links that were rewritten
        "uploaded": [],  # ... uploaded to Lens as a new version
        "not uploaded": [],  # ... with local changes, not uploaded
        "failed": [],  # (document, error)
    }
    root = wsm.path
    api = wsm.apiClient if online else None
    server = {}
    if api is not None:
        progress("Looking for documents on Lens")
        try:
            server = server_freecad_documents(api, wsm.workspace["rootDirectory"])
        except Exception as e:
            result["failed"].append(("documents on Lens", str(e)))
    local = {
        os.path.relpath(path, root).replace("\\", "/"): path
        for path in freecad_documents(root)
    }

    rerender = []
    temp_dir = tempfile.mkdtemp(prefix="lens-rename-")
    try:
        for n, relative in enumerate(sorted(set(local) | set(server), key=str.lower)):
            path = local.get(relative) or os.path.normpath(os.path.join(root, relative))
            doc_dir_new = os.path.dirname(path)
            doc_dir_old = moved_path(doc_dir_new, new_folder, old_folder)
            folders = (doc_dir_old, doc_dir_new, old_folder, new_folder)
            on_lens = server.get(relative)
            progress(f"Checking links in {relative}")
            try:
                state = _sync_state(path, on_lens) if relative in local else None
                if state is not None and state != "server newer":
                    if not rewrite_freecad_file(path, *folders):
                        continue
                    result["rewritten"].append(relative)
                    if state == "synced":
                        file_dict, directory = on_lens
                        ids = wsm.uploadPath(
                            path, file_dict["custFileName"], directory,
                            file_dict["_id"], message,
                        )
                        result["uploaded"].append(relative)
                        rerender.append((relative, ids, file_dict["_id"]))
                    elif state == "local newer":
                        result["not uploaded"].append(relative)
                    continue
                if on_lens is None:
                    continue
                # only on Lens, or newer on Lens: fix the version on Lens
                file_dict, directory = on_lens
                temp = os.path.join(temp_dir, str(n), file_dict["custFileName"])
                os.makedirs(os.path.dirname(temp))
                api.downloadFileFromServer(
                    file_dict["currentVersion"]["uniqueFileName"], temp
                )
                if not rewrite_freecad_file(temp, *folders):
                    continue
                ids = wsm.uploadPath(
                    temp, file_dict["custFileName"], directory, file_dict["_id"],
                    message,
                )
                result["rewritten"].append(relative)
                result["uploaded"].append(relative)
                rerender.append((relative, ids, file_dict["_id"]))
            except Exception as e:  # one document must not stop the others
                logger.warn(f"Could not update the links in {relative}: {e}")
                result["failed"].append((relative, str(e)))

        # render the documents again now that they all point to the new folder
        for relative, ids, file_id in rerender:
            model_id = (ids or {}).get("modelId")
            if model_id:
                progress(f"Re-rendering {relative}")
                try:
                    api.regenerateModelObj(model_id, file_id)
                except Exception as e:
                    result["failed"].append((f"re-render {relative}", str(e)))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return result


def rename_folder(wsm, folder_name, new_name, server_folder_id, online, progress):
    """Rename folder_name (in the current folder of wsm) to new_name: on
    Lens, locally, and the links to it.

    Returns a dict with:
    - "lens failures": [(path, error)] (when not empty nothing else was done:
      try again to complete the rename),
    - "renamed on lens", "renamed locally": bool,
    - "local error": why the local folder could not be renamed,
    - the result of fix_links."""
    result = {
        "lens failures": [],
        "renamed on lens": False,
        "renamed locally": False,
        "local error": None,
        "rewritten": [],
        "uploaded": [],
        "not uploaded": [],
        "failed": [],
    }
    base = wsm.getFullPath()
    old_folder = os.path.normpath(os.path.join(base, folder_name))
    new_folder = os.path.normpath(os.path.join(base, new_name))
    shown_old = "/".join(filter(None, [wsm.subPath.replace("\\", "/"), folder_name]))
    message = f"Updated links: folder {shown_old} was renamed to {new_name}"

    if server_folder_id and online:
        progress(f"Renaming {folder_name} on Lens")
        rename_server_folder(
            wsm, wsm.currentDirectory[-1], server_folder_id, folder_name, new_name,
            result["lens failures"],
        )
        if result["lens failures"]:
            return result
        result["renamed on lens"] = True

    if os.path.isdir(old_folder):
        progress("Renaming the folder on this computer")
        try:
            rename_local_folder(old_folder, new_folder)
            result["renamed locally"] = True
        except OSError as e:
            result["local error"] = str(e)
            return result  # the links would point to a folder that isn't there

    result.update(fix_links(wsm, old_folder, new_folder, message, online, progress))
    return result
