"""Comprehensive tests for EvernoteAPI class and api_call function.

Tests cover: api_call rate limiting/RTE detection/retries, EvernoteAPI
CRUD operations, notebook/tag caching and resolution, and new methods
(find_note_counts, list_note_versions, get_note_version, find_related,
copy_note, create/update notebook, get_default_notebook,
get_resource_recognition, get_user_info, _parse_recognition_xml).
Also covers: load_token, save_token, _parse_date_to_ms, resolve_tag,
tag_names_for_guids, create_tag, update_tag, expunge_tag, get_resource,
add_resource, test_connection, update_note_metadata branches,
update_note branches, get_note_version with resources,
create_note with resources.
"""

import json
import time
import os

import pytest
from unittest.mock import MagicMock, call, patch

from evernote.edam.error.ttypes import (
    EDAMSystemException,
    EDAMErrorCode,
    EDAMUserException,
    EDAMNotFoundException,
)
from evernote_client import (
    api_call,
    RateLimitError,
    RTEConflictError,
    EvernoteAPI,
    _RTE_FAKE_RATELIMIT_THRESHOLD,
    load_token,
    save_token,
    _parse_date_to_ms,
)


# ===================================================================
# api_call function tests
# ===================================================================

@pytest.mark.unit
class TestApiCallSuccess:
    """api_call with a function that succeeds on the first attempt."""

    def test_api_call_success(self):
        """1. Function succeeds on first try — result returned directly."""
        func = MagicMock(return_value={"guid": "note-1"})

        result = api_call(func, "arg1", key="val")

        func.assert_called_once_with("arg1", key="val")
        assert result == {"guid": "note-1"}


@pytest.mark.unit
class TestApiCallRateLimit:
    """api_call handling of RATE_LIMIT_REACHED EDAMSystemException."""

    def test_api_call_rate_limit_real(self):
        """2. EDAMSystemException(errorCode=19, rateLimitDuration=600) raises
        RateLimitError because 600 >= threshold (300)."""
        exc = EDAMSystemException()
        exc.errorCode = EDAMErrorCode.RATE_LIMIT_REACHED
        exc.rateLimitDuration = 600
        exc.message = "Rate limit"

        func = MagicMock(side_effect=exc)

        with pytest.raises(RateLimitError) as exc_info:
            api_call(func)

        assert exc_info.value.retry_after == 600
        func.assert_called_once()

    def test_api_call_short_rate_limit_is_rte(self):
        """3. EDAMSystemException(errorCode=19, rateLimitDuration=60) raises
        RTEConflictError because 60 < threshold (300)."""
        exc = EDAMSystemException()
        exc.errorCode = EDAMErrorCode.RATE_LIMIT_REACHED
        exc.rateLimitDuration = 60
        exc.message = "Rate limit"

        func = MagicMock(side_effect=exc)

        with pytest.raises(RTEConflictError):
            api_call(func)

        func.assert_called_once()

    def test_api_call_rate_limit_no_duration(self):
        """4. EDAMSystemException(errorCode=19, rateLimitDuration=None) raises
        RateLimitError(300) because default 300 >= threshold."""
        exc = EDAMSystemException()
        exc.errorCode = EDAMErrorCode.RATE_LIMIT_REACHED
        exc.rateLimitDuration = None
        exc.message = "Rate limit"

        func = MagicMock(side_effect=exc)

        with pytest.raises(RateLimitError) as exc_info:
            api_call(func)

        assert exc_info.value.retry_after == 300


@pytest.mark.unit
class TestApiCallRTEDetection:
    """api_call detecting RTE conflict from EDAMUserException messages."""

    def test_api_call_rte_room_message(self):
        """5. EDAMUserException containing 'RTE room has already been open'
        raises RTEConflictError."""
        exc = EDAMUserException()
        exc.errorCode = 0
        exc.parameter = "RTE room has already been open for note abc"

        func = MagicMock(side_effect=exc)

        with pytest.raises(RTEConflictError):
            api_call(func)

        func.assert_called_once()


@pytest.mark.unit
class TestApiCallRetries:
    """api_call retry behaviour for transient and non-transient errors."""

    def test_api_call_transient_error_retries(self):
        """6. Generic exception first, then success on retry — returns result."""
        func = MagicMock(
            side_effect=[ConnectionError("network down"), {"ok": True}]
        )

        with patch("evernote_client.time.sleep"):
            result = api_call(func)

        assert result == {"ok": True}
        assert func.call_count == 2

    def test_api_call_edam_user_exception_passthrough(self):
        """7. EDAMUserException without RTE message propagates unchanged."""
        exc = EDAMUserException()
        exc.errorCode = 3  # PERMISSION_DENIED
        exc.parameter = "authenticationToken"

        func = MagicMock(side_effect=exc)

        with pytest.raises(EDAMUserException):
            api_call(func)

        func.assert_called_once()

    def test_api_call_edam_system_non_rate_limit(self):
        """8. EDAMSystemException with errorCode != 19 raises directly
        (no retry, no RateLimitError wrapping)."""
        exc = EDAMSystemException()
        exc.errorCode = EDAMErrorCode.INTERNAL_ERROR
        exc.rateLimitDuration = None
        exc.message = "Internal error"

        func = MagicMock(side_effect=exc)

        with pytest.raises(EDAMSystemException) as exc_info:
            api_call(func)

        assert exc_info.value.errorCode == EDAMErrorCode.INTERNAL_ERROR
        func.assert_called_once()


# ===================================================================
# Helpers: factory functions for mock SDK objects
# ===================================================================

def _make_notebook(guid="nb-1", name="Default", stack=None, default=True,
                   created=1700000000000, updated=1700000000000):
    """Create a MagicMock mimicking an Evernote Notebook object."""
    nb = MagicMock()
    nb.guid = guid
    nb.name = name
    nb.stack = stack
    nb.defaultNotebook = default
    nb.serviceCreated = created
    nb.serviceUpdated = updated
    return nb


def _make_tag(guid="tag-1", name="TestTag", parent_guid=None):
    """Create a MagicMock mimicking an Evernote Tag object."""
    tag = MagicMock()
    tag.guid = guid
    tag.name = name
    tag.parentGuid = parent_guid
    return tag


def _make_note(guid="note-1", title="Test Note", content=None,
               notebook_guid="nb-1", tag_guids=None, resources=None,
               created=1700000000000, updated=1700000000000,
               attributes=None):
    """Create a MagicMock mimicking an Evernote Note object."""
    note = MagicMock()
    note.guid = guid
    note.title = title
    note.content = content or "<en-note><p>Hello</p></en-note>"
    note.notebookGuid = notebook_guid
    note.tagGuids = tag_guids
    note.tagNames = None
    note.resources = resources
    note.created = created
    note.updated = updated
    note.attributes = attributes
    return note


def _make_note_metadata(guid="note-1", title="Test Note",
                        notebook_guid="nb-1", tag_guids=None,
                        created=1700000000000, updated=1700000000000,
                        content_length=500):
    """Create a MagicMock mimicking a NoteMetadata object."""
    meta = MagicMock()
    meta.guid = guid
    meta.title = title
    meta.notebookGuid = notebook_guid
    meta.tagGuids = tag_guids
    meta.created = created
    meta.updated = updated
    meta.contentLength = content_length
    return meta


