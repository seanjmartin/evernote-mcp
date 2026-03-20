# Copyright (c) 2026 Sean Martin. MIT License. See LICENSE file.
"""
Evernote SDK wrapper — authentication, rate limiting, and all API calls.

Usage:
    # Interactive OAuth (run once to get a token)
    python evernote_client.py --auth

    # Quick connection test
    python evernote_client.py --test

As a module, import EvernoteAPI for use by the MCP server.
"""

import sys
import os
import logging

# ── Fix import shadowing ─────────────────────────────────────────────
# Remove the project root (which contains evernote.py) from sys.path
# so the evernote3 SDK package can be imported.
_src_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(_src_dir)
sys.path = [p for p in sys.path if os.path.abspath(p) != _project_root]

import inspect
if not hasattr(inspect, "getargspec"):
    inspect.getargspec = inspect.getfullargspec

from evernote.api.client import EvernoteClient
from evernote.edam.notestore.ttypes import (
    NoteFilter, NotesMetadataResultSpec,
    RelatedQuery, RelatedResultSpec,
)
from evernote.edam.type.ttypes import Note, Notebook, Tag, Resource, Data, NoteAttributes
from evernote.edam.error.ttypes import (
    EDAMSystemException, EDAMErrorCode,
    EDAMUserException, EDAMNotFoundException,
)

import json
import time
import random
import hashlib
import xml.etree.ElementTree as ET
import mimetypes
import datetime
import webbrowser
import http.server
import socketserver
import threading
import urllib.parse

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────
CONSUMER_KEY = os.getenv("EVERNOTE_CONSUMER_KEY", "mcpserver-6972")
CONSUMER_SECRET = os.getenv(
    "EVERNOTE_CONSUMER_SECRET",
    "3149cca40e5c480c9ac10257ba2208b153b6dc833f221e68228ac1aa",
)
SANDBOX = os.getenv("EVERNOTE_SANDBOX", "false").lower() == "true"
DEFAULT_TOKEN_FILE = os.path.join(_project_root, ".evernote-token.json")
TOKEN_FILE = os.getenv("EVERNOTE_TOKEN_FILE", DEFAULT_TOKEN_FILE)
CALLBACK_PORT = 8080

INITIAL_BACKOFF = 2
MAX_BACKOFF = 60
MAX_RETRIES = 3

# RTE error message substring — indicates note is open in an Evernote client
_RTE_ROOM_ERROR = "RTE room has already been open"

# Threshold (seconds) to distinguish real rate limits from RTE-induced ones.
#
# Since Evernote's Real-Time Editing (RTE/CRDT) migration in May 2023, the API
# sometimes returns RATE_LIMIT_REACHED (errorCode=19) with unusually short
# rateLimitDuration values (~60s) when a note is open in an Evernote client.
# These are NOT real quota exhaustion — they're the RTE system telling us to
# back off because the note is being actively edited via CRDTs internally.
#
# Real rate limits from quota exhaustion use much longer durations, typically
# 900-3600 seconds (15-60 minutes). We use this threshold to tell them apart:
#   - rateLimitDuration < threshold  → likely RTE conflict → raise RTEConflictError
#   - rateLimitDuration >= threshold → real quota limit    → raise RateLimitError
_RTE_FAKE_RATELIMIT_THRESHOLD = 300  # 5 minutes


# ── Custom exceptions ────────────────────────────────────────────────
class RateLimitError(Exception):
    """Raised when Evernote rate limit is hit. Contains retry_after_seconds."""
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        minutes = retry_after // 60
        seconds = retry_after % 60
        super().__init__(
            f"Evernote rate limit reached. Try again in {minutes}m {seconds}s."
        )


class RTEConflictError(Exception):
    """Raised when a note is open in an Evernote client with Real-Time Editing."""
    def __init__(self, guid: str = ""):
        self.guid = guid
        super().__init__(
            "This note is currently open in an Evernote client (Real-Time Editing active). "
            "Navigate away from the open note before closing Evernote, then try again. "
            "Note: Evernote holds a lock on the last viewed note even after the app is closed."
        )


