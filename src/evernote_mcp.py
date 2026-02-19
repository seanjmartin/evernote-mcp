# Copyright (c) 2026 Sean Martin. MIT License. See LICENSE file.
"""
Evernote MCP Server — exposes Evernote operations as MCP tools.

Usage:
  # stdio mode (default, for Claude Code .mcp.json)
  python evernote_mcp.py

  # HTTP/SSE mode
  python evernote_mcp.py --http --http-port 8082

  # HTTPS mode
  python evernote_mcp.py --https --https-port 8443 --ssl-cert cert.pem --ssl-key key.pem

  # First-time auth (run once before starting the server)
  python evernote_client.py --auth
"""

import sys
import os
import logging
import argparse
import asyncio
import base64
import hashlib
import mimetypes

# ── Fix import shadowing ─────────────────────────────────────────────
_src_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(_src_dir)
sys.path = [p for p in sys.path if os.path.abspath(p) != _project_root]
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

import inspect
if not hasattr(inspect, "getargspec"):
    inspect.getargspec = inspect.getfullargspec

from typing import Dict, Any, Optional, List
from mcp.server.fastmcp import FastMCP

from evernote_client import EvernoteAPI, TOKEN_FILE, RateLimitError, RTEConflictError
from enml_converter import enml_to_markdown, markdown_to_enml
from write_queue import WriteQueue

# ── Logging ───────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ── MCP Server ────────────────────────────────────────────────────────
mcp = FastMCP("Evernote-MCP")

# Global instances (initialized in main)
api: Optional[EvernoteAPI] = None
write_queue: Optional[WriteQueue] = None


def _require_api() -> EvernoteAPI:
    """Return the API instance or raise a clear error."""
    if api is None:
        raise RuntimeError(
            "Evernote API not initialized. "
            "Run 'python src/evernote_client.py --auth' to authenticate first."
        )
    return api


def _require_queue() -> WriteQueue:
    """Return the write queue or raise a clear error."""
    if write_queue is None:
        raise RuntimeError("Write queue not initialized.")
    return write_queue


def _error(message: str, error_type: str = "ERROR", **kwargs) -> Dict[str, Any]:
    return {"success": False, "error": message, "error_type": error_type, **kwargs}


def _ok(**kwargs) -> Dict[str, Any]:
    return {"success": True, **kwargs}


def _handle_exception(e: Exception) -> Dict[str, Any]:
    """Convert known exceptions to structured error responses."""
    if isinstance(e, RateLimitError):
        return _error(
            str(e),
            error_type="RATE_LIMITED",
            retry_after_seconds=e.retry_after,
        )
    if isinstance(e, RTEConflictError):
        return _error(str(e), error_type="RTE_CONFLICT")
    return _error(str(e))


# ══════════════════════════════════════════════════════════════════════
#  Write Operation Executors
#
#  These functions contain the actual logic for each write operation.
#  They are called either immediately (when the queue is clear) or
#  by the background queue processor. They raise exceptions on failure
#  (the queue handles RateLimitError/RTEConflictError specially).
# ══════════════════════════════════════════════════════════════════════

def _exec_create_note(params: dict) -> dict:
    en = _require_api()
    title = params["title"]
    content = params.get("content", "")
    notebook = params.get("notebook", "")
    tags = params.get("tags", "")
    attachment_paths = params.get("attachment_paths", "")

    notebook_guid = None
    if notebook:
        notebook_guid = en.resolve_notebook(notebook)
        if not notebook_guid:
            raise ValueError(f"Notebook not found: {notebook}")

    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None

    resources = None
    resource_map = {}
    if attachment_paths:
        from evernote.edam.type.ttypes import Resource, Data, ResourceAttributes
        resources = []
        for path in attachment_paths.split(","):
            path = path.strip()
            if not path or not os.path.exists(path):
                continue
            with open(path, "rb") as f:
                data_bytes = f.read()
            md5 = hashlib.md5(data_bytes).digest()
            md5_hex = md5.hex()
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            filename = os.path.basename(path)

            r = Resource()
            r.mime = mime
            r.data = Data()
            r.data.body = data_bytes
            r.data.size = len(data_bytes)
            r.data.bodyHash = md5
            r.attributes = ResourceAttributes()
            r.attributes.fileName = filename
            resources.append(r)
            resource_map[md5_hex] = mime

            if mime.startswith("image/"):
                content += f"\n\n![{filename}](evernote-resource:{md5_hex})"
            else:
                content += f"\n\n[{filename}](evernote-resource:{md5_hex})"

    enml = markdown_to_enml(content, resource_map=resource_map)
    result = en.create_note(
        title=title,
        content_enml=enml,
        notebook_guid=notebook_guid,
        tag_names=tag_list,
        resources=resources,
    )
    return _ok(note=result)