def _populate_notebook_cache(evernote_api, mock_note_store):
    """Populate the notebook cache by calling list_notebooks with a mock."""
    mock_note_store.listNotebooks.return_value = [
        _make_notebook("nb-1", "Default", default=True),
        _make_notebook("nb-2", "Work", stack="Projects", default=False),
    ]
    evernote_api.list_notebooks()


def _populate_tag_cache(evernote_api, mock_note_store):
    """Populate the tag cache by calling list_tags with a mock."""
    mock_note_store.listTags.return_value = [
        _make_tag("tag-1", "Parent"),
        _make_tag("tag-2", "Child", parent_guid="tag-1"),
    ]
    evernote_api.list_tags()


# ===================================================================
# EvernoteAPI method tests — existing methods
# ===================================================================

@pytest.mark.unit
class TestListNotebooks:
    """EvernoteAPI.list_notebooks()"""

    def test_list_notebooks(self, evernote_api, mock_note_store):
        """9. list_notebooks returns dicts with expected keys and populates cache."""
        mock_note_store.listNotebooks.return_value = [
            _make_notebook("nb-1", "Default", default=True),
            _make_notebook("nb-2", "Work", stack="Projects", default=False),
        ]

        result = evernote_api.list_notebooks()

        assert len(result) == 2
        assert result[0]["guid"] == "nb-1"
        assert result[0]["name"] == "Default"
        assert result[0]["defaultNotebook"] is True
        assert result[0]["stack"] is None
        assert result[1]["guid"] == "nb-2"
        assert result[1]["name"] == "Work"
        assert result[1]["stack"] == "Projects"
        assert result[1]["defaultNotebook"] is False
        # Verify ISO timestamps are present
        assert result[0]["created"] is not None
        assert result[0]["updated"] is not None
        mock_note_store.listNotebooks.assert_called_once()


@pytest.mark.unit
class TestListTags:
    """EvernoteAPI.list_tags()"""

    def test_list_tags_with_hierarchy(self, evernote_api, mock_note_store):
        """10. list_tags builds parent/child hierarchy and path strings."""
        parent = _make_tag("tag-1", "Parent")
        child = _make_tag("tag-2", "Child", parent_guid="tag-1")
        grandchild = _make_tag("tag-3", "Grandchild", parent_guid="tag-2")

        mock_note_store.listTags.return_value = [parent, child, grandchild]

        result = evernote_api.list_tags()

        assert len(result) == 3

        # Parent tag: path is just the name
        parent_tag = next(t for t in result if t["guid"] == "tag-1")
        assert parent_tag["path"] == "Parent"
        assert parent_tag["parentGuid"] is None
        assert parent_tag["parentName"] is None

        # Child tag: path includes parent
        child_tag = next(t for t in result if t["guid"] == "tag-2")
        assert child_tag["path"] == "Parent/Child"
        assert child_tag["parentGuid"] == "tag-1"
        assert child_tag["parentName"] == "Parent"

        # Grandchild: full path
        grandchild_tag = next(t for t in result if t["guid"] == "tag-3")
        assert grandchild_tag["path"] == "Parent/Child/Grandchild"
        assert grandchild_tag["parentGuid"] == "tag-2"
        assert grandchild_tag["parentName"] == "Child"


@pytest.mark.unit
class TestSearchNotes:
    """EvernoteAPI.search_notes()"""

    def test_search_notes(self, evernote_api, mock_note_store):
        """11. search_notes constructs NoteFilter, parses results, resolves names."""
        _populate_notebook_cache(evernote_api, mock_note_store)
        _populate_tag_cache(evernote_api, mock_note_store)

        meta1 = _make_note_metadata(
            "note-1", "First Note", "nb-1", tag_guids=["tag-1"]
        )
        meta2 = _make_note_metadata(
            "note-2", "Second Note", "nb-2", tag_guids=["tag-2"]
        )

        search_result = MagicMock()
        search_result.notes = [meta1, meta2]
        search_result.totalNotes = 2
        mock_note_store.findNotesMetadata.return_value = search_result

        result = evernote_api.search_notes(query="test", max_results=10)

        assert result["totalNotes"] == 2
        assert len(result["notes"]) == 2
        assert result["notes"][0]["title"] == "First Note"
        assert result["notes"][0]["notebookName"] == "Default"
        assert result["notes"][0]["tags"] == ["Parent"]
        assert result["notes"][1]["notebookName"] == "Work"
        assert result["notes"][1]["tags"] == ["Child"]
        assert result["hasMore"] is False

        # Verify NoteFilter was passed correctly
        filter_arg = mock_note_store.findNotesMetadata.call_args[0][0]
        assert filter_arg.words == "test"


@pytest.mark.unit
class TestGetNote:
    """EvernoteAPI.get_note()"""

    def test_get_note(self, evernote_api, mock_note_store):
        """12. get_note returns content_enml, parses resources, resolves names."""
        _populate_notebook_cache(evernote_api, mock_note_store)
        _populate_tag_cache(evernote_api, mock_note_store)

        # Create a resource with data
        res_data = MagicMock()
        res_data.bodyHash = b'\xab\xcd\xef\x01\x23\x45\x67\x89' * 2
        res_data.size = 1024
        resource = MagicMock()
        resource.guid = "res-1"
        resource.mime = "image/png"
        resource.data = res_data
        resource.attributes = MagicMock()
        resource.attributes.fileName = "image.png"
        resource.width = 800
        resource.height = 600

        note = _make_note(
            "note-1", "My Note",
            content="<en-note><p>Content</p></en-note>",
            notebook_guid="nb-1",
            tag_guids=["tag-1"],
            resources=[resource],
        )
        # Give it real NoteAttributes
        attrs = MagicMock()
        attrs.author = "testuser"
        attrs.sourceURL = "https://example.com"
        attrs.source = "web.clip"
        attrs.latitude = 40.7128
        attrs.longitude = -74.0060
        attrs.altitude = 10.0
        attrs.reminderTime = None
        attrs.reminderDoneTime = None
        attrs.placeName = "New York"
        note.attributes = attrs

        mock_note_store.getNote.return_value = note

        result = evernote_api.get_note("note-1")

        assert result["guid"] == "note-1"
        assert result["title"] == "My Note"
        assert result["content_enml"] == "<en-note><p>Content</p></en-note>"
        assert result["notebookName"] == "Default"
        assert result["tags"] == ["Parent"]
        assert len(result["resources"]) == 1
        assert result["resources"][0]["guid"] == "res-1"
        assert result["resources"][0]["mime"] == "image/png"
        assert result["resources"][0]["filename"] == "image.png"
        assert result["resources"][0]["width"] == 800
        assert result["resources"][0]["size"] == 1024
        assert result["attributes"]["author"] == "testuser"
        assert result["attributes"]["sourceURL"] == "https://example.com"
        assert result["attributes"]["placeName"] == "New York"

        mock_note_store.getNote.assert_called_once_with(
            "note-1", True, False, False, False
        )