# ── Rate-limited API call ────────────────────────────────────────────
def api_call(func, *args, **kwargs):
    """Execute an API call with retry for transient errors.

    Rate limiting: Instead of retrying (which burns more quota), we raise
    RateLimitError with the server's suggested wait time so the caller can
    decide what to do.

    RTE conflicts: Detected and raised as RTEConflictError with a clear
    message about closing the note in the Evernote client.

    Transient errors: Retried with exponential backoff up to MAX_RETRIES.
    """
    backoff = INITIAL_BACKOFF
    for attempt in range(MAX_RETRIES):
        try:
            return func(*args, **kwargs)
        except EDAMSystemException as e:
            if e.errorCode == EDAMErrorCode.RATE_LIMIT_REACHED:
                wait = e.rateLimitDuration if e.rateLimitDuration else 300
                func_name = getattr(func, '__name__', str(func))

                # Short-duration "rate limits" are typically RTE conflicts in
                # disguise — see _RTE_FAKE_RATELIMIT_THRESHOLD comment above.
                if wait < _RTE_FAKE_RATELIMIT_THRESHOLD:
                    logger.warning(
                        "RTE conflict (disguised as rate limit) on %s — "
                        "rateLimitDuration=%ss is below %ss threshold. "
                        "Note is likely open in Evernote client.",
                        func_name, wait, _RTE_FAKE_RATELIMIT_THRESHOLD,
                    )
                    raise RTEConflictError()

                logger.warning(
                    "RATE_LIMIT on %s — errorCode=%s, rateLimitDuration=%s, message=%s",
                    func_name, e.errorCode, e.rateLimitDuration, e.message,
                )
                raise RateLimitError(wait)
            else:
                func_name = getattr(func, '__name__', str(func))
                logger.error(
                    "EDAMSystemException on %s — errorCode=%s, message=%s",
                    func_name, e.errorCode, e.message,
                )
                raise
        except (EDAMUserException, EDAMNotFoundException) as e:
            msg = str(e)
            if _RTE_ROOM_ERROR in msg:
                logger.warning("RTE conflict detected: %s", msg)
                raise RTEConflictError()
            raise
        except Exception as e:
            # Retry on transient network/Thrift errors
            if attempt < MAX_RETRIES - 1:
                wait = backoff + random.uniform(0.5, 1.5)
                logger.warning(
                    "Transient error: %s — retrying in %.1fs (attempt %d/%d)",
                    e, wait, attempt + 1, MAX_RETRIES,
                )
                time.sleep(wait)
                backoff = min(backoff * 2, MAX_BACKOFF)
            else:
                raise


# ── Token persistence ────────────────────────────────────────────────
def load_token(token_file: str = TOKEN_FILE) -> dict | None:
    if not os.path.exists(token_file):
        return None
    with open(token_file) as f:
        data = json.load(f)
    expires = data.get("expires", 0)
    if expires and time.time() * 1000 > expires:
        return None
    return data


def save_token(token_data: dict, token_file: str = TOKEN_FILE):
    with open(token_file, "w") as f:
        json.dump(token_data, f, indent=2)


# ── OAuth callback server ────────────────────────────────────────────
class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        query = urllib.parse.urlparse(self.path).query
        params = dict(urllib.parse.parse_qsl(query))
        if "oauth_verifier" in params:
            self.server.oauth_verifier = params["oauth_verifier"]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<h2>Authentication successful!</h2>"
                b"<p>You can close this tab and return to the terminal.</p>"
            )
        else:
            self.send_response(400)
            self.end_headers()

    def log_message(self, format, *args):
        pass


def authenticate_interactive(token_file: str = TOKEN_FILE) -> str:
    """Run the full OAuth 1.0a flow interactively. Returns access token."""
    saved = load_token(token_file)
    if saved:
        print("Using saved access token.")
        return saved["access_token"]

    print("Starting OAuth flow...")
    server = socketserver.TCPServer(("localhost", CALLBACK_PORT), _CallbackHandler)
    server.oauth_verifier = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    callback_url = f"http://localhost:{CALLBACK_PORT}"
    client = EvernoteClient(
        consumer_key=CONSUMER_KEY,
        consumer_secret=CONSUMER_SECRET,
        sandbox=SANDBOX,
    )

    request_token = client.get_request_token(callback_url)
    authorize_url = client.get_authorize_url(request_token)

    print(f"\nOpening browser for authorization...")
    print(f"URL: {authorize_url}\n")
    webbrowser.open(authorize_url)

    print("Waiting for you to authorize in the browser (up to 5 minutes)...")
    deadline = time.time() + 300
    while server.oauth_verifier is None and time.time() < deadline:
        time.sleep(0.5)

    server.shutdown()

    if not server.oauth_verifier:
        print("Timed out waiting for authorization.")
        server.oauth_verifier = input("Enter the oauth_verifier manually: ").strip()

    access_token = client.get_access_token(
        request_token["oauth_token"],
        request_token["oauth_token_secret"],
        server.oauth_verifier,
    )

    save_token(
        {
            "access_token": access_token,
            "created": int(time.time() * 1000),
            "expires": int(time.time() * 1000) + 365 * 24 * 3600 * 1000,
        },
        token_file,
    )
    print(f"Token saved to {token_file}")
    return access_token