def _exec_update_note(params: dict) -> dict:
    en = _require_api()
    guid = params["guid"]
    title = params.get("title", "")
    content = params.get("content", "")
    tags = params.get("tags", "")
    notebook = params.get("notebook", "")
    created = params.get("created", "")
    reminder_time = params.get("reminder_time", "")
    author = params.get("author", "")
    source_url = params.get("source_url", "")
    latitude = params.get("latitude")
    longitude = params.get("longitude")
    attachment_paths = params.get("attachment_paths", "")

    notebook_guid = None
    if notebook:
        notebook_guid = en.resolve_notebook(notebook)
        if not notebook_guid:
            raise ValueError(f"Notebook not found: {notebook}")

    tag_list = None
    if tags:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]

    # Metadata-only path (1 API call, avoids RTE conflicts)
    if not content and not attachment_paths:
        result = en.update_note_metadata(
            guid=guid,
            title=title or None,
            tag_names=tag_list,
            notebook_guid=notebook_guid,
            created=created or None,
            reminder_time=reminder_time or None,
            author=author or None,
            source_url=source_url or None,
            latitude=latitude,
            longitude=longitude,
        )
        return _ok(note=result, update_type="metadata_only")

    # Full content update path (2 API calls: get + update)
    content_enml = None
    resources = None
    resource_map = {}
    if attachment_paths:
        from evernote.edam.type.ttypes import Resource, Data, ResourceAttributes
        resources = []
        for path in attachment_paths.split(","):
            path = path.strip()
            if not path or not os.path.exists(path):
                continue
            with open(path, "rb") as f:
                data_bytes = f.read()
            md5 = hashlib.md5(data_bytes).digest()
            md5_hex = md5.hex()
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            filename = os.path.basename(path)

            r = Resource()
            r.mime = mime
            r.data = Data()
            r.data.body = data_bytes
            r.data.size = len(data_bytes)
            r.data.bodyHash = md5
            r.attributes = ResourceAttributes()
            r.attributes.fileName = filename
            resources.append(r)
            resource_map[md5_hex] = mime

            if content is None:
                content = ""
            if mime.startswith("image/"):
                content += f"\n\n![{filename}](evernote-resource:{md5_hex})"
            else:
                content += f"\n\n[{filename}](evernote-resource:{md5_hex})"

    if content:
        content_enml = markdown_to_enml(content, resource_map=resource_map)

    result = en.update_note(
        guid=guid,
        title=title or None,
        content_enml=content_enml,
        tag_names=tag_list,
        notebook_guid=notebook_guid,
        created=created or None,
        reminder_time=reminder_time or None,
        author=author or None,
        source_url=source_url or None,
        latitude=latitude,
        longitude=longitude,
        resources=resources,
    )
    return _ok(note=result, update_type="full_content")


def _exec_delete_note(params: dict) -> dict:
    en = _require_api()
    result = en.delete_note(params["guid"])
    return _ok(**result, message="Note moved to trash (recoverable for 30 days)")