@pytest.mark.unit
class TestCreateNote:
    """EvernoteAPI.create_note()"""

    def test_create_note(self, evernote_api, mock_note_store):
        """13. create_note builds a Note object and returns parsed result."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        created_note = _make_note(
            "note-new", "New Note", notebook_guid="nb-1",
            created=1700000000000,
        )
        mock_note_store.createNote.return_value = created_note

        result = evernote_api.create_note(
            title="New Note",
            content_enml="<en-note><p>Body</p></en-note>",
            notebook_guid="nb-1",
            tag_names=["Parent"],
        )

        assert result["guid"] == "note-new"
        assert result["title"] == "New Note"
        assert result["notebookName"] == "Default"
        assert result["created"] is not None

        # Verify the Note object was constructed correctly
        note_arg = mock_note_store.createNote.call_args[0][0]
        assert note_arg.title == "New Note"
        assert note_arg.content == "<en-note><p>Body</p></en-note>"
        assert note_arg.notebookGuid == "nb-1"
        assert note_arg.tagNames == ["Parent"]


@pytest.mark.unit
class TestUpdateNote:
    """EvernoteAPI.update_note() — full content update path."""

    def test_update_note_full(self, evernote_api, mock_note_store):
        """14. update_note fetches note (2-call path), applies changes."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing = _make_note(
            "note-1", "Old Title",
            content="<en-note><p>Old</p></en-note>",
            notebook_guid="nb-1",
        )
        existing.attributes = None

        updated_note = _make_note(
            "note-1", "New Title",
            content="<en-note><p>New</p></en-note>",
            notebook_guid="nb-1",
        )

        mock_note_store.getNote.return_value = existing
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note(
            guid="note-1",
            title="New Title",
            content_enml="<en-note><p>New</p></en-note>",
        )

        assert result["guid"] == "note-1"
        assert result["title"] == "New Title"

        # Verify 2-call path: getNote(with_content=True) + updateNote
        mock_note_store.getNote.assert_called_once_with(
            "note-1", True, False, False, False
        )
        mock_note_store.updateNote.assert_called_once()

        # Verify the note object passed to updateNote has updated fields
        updated_arg = mock_note_store.updateNote.call_args[0][0]
        assert updated_arg.title == "New Title"
        assert updated_arg.content == "<en-note><p>New</p></en-note>"

    def test_update_note_merges_resources(self, evernote_api, mock_note_store):
        """update_note preserves existing resources when adding new ones."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        # Existing note has one resource
        existing_resource = MagicMock()
        existing_resource.data = MagicMock()
        existing_resource.data.bodyHash = b'\x01' * 16

        existing = _make_note(
            "note-1", "Title",
            notebook_guid="nb-1",
            resources=[existing_resource],
        )
        existing.attributes = None

        # New resource being added
        new_resource = MagicMock()
        new_resource.data = MagicMock()
        new_resource.data.bodyHash = b'\x02' * 16

        updated_note = _make_note("note-1", "Title", notebook_guid="nb-1")
        mock_note_store.getNote.return_value = existing
        mock_note_store.updateNote.return_value = updated_note

        evernote_api.update_note(
            guid="note-1",
            content_enml="<en-note><p>Updated</p></en-note>",
            resources=[new_resource],
        )

        note_arg = mock_note_store.updateNote.call_args[0][0]
        # Both existing and new resources should be present
        assert len(note_arg.resources) == 2
        assert existing_resource in note_arg.resources
        assert new_resource in note_arg.resources

    def test_update_note_replaces_resource_with_same_hash(self, evernote_api, mock_note_store):
        """update_note replaces an existing resource if new one has the same hash."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        same_hash = b'\xaa' * 16

        existing_resource = MagicMock()
        existing_resource.data = MagicMock()
        existing_resource.data.bodyHash = same_hash

        existing = _make_note(
            "note-1", "Title",
            notebook_guid="nb-1",
            resources=[existing_resource],
        )
        existing.attributes = None

        new_resource = MagicMock()
        new_resource.data = MagicMock()
        new_resource.data.bodyHash = same_hash

        updated_note = _make_note("note-1", "Title", notebook_guid="nb-1")
        mock_note_store.getNote.return_value = existing
        mock_note_store.updateNote.return_value = updated_note

        evernote_api.update_note(
            guid="note-1",
            content_enml="<en-note><p>Updated</p></en-note>",
            resources=[new_resource],
        )

        note_arg = mock_note_store.updateNote.call_args[0][0]
        # Only the new resource (same hash replaces old)
        assert len(note_arg.resources) == 1
        assert note_arg.resources[0] is new_resource


@pytest.mark.unit
class TestUpdateNoteMetadata:
    """EvernoteAPI.update_note_metadata() — lightweight metadata path."""

    def test_update_note_metadata(self, evernote_api, mock_note_store):
        """15. update_note_metadata with title does NOT fetch content."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        updated_note = _make_note("note-1", "Renamed Note", notebook_guid="nb-1")
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note_metadata(
            guid="note-1",
            title="Renamed Note",
            tag_names=["Parent", "Child"],
        )

        assert result["guid"] == "note-1"
        assert result["title"] == "Renamed Note"

        # When title is provided, getNote should NOT be called
        mock_note_store.getNote.assert_not_called()
        mock_note_store.updateNote.assert_called_once()

        # Verify note object has correct fields
        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert note_arg.guid == "note-1"
        assert note_arg.title == "Renamed Note"
        assert note_arg.tagNames == ["Parent", "Child"]
        assert note_arg.tagGuids is None  # cleared so tagNames takes precedence

    def test_update_note_metadata_fetches_title(self, evernote_api, mock_note_store):
        """16. When title is None, update_note_metadata fetches current title
        via getNote(with_content=False)."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing = _make_note("note-1", "Existing Title", notebook_guid="nb-1")
        mock_note_store.getNote.return_value = existing

        updated_note = _make_note("note-1", "Existing Title", notebook_guid="nb-1")
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note_metadata(
            guid="note-1",
            title=None,  # no new title
            tag_names=["NewTag"],
        )

        # getNote called with with_content=False to fetch the title
        mock_note_store.getNote.assert_called_once_with(
            "note-1", False, False, False, False
        )

        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert note_arg.title == "Existing Title"


@pytest.mark.unit
class TestDeleteNote:
    """EvernoteAPI.delete_note()"""

    def test_delete_note(self, evernote_api, mock_note_store):
        """17. delete_note calls deleteNote and returns {guid, deleted: True}."""
        mock_note_store.deleteNote.return_value = None

        result = evernote_api.delete_note("note-1")

        assert result == {"guid": "note-1", "deleted": True}
        mock_note_store.deleteNote.assert_called_once_with("note-1")