# ── Timestamp helpers ─────────────────────────────────────────────────
def _ts_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.datetime.fromtimestamp(ms / 1000).isoformat()


def _parse_date_to_ms(date_str: str) -> int:
    """Parse a date string (ISO or YYYYMMDD) to Unix milliseconds."""
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
        try:
            dt = datetime.datetime.strptime(date_str, fmt)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse date: {date_str}")


# ══════════════════════════════════════════════════════════════════════
#  EvernoteAPI — the main wrapper class
# ══════════════════════════════════════════════════════════════════════

class EvernoteAPI:
    """Wraps the Evernote SDK behind plain-dict returns and rate limiting."""

    def __init__(self, token_file: str = TOKEN_FILE):
        token_data = load_token(token_file)
        if not token_data:
            raise RuntimeError(
                "No valid Evernote token found. "
                "Run 'python src/evernote_client.py --auth' to authenticate."
            )
        self._token = token_data["access_token"]
        self._client = EvernoteClient(token=self._token, sandbox=SANDBOX)
        self._note_store = self._client.get_note_store()
        self._user_store = self._client.get_user_store()

        # Caches (populated lazily)
        self._notebooks: list[dict] | None = None
        self._tags: list[dict] | None = None
        self._nb_guid_to_name: dict[str, str] = {}
        self._nb_name_to_guid: dict[str, str] = {}
        self._tag_guid_to_name: dict[str, str] = {}

    # ── Cache helpers ─────────────────────────────────────────────────

    def _ensure_notebook_cache(self):
        if self._notebooks is None:
            self.list_notebooks()

    def _ensure_tag_cache(self):
        if self._tags is None:
            self.list_tags()

    def resolve_notebook(self, name_or_guid: str) -> str | None:
        """Resolve a notebook name or GUID to a GUID. Returns None if not found."""
        self._ensure_notebook_cache()
        if name_or_guid in self._nb_guid_to_name:
            return name_or_guid
        return self._nb_name_to_guid.get(name_or_guid.lower())

    def resolve_tag(self, name_or_guid: str) -> str | None:
        """Resolve a tag name or GUID to a GUID."""
        self._ensure_tag_cache()
        if name_or_guid in self._tag_guid_to_name:
            return name_or_guid
        for tag in self._tags:
            if tag["name"].lower() == name_or_guid.lower():
                return tag["guid"]
        return None

    def notebook_name(self, guid: str) -> str:
        self._ensure_notebook_cache()
        return self._nb_guid_to_name.get(guid, guid)

    def tag_names_for_guids(self, guids: list[str] | None) -> list[str]:
        if not guids:
            return []
        self._ensure_tag_cache()
        return [self._tag_guid_to_name.get(g, g) for g in guids]

    # ── Notebooks ─────────────────────────────────────────────────────

    def list_notebooks(self) -> list[dict]:
        raw = api_call(self._note_store.listNotebooks)
        notebooks = []
        self._nb_guid_to_name = {}
        self._nb_name_to_guid = {}
        for nb in raw:
            d = {
                "guid": nb.guid,
                "name": nb.name,
                "stack": nb.stack,
                "defaultNotebook": nb.defaultNotebook or False,
                "created": _ts_to_iso(nb.serviceCreated),
                "updated": _ts_to_iso(nb.serviceUpdated),
            }
            notebooks.append(d)
            self._nb_guid_to_name[nb.guid] = nb.name
            self._nb_name_to_guid[nb.name.lower()] = nb.guid
        self._notebooks = notebooks
        return notebooks

    def create_notebook(self, name: str, stack: str | None = None) -> dict:
        """Create a new notebook."""
        nb = Notebook(name=name)
        if stack:
            nb.stack = stack
        result = api_call(self._note_store.createNotebook, nb)
        # Invalidate cache so next resolve picks up the new notebook
        self._notebooks = None
        self._nb_guid_to_name = {}
        self._nb_name_to_guid = {}
        return {
            "guid": result.guid,
            "name": result.name,
            "stack": result.stack,
            "defaultNotebook": result.defaultNotebook or False,
        }

    def update_notebook(
        self, guid: str, name: str | None = None, stack: str | None = None
    ) -> dict:
        """Update a notebook (rename or change stack)."""
        nb = api_call(self._note_store.getNotebook, guid)
        if name:
            nb.name = name
        if stack is not None:
            nb.stack = stack if stack else None  # empty string clears stack
        api_call(self._note_store.updateNotebook, nb)
        # Invalidate cache
        self._notebooks = None
        self._nb_guid_to_name = {}
        self._nb_name_to_guid = {}
        return {
            "guid": nb.guid,
            "name": nb.name,
            "stack": nb.stack,
        }

    def get_default_notebook(self) -> dict:
        """Get the default notebook."""
        nb = api_call(self._note_store.getDefaultNotebook)
        return {
            "guid": nb.guid,
            "name": nb.name,
            "stack": nb.stack,
            "defaultNotebook": True,
        }

    # ── Tags ──────────────────────────────────────────────────────────

    def list_tags(self) -> list[dict]:
        raw = api_call(self._note_store.listTags)
        guid_to_tag = {}
        self._tag_guid_to_name = {}
        for t in raw:
            guid_to_tag[t.guid] = t
            self._tag_guid_to_name[t.guid] = t.name

        tags = []
        for t in raw:
            path_parts = []
            current = t
            while current:
                path_parts.insert(0, current.name)
                current = guid_to_tag.get(current.parentGuid) if current.parentGuid else None

            tags.append({
                "guid": t.guid,
                "name": t.name,
                "parentGuid": t.parentGuid,
                "parentName": self._tag_guid_to_name.get(t.parentGuid) if t.parentGuid else None,
                "path": "/".join(path_parts),
            })
        self._tags = tags
        return tags

    def create_tag(self, name: str, parent_guid: str | None = None) -> dict:
        tag = Tag(name=name)
        if parent_guid:
            tag.parentGuid = parent_guid
        result = api_call(self._note_store.createTag, tag)
        # Invalidate cache
        self._tags = None
        return {"guid": result.guid, "name": result.name, "parentGuid": result.parentGuid}

    def update_tag(self, guid: str, name: str | None = None, parent_guid: str | None = None) -> dict:
        tag = api_call(self._note_store.getTag, guid)
        if name:
            tag.name = name
        if parent_guid is not None:
            tag.parentGuid = parent_guid if parent_guid else None
        api_call(self._note_store.updateTag, tag)
        self._tags = None
        return {"guid": tag.guid, "name": tag.name, "parentGuid": tag.parentGuid}

    def expunge_tag(self, guid: str):
        api_call(self._note_store.expungeTag, guid)
        self._tags = None

    # ── Search ────────────────────────────────────────────────────────

    def search_notes(
        self,
        query: str = "",
        notebook_guid: str | None = None,
        max_results: int = 25,
        offset: int = 0,
    ) -> dict:
        note_filter = NoteFilter()
        if query:
            note_filter.words = query
        if notebook_guid:
            note_filter.notebookGuid = notebook_guid

        spec = NotesMetadataResultSpec(
            includeTitle=True,
            includeCreated=True,
            includeUpdated=True,
            includeContentLength=True,
            includeNotebookGuid=True,
            includeTagGuids=True,
        )

        result = api_call(
            self._note_store.findNotesMetadata, note_filter, offset, max_results, spec
        )

        self._ensure_notebook_cache()
        self._ensure_tag_cache()

        notes = []
        for n in result.notes:
            notes.append({
                "guid": n.guid,
                "title": n.title,
                "created": _ts_to_iso(n.created),
                "updated": _ts_to_iso(n.updated),
                "contentLength": n.contentLength,
                "notebookGuid": n.notebookGuid,
                "notebookName": self.notebook_name(n.notebookGuid),
                "tags": self.tag_names_for_guids(n.tagGuids),
            })

        return {
            "notes": notes,
            "totalNotes": result.totalNotes,
            "offset": offset,
            "hasMore": offset + len(notes) < result.totalNotes,
        }

    def find_note_counts(
        self,
        query: str = "",
        notebook_guid: str | None = None,
        with_trash: bool = False,
    ) -> dict:
        """Return note counts per notebook and per tag for a given filter."""
        note_filter = NoteFilter()
        if query:
            note_filter.words = query
        if notebook_guid:
            note_filter.notebookGuid = notebook_guid

        counts = api_call(self._note_store.findNoteCounts, note_filter, with_trash)

        self._ensure_notebook_cache()
        self._ensure_tag_cache()

        notebook_counts = {}
        if counts.notebookCounts:
            for nb_guid, count in counts.notebookCounts.items():
                name = self._nb_guid_to_name.get(nb_guid, nb_guid)
                notebook_counts[name] = count

        tag_counts = {}
        if counts.tagCounts:
            for tag_guid, count in counts.tagCounts.items():
                name = self._tag_guid_to_name.get(tag_guid, tag_guid)
                tag_counts[name] = count

        return {
            "notebookCounts": notebook_counts,
            "tagCounts": tag_counts,
            "trashCount": counts.trashCount if counts.trashCount else 0,
        }

    # ── Get note ──────────────────────────────────────────────────────

    def get_note(
        self,
        guid: str,
        with_content: bool = True,
        with_resources_data: bool = False,
    ) -> dict:
        note = api_call(
            self._note_store.getNote,
            guid, with_content, with_resources_data, False, False,
        )

        self._ensure_notebook_cache()
        self._ensure_tag_cache()

        resources = []
        if note.resources:
            for r in note.resources:
                res = {
                    "guid": r.guid,
                    "mime": r.mime,
                    "hash": r.data.bodyHash.hex() if r.data and r.data.bodyHash else None,
                    "size": r.data.size if r.data else None,
                    "filename": r.attributes.fileName if r.attributes else None,
                    "width": r.width,
                    "height": r.height,
                }
                resources.append(res)

        attrs = note.attributes or NoteAttributes()
        return {
            "guid": note.guid,
            "title": note.title,
            "content_enml": note.content if with_content else None,
            "notebookGuid": note.notebookGuid,
            "notebookName": self.notebook_name(note.notebookGuid),
            "tags": self.tag_names_for_guids(note.tagGuids),
            "tagGuids": note.tagGuids,
            "created": _ts_to_iso(note.created),
            "updated": _ts_to_iso(note.updated),
            "resources": resources,
            "attributes": {
                "author": attrs.author,
                "sourceURL": attrs.sourceURL,
                "source": attrs.source,
                "latitude": attrs.latitude,
                "longitude": attrs.longitude,
                "altitude": attrs.altitude,
                "reminderTime": _ts_to_iso(attrs.reminderTime),
                "reminderDoneTime": _ts_to_iso(attrs.reminderDoneTime),
                "placeName": attrs.placeName,
            },
        }

    def list_note_versions(self, guid: str) -> list[dict]:
        """List version history for a note (premium accounts only)."""
        versions = api_call(self._note_store.listNoteVersions, guid)
        return [
            {
                "updateSequenceNum": v.updateSequenceNum,
                "updated": _ts_to_iso(v.updated),
                "saved": _ts_to_iso(v.saved),
                "title": v.title,
            }
            for v in versions
        ]

    def get_note_version(
        self,
        guid: str,
        update_sequence_num: int,
        with_resources_data: bool = False,
    ) -> dict:
        """Get a specific version of a note (premium accounts only)."""
        note = api_call(
            self._note_store.getNoteVersion,
            guid, update_sequence_num,
            with_resources_data, False, False,
        )
        self._ensure_notebook_cache()
        self._ensure_tag_cache()

        resources = []
        if note.resources:
            for r in note.resources:
                resources.append({
                    "guid": r.guid,
                    "mime": r.mime,
                    "hash": r.data.bodyHash.hex() if r.data and r.data.bodyHash else None,
                    "size": r.data.size if r.data else None,
                    "filename": r.attributes.fileName if r.attributes else None,
                    "width": r.width,
                    "height": r.height,
                })

        return {
            "guid": note.guid,
            "title": note.title,
            "content_enml": note.content,
            "notebookGuid": note.notebookGuid,
            "notebookName": self.notebook_name(note.notebookGuid) if note.notebookGuid else None,
            "tags": self.tag_names_for_guids(note.tagGuids),
            "created": _ts_to_iso(note.created),
            "updated": _ts_to_iso(note.updated),
            "resources": resources,
            "updateSequenceNum": update_sequence_num,
        }

    def find_related(self, guid: str, max_notes: int = 10, max_tags: int = 5) -> dict:
        """Find notes and tags related to a given note."""
        query = RelatedQuery(noteGuid=guid)
        spec = RelatedResultSpec(maxNotes=max_notes, maxTags=max_tags)
        result = api_call(self._note_store.findRelated, query, spec)

        self._ensure_notebook_cache()

        related_notes = []
        if result.notes:
            for n in result.notes:
                related_notes.append({
                    "guid": n.guid,
                    "title": n.title,
                    "notebookGuid": n.notebookGuid,
                    "notebookName": self.notebook_name(n.notebookGuid) if n.notebookGuid else None,
                })

        related_tags = []
        if result.tags:
            for t in result.tags:
                related_tags.append({"guid": t.guid, "name": t.name})

        return {
            "relatedNotes": related_notes,
            "relatedTags": related_tags,
        }

    # ── Create note ───────────────────────────────────────────────────

    def create_note(
        self,
        title: str,
        content_enml: str,
        notebook_guid: str | None = None,
        tag_names: list[str] | None = None,
        resources: list[Resource] | None = None,
    ) -> dict:
        note = Note()
        note.title = title
        note.content = content_enml
        if notebook_guid:
            note.notebookGuid = notebook_guid
        if tag_names:
            note.tagNames = tag_names
        if resources:
            note.resources = resources

        created = api_call(self._note_store.createNote, note)
        return {
            "guid": created.guid,
            "title": created.title,
            "notebookGuid": created.notebookGuid,
            "notebookName": self.notebook_name(created.notebookGuid),
            "created": _ts_to_iso(created.created),
        }

    def copy_note(self, guid: str, to_notebook_guid: str | None = None) -> dict:
        """Copy a note, optionally to a different notebook."""
        copied = api_call(
            self._note_store.copyNote, guid, to_notebook_guid or ""
        )
        self._ensure_notebook_cache()
        return {
            "guid": copied.guid,
            "title": copied.title,
            "notebookGuid": copied.notebookGuid,
            "notebookName": self.notebook_name(copied.notebookGuid),
            "created": _ts_to_iso(copied.created),
            "sourceNoteGuid": guid,
        }

    # ── Update note ───────────────────────────────────────────────────

    def update_note_metadata(
        self,
        guid: str,
        title: str | None = None,
        tag_names: list[str] | None = None,
        notebook_guid: str | None = None,
        created: str | None = None,
        reminder_time: str | None = None,
        author: str | None = None,
        source_url: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> dict:
        """Update only note metadata (title, tags, dates, attributes).

        This is a lighter-weight operation than update_note — it does NOT
        fetch or send note content, which avoids RTE conflicts and uses
        fewer API resources. Uses RENT (metadata sync) path internally.
        """
        # Build a minimal Note object with just the fields we're changing.
        # The API requires Note.title on every updateNote call, so if
        # no new title is provided, fetch the current one (without content).
        note = Note()
        note.guid = guid
        if title:
            note.title = title
        else:
            # Fetch just metadata (no content) to get current title
            existing = api_call(
                self._note_store.getNote, guid, False, False, False, False
            )
            note.title = existing.title
        if tag_names is not None:
            note.tagNames = tag_names
            note.tagGuids = None
        if notebook_guid:
            note.notebookGuid = notebook_guid

        note.attributes = NoteAttributes()
        if created:
            note.created = _parse_date_to_ms(created)
        if reminder_time:
            note.attributes.reminderTime = _parse_date_to_ms(reminder_time)
            note.attributes.reminderOrder = int(time.time() * 1000)
        if author:
            note.attributes.author = author
        if source_url:
            note.attributes.sourceURL = source_url
        if latitude is not None:
            note.attributes.latitude = latitude
        if longitude is not None:
            note.attributes.longitude = longitude

        updated = api_call(self._note_store.updateNote, note)
        return {
            "guid": updated.guid,
            "title": updated.title,
            "notebookName": self.notebook_name(updated.notebookGuid),
            "updated": _ts_to_iso(updated.updated),
        }

    def update_note(
        self,
        guid: str,
        title: str | None = None,
        content_enml: str | None = None,
        tag_names: list[str] | None = None,
        notebook_guid: str | None = None,
        created: str | None = None,
        reminder_time: str | None = None,
        author: str | None = None,
        source_url: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        resources: list[Resource] | None = None,
    ) -> dict:
        """Full note update including content. Requires 2 API calls (get + update).

        If you only need to change metadata (title, tags, dates, etc.),
        use update_note_metadata() instead — it's faster and avoids
        RTE conflicts since it doesn't touch content.
        """
        # Fetch current note to preserve fields we're not changing
        note = api_call(
            self._note_store.getNote, guid, True, False, False, False
        )

        if title:
            note.title = title
        if content_enml:
            note.content = content_enml
        if tag_names is not None:
            note.tagNames = tag_names
            note.tagGuids = None  # let tagNames take precedence
        if notebook_guid:
            note.notebookGuid = notebook_guid
        if resources is not None:
            # Merge: preserve existing resources, add/replace new ones by hash
            existing = note.resources or []
            new_hashes = {r.data.bodyHash for r in resources
                          if r.data and r.data.bodyHash}
            kept = [r for r in existing
                    if not (r.data and r.data.bodyHash
                            and r.data.bodyHash in new_hashes)]
            note.resources = kept + resources

        # NoteAttributes
        if not note.attributes:
            note.attributes = NoteAttributes()
        if created:
            note.created = _parse_date_to_ms(created)
        if reminder_time:
            note.attributes.reminderTime = _parse_date_to_ms(reminder_time)
            if not note.attributes.reminderOrder:
                note.attributes.reminderOrder = int(time.time() * 1000)
        if author:
            note.attributes.author = author
        if source_url:
            note.attributes.sourceURL = source_url
        if latitude is not None:
            note.attributes.latitude = latitude
        if longitude is not None:
            note.attributes.longitude = longitude

        updated = api_call(self._note_store.updateNote, note)
        return {
            "guid": updated.guid,
            "title": updated.title,
            "notebookName": self.notebook_name(updated.notebookGuid),
            "updated": _ts_to_iso(updated.updated),
        }

    # ── Delete note ───────────────────────────────────────────────────

    def delete_note(self, guid: str) -> dict:
        """Move a note to trash (recoverable for 30 days)."""
        api_call(self._note_store.deleteNote, guid)
        return {"guid": guid, "deleted": True}

    # ── Resources / Attachments ───────────────────────────────────────

    def get_resource(
        self,
        resource_guid: str | None = None,
        note_guid: str | None = None,
        resource_hash: str | None = None,
        with_data: bool = False,
    ) -> dict:
        if resource_guid:
            r = api_call(
                self._note_store.getResource,
                resource_guid, with_data, False, False, False,
            )
        elif note_guid and resource_hash:
            hash_bytes = bytes.fromhex(resource_hash)
            r = api_call(
                self._note_store.getResourceByHash,
                note_guid, hash_bytes, with_data, False,
            )
        else:
            raise ValueError("Provide resource_guid, or note_guid + resource_hash")

        import base64
        result = {
            "guid": r.guid,
            "noteGuid": r.noteGuid,
            "mime": r.mime,
            "hash": r.data.bodyHash.hex() if r.data and r.data.bodyHash else None,
            "size": r.data.size if r.data else None,
            "filename": r.attributes.fileName if r.attributes else None,
            "width": r.width,
            "height": r.height,
        }
        if with_data and r.data and r.data.body:
            result["data_base64"] = base64.b64encode(r.data.body).decode("ascii")
            result["data_size"] = len(r.data.body)
        return result

    def get_resource_recognition(self, resource_guid: str) -> dict:
        """Get OCR/recognition data for a resource."""
        recognition = api_call(
            self._note_store.getResourceRecognition, resource_guid
        )
        if recognition and recognition.body:
            xml_str = (
                recognition.body.decode("utf-8")
                if isinstance(recognition.body, bytes)
                else recognition.body
            )
            recognized_text = self._parse_recognition_xml(xml_str)
            return {
                "resourceGuid": resource_guid,
                "recognitionXml": xml_str,
                "recognizedText": recognized_text,
            }
        return {
            "resourceGuid": resource_guid,
            "recognitionXml": None,
            "recognizedText": [],
        }

    @staticmethod
    def _parse_recognition_xml(xml_str: str) -> list[str]:
        """Extract recognized text strings from Evernote recognition XML."""
        texts = []
        try:
            root = ET.fromstring(xml_str)
            for item in root.iter("t"):
                if item.text:
                    texts.append(item.text)
        except ET.ParseError:
            pass
        return texts

    def add_resource(
        self,
        note_guid: str,
        data_bytes: bytes,
        mime_type: str,
        filename: str,
    ) -> dict:
        """Attach a file to an existing note."""
        md5_hash = hashlib.md5(data_bytes).digest()
        md5_hex = md5_hash.hex()

        resource = Resource()
        resource.mime = mime_type
        resource.data = Data()
        resource.data.body = data_bytes
        resource.data.size = len(data_bytes)
        resource.data.bodyHash = md5_hash
        from evernote.edam.type.ttypes import ResourceAttributes
        resource.attributes = ResourceAttributes()
        resource.attributes.fileName = filename

        # Fetch current note with content and resource metadata
        note = api_call(
            self._note_store.getNote, note_guid, True, False, False, False
        )

        # Append resource
        if note.resources is None:
            note.resources = []
        note.resources.append(resource)

        # Append en-media tag before closing </en-note>
        media_tag = f'<en-media type="{mime_type}" hash="{md5_hex}"/>'
        if "</en-note>" in note.content:
            note.content = note.content.replace(
                "</en-note>",
                f"<p>{media_tag}</p></en-note>",
            )

        updated = api_call(self._note_store.updateNote, note)

        return {
            "noteGuid": updated.guid,
            "resourceHash": md5_hex,
            "filename": filename,
            "mime": mime_type,
            "size": len(data_bytes),
            "totalResources": len(updated.resources) if updated.resources else 0,
        }

    # ── Connection test ───────────────────────────────────────────────

    def test_connection(self) -> dict:
        user = api_call(self._user_store.getUser)
        notebooks = self.list_notebooks()
        return {
            "username": user.username,
            "userId": user.id,
            "notebookCount": len(notebooks),
        }

    def get_user_info(self) -> dict:
        """Get user account information, quota, and sync state."""
        user = api_call(self._user_store.getUser)
        sync_state = api_call(self._note_store.getSyncState)

        result = {
            "username": user.username,
            "email": getattr(user, "email", None),
            "name": getattr(user, "name", None),
            "userId": user.id,
            "created": _ts_to_iso(user.created),
            "privilege": getattr(user, "privilege", None),
            "active": getattr(user, "active", None),
            "shardId": getattr(user, "shardId", None),
        }

        accounting = getattr(user, "accounting", None)
        if accounting:
            result["accounting"] = {
                "uploadLimit": getattr(accounting, "uploadLimit", None),
                "uploadLimitEnd": _ts_to_iso(getattr(accounting, "uploadLimitEnd", None)),
                "premiumServiceStatus": getattr(accounting, "premiumServiceStatus", None),
            }

        premium_info = getattr(user, "premiumInfo", None)
        if premium_info:
            result["premium"] = {
                "isPremium": getattr(premium_info, "premium", None),
                "premiumRecurring": getattr(premium_info, "premiumRecurring", None),
                "premiumExpirationDate": _ts_to_iso(
                    getattr(premium_info, "premiumExpirationDate", None)
                ),
            }

        result["syncState"] = {
            "currentTime": _ts_to_iso(getattr(sync_state, "currentTime", None)),
            "fullSyncBefore": _ts_to_iso(getattr(sync_state, "fullSyncBefore", None)),
            "updateCount": getattr(sync_state, "updateCount", None),
            "uploaded": getattr(sync_state, "uploaded", None),
        }

        return result


# ══════════════════════════════════════════════════════════════════════
#  CLI entry point
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    if "--auth" in sys.argv:
        token = authenticate_interactive()
        # Quick verification
        client = EvernoteClient(token=token, sandbox=SANDBOX)
        user = api_call(client.get_user_store().getUser)
        print(f"\nAuthenticated as: {user.username}")

    elif "--test" in sys.argv:
        api = EvernoteAPI()
        info = api.test_connection()
        print(f"Connected as: {info['username']} (id={info['userId']})")
        print(f"Notebooks: {info['notebookCount']}")

        # Quick search test
        results = api.search_notes(max_results=3)
        print(f"\nFirst 3 notes (of {results['totalNotes']} total):")
        for n in results["notes"]:
            print(f"  [{n['created'][:10]}] {n['title']} ({n['notebookName']})")

        # Get one note with content
        if results["notes"]:
            note = api.get_note(results["notes"][0]["guid"])
            enml_preview = (note["content_enml"] or "")[:200]
            print(f"\nFirst note ENML preview:\n  {enml_preview}...")

    else:
        print("Usage:")
        print("  python evernote_client.py --auth   # OAuth flow")
        print("  python evernote_client.py --test   # Connection test")