def _exec_manage_tags(params: dict) -> dict:
    en = _require_api()
    action = params["action"]
    name = params.get("name", "")
    guid = params.get("guid", "")
    new_name = params.get("new_name", "")
    parent = params.get("parent", "")

    if action == "create":
        if not name:
            raise ValueError("Tag name is required for create")
        parent_guid = None
        if parent:
            parent_guid = en.resolve_tag(parent)
            if not parent_guid:
                raise ValueError(f"Parent tag not found: {parent}")
        result = en.create_tag(name, parent_guid)
        return _ok(tag=result, message=f"Tag '{name}' created")

    elif action == "rename":
        tag_guid = guid or (en.resolve_tag(name) if name else None)
        if not tag_guid:
            raise ValueError("Tag not found — provide guid or name")
        if not new_name:
            raise ValueError("new_name is required for rename")
        result = en.update_tag(tag_guid, name=new_name)
        return _ok(tag=result, message=f"Tag renamed to '{new_name}'")

    elif action == "delete":
        tag_guid = guid or (en.resolve_tag(name) if name else None)
        if not tag_guid:
            raise ValueError("Tag not found — provide guid or name")
        en.expunge_tag(tag_guid)
        return _ok(message="Tag deleted permanently")

    else:
        raise ValueError(
            f"Unknown action: {action}. Use 'create', 'rename', or 'delete'."
        )


def _exec_add_attachment(params: dict) -> dict:
    en = _require_api()
    note_guid = params["note_guid"]
    file_path = params.get("file_path", "")
    data_base64 = params.get("data_base64", "")
    filename = params.get("filename", "")
    mime_type = params.get("mime_type", "")

    if file_path:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")
        with open(file_path, "rb") as f:
            data_bytes = f.read()
        mime = mime_type or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        fname = filename or os.path.basename(file_path)
    elif data_base64:
        if not filename or not mime_type:
            raise ValueError("filename and mime_type are required with data_base64")
        data_bytes = base64.b64decode(data_base64)
        mime = mime_type
        fname = filename
    else:
        raise ValueError(
            "Provide either file_path or data_base64 + filename + mime_type"
        )

    result = en.add_resource(note_guid, data_bytes, mime, fname)
    return _ok(resource=result)


def _exec_copy_note(params: dict) -> dict:
    en = _require_api()
    guid = params["guid"]
    notebook = params.get("notebook", "")

    notebook_guid = None
    if notebook:
        notebook_guid = en.resolve_notebook(notebook)
        if not notebook_guid:
            raise ValueError(f"Notebook not found: {notebook}")

    result = en.copy_note(guid, to_notebook_guid=notebook_guid)
    return _ok(note=result, message="Note copied successfully")


def _exec_manage_notebooks(params: dict) -> dict:
    en = _require_api()
    action = params["action"]
    name = params.get("name", "")
    guid = params.get("guid", "")
    new_name = params.get("new_name", "")
    stack = params.get("stack", "")

    if action == "create":
        if not name:
            raise ValueError("Notebook name is required for create")
        result = en.create_notebook(name, stack=stack or None)
        return _ok(notebook=result, message=f"Notebook '{name}' created")

    elif action == "update":
        nb_guid = guid or (en.resolve_notebook(name) if name else None)
        if not nb_guid:
            raise ValueError("Notebook not found — provide guid or name")
        result = en.update_notebook(
            nb_guid,
            name=new_name or None,
            stack=stack if stack != "" else None,
        )
        return _ok(notebook=result, message="Notebook updated")

    elif action == "get_default":
        result = en.get_default_notebook()
        return _ok(notebook=result)

    else:
        raise ValueError(
            f"Unknown action: {action}. Use 'create', 'update', or 'get_default'."
        )


# ── Executor dispatch ────────────────────────────────────────────────

_EXECUTORS = {
    "create_note": _exec_create_note,
    "copy_note": _exec_copy_note,
    "update_note": _exec_update_note,
    "delete_note": _exec_delete_note,
    "manage_tags": _exec_manage_tags,
    "manage_notebooks": _exec_manage_notebooks,
    "add_attachment": _exec_add_attachment,
}


def _execute_job(operation: str, params: dict) -> dict:
    """Dispatch a queued job to the appropriate executor."""
    executor = _EXECUTORS.get(operation)
    if not executor:
        raise ValueError(f"Unknown operation: {operation}")
    return executor(params)


# ══════════════════════════════════════════════════════════════════════
#  Tools — Read Operations (direct, no queue)
# ══════════════════════════════════════════════════════════════════════