@pytest.mark.unit
class TestResolveNotebook:
    """EvernoteAPI.resolve_notebook() cache-based resolution."""

    def test_resolve_notebook(self, evernote_api, mock_note_store):
        """18. After list_notebooks, resolves by GUID and by name (case-insensitive)."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        # Resolve by GUID
        assert evernote_api.resolve_notebook("nb-1") == "nb-1"
        assert evernote_api.resolve_notebook("nb-2") == "nb-2"

        # Resolve by name (case-insensitive)
        assert evernote_api.resolve_notebook("Default") == "nb-1"
        assert evernote_api.resolve_notebook("default") == "nb-1"
        assert evernote_api.resolve_notebook("Work") == "nb-2"
        assert evernote_api.resolve_notebook("work") == "nb-2"

        # Non-existent returns None
        assert evernote_api.resolve_notebook("NonExistent") is None


# ===================================================================
# EvernoteAPI new method tests
# ===================================================================

@pytest.mark.unit
class TestFindNoteCounts:
    """EvernoteAPI.find_note_counts()"""

    def test_find_note_counts(self, evernote_api, mock_note_store):
        """19. find_note_counts returns resolved notebook/tag names with counts."""
        _populate_notebook_cache(evernote_api, mock_note_store)
        _populate_tag_cache(evernote_api, mock_note_store)

        counts = MagicMock()
        counts.notebookCounts = {"nb-1": 42, "nb-2": 15}
        counts.tagCounts = {"tag-1": 30, "tag-2": 10}
        counts.trashCount = 3
        mock_note_store.findNoteCounts.return_value = counts

        result = evernote_api.find_note_counts(query="python")

        assert result["notebookCounts"]["Default"] == 42
        assert result["notebookCounts"]["Work"] == 15
        assert result["tagCounts"]["Parent"] == 30
        assert result["tagCounts"]["Child"] == 10
        assert result["trashCount"] == 3


@pytest.mark.unit
class TestListNoteVersions:
    """EvernoteAPI.list_note_versions()"""

    def test_list_note_versions(self, evernote_api, mock_note_store):
        """20. list_note_versions returns version history with timestamps."""
        v1 = MagicMock()
        v1.updateSequenceNum = 100
        v1.updated = 1700000000000
        v1.saved = 1700000100000
        v1.title = "Version 1"

        v2 = MagicMock()
        v2.updateSequenceNum = 200
        v2.updated = 1700001000000
        v2.saved = 1700001100000
        v2.title = "Version 2"

        mock_note_store.listNoteVersions.return_value = [v1, v2]

        result = evernote_api.list_note_versions("note-1")

        assert len(result) == 2
        assert result[0]["updateSequenceNum"] == 100
        assert result[0]["title"] == "Version 1"
        assert result[0]["updated"] is not None
        assert result[0]["saved"] is not None
        assert result[1]["updateSequenceNum"] == 200
        assert result[1]["title"] == "Version 2"

        mock_note_store.listNoteVersions.assert_called_once_with("note-1")


@pytest.mark.unit
class TestGetNoteVersion:
    """EvernoteAPI.get_note_version()"""

    def test_get_note_version(self, evernote_api, mock_note_store):
        """21. get_note_version retrieves a specific historical version."""
        _populate_notebook_cache(evernote_api, mock_note_store)
        _populate_tag_cache(evernote_api, mock_note_store)

        version_note = _make_note(
            "note-1", "Old Title",
            content="<en-note><p>Old content</p></en-note>",
            notebook_guid="nb-1",
            tag_guids=["tag-1"],
            resources=None,
        )
        mock_note_store.getNoteVersion.return_value = version_note

        result = evernote_api.get_note_version("note-1", 100)

        assert result["guid"] == "note-1"
        assert result["title"] == "Old Title"
        assert result["content_enml"] == "<en-note><p>Old content</p></en-note>"
        assert result["notebookName"] == "Default"
        assert result["tags"] == ["Parent"]
        assert result["updateSequenceNum"] == 100
        assert result["resources"] == []

        mock_note_store.getNoteVersion.assert_called_once_with(
            "note-1", 100, False, False, False
        )


@pytest.mark.unit
class TestFindRelated:
    """EvernoteAPI.find_related()"""

    def test_find_related(self, evernote_api, mock_note_store):
        """22. find_related returns related notes and tags."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        related_note = MagicMock()
        related_note.guid = "note-related-1"
        related_note.title = "Related Note"
        related_note.notebookGuid = "nb-1"

        related_tag = MagicMock()
        related_tag.guid = "tag-related-1"
        related_tag.name = "RelatedTag"

        result_obj = MagicMock()
        result_obj.notes = [related_note]
        result_obj.tags = [related_tag]
        mock_note_store.findRelated.return_value = result_obj

        result = evernote_api.find_related("note-1", max_notes=5, max_tags=3)

        assert len(result["relatedNotes"]) == 1
        assert result["relatedNotes"][0]["guid"] == "note-related-1"
        assert result["relatedNotes"][0]["title"] == "Related Note"
        assert result["relatedNotes"][0]["notebookName"] == "Default"

        assert len(result["relatedTags"]) == 1
        assert result["relatedTags"][0]["guid"] == "tag-related-1"
        assert result["relatedTags"][0]["name"] == "RelatedTag"

        # Verify query and spec construction
        query_arg = mock_note_store.findRelated.call_args[0][0]
        spec_arg = mock_note_store.findRelated.call_args[0][1]
        assert query_arg.noteGuid == "note-1"
        assert spec_arg.maxNotes == 5
        assert spec_arg.maxTags == 3


@pytest.mark.unit
class TestCopyNote:
    """EvernoteAPI.copy_note()"""

    def test_copy_note(self, evernote_api, mock_note_store):
        """23. copy_note copies to target notebook and returns source guid."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        copied = _make_note(
            "note-copy-1", "Copied Note", notebook_guid="nb-2",
            created=1700000000000,
        )
        mock_note_store.copyNote.return_value = copied

        result = evernote_api.copy_note("note-1", to_notebook_guid="nb-2")

        assert result["guid"] == "note-copy-1"
        assert result["title"] == "Copied Note"
        assert result["notebookName"] == "Work"
        assert result["sourceNoteGuid"] == "note-1"
        assert result["created"] is not None

        mock_note_store.copyNote.assert_called_once_with("note-1", "nb-2")


@pytest.mark.unit
class TestCreateNotebook:
    """EvernoteAPI.create_notebook()"""

    def test_create_notebook(self, evernote_api, mock_note_store):
        """24. create_notebook creates notebook and invalidates cache."""
        # Populate cache first
        _populate_notebook_cache(evernote_api, mock_note_store)
        assert evernote_api._notebooks is not None

        result_nb = MagicMock()
        result_nb.guid = "nb-new"
        result_nb.name = "New Notebook"
        result_nb.stack = "MyStack"
        result_nb.defaultNotebook = False
        mock_note_store.createNotebook.return_value = result_nb

        result = evernote_api.create_notebook("New Notebook", stack="MyStack")

        assert result["guid"] == "nb-new"
        assert result["name"] == "New Notebook"
        assert result["stack"] == "MyStack"
        assert result["defaultNotebook"] is False

        # Cache should be invalidated
        assert evernote_api._notebooks is None
        assert evernote_api._nb_guid_to_name == {}
        assert evernote_api._nb_name_to_guid == {}


@pytest.mark.unit
class TestUpdateNotebook:
    """EvernoteAPI.update_notebook()"""

    def test_update_notebook(self, evernote_api, mock_note_store):
        """25. update_notebook gets then updates notebook, invalidates cache."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing_nb = MagicMock()
        existing_nb.guid = "nb-1"
        existing_nb.name = "Default"
        existing_nb.stack = None
        mock_note_store.getNotebook.return_value = existing_nb
        mock_note_store.updateNotebook.return_value = None

        result = evernote_api.update_notebook("nb-1", name="Renamed", stack="NewStack")

        assert result["guid"] == "nb-1"
        assert result["name"] == "Renamed"
        assert result["stack"] == "NewStack"

        mock_note_store.getNotebook.assert_called_once_with("nb-1")
        mock_note_store.updateNotebook.assert_called_once()

        # Verify the notebook object was mutated
        nb_arg = mock_note_store.updateNotebook.call_args[0][0]
        assert nb_arg.name == "Renamed"
        assert nb_arg.stack == "NewStack"

        # Cache invalidated
        assert evernote_api._notebooks is None


@pytest.mark.unit
class TestGetDefaultNotebook:
    """EvernoteAPI.get_default_notebook()"""

    def test_get_default_notebook(self, evernote_api, mock_note_store):
        """26. get_default_notebook returns the default notebook dict."""
        nb = MagicMock()
        nb.guid = "nb-default"
        nb.name = "My Default"
        nb.stack = None
        mock_note_store.getDefaultNotebook.return_value = nb

        result = evernote_api.get_default_notebook()

        assert result["guid"] == "nb-default"
        assert result["name"] == "My Default"
        assert result["defaultNotebook"] is True
        assert result["stack"] is None

        mock_note_store.getDefaultNotebook.assert_called_once()