@mcp.tool()
def list_notebooks() -> Dict[str, Any]:
    """List all Evernote notebooks with name, GUID, stack, and default flag."""
    try:
        en = _require_api()
        notebooks = en.list_notebooks()
        return _ok(notebooks=notebooks, count=len(notebooks))
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def list_tags() -> Dict[str, Any]:
    """List all Evernote tags with name, GUID, parent hierarchy, and path."""
    try:
        en = _require_api()
        tags = en.list_tags()
        return _ok(tags=tags, count=len(tags))
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def search_notes(
    query: str = "",
    notebook: str = "",
    max_results: int = 25,
    offset: int = 0,
    counts_only: bool = False,
) -> Dict[str, Any]:
    """Search notes using Evernote search grammar.

    The query supports: notebook:"name", tag:tagname, intitle:text,
    created:YYYYMMDD, updated:YYYYMMDD, resource:mime/type,
    source:app, todo:true/false, encryption:, wildcards (*),
    boolean (any:, -term), exact phrases ("...").

    Args:
        query: Search query string (Evernote search grammar).
        notebook: Optional notebook name or GUID to scope the search.
        max_results: Maximum notes to return (default 25).
        offset: Pagination offset.
        counts_only: If True, return note counts per notebook/tag instead of note list.
    """
    try:
        en = _require_api()
        notebook_guid = None
        if notebook:
            notebook_guid = en.resolve_notebook(notebook)
            if not notebook_guid:
                return _error(f"Notebook not found: {notebook}", "NOT_FOUND")

        if counts_only:
            counts = en.find_note_counts(
                query=query,
                notebook_guid=notebook_guid,
            )
            return _ok(**counts)

        results = en.search_notes(
            query=query,
            notebook_guid=notebook_guid,
            max_results=max_results,
            offset=offset,
        )
        return _ok(**results)
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def get_note(
    guid: str,
    include_content: bool = True,
    passphrase: str = "",
    list_versions: bool = False,
    version: int = 0,
    find_related: bool = False,
) -> Dict[str, Any]:
    """Read a specific note by GUID. Returns content as Markdown.

    Args:
        guid: The note's GUID (from search_notes results).
        include_content: Whether to include note content (default True).
        passphrase: Optional passphrase to decrypt en-crypt blocks inline.
        list_versions: If True, return version history instead of content (premium).
        version: If > 0, return this specific version's content (premium).
            Use list_versions=True first to get available version numbers.
        find_related: If True, include related notes and tags in response.
    """
    try:
        en = _require_api()

        # Version history mode
        if list_versions:
            versions = en.list_note_versions(guid)
            return _ok(guid=guid, versions=versions)

        # Specific version mode
        if version > 0:
            note = en.get_note_version(guid, version)
            content_markdown = None
            if note.get("content_enml"):
                content_markdown = enml_to_markdown(
                    note["content_enml"],
                    resources=note.get("resources"),
                    passphrase=passphrase or None,
                )
            result = {
                "guid": note["guid"],
                "title": note["title"],
                "content_markdown": content_markdown,
                "updated": note["updated"],
                "updateSequenceNum": note["updateSequenceNum"],
                "resources": note["resources"],
            }
            return _ok(note=result, version=version)

        # Standard get_note
        note = en.get_note(guid, with_content=include_content)

        content_markdown = None
        if include_content and note.get("content_enml"):
            content_markdown = enml_to_markdown(
                note["content_enml"],
                resources=note.get("resources"),
                passphrase=passphrase or None,
            )

        result = {
            "guid": note["guid"],
            "title": note["title"],
            "content_markdown": content_markdown,
            "notebookGuid": note["notebookGuid"],
            "notebookName": note["notebookName"],
            "tags": note["tags"],
            "created": note["created"],
            "updated": note["updated"],
            "attributes": note["attributes"],
            "resources": note["resources"],
        }

        if find_related:
            related = en.find_related(guid)
            result["related"] = related

        return _ok(note=result)
    except Exception as e:
        return _handle_exception(e)


# ══════════════════════════════════════════════════════════════════════
#  Tools — Write Operations (through paced queue)
# ══════════════════════════════════════════════════════════════════════

@mcp.tool()
def create_note(
    title: str,
    content: str = "",
    notebook: str = "",
    tags: str = "",
    attachment_paths: str = "",
    copy_from_guid: str = "",
) -> Dict[str, Any]:
    """Create a new Evernote note from Markdown content.

    Args:
        title: Note title.
        content: Note body in Markdown.
        notebook: Notebook name or GUID (uses default if empty).
        tags: Comma-separated tag names (auto-created if they don't exist).
        attachment_paths: Comma-separated file paths to attach.
        copy_from_guid: If provided, clone this note instead of creating from content.
            When cloning, title/content/tags params are ignored. Notebook can override destination.
    """
    try:
        q = _require_queue()

        if copy_from_guid:
            return q.submit("copy_note", {
                "guid": copy_from_guid,
                "notebook": notebook,
            })

        return q.submit("create_note", {
            "title": title,
            "content": content,
            "notebook": notebook,
            "tags": tags,
            "attachment_paths": attachment_paths,
        })
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def update_note(
    guid: str,
    title: str = "",
    content: str = "",
    tags: str = "",
    notebook: str = "",
    created: str = "",
    reminder_time: str = "",
    author: str = "",
    source_url: str = "",
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    attachment_paths: str = "",
) -> Dict[str, Any]:
    """Update an existing note. Only provided (non-empty) fields are changed.

    Automatically uses a lightweight metadata-only path when content is not
    being changed (saves API calls and avoids RTE conflicts). When content
    or attachments are provided, uses the full update path (2 API calls).

    Args:
        guid: Note GUID (required).
        title: New title (empty = keep current).
        content: New content in Markdown (empty = keep current).
        tags: Comma-separated tag names, replaces all tags (empty = keep current).
        notebook: Move to this notebook name or GUID (empty = keep current).
        created: Override created date (ISO or YYYYMMDD format).
        reminder_time: Set reminder (ISO or YYYYMMDD format).
        author: Set author attribute.
        source_url: Set source URL attribute.
        latitude: Set latitude (float).
        longitude: Set longitude (float).
        attachment_paths: Comma-separated file paths to attach.
    """
    try:
        q = _require_queue()
        return q.submit("update_note", {
            "guid": guid,
            "title": title,
            "content": content,
            "tags": tags,
            "notebook": notebook,
            "created": created,
            "reminder_time": reminder_time,
            "author": author,
            "source_url": source_url,
            "latitude": latitude,
            "longitude": longitude,
            "attachment_paths": attachment_paths,
        })
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def delete_note(guid: str) -> Dict[str, Any]:
    """Move a note to trash (recoverable for 30 days).

    Args:
        guid: The note's GUID.
    """
    try:
        q = _require_queue()
        return q.submit("delete_note", {"guid": guid})
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def manage_tags(
    action: str,
    name: str = "",
    guid: str = "",
    new_name: str = "",
    parent: str = "",
) -> Dict[str, Any]:
    """Create, rename, or delete tags.

    Args:
        action: One of 'create', 'rename', 'delete'.
        name: Tag name (for create, or to look up for rename/delete).
        guid: Tag GUID (alternative to name for rename/delete).
        new_name: New name (for rename action).
        parent: Parent tag name or GUID (for create action).
    """
    try:
        q = _require_queue()
        return q.submit("manage_tags", {
            "action": action,
            "name": name,
            "guid": guid,
            "new_name": new_name,
            "parent": parent,
        })
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def get_attachment(
    resource_guid: str = "",
    note_guid: str = "",
    resource_hash: str = "",
    include_data: bool = False,
    include_recognition: bool = False,
) -> Dict[str, Any]:
    """Retrieve resource/attachment metadata and optionally its data.

    Identify by EITHER resource_guid OR (note_guid + resource_hash).

    Args:
        resource_guid: Direct resource GUID.
        note_guid: Note GUID (used with resource_hash).
        resource_hash: MD5 hex hash of the resource (used with note_guid).
        include_data: If True, include base64-encoded file data (can be large).
        include_recognition: If True, include OCR/recognition text data.
    """
    try:
        en = _require_api()
        result = en.get_resource(
            resource_guid=resource_guid or None,
            note_guid=note_guid or None,
            resource_hash=resource_hash or None,
            with_data=include_data,
        )

        if include_recognition:
            reco_guid = resource_guid or result.get("guid")
            if reco_guid:
                recognition = en.get_resource_recognition(reco_guid)
                result["recognition"] = recognition

        return _ok(resource=result)
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def add_attachment(
    note_guid: str,
    file_path: str = "",
    data_base64: str = "",
    filename: str = "",
    mime_type: str = "",
) -> Dict[str, Any]:
    """Attach a file to an existing note.

    Provide EITHER file_path (local file) OR data_base64 + filename + mime_type.

    Args:
        note_guid: GUID of the note to attach to.
        file_path: Path to a local file to attach.
        data_base64: Base64-encoded file data (alternative to file_path).
        filename: Filename for the attachment (required with data_base64).
        mime_type: MIME type (required with data_base64, e.g. 'image/png').
    """
    try:
        q = _require_queue()
        return q.submit("add_attachment", {
            "note_guid": note_guid,
            "file_path": file_path,
            "data_base64": data_base64,
            "filename": filename,
            "mime_type": mime_type,
        })
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def manage_notebooks(
    action: str,
    name: str = "",
    guid: str = "",
    new_name: str = "",
    stack: str = "",
) -> Dict[str, Any]:
    """Create, update, or get the default notebook.

    Args:
        action: One of 'create', 'update', 'get_default'.
        name: Notebook name (for create, or to look up for update).
        guid: Notebook GUID (alternative to name for update).
        new_name: New name (for update action).
        stack: Stack name (for create/update). Empty = no change on update.
    """
    try:
        if action == "get_default":
            # Read operation — execute directly, no queue
            en = _require_api()
            result = en.get_default_notebook()
            return _ok(notebook=result)

        q = _require_queue()
        return q.submit("manage_notebooks", {
            "action": action,
            "name": name,
            "guid": guid,
            "new_name": new_name,
            "stack": stack,
        })
    except Exception as e:
        return _handle_exception(e)