@pytest.mark.unit
class TestGetResourceRecognition:
    """EvernoteAPI.get_resource_recognition()"""

    def test_get_resource_recognition(self, evernote_api, mock_note_store):
        """27. get_resource_recognition parses recognition XML for OCR text."""
        recognition_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<recoIndex docType="picture" objType="image">'
            '<item><t>Hello</t></item>'
            '<item><t>World</t></item>'
            '</recoIndex>'
        )

        recognition = MagicMock()
        recognition.body = recognition_xml.encode("utf-8")
        mock_note_store.getResourceRecognition.return_value = recognition

        result = evernote_api.get_resource_recognition("res-1")

        assert result["resourceGuid"] == "res-1"
        assert result["recognitionXml"] == recognition_xml
        assert result["recognizedText"] == ["Hello", "World"]

        mock_note_store.getResourceRecognition.assert_called_once_with("res-1")

    def test_get_resource_recognition_empty(self, evernote_api, mock_note_store):
        """28. When recognition body is None, returns empty results."""
        recognition = MagicMock()
        recognition.body = None
        mock_note_store.getResourceRecognition.return_value = recognition

        result = evernote_api.get_resource_recognition("res-1")

        assert result["resourceGuid"] == "res-1"
        assert result["recognitionXml"] is None
        assert result["recognizedText"] == []


@pytest.mark.unit
class TestGetUserInfo:
    """EvernoteAPI.get_user_info()"""

    def test_get_user_info(self, evernote_api, mock_note_store, mock_user_store):
        """29. get_user_info combines user, accounting, premium, and sync state."""
        user = MagicMock()
        user.username = "testuser"
        user.email = "test@example.com"
        user.name = "Test User"
        user.id = 12345
        user.created = 1600000000000
        user.privilege = 3
        user.active = True
        user.shardId = "s123"

        accounting = MagicMock()
        accounting.uploadLimit = 10737418240  # 10 GB
        accounting.uploadLimitEnd = 1700000000000
        accounting.premiumServiceStatus = 3
        user.accounting = accounting

        premium_info = MagicMock()
        premium_info.premium = True
        premium_info.premiumRecurring = True
        premium_info.premiumExpirationDate = 1800000000000
        user.premiumInfo = premium_info

        mock_user_store.getUser.return_value = user

        sync_state = MagicMock()
        sync_state.currentTime = 1700000000000
        sync_state.fullSyncBefore = 1690000000000
        sync_state.updateCount = 5000
        sync_state.uploaded = 1073741824  # 1 GB
        mock_note_store.getSyncState.return_value = sync_state

        result = evernote_api.get_user_info()

        assert result["username"] == "testuser"
        assert result["email"] == "test@example.com"
        assert result["name"] == "Test User"
        assert result["userId"] == 12345
        assert result["active"] is True
        assert result["shardId"] == "s123"

        # Accounting info
        assert result["accounting"]["uploadLimit"] == 10737418240
        assert result["accounting"]["premiumServiceStatus"] == 3
        assert result["accounting"]["uploadLimitEnd"] is not None

        # Premium info
        assert result["premium"]["isPremium"] is True
        assert result["premium"]["premiumRecurring"] is True
        assert result["premium"]["premiumExpirationDate"] is not None

        # Sync state
        assert result["syncState"]["updateCount"] == 5000
        assert result["syncState"]["uploaded"] == 1073741824
        assert result["syncState"]["currentTime"] is not None


@pytest.mark.unit
class TestParseRecognitionXml:
    """EvernoteAPI._parse_recognition_xml() — static method."""

    def test_parse_recognition_xml(self):
        """30. _parse_recognition_xml extracts text from <t> elements."""
        xml_str = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<recoIndex docType="picture" objType="image">'
            '<item x="10" y="20" w="100" h="30">'
            '<t w="95">Hello</t>'
            '<t w="80">Helo</t>'
            '</item>'
            '<item x="10" y="60" w="100" h="30">'
            '<t w="98">World</t>'
            '</item>'
            '</recoIndex>'
        )

        result = EvernoteAPI._parse_recognition_xml(xml_str)

        assert result == ["Hello", "Helo", "World"]

    def test_parse_recognition_xml_empty(self):
        """_parse_recognition_xml returns empty list for invalid XML."""
        result = EvernoteAPI._parse_recognition_xml("not valid xml <<>")
        assert result == []

    def test_parse_recognition_xml_no_text(self):
        """_parse_recognition_xml returns empty list when no <t> elements."""
        xml_str = '<recoIndex docType="picture"></recoIndex>'
        result = EvernoteAPI._parse_recognition_xml(xml_str)
        assert result == []


# ===================================================================
# Token persistence tests (lines 177-189)
# ===================================================================

@pytest.mark.unit
class TestLoadToken:
    """load_token() — file-based token loading with expiry check."""

    def test_load_token_no_file(self, tmp_path):
        """33. load_token returns None when the token file does not exist."""
        result = load_token(str(tmp_path / "nonexistent.json"))
        assert result is None

    def test_load_token_valid(self, tmp_path):
        """34. load_token returns token data when file exists and not expired."""
        token_file = tmp_path / "token.json"
        token_data = {
            "access_token": "test-token-123",
            "created": int(time.time() * 1000),
            "expires": int(time.time() * 1000) + 365 * 24 * 3600 * 1000,
        }
        token_file.write_text(json.dumps(token_data))

        result = load_token(str(token_file))
        assert result is not None
        assert result["access_token"] == "test-token-123"

    def test_load_token_expired(self, tmp_path):
        """35. load_token returns None when the token has expired."""
        token_file = tmp_path / "token.json"
        token_data = {
            "access_token": "expired-token",
            "created": 1000,
            "expires": 2000,  # expired long ago (Unix ms in the past)
        }
        token_file.write_text(json.dumps(token_data))

        result = load_token(str(token_file))
        assert result is None

    def test_load_token_no_expires_field(self, tmp_path):
        """36. load_token returns data when expires is 0 (no expiry check)."""
        token_file = tmp_path / "token.json"
        token_data = {
            "access_token": "no-expiry-token",
            "expires": 0,
        }
        token_file.write_text(json.dumps(token_data))

        result = load_token(str(token_file))
        assert result is not None
        assert result["access_token"] == "no-expiry-token"


@pytest.mark.unit
class TestSaveToken:
    """save_token() — persisting token data to file."""

    def test_save_token(self, tmp_path):
        """37. save_token writes JSON to the specified file."""
        token_file = tmp_path / "token.json"
        token_data = {
            "access_token": "saved-token",
            "created": 1000,
            "expires": 999999999999999,
        }
        save_token(token_data, str(token_file))

        assert token_file.exists()
        loaded = json.loads(token_file.read_text())
        assert loaded["access_token"] == "saved-token"
        assert loaded["expires"] == 999999999999999


# ===================================================================
# _parse_date_to_ms tests (lines 279-285)
# ===================================================================