@mcp.tool()
def get_user_info() -> Dict[str, Any]:
    """Get user account information, premium status, upload quota, and sync state.

    Returns username, email, premium status, upload limits, and sync info.
    """
    try:
        en = _require_api()
        info = en.get_user_info()
        return _ok(**info)
    except Exception as e:
        return _handle_exception(e)


# ══════════════════════════════════════════════════════════════════════
#  Tools — Queue Management
# ══════════════════════════════════════════════════════════════════════

@mcp.tool()
def check_queue(
    job_id: str = "",
    status: str = "",
    clear_completed: bool = False,
) -> Dict[str, Any]:
    """Check status of queued write operations.

    Write operations (create, update, delete, tags, attachments) are
    paced through a queue to respect Evernote's rate limits. Use this
    tool to check on pending, completed, or failed operations.

    Args:
        job_id: Check a specific job by ID (empty = show all).
        status: Filter by status: pending, processing, completed, failed.
        clear_completed: If True, remove all completed/failed jobs from history.
    """
    try:
        q = _require_queue()
        if clear_completed:
            removed = q.clear_completed()
            return _ok(message=f"Cleared {removed} completed/failed jobs")
        return _ok(**q.get_jobs(job_id=job_id, status=status))
    except Exception as e:
        return _handle_exception(e)


# ══════════════════════════════════════════════════════════════════════
#  Multi-transport entry point
# ══════════════════════════════════════════════════════════════════════