@pytest.mark.unit
class TestParseDateToMs:
    """_parse_date_to_ms() — date string to Unix milliseconds conversion."""

    def test_parse_iso_datetime(self):
        """38. Parses ISO datetime format YYYY-MM-DDTHH:MM:SS."""
        result = _parse_date_to_ms("2024-01-15T10:30:00")
        assert isinstance(result, int)
        assert result > 0

    def test_parse_datetime_with_space(self):
        """39. Parses datetime with space separator YYYY-MM-DD HH:MM:SS."""
        result = _parse_date_to_ms("2024-01-15 10:30:00")
        assert isinstance(result, int)
        assert result > 0

    def test_parse_date_only(self):
        """40. Parses date-only format YYYY-MM-DD."""
        result = _parse_date_to_ms("2024-01-15")
        assert isinstance(result, int)
        assert result > 0

    def test_parse_compact_date(self):
        """41. Parses compact date format YYYYMMDD."""
        result = _parse_date_to_ms("20240115")
        assert isinstance(result, int)
        assert result > 0

    def test_parse_invalid_date_raises(self):
        """42. Raises ValueError for unparseable date string."""
        with pytest.raises(ValueError, match="Cannot parse date"):
            _parse_date_to_ms("not-a-date")

    def test_parse_date_consistency(self):
        """43. ISO and compact formats for same date produce same result."""
        iso_result = _parse_date_to_ms("2024-01-15")
        compact_result = _parse_date_to_ms("20240115")
        assert iso_result == compact_result


# ===================================================================
# resolve_tag tests (lines 333-339)
# ===================================================================

@pytest.mark.unit
class TestResolveTag:
    """EvernoteAPI.resolve_tag() — tag name/GUID resolution."""

    def test_resolve_tag_by_guid(self, evernote_api, mock_note_store):
        """44. resolve_tag returns the GUID when passed a known GUID."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.resolve_tag("tag-1")
        assert result == "tag-1"

    def test_resolve_tag_by_name(self, evernote_api, mock_note_store):
        """45. resolve_tag resolves a tag name (case-insensitive) to its GUID."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.resolve_tag("Parent")
        assert result == "tag-1"

    def test_resolve_tag_by_name_case_insensitive(self, evernote_api, mock_note_store):
        """46. resolve_tag is case-insensitive when matching by name."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.resolve_tag("parent")
        assert result == "tag-1"

        result2 = evernote_api.resolve_tag("CHILD")
        assert result2 == "tag-2"

    def test_resolve_tag_not_found(self, evernote_api, mock_note_store):
        """47. resolve_tag returns None for unknown tag name/GUID."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.resolve_tag("nonexistent-tag")
        assert result is None


# ===================================================================
# tag_names_for_guids tests (line 347)
# ===================================================================

@pytest.mark.unit
class TestTagNamesForGuids:
    """EvernoteAPI.tag_names_for_guids() — GUID list to name list."""

    def test_tag_names_for_guids_with_cache(self, evernote_api, mock_note_store):
        """48. tag_names_for_guids resolves known GUIDs to their names."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.tag_names_for_guids(["tag-1", "tag-2"])
        assert result == ["Parent", "Child"]

    def test_tag_names_for_guids_unknown_guid(self, evernote_api, mock_note_store):
        """49. tag_names_for_guids returns the GUID itself for unknown entries."""
        _populate_tag_cache(evernote_api, mock_note_store)

        result = evernote_api.tag_names_for_guids(["tag-1", "unknown-guid"])
        assert result == ["Parent", "unknown-guid"]

    def test_tag_names_for_guids_empty(self, evernote_api, mock_note_store):
        """50. tag_names_for_guids returns empty list for empty/None input."""
        result = evernote_api.tag_names_for_guids(None)
        assert result == []

        result2 = evernote_api.tag_names_for_guids([])
        assert result2 == []


# ===================================================================
# create_tag, update_tag, expunge_tag tests (lines 449-469)
# ===================================================================

@pytest.mark.unit
class TestCreateTag:
    """EvernoteAPI.create_tag()"""

    def test_create_tag(self, evernote_api, mock_note_store):
        """51. create_tag creates a tag and invalidates cache."""
        # Populate cache first
        _populate_tag_cache(evernote_api, mock_note_store)
        assert evernote_api._tags is not None

        result_tag = MagicMock()
        result_tag.guid = "tag-new"
        result_tag.name = "NewTag"
        result_tag.parentGuid = None
        mock_note_store.createTag.return_value = result_tag

        result = evernote_api.create_tag("NewTag")

        assert result["guid"] == "tag-new"
        assert result["name"] == "NewTag"
        assert result["parentGuid"] is None
        # Cache should be invalidated
        assert evernote_api._tags is None

    def test_create_tag_with_parent(self, evernote_api, mock_note_store):
        """52. create_tag with parent_guid sets the parent."""
        result_tag = MagicMock()
        result_tag.guid = "tag-child-new"
        result_tag.name = "ChildTag"
        result_tag.parentGuid = "tag-1"
        mock_note_store.createTag.return_value = result_tag

        result = evernote_api.create_tag("ChildTag", parent_guid="tag-1")

        assert result["guid"] == "tag-child-new"
        assert result["parentGuid"] == "tag-1"

        # Verify the Tag object passed to createTag
        tag_arg = mock_note_store.createTag.call_args[0][0]
        assert tag_arg.parentGuid == "tag-1"


@pytest.mark.unit
class TestUpdateTag:
    """EvernoteAPI.update_tag()"""

    def test_update_tag(self, evernote_api, mock_note_store):
        """53. update_tag fetches, modifies, and updates a tag."""
        existing_tag = MagicMock()
        existing_tag.guid = "tag-1"
        existing_tag.name = "OldName"
        existing_tag.parentGuid = None
        mock_note_store.getTag.return_value = existing_tag
        mock_note_store.updateTag.return_value = None

        # Populate cache to verify invalidation
        _populate_tag_cache(evernote_api, mock_note_store)
        assert evernote_api._tags is not None

        result = evernote_api.update_tag("tag-1", name="RenamedTag")

        assert result["guid"] == "tag-1"
        assert result["name"] == "RenamedTag"
        mock_note_store.getTag.assert_called_with("tag-1")
        mock_note_store.updateTag.assert_called_once()
        # Cache should be invalidated
        assert evernote_api._tags is None

    def test_update_tag_with_parent(self, evernote_api, mock_note_store):
        """54. update_tag can set a parent GUID."""
        existing_tag = MagicMock()
        existing_tag.guid = "tag-2"
        existing_tag.name = "Child"
        existing_tag.parentGuid = None
        mock_note_store.getTag.return_value = existing_tag
        mock_note_store.updateTag.return_value = None

        result = evernote_api.update_tag("tag-2", parent_guid="tag-1")

        assert result["parentGuid"] == "tag-1"
        # Verify the tag object was mutated
        tag_arg = mock_note_store.updateTag.call_args[0][0]
        assert tag_arg.parentGuid == "tag-1"


@pytest.mark.unit
class TestExpungeTag:
    """EvernoteAPI.expunge_tag()"""

    def test_expunge_tag(self, evernote_api, mock_note_store):
        """55. expunge_tag calls expungeTag and invalidates cache."""
        # Populate cache first
        _populate_tag_cache(evernote_api, mock_note_store)
        assert evernote_api._tags is not None

        mock_note_store.expungeTag.return_value = None

        evernote_api.expunge_tag("tag-1")

        mock_note_store.expungeTag.assert_called_once_with("tag-1")
        assert evernote_api._tags is None


# ===================================================================
# get_resource tests (lines 882-910)
# ===================================================================

@pytest.mark.unit
class TestGetResource:
    """EvernoteAPI.get_resource()"""

    def _make_resource_mock(self, with_body=False):
        """Helper to create a mock resource with optional body data."""
        res = MagicMock()
        res.guid = "res-1"
        res.noteGuid = "note-1"
        res.mime = "image/png"
        res.width = 800
        res.height = 600
        res.data = MagicMock()
        res.data.bodyHash = b'\xab\xcd\xef\x01' * 4
        res.data.size = 2048
        res.attributes = MagicMock()
        res.attributes.fileName = "photo.png"
        if with_body:
            res.data.body = b'\x89PNG\r\n\x1a\n' + b'\x00' * 100
        else:
            res.data.body = None
        return res

    def test_get_resource_by_guid(self, evernote_api, mock_note_store):
        """56. get_resource with resource_guid calls getResource."""
        resource = self._make_resource_mock()
        mock_note_store.getResource.return_value = resource

        result = evernote_api.get_resource(resource_guid="res-1")

        assert result["guid"] == "res-1"
        assert result["noteGuid"] == "note-1"
        assert result["mime"] == "image/png"
        assert result["width"] == 800
        assert result["height"] == 600
        assert result["filename"] == "photo.png"
        assert result["size"] == 2048
        assert result["hash"] is not None
        assert "data_base64" not in result

        mock_note_store.getResource.assert_called_once_with(
            "res-1", False, False, False, False
        )

    def test_get_resource_by_note_guid_and_hash(self, evernote_api, mock_note_store):
        """57. get_resource with note_guid + resource_hash calls getResourceByHash."""
        resource = self._make_resource_mock()
        mock_note_store.getResourceByHash.return_value = resource

        hash_hex = "abcdef01" * 4
        result = evernote_api.get_resource(
            note_guid="note-1", resource_hash=hash_hex
        )

        assert result["guid"] == "res-1"
        assert result["noteGuid"] == "note-1"
        mock_note_store.getResourceByHash.assert_called_once_with(
            "note-1", bytes.fromhex(hash_hex), False, False
        )

    def test_get_resource_with_data(self, evernote_api, mock_note_store):
        """58. get_resource with with_data=True includes base64-encoded body."""
        resource = self._make_resource_mock(with_body=True)
        mock_note_store.getResource.return_value = resource

        result = evernote_api.get_resource(resource_guid="res-1", with_data=True)

        assert "data_base64" in result
        assert result["data_size"] == len(resource.data.body)
        mock_note_store.getResource.assert_called_once_with(
            "res-1", True, False, False, False
        )

    def test_get_resource_missing_params_raises(self, evernote_api, mock_note_store):
        """59. get_resource raises ValueError without resource_guid or note_guid+hash."""
        with pytest.raises(ValueError, match="Provide resource_guid"):
            evernote_api.get_resource()

    def test_get_resource_note_guid_only_raises(self, evernote_api, mock_note_store):
        """60. get_resource raises ValueError with note_guid but no hash."""
        with pytest.raises(ValueError, match="Provide resource_guid"):
            evernote_api.get_resource(note_guid="note-1")


# ===================================================================
# add_resource tests (lines 956-989)
# ===================================================================

@pytest.mark.unit
class TestAddResource:
    """EvernoteAPI.add_resource()"""

    def test_add_resource(self, evernote_api, mock_note_store):
        """61. add_resource attaches data to a note and returns metadata."""
        # Existing note with content
        existing_note = _make_note(
            "note-1", "My Note",
            content="<en-note><p>Hello</p></en-note>",
            resources=None,
        )
        existing_note.resources = None
        mock_note_store.getNote.return_value = existing_note

        # Updated note after attachment
        updated_note = MagicMock()
        updated_note.guid = "note-1"
        updated_note.resources = [MagicMock(), MagicMock()]  # 2 resources total
        mock_note_store.updateNote.return_value = updated_note

        data_bytes = b"fake image data for testing"
        result = evernote_api.add_resource(
            note_guid="note-1",
            data_bytes=data_bytes,
            mime_type="image/jpeg",
            filename="test.jpg",
        )

        assert result["noteGuid"] == "note-1"
        assert result["filename"] == "test.jpg"
        assert result["mime"] == "image/jpeg"
        assert result["size"] == len(data_bytes)
        assert result["totalResources"] == 2

        # Verify getNote was called to fetch current content
        mock_note_store.getNote.assert_called_once_with(
            "note-1", True, False, False, False
        )
        # Verify updateNote was called
        mock_note_store.updateNote.assert_called_once()

        # Verify the note content was updated with en-media tag
        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert "<en-media" in note_arg.content
        assert "image/jpeg" in note_arg.content
        assert "</en-note>" in note_arg.content

    def test_add_resource_to_note_with_existing_resources(self, evernote_api, mock_note_store):
        """62. add_resource appends to existing resources list."""
        existing_resource = MagicMock()
        existing_note = _make_note(
            "note-1", "My Note",
            content="<en-note><p>Hello</p></en-note>",
            resources=[existing_resource],
        )
        mock_note_store.getNote.return_value = existing_note

        updated_note = MagicMock()
        updated_note.guid = "note-1"
        updated_note.resources = [MagicMock(), MagicMock(), MagicMock()]
        mock_note_store.updateNote.return_value = updated_note

        data_bytes = b"new attachment data"
        result = evernote_api.add_resource(
            note_guid="note-1",
            data_bytes=data_bytes,
            mime_type="application/pdf",
            filename="doc.pdf",
        )

        assert result["totalResources"] == 3


# ===================================================================
# test_connection tests (lines 1001-1003)
# ===================================================================

@pytest.mark.unit
class TestTestConnection:
    """EvernoteAPI.test_connection()"""

    def test_test_connection(self, evernote_api, mock_note_store, mock_user_store):
        """63. test_connection returns username, userId, notebookCount."""
        user = MagicMock()
        user.username = "testuser"
        user.id = 12345
        mock_user_store.getUser.return_value = user

        mock_note_store.listNotebooks.return_value = [
            _make_notebook("nb-1", "Default", default=True),
            _make_notebook("nb-2", "Work", default=False),
        ]

        result = evernote_api.test_connection()

        assert result["username"] == "testuser"
        assert result["userId"] == 12345
        assert result["notebookCount"] == 2


# ===================================================================
# update_note_metadata with all optional params (lines 777-792)
# ===================================================================

@pytest.mark.unit
class TestUpdateNoteMetadataAllBranches:
    """EvernoteAPI.update_note_metadata() — cover all optional param branches."""

    def test_update_note_metadata_all_params(self, evernote_api, mock_note_store):
        """64. update_note_metadata with all optional parameters set."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        updated_note = _make_note("note-1", "Updated Title", notebook_guid="nb-2")
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note_metadata(
            guid="note-1",
            title="Updated Title",
            tag_names=["Tag1", "Tag2"],
            notebook_guid="nb-2",
            created="2024-06-15",
            reminder_time="2024-07-01T09:00:00",
            author="John Doe",
            source_url="https://example.com/article",
            latitude=40.7128,
            longitude=-74.0060,
        )

        assert result["guid"] == "note-1"

        # Verify the Note object passed to updateNote
        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert note_arg.guid == "note-1"
        assert note_arg.title == "Updated Title"
        assert note_arg.tagNames == ["Tag1", "Tag2"]
        assert note_arg.tagGuids is None
        assert note_arg.notebookGuid == "nb-2"
        assert note_arg.created is not None  # parsed from "2024-06-15"
        assert note_arg.attributes.reminderTime is not None
        assert note_arg.attributes.reminderOrder is not None
        assert note_arg.attributes.author == "John Doe"
        assert note_arg.attributes.sourceURL == "https://example.com/article"
        assert note_arg.attributes.latitude == 40.7128
        assert note_arg.attributes.longitude == -74.0060

        # getNote should NOT be called when title is provided
        mock_note_store.getNote.assert_not_called()

    def test_update_note_metadata_no_title_fetches_existing(self, evernote_api, mock_note_store):
        """65. update_note_metadata without title fetches existing title."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing = _make_note("note-1", "Existing Title", notebook_guid="nb-1")
        mock_note_store.getNote.return_value = existing

        updated_note = _make_note("note-1", "Existing Title", notebook_guid="nb-1")
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note_metadata(
            guid="note-1",
            notebook_guid="nb-1",
            author="Jane Doe",
        )

        # getNote called with with_content=False
        mock_note_store.getNote.assert_called_once_with(
            "note-1", False, False, False, False
        )
        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert note_arg.title == "Existing Title"
        assert note_arg.attributes.author == "Jane Doe"


# ===================================================================
# update_note with all optional params (lines 833-856)
# ===================================================================

@pytest.mark.unit
class TestUpdateNoteAllBranches:
    """EvernoteAPI.update_note() — cover all optional param branches."""

    def test_update_note_all_params(self, evernote_api, mock_note_store):
        """66. update_note with tag_names, notebook_guid, resources, dates, attrs."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing = _make_note(
            "note-1", "Old Title",
            content="<en-note><p>Old</p></en-note>",
            notebook_guid="nb-1",
        )
        existing.attributes = None  # no existing attributes
        mock_note_store.getNote.return_value = existing

        updated_note = _make_note(
            "note-1", "New Title",
            content="<en-note><p>New</p></en-note>",
            notebook_guid="nb-2",
        )
        mock_note_store.updateNote.return_value = updated_note

        mock_resource = MagicMock()
        mock_resource.guid = "res-new"

        result = evernote_api.update_note(
            guid="note-1",
            title="New Title",
            content_enml="<en-note><p>New</p></en-note>",
            tag_names=["Tag1", "Tag2"],
            notebook_guid="nb-2",
            created="2024-06-15",
            reminder_time="2024-07-01T09:00:00",
            author="Jane Author",
            source_url="https://example.com/source",
            latitude=51.5074,
            longitude=-0.1278,
            resources=[mock_resource],
        )

        assert result["guid"] == "note-1"
        assert result["title"] == "New Title"

        # Verify the Note object passed to updateNote
        note_arg = mock_note_store.updateNote.call_args[0][0]
        assert note_arg.title == "New Title"
        assert note_arg.content == "<en-note><p>New</p></en-note>"
        assert note_arg.tagNames == ["Tag1", "Tag2"]
        assert note_arg.tagGuids is None
        assert note_arg.notebookGuid == "nb-2"
        assert note_arg.resources == [mock_resource]
        assert note_arg.created is not None
        assert note_arg.attributes.reminderTime is not None
        assert note_arg.attributes.reminderOrder is not None
        assert note_arg.attributes.author == "Jane Author"
        assert note_arg.attributes.sourceURL == "https://example.com/source"
        assert note_arg.attributes.latitude == 51.5074
        assert note_arg.attributes.longitude == -0.1278

    def test_update_note_with_existing_attributes(self, evernote_api, mock_note_store):
        """67. update_note preserves existing NoteAttributes when present."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        existing = _make_note(
            "note-1", "Title",
            content="<en-note><p>Content</p></en-note>",
            notebook_guid="nb-1",
        )
        from evernote.edam.type.ttypes import NoteAttributes
        existing.attributes = NoteAttributes()
        existing.attributes.author = "Original Author"
        existing.attributes.reminderOrder = None  # no existing reminder
        mock_note_store.getNote.return_value = existing

        updated_note = _make_note("note-1", "Title", notebook_guid="nb-1")
        mock_note_store.updateNote.return_value = updated_note

        result = evernote_api.update_note(
            guid="note-1",
            reminder_time="2024-12-25",
            author="New Author",
        )

        note_arg = mock_note_store.updateNote.call_args[0][0]
        # Author should be overwritten
        assert note_arg.attributes.author == "New Author"
        # Reminder should be set and reminderOrder should be created since it was None
        assert note_arg.attributes.reminderTime is not None
        assert note_arg.attributes.reminderOrder is not None


# ===================================================================
# get_note_version with resources (lines 643-644)
# ===================================================================

@pytest.mark.unit
class TestGetNoteVersionWithResources:
    """EvernoteAPI.get_note_version() — version with resources."""

    def test_get_note_version_with_resources(self, evernote_api, mock_note_store):
        """68. get_note_version includes resources when present on the version."""
        _populate_notebook_cache(evernote_api, mock_note_store)
        _populate_tag_cache(evernote_api, mock_note_store)

        # Create a resource
        res_data = MagicMock()
        res_data.bodyHash = b'\xab\xcd\xef\x01' * 4
        res_data.size = 512
        resource = MagicMock()
        resource.guid = "res-v1"
        resource.mime = "image/jpeg"
        resource.data = res_data
        resource.attributes = MagicMock()
        resource.attributes.fileName = "version_photo.jpg"
        resource.width = 1024
        resource.height = 768

        version_note = _make_note(
            "note-1", "Version Title",
            content="<en-note><p>Version content</p></en-note>",
            notebook_guid="nb-1",
            tag_guids=["tag-1"],
            resources=[resource],
        )
        mock_note_store.getNoteVersion.return_value = version_note

        result = evernote_api.get_note_version("note-1", 100)

        assert result["guid"] == "note-1"
        assert result["title"] == "Version Title"
        assert len(result["resources"]) == 1
        assert result["resources"][0]["guid"] == "res-v1"
        assert result["resources"][0]["mime"] == "image/jpeg"
        assert result["resources"][0]["filename"] == "version_photo.jpg"
        assert result["resources"][0]["width"] == 1024
        assert result["resources"][0]["height"] == 768
        assert result["resources"][0]["size"] == 512
        assert result["resources"][0]["hash"] is not None


# ===================================================================
# create_note with resources (line 713)
# ===================================================================

@pytest.mark.unit
class TestCreateNoteWithResources:
    """EvernoteAPI.create_note() — with resources attached."""

    def test_create_note_with_resources(self, evernote_api, mock_note_store):
        """69. create_note attaches resources to the note object."""
        _populate_notebook_cache(evernote_api, mock_note_store)

        mock_resource = MagicMock()
        mock_resource.guid = "res-new"

        created_note = _make_note(
            "note-new", "Note With Resource", notebook_guid="nb-1",
            created=1700000000000,
        )
        mock_note_store.createNote.return_value = created_note

        result = evernote_api.create_note(
            title="Note With Resource",
            content_enml="<en-note><p>Body with image</p></en-note>",
            notebook_guid="nb-1",
            tag_names=["Tag1"],
            resources=[mock_resource],
        )

        assert result["guid"] == "note-new"
        assert result["title"] == "Note With Resource"

        # Verify the Note object had resources set
        note_arg = mock_note_store.createNote.call_args[0][0]
        assert note_arg.resources == [mock_resource]
        assert note_arg.tagNames == ["Tag1"]
        assert note_arg.notebookGuid == "nb-1"