def main():
    global api, write_queue

    parser = argparse.ArgumentParser(
        description="Evernote MCP Server — multi-transport support",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # stdio mode (default, for Claude Code)
  python evernote_mcp.py

  # HTTP/SSE mode
  python evernote_mcp.py --http --http-port 8082

  # HTTPS mode
  python evernote_mcp.py --https --https-port 8443 \\
    --ssl-cert cert.pem --ssl-key key.pem

  # HTTP + HTTPS together
  python evernote_mcp.py --http --https \\
    --http-port 8082 --https-port 8443 \\
    --ssl-cert cert.pem --ssl-key key.pem
        """,
    )

    # Transport selection
    parser.add_argument("--stdio", action="store_true",
                        help="Enable stdio transport (default if no transports specified)")
    parser.add_argument("--http", "--sse", action="store_true",
                        help="Enable HTTP/SSE server")
    parser.add_argument("--https", action="store_true",
                        help="Enable HTTPS/SSE server (requires --ssl-cert and --ssl-key)")

    # HTTP configuration
    parser.add_argument("--http-port", type=int, default=8082,
                        help="HTTP server port (default: 8082)")
    parser.add_argument("--http-host", type=str, default="127.0.0.1",
                        help="HTTP server host (default: 127.0.0.1)")

    # HTTPS configuration
    parser.add_argument("--https-port", type=int, default=8443,
                        help="HTTPS server port (default: 8443)")
    parser.add_argument("--https-host", type=str, default="127.0.0.1",
                        help="HTTPS server host (default: 127.0.0.1)")
    parser.add_argument("--ssl-cert", type=str, default=None,
                        help="Path to SSL certificate file")
    parser.add_argument("--ssl-key", type=str, default=None,
                        help="Path to SSL private key file")

    # Token file override
    parser.add_argument("--token-file", type=str, default=TOKEN_FILE,
                        help=f"Path to token file (default: {TOKEN_FILE})")

    # Queue configuration
    parser.add_argument("--queue-pace", type=int,
                        default=int(os.getenv("EVERNOTE_QUEUE_PACE_SECONDS", "10")),
                        help="Seconds between queued write operations (default: 10)")

    args = parser.parse_args()

    # Initialize Evernote API
    try:
        api = EvernoteAPI(token_file=args.token_file)
        info = api.test_connection()
        logger.info(
            "Connected to Evernote as %s (%d notebooks)",
            info["username"], info["notebookCount"],
        )
    except Exception as e:
        logger.error("Failed to connect to Evernote: %s", e)
        logger.error("Run 'python src/evernote_client.py --auth' to authenticate.")
        sys.exit(1)

    # Initialize write queue
    queue_file = os.path.join(os.path.dirname(args.token_file), ".evernote-queue.json")
    write_queue = WriteQueue(queue_file, pace_seconds=args.queue_pace)
    write_queue.set_executor(_execute_job)
    write_queue.start()

    # Determine transports
    stdio_enabled = args.stdio or (not args.http and not args.https)
    http_enabled = args.http
    https_enabled = args.https

    # stdio-only mode (simple, blocking)
    if stdio_enabled and not http_enabled and not https_enabled:
        logger.info("Starting Evernote MCP server (stdio)")
        try:
            mcp.run(transport="stdio")
        finally:
            write_queue.stop()
        return

    # HTTP/HTTPS mode (async with uvicorn)
    import uvicorn

    async def run_servers():
        tasks = []

        if http_enabled:
            app = mcp.sse_app()
            config = uvicorn.Config(
                app,
                host=args.http_host,
                port=args.http_port,
                log_level="info",
                timeout_graceful_shutdown=10,
            )
            server = uvicorn.Server(config)
            logger.info("Enabling HTTP/SSE on %s:%d", args.http_host, args.http_port)
            tasks.append(asyncio.create_task(server.serve()))

        if https_enabled:
            if not args.ssl_cert or not args.ssl_key:
                logger.error("HTTPS requires --ssl-cert and --ssl-key")
                return
            if not os.path.exists(args.ssl_cert):
                logger.error("SSL cert not found: %s", args.ssl_cert)
                return
            if not os.path.exists(args.ssl_key):
                logger.error("SSL key not found: %s", args.ssl_key)
                return

            app = mcp.sse_app()
            config = uvicorn.Config(
                app,
                host=args.https_host,
                port=args.https_port,
                log_level="info",
                timeout_graceful_shutdown=10,
                ssl_keyfile=args.ssl_key,
                ssl_certfile=args.ssl_cert,
            )
            server = uvicorn.Server(config)
            logger.info(
                "Enabling HTTPS/SSE on %s:%d", args.https_host, args.https_port
            )
            tasks.append(asyncio.create_task(server.serve()))

        if not tasks:
            logger.error("No transports enabled!")
            return

        if stdio_enabled:
            logger.warning(
                "stdio cannot run concurrently with HTTP/HTTPS — "
                "using network transports only"
            )

        logger.info("Press Ctrl+C to stop")
        try:
            await asyncio.gather(*tasks)
        except KeyboardInterrupt:
            logger.info("Shutting down...")

    try:
        asyncio.run(run_servers())
    finally:
        write_queue.stop()


if __name__ == "__main__":
    main()
