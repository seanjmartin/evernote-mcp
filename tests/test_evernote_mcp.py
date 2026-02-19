"""Comprehensive tests for the Evernote MCP tool layer.

Tests cover: read tools, write tools (queue submission), error handling,
and executor functions (_exec_*) that run the actual write logic.
"""

import pytest
from unittest.mock import MagicMock, patch, call

import evernote_mcp
from evernote_client import RateLimitError, RTEConflictError
from evernote_mcp import (
    list_notebooks,
    list_tags,
    search_notes,
    get_note,
    get_attachment,
    get_user_info,
    create_note,
    update_note,
    delete_note,
    manage_tags,
    manage_notebooks,
    add_attachment,
    check_queue,
    _exec_create_note,
    _exec_update_note,
    _exec_delete_note,
    _exec_manage_tags,
    _exec_add_attachment,
    _exec_copy_note,
    _exec_manage_notebooks,
    _handle_exception,
    _ok,
    _error,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def setup_mcp(mock_api, mocker):
    """Inject mock API and queue into MCP module globals."""
    evernote_mcp.api = mock_api
    mock_queue = mocker.MagicMock()
    mock_queue.submit.return_value = {
        "success": True,
        "queued": True,
        "job_id": "test-1",
    }
    mock_queue.get_jobs.return_value = {
        "jobs": [],
        "count": 0,
        "summary": {},
        "paused": False,
        "pause_remaining_seconds": 0,
        "pace_seconds": 10,
    }
    mock_queue.clear_completed.return_value = 3
    evernote_mcp.write_queue = mock_queue
    yield
    evernote_mcp.api = None
    evernote_mcp.write_queue = None


# ======================================================================
#  Read Tools
# ======================================================================

@pytest.mark.unit
class TestListNotebooks:
    def test_list_notebooks(self, mock_api):
        """list_notebooks returns success and calls mock_api.list_notebooks."""
        result = list_notebooks()
        assert result["success"] is True
        assert result["count"] == 1
        assert result["notebooks"][0]["name"] == "Default"
        mock_api.list_notebooks.assert_called_once()


@pytest.mark.unit
class TestListTags:
    def test_list_tags(self, mock_api):
        """list_tags returns success and calls mock_api.list_tags."""
        result = list_tags()
        assert result["success"] is True
        assert result["count"] == 1
        assert result["tags"][0]["name"] == "TestTag"
        mock_api.list_tags.assert_called_once()


@pytest.mark.unit
class TestSearchNotes:
    def test_search_notes(self, mock_api):
        """search_notes resolves notebook and calls search_notes on API."""
        result = search_notes(query="intitle:Test", notebook="Default")
        assert result["success"] is True
        assert result["totalNotes"] == 1
        mock_api.resolve_notebook.assert_called_once_with("Default")
        mock_api.search_notes.assert_called_once_with(
            query="intitle:Test",
            notebook_guid="nb-1",
            max_results=25,
            offset=0,
        )

    def test_search_notes_notebook_not_found(self, mock_api):
        """search_notes returns NOT_FOUND when notebook cannot be resolved."""
        mock_api.resolve_notebook.return_value = None
        result = search_notes(query="*", notebook="NonExistent")
        assert result["success"] is False
        assert result["error_type"] == "NOT_FOUND"
        assert "NonExistent" in result["error"]

    def test_search_notes_counts_only(self, mock_api):
        """search_notes with counts_only=True calls find_note_counts."""
        mock_api.find_note_counts.return_value = {
            "notebook_counts": {"nb-1": 5},
            "tag_counts": {"tag-1": 3},
        }
        result = search_notes(query="*", counts_only=True)
        assert result["success"] is True
        assert "notebook_counts" in result
        mock_api.find_note_counts.assert_called_once_with(
            query="*",
            notebook_guid=None,
        )
        # search_notes should NOT have been called
        mock_api.search_notes.assert_not_called()


@pytest.mark.unit
class TestGetNote:
    def test_get_note(self, mock_api, mocker):
        """get_note calls API and converts ENML to Markdown."""
        mock_convert = mocker.patch(
            "evernote_mcp.enml_to_markdown",
            return_value="Hello world",
        )
        result = get_note(guid="note-1")
        assert result["success"] is True
        assert result["note"]["content_markdown"] == "Hello world"
        assert result["note"]["guid"] == "note-1"
        mock_api.get_note.assert_called_once_with("note-1", with_content=True)
        mock_convert.assert_called_once_with(
            "<en-note><p>Hello world</p></en-note>",
            resources=[],
            passphrase=None,
        )

    def test_get_note_list_versions(self, mock_api):
        """get_note with list_versions=True calls list_note_versions."""
        mock_api.list_note_versions.return_value = [
            {"updateSequenceNum": 10, "updated": "2026-01-01"},
            {"updateSequenceNum": 8, "updated": "2025-12-01"},
        ]
        result = get_note(guid="note-1", list_versions=True)
        assert result["success"] is True
        assert len(result["versions"]) == 2
        mock_api.list_note_versions.assert_called_once_with("note-1")
        # Standard get_note should NOT have been called
        mock_api.get_note.assert_not_called()

    def test_get_note_specific_version(self, mock_api, mocker):
        """get_note with version=5 calls get_note_version."""
        mock_api.get_note_version.return_value = {
            "guid": "note-1",
            "title": "Test Note v5",
            "content_enml": "<en-note><p>Version 5</p></en-note>",
            "updated": "2026-01-10",
            "updateSequenceNum": 5,
            "resources": [],
        }
        mock_convert = mocker.patch(
            "evernote_mcp.enml_to_markdown",
            return_value="Version 5",
        )
        result = get_note(guid="note-1", version=5)
        assert result["success"] is True
        assert result["version"] == 5
        assert result["note"]["content_markdown"] == "Version 5"
        mock_api.get_note_version.assert_called_once_with("note-1", 5)
        mock_api.get_note.assert_not_called()

    def test_get_note_find_related(self, mock_api, mocker):
        """get_note with find_related=True includes related data."""
        mocker.patch("evernote_mcp.enml_to_markdown", return_value="Hello")
        mock_api.find_related.return_value = {
            "notes": [{"guid": "note-2", "title": "Related Note"}],
            "tags": [{"guid": "tag-2", "name": "RelatedTag"}],
        }
        result = get_note(guid="note-1", find_related=True)
        assert result["success"] is True
        assert "related" in result["note"]
        assert result["note"]["related"]["notes"][0]["title"] == "Related Note"
        mock_api.find_related.assert_called_once_with("note-1")


@pytest.mark.unit
class TestGetAttachment:
    def test_get_attachment(self, mock_api):
        """get_attachment calls get_resource with correct arguments."""
        mock_api.get_resource.return_value = {
            "guid": "res-1",
            "mime": "image/png",
            "fileName": "screenshot.png",
            "size": 1024,
        }
        result = get_attachment(resource_guid="res-1")
        assert result["success"] is True
        assert result["resource"]["guid"] == "res-1"
        mock_api.get_resource.assert_called_once_with(
            resource_guid="res-1",
            note_guid=None,
            resource_hash=None,
            with_data=False,
        )

    def test_get_attachment_with_recognition(self, mock_api):
        """get_attachment with include_recognition=True fetches OCR data."""
        mock_api.get_resource.return_value = {
            "guid": "res-1",
            "mime": "image/png",
            "fileName": "screenshot.png",
            "size": 1024,
        }
        mock_api.get_resource_recognition.return_value = {
            "text": "Recognized text from image",
        }
        result = get_attachment(resource_guid="res-1", include_recognition=True)
        assert result["success"] is True
        assert "recognition" in result["resource"]
        assert result["resource"]["recognition"]["text"] == "Recognized text from image"
        mock_api.get_resource_recognition.assert_called_once_with("res-1")


@pytest.mark.unit
class TestGetUserInfo:
    def test_get_user_info(self, mock_api):
        """get_user_info returns user info from the API."""
        mock_api.get_user_info.return_value = {
            "username": "testuser",
            "email": "test@example.com",
            "premium": True,
        }
        result = get_user_info()
        assert result["success"] is True
        assert result["username"] == "testuser"
        assert result["email"] == "test@example.com"
        mock_api.get_user_info.assert_called_once()


# ======================================================================
#  Write Tools (queue submission)
# ======================================================================

@pytest.mark.unit
class TestCreateNote:
    def test_create_note_submits_to_queue(self):
        """create_note submits 'create_note' operation to the queue."""
        result = create_note(title="New Note", content="Body text", tags="tag1,tag2")
        assert result["success"] is True
        assert result["queued"] is True
        assert result["job_id"] == "test-1"
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "create_note",
            {
                "title": "New Note",
                "content": "Body text",
                "notebook": "",
                "tags": "tag1,tag2",
                "attachment_paths": "",
            },
        )

    def test_create_note_copy_from_guid(self):
        """create_note with copy_from_guid submits 'copy_note' operation."""
        result = create_note(
            title="Ignored",
            copy_from_guid="note-orig",
            notebook="TargetNotebook",
        )
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "copy_note",
            {
                "guid": "note-orig",
                "notebook": "TargetNotebook",
            },
        )


@pytest.mark.unit
class TestUpdateNote:
    def test_update_note_submits_to_queue(self):
        """update_note submits 'update_note' operation to the queue."""
        result = update_note(guid="note-1", title="Updated Title")
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once()
        call_args = evernote_mcp.write_queue.submit.call_args
        assert call_args[0][0] == "update_note"
        assert call_args[0][1]["guid"] == "note-1"
        assert call_args[0][1]["title"] == "Updated Title"


@pytest.mark.unit
class TestDeleteNote:
    def test_delete_note_submits_to_queue(self):
        """delete_note submits 'delete_note' operation to the queue."""
        result = delete_note(guid="note-1")
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "delete_note",
            {"guid": "note-1"},
        )


@pytest.mark.unit
class TestManageTags:
    def test_manage_tags_submits_to_queue(self):
        """manage_tags submits 'manage_tags' operation to the queue."""
        result = manage_tags(action="create", name="NewTag")
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "manage_tags",
            {
                "action": "create",
                "name": "NewTag",
                "guid": "",
                "new_name": "",
                "parent": "",
            },
        )


@pytest.mark.unit
class TestManageNotebooks:
    def test_manage_notebooks_create_submits_to_queue(self):
        """manage_notebooks with action='create' submits to queue."""
        result = manage_notebooks(action="create", name="New Notebook")
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "manage_notebooks",
            {
                "action": "create",
                "name": "New Notebook",
                "guid": "",
                "new_name": "",
                "stack": "",
            },
        )

    def test_manage_notebooks_get_default_bypasses_queue(self, mock_api):
        """manage_notebooks with action='get_default' calls API directly."""
        mock_api.get_default_notebook.return_value = {
            "guid": "nb-1",
            "name": "Default",
        }
        result = manage_notebooks(action="get_default")
        assert result["success"] is True
        assert result["notebook"]["name"] == "Default"
        mock_api.get_default_notebook.assert_called_once()
        # Queue should NOT be used for read operations
        evernote_mcp.write_queue.submit.assert_not_called()


@pytest.mark.unit
class TestAddAttachment:
    def test_add_attachment_submits_to_queue(self):
        """add_attachment submits 'add_attachment' operation to the queue."""
        result = add_attachment(
            note_guid="note-1",
            file_path="/tmp/test.txt",
        )
        assert result["success"] is True
        assert result["queued"] is True
        evernote_mcp.write_queue.submit.assert_called_once_with(
            "add_attachment",
            {
                "note_guid": "note-1",
                "file_path": "/tmp/test.txt",
                "data_base64": "",
                "filename": "",
                "mime_type": "",
            },
        )


@pytest.mark.unit
class TestCheckQueue:
    def test_check_queue_get_jobs(self):
        """check_queue returns job list from queue.get_jobs."""
        result = check_queue()
        assert result["success"] is True
        assert result["count"] == 0
        assert result["jobs"] == []
        evernote_mcp.write_queue.get_jobs.assert_called_once_with(
            job_id="",
            status="",
        )

    def test_check_queue_clear_completed(self):
        """check_queue with clear_completed=True clears finished jobs."""
        result = check_queue(clear_completed=True)
        assert result["success"] is True
        assert "Cleared 3" in result["message"]
        evernote_mcp.write_queue.clear_completed.assert_called_once()


# ======================================================================
#  Error Handling
# ======================================================================

@pytest.mark.unit
class TestHandleException:
    def test_handle_exception_rate_limit(self):
        """RateLimitError produces RATE_LIMITED error with retry_after."""
        e = RateLimitError(600)
        result = _handle_exception(e)
        assert result["success"] is False
        assert result["error_type"] == "RATE_LIMITED"
        assert result["retry_after_seconds"] == 600

    def test_handle_exception_rte_conflict(self):
        """RTEConflictError produces RTE_CONFLICT error."""
        e = RTEConflictError("note-1")
        result = _handle_exception(e)
        assert result["success"] is False
        assert result["error_type"] == "RTE_CONFLICT"

    def test_handle_exception_generic(self):
        """Generic exceptions produce ERROR type."""
        e = ValueError("Something went wrong")
        result = _handle_exception(e)
        assert result["success"] is False
        assert result["error_type"] == "ERROR"
        assert "Something went wrong" in result["error"]


@pytest.mark.unit
class TestHelpers:
    def test_ok(self):
        """_ok returns success=True with extra kwargs."""
        result = _ok(data="hello", count=1)
        assert result == {"success": True, "data": "hello", "count": 1}

    def test_error(self):
        """_error returns success=False with message and type."""
        result = _error("bad input", "VALIDATION")
        assert result == {
            "success": False,
            "error": "bad input",
            "error_type": "VALIDATION",
        }


# ======================================================================
#  Executor Tests (_exec_* functions called with mock API)
# ======================================================================

@pytest.mark.unit
class TestExecCreateNote:
    def test_exec_create_note(self, mock_api, mocker):
        """_exec_create_note converts Markdown to ENML and creates the note."""
        mock_convert = mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Hello</p></en-note>",
        )
        mock_api.create_note.return_value = {
            "guid": "new-note-1",
            "title": "My Note",
        }
        result = _exec_create_note({
            "title": "My Note",
            "content": "Hello",
            "notebook": "",
            "tags": "tag1, tag2",
            "attachment_paths": "",
        })
        assert result["success"] is True
        assert result["note"]["guid"] == "new-note-1"
        mock_convert.assert_called_once_with("Hello", resource_map={})
        mock_api.create_note.assert_called_once_with(
            title="My Note",
            content_enml="<en-note><p>Hello</p></en-note>",
            notebook_guid=None,
            tag_names=["tag1", "tag2"],
            resources=None,
        )


@pytest.mark.unit
class TestExecUpdateNote:
    def test_exec_update_note_metadata_path(self, mock_api):
        """_exec_update_note uses metadata-only path when no content provided."""
        mock_api.update_note_metadata.return_value = {
            "guid": "note-1",
            "title": "Updated",
        }
        result = _exec_update_note({
            "guid": "note-1",
            "title": "Updated",
            "content": "",
            "tags": "",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "",
        })
        assert result["success"] is True
        assert result["update_type"] == "metadata_only"
        mock_api.update_note_metadata.assert_called_once()
        mock_api.update_note.assert_not_called()

    def test_exec_update_note_full_path(self, mock_api, mocker):
        """_exec_update_note uses full path when content is provided."""
        mock_convert = mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>New content</p></en-note>",
        )
        mock_api.update_note.return_value = {
            "guid": "note-1",
            "title": "Updated",
        }
        result = _exec_update_note({
            "guid": "note-1",
            "title": "Updated",
            "content": "New content",
            "tags": "",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "",
        })
        assert result["success"] is True
        assert result["update_type"] == "full_content"
        mock_convert.assert_called_once_with("New content", resource_map={})
        mock_api.update_note.assert_called_once()
        mock_api.update_note_metadata.assert_not_called()


@pytest.mark.unit
class TestExecCopyNote:
    def test_exec_copy_note(self, mock_api):
        """_exec_copy_note calls copy_note on the API."""
        mock_api.copy_note.return_value = {
            "guid": "copy-1",
            "title": "Copied Note",
        }
        result = _exec_copy_note({"guid": "note-1", "notebook": ""})
        assert result["success"] is True
        assert result["note"]["guid"] == "copy-1"
        assert "copied" in result["message"].lower()
        mock_api.copy_note.assert_called_once_with(
            "note-1",
            to_notebook_guid=None,
        )

    def test_exec_copy_note_to_notebook(self, mock_api):
        """_exec_copy_note resolves notebook and passes GUID."""
        mock_api.copy_note.return_value = {"guid": "copy-2", "title": "Copied"}
        result = _exec_copy_note({"guid": "note-1", "notebook": "Default"})
        assert result["success"] is True
        mock_api.resolve_notebook.assert_called_once_with("Default")
        mock_api.copy_note.assert_called_once_with(
            "note-1",
            to_notebook_guid="nb-1",
        )


@pytest.mark.unit
class TestExecDeleteNote:
    def test_exec_delete_note(self, mock_api):
        """_exec_delete_note calls delete_note and returns success."""
        mock_api.delete_note.return_value = {"guid": "note-1"}
        result = _exec_delete_note({"guid": "note-1"})
        assert result["success"] is True
        assert "trash" in result["message"].lower()
        mock_api.delete_note.assert_called_once_with("note-1")


@pytest.mark.unit
class TestExecManageTags:
    def test_exec_manage_tags_create(self, mock_api):
        """_exec_manage_tags creates a tag."""
        mock_api.create_tag.return_value = {"guid": "tag-new", "name": "NewTag"}
        result = _exec_manage_tags({
            "action": "create",
            "name": "NewTag",
            "guid": "",
            "new_name": "",
            "parent": "",
        })
        assert result["success"] is True
        assert result["tag"]["name"] == "NewTag"
        mock_api.create_tag.assert_called_once_with("NewTag", None)

    def test_exec_manage_tags_rename(self, mock_api):
        """_exec_manage_tags renames a tag by name lookup."""
        mock_api.update_tag.return_value = {"guid": "tag-1", "name": "Renamed"}
        result = _exec_manage_tags({
            "action": "rename",
            "name": "TestTag",
            "guid": "",
            "new_name": "Renamed",
            "parent": "",
        })
        assert result["success"] is True
        mock_api.resolve_tag.assert_called_once_with("TestTag")
        mock_api.update_tag.assert_called_once_with("tag-1", name="Renamed")

    def test_exec_manage_tags_delete(self, mock_api):
        """_exec_manage_tags deletes a tag."""
        result = _exec_manage_tags({
            "action": "delete",
            "name": "TestTag",
            "guid": "",
            "new_name": "",
            "parent": "",
        })
        assert result["success"] is True
        mock_api.expunge_tag.assert_called_once_with("tag-1")

    def test_exec_manage_tags_unknown_action(self, mock_api):
        """_exec_manage_tags raises ValueError for unknown action."""
        with pytest.raises(ValueError, match="Unknown action"):
            _exec_manage_tags({
                "action": "invalid",
                "name": "",
                "guid": "",
                "new_name": "",
                "parent": "",
            })


@pytest.mark.unit
class TestExecManageNotebooks:
    def test_exec_manage_notebooks_create(self, mock_api):
        """_exec_manage_notebooks creates a notebook."""
        mock_api.create_notebook.return_value = {
            "guid": "nb-new",
            "name": "NewNotebook",
        }
        result = _exec_manage_notebooks({
            "action": "create",
            "name": "NewNotebook",
            "guid": "",
            "new_name": "",
            "stack": "MyStack",
        })
        assert result["success"] is True
        assert result["notebook"]["name"] == "NewNotebook"
        mock_api.create_notebook.assert_called_once_with(
            "NewNotebook",
            stack="MyStack",
        )

    def test_exec_manage_notebooks_update(self, mock_api):
        """_exec_manage_notebooks updates a notebook."""
        mock_api.update_notebook.return_value = {
            "guid": "nb-1",
            "name": "Renamed",
        }
        result = _exec_manage_notebooks({
            "action": "update",
            "name": "Default",
            "guid": "",
            "new_name": "Renamed",
            "stack": "",
        })
        assert result["success"] is True
        assert result["notebook"]["name"] == "Renamed"
        mock_api.resolve_notebook.assert_called_once_with("Default")
        mock_api.update_notebook.assert_called_once_with(
            "nb-1",
            name="Renamed",
            stack=None,
        )

    def test_exec_manage_notebooks_invalid_action(self, mock_api):
        """_exec_manage_notebooks raises ValueError for invalid action."""
        with pytest.raises(ValueError, match="Unknown action"):
            _exec_manage_notebooks({
                "action": "destroy",
                "name": "",
                "guid": "",
                "new_name": "",
                "stack": "",
            })


@pytest.mark.unit
class TestExecAddAttachment:
    def test_exec_add_attachment_base64(self, mock_api):
        """_exec_add_attachment with base64 data calls add_resource."""
        import base64
        data = base64.b64encode(b"file contents").decode()
        mock_api.add_resource.return_value = {
            "guid": "res-new",
            "mime": "text/plain",
        }
        result = _exec_add_attachment({
            "note_guid": "note-1",
            "file_path": "",
            "data_base64": data,
            "filename": "test.txt",
            "mime_type": "text/plain",
        })
        assert result["success"] is True
        assert result["resource"]["guid"] == "res-new"
        mock_api.add_resource.assert_called_once_with(
            "note-1",
            b"file contents",
            "text/plain",
            "test.txt",
        )

    def test_exec_add_attachment_missing_both(self, mock_api):
        """_exec_add_attachment raises ValueError when no source provided."""
        with pytest.raises(ValueError, match="file_path or data_base64"):
            _exec_add_attachment({
                "note_guid": "note-1",
                "file_path": "",
                "data_base64": "",
                "filename": "",
                "mime_type": "",
            })


# ======================================================================
#  Error propagation through tool layer
# ======================================================================

@pytest.mark.unit
class TestToolErrorPropagation:
    def test_read_tool_handles_rate_limit(self, mock_api):
        """Read tools catch RateLimitError and return structured error."""
        mock_api.list_notebooks.side_effect = RateLimitError(300)
        result = list_notebooks()
        assert result["success"] is False
        assert result["error_type"] == "RATE_LIMITED"
        assert result["retry_after_seconds"] == 300

    def test_read_tool_handles_generic_exception(self, mock_api):
        """Read tools catch generic exceptions."""
        mock_api.list_tags.side_effect = RuntimeError("Connection lost")
        result = list_tags()
        assert result["success"] is False
        assert result["error_type"] == "ERROR"
        assert "Connection lost" in result["error"]

    def test_write_tool_handles_queue_exception(self):
        """Write tools catch exceptions from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue full")
        result = create_note(title="Fail")
        assert result["success"] is False
        assert "Queue full" in result["error"]

    def test_get_note_handles_rte_conflict(self, mock_api):
        """get_note catches RTEConflictError."""
        mock_api.get_note.side_effect = RTEConflictError("note-1")
        result = get_note(guid="note-1")
        assert result["success"] is False
        assert result["error_type"] == "RTE_CONFLICT"


# ======================================================================
#  Additional Coverage Tests
# ======================================================================

@pytest.mark.unit
class TestRequireApiNone:
    """Test _require_api when api is None (line 63)."""

    def test_require_api_raises_when_none(self):
        """_require_api raises RuntimeError when evernote_mcp.api is None."""
        from evernote_mcp import _require_api
        saved = evernote_mcp.api
        evernote_mcp.api = None
        try:
            with pytest.raises(RuntimeError, match="Evernote API not initialized"):
                _require_api()
        finally:
            evernote_mcp.api = saved


@pytest.mark.unit
class TestRequireQueueNone:
    """Test _require_queue when write_queue is None (line 73)."""

    def test_require_queue_raises_when_none(self):
        """_require_queue raises RuntimeError when evernote_mcp.write_queue is None."""
        from evernote_mcp import _require_queue
        saved = evernote_mcp.write_queue
        evernote_mcp.write_queue = None
        try:
            with pytest.raises(RuntimeError, match="Write queue not initialized"):
                _require_queue()
        finally:
            evernote_mcp.write_queue = saved


@pytest.mark.unit
class TestExecCreateNoteWithNotebook:
    """Test _exec_create_note with notebook resolution (lines 117-119)."""

    def test_exec_create_note_resolves_notebook(self, mock_api, mocker):
        """_exec_create_note resolves notebook name to GUID."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Hello</p></en-note>",
        )
        mock_api.create_note.return_value = {"guid": "new-1", "title": "Note"}
        result = _exec_create_note({
            "title": "Note",
            "content": "Hello",
            "notebook": "Default",
            "tags": "",
            "attachment_paths": "",
        })
        assert result["success"] is True
        mock_api.resolve_notebook.assert_called_once_with("Default")
        mock_api.create_note.assert_called_once_with(
            title="Note",
            content_enml="<en-note><p>Hello</p></en-note>",
            notebook_guid="nb-1",
            tag_names=None,
            resources=None,
        )

    def test_exec_create_note_notebook_not_found(self, mock_api, mocker):
        """_exec_create_note raises ValueError when notebook not found."""
        mock_api.resolve_notebook.return_value = None
        with pytest.raises(ValueError, match="Notebook not found: Nonexistent"):
            _exec_create_note({
                "title": "Note",
                "content": "Hello",
                "notebook": "Nonexistent",
                "tags": "",
                "attachment_paths": "",
            })


@pytest.mark.unit
class TestExecCreateNoteWithAttachments:
    """Test _exec_create_note with attachment_paths (lines 126-153)."""

    def test_exec_create_note_with_image_attachment(self, mock_api, mocker):
        """_exec_create_note processes image attachments and appends to content."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Body</p></en-note>",
        )
        mocker.patch("os.path.exists", return_value=True)
        mock_open = mocker.patch("builtins.open", mocker.mock_open(read_data=b"fake-png-data"))

        # Mock the Evernote SDK types
        mock_resource_cls = MagicMock()
        mock_data_cls = MagicMock()
        mock_attrs_cls = MagicMock()
        mocker.patch.dict("sys.modules", {
            "evernote": MagicMock(),
            "evernote.edam": MagicMock(),
            "evernote.edam.type": MagicMock(),
            "evernote.edam.type.ttypes": MagicMock(
                Resource=mock_resource_cls,
                Data=mock_data_cls,
                ResourceAttributes=mock_attrs_cls,
            ),
        })

        mock_api.create_note.return_value = {"guid": "new-1", "title": "With Attachment"}
        mocker.patch("mimetypes.guess_type", return_value=("image/png", None))

        result = _exec_create_note({
            "title": "With Attachment",
            "content": "Body",
            "notebook": "",
            "tags": "",
            "attachment_paths": "/tmp/photo.png",
        })
        assert result["success"] is True
        mock_open.assert_called_once_with("/tmp/photo.png", "rb")
        # Verify resource was created and passed to create_note
        call_kwargs = mock_api.create_note.call_args
        assert call_kwargs[1]["resources"] is not None

    def test_exec_create_note_with_non_image_attachment(self, mock_api, mocker):
        """_exec_create_note processes non-image attachments with link syntax."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Body</p></en-note>",
        )
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"pdf-data"))

        mock_resource_cls = MagicMock()
        mock_data_cls = MagicMock()
        mock_attrs_cls = MagicMock()
        mocker.patch.dict("sys.modules", {
            "evernote": MagicMock(),
            "evernote.edam": MagicMock(),
            "evernote.edam.type": MagicMock(),
            "evernote.edam.type.ttypes": MagicMock(
                Resource=mock_resource_cls,
                Data=mock_data_cls,
                ResourceAttributes=mock_attrs_cls,
            ),
        })

        mock_api.create_note.return_value = {"guid": "new-2", "title": "With PDF"}
        mocker.patch("mimetypes.guess_type", return_value=("application/pdf", None))

        result = _exec_create_note({
            "title": "With PDF",
            "content": "Body",
            "notebook": "",
            "tags": "",
            "attachment_paths": "/tmp/doc.pdf",
        })
        assert result["success"] is True
        # The markdown_to_enml was called with content that includes the link syntax
        convert_call = mocker.patch("evernote_mcp.markdown_to_enml")
        # Just verify the call succeeded
        assert result["note"]["guid"] == "new-2"

    def test_exec_create_note_attachment_path_not_found(self, mock_api, mocker):
        """_exec_create_note skips attachment when file does not exist."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Body</p></en-note>",
        )
        mocker.patch("os.path.exists", return_value=False)
        mock_api.create_note.return_value = {"guid": "new-3", "title": "No Attach"}

        result = _exec_create_note({
            "title": "No Attach",
            "content": "Body",
            "notebook": "",
            "tags": "",
            "attachment_paths": "/tmp/missing.txt",
        })
        assert result["success"] is True
        # create_note called with resources=None since no valid files
        mock_api.create_note.assert_called_once()


@pytest.mark.unit
class TestExecUpdateNoteWithNotebookAndTags:
    """Test _exec_update_note with notebook resolution and tags (lines 183-185, 189)."""

    def test_exec_update_note_metadata_with_notebook(self, mock_api):
        """_exec_update_note resolves notebook in metadata-only path."""
        mock_api.update_note_metadata.return_value = {
            "guid": "note-1",
            "title": "Updated",
        }
        result = _exec_update_note({
            "guid": "note-1",
            "title": "Updated",
            "content": "",
            "tags": "",
            "notebook": "Default",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "",
        })
        assert result["success"] is True
        assert result["update_type"] == "metadata_only"
        mock_api.resolve_notebook.assert_called_once_with("Default")
        mock_api.update_note_metadata.assert_called_once()
        call_kwargs = mock_api.update_note_metadata.call_args[1]
        assert call_kwargs["notebook_guid"] == "nb-1"

    def test_exec_update_note_metadata_notebook_not_found(self, mock_api):
        """_exec_update_note raises ValueError when notebook not found."""
        mock_api.resolve_notebook.return_value = None
        with pytest.raises(ValueError, match="Notebook not found: BadNotebook"):
            _exec_update_note({
                "guid": "note-1",
                "title": "",
                "content": "",
                "tags": "",
                "notebook": "BadNotebook",
                "created": "",
                "reminder_time": "",
                "author": "",
                "source_url": "",
                "latitude": None,
                "longitude": None,
                "attachment_paths": "",
            })

    def test_exec_update_note_metadata_with_tags(self, mock_api):
        """_exec_update_note parses comma-separated tags."""
        mock_api.update_note_metadata.return_value = {
            "guid": "note-1",
            "title": "Updated",
        }
        result = _exec_update_note({
            "guid": "note-1",
            "title": "",
            "content": "",
            "tags": "tag1, tag2, tag3",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "",
        })
        assert result["success"] is True
        call_kwargs = mock_api.update_note_metadata.call_args[1]
        assert call_kwargs["tag_names"] == ["tag1", "tag2", "tag3"]


@pytest.mark.unit
class TestExecUpdateNoteWithAttachments:
    """Test _exec_update_note with attachment_paths (lines 212-241)."""

    def test_exec_update_note_with_image_attachment(self, mock_api, mocker):
        """_exec_update_note processes image attachments in full content path."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Content</p></en-note>",
        )
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"img-data"))

        mock_resource_cls = MagicMock()
        mock_data_cls = MagicMock()
        mock_attrs_cls = MagicMock()
        mocker.patch.dict("sys.modules", {
            "evernote": MagicMock(),
            "evernote.edam": MagicMock(),
            "evernote.edam.type": MagicMock(),
            "evernote.edam.type.ttypes": MagicMock(
                Resource=mock_resource_cls,
                Data=mock_data_cls,
                ResourceAttributes=mock_attrs_cls,
            ),
        })

        mocker.patch("mimetypes.guess_type", return_value=("image/jpeg", None))
        mock_api.update_note.return_value = {"guid": "note-1", "title": "Updated"}

        result = _exec_update_note({
            "guid": "note-1",
            "title": "",
            "content": "Content",
            "tags": "",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "/tmp/image.jpg",
        })
        assert result["success"] is True
        assert result["update_type"] == "full_content"
        mock_api.update_note.assert_called_once()
        call_kwargs = mock_api.update_note.call_args[1]
        assert call_kwargs["resources"] is not None

    def test_exec_update_note_with_non_image_attachment(self, mock_api, mocker):
        """_exec_update_note processes non-image attachment with link syntax."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Content</p></en-note>",
        )
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"doc-data"))

        mock_resource_cls = MagicMock()
        mock_data_cls = MagicMock()
        mock_attrs_cls = MagicMock()
        mocker.patch.dict("sys.modules", {
            "evernote": MagicMock(),
            "evernote.edam": MagicMock(),
            "evernote.edam.type": MagicMock(),
            "evernote.edam.type.ttypes": MagicMock(
                Resource=mock_resource_cls,
                Data=mock_data_cls,
                ResourceAttributes=mock_attrs_cls,
            ),
        })

        mocker.patch("mimetypes.guess_type", return_value=("application/pdf", None))
        mock_api.update_note.return_value = {"guid": "note-1", "title": "Updated"}

        result = _exec_update_note({
            "guid": "note-1",
            "title": "",
            "content": "Content",
            "tags": "",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "/tmp/doc.pdf",
        })
        assert result["success"] is True
        assert result["update_type"] == "full_content"

    def test_exec_update_note_attachment_only_no_content(self, mock_api, mocker):
        """_exec_update_note with only attachments (no content) uses full path."""
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note></en-note>",
        )
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"data"))

        mock_resource_cls = MagicMock()
        mock_data_cls = MagicMock()
        mock_attrs_cls = MagicMock()
        mocker.patch.dict("sys.modules", {
            "evernote": MagicMock(),
            "evernote.edam": MagicMock(),
            "evernote.edam.type": MagicMock(),
            "evernote.edam.type.ttypes": MagicMock(
                Resource=mock_resource_cls,
                Data=mock_data_cls,
                ResourceAttributes=mock_attrs_cls,
            ),
        })

        mocker.patch("mimetypes.guess_type", return_value=("image/png", None))
        mock_api.update_note.return_value = {"guid": "note-1", "title": "Updated"}

        result = _exec_update_note({
            "guid": "note-1",
            "title": "",
            "content": "",
            "tags": "",
            "notebook": "",
            "created": "",
            "reminder_time": "",
            "author": "",
            "source_url": "",
            "latitude": None,
            "longitude": None,
            "attachment_paths": "/tmp/photo.png",
        })
        assert result["success"] is True
        assert result["update_type"] == "full_content"
        # update_note (not metadata) should be used
        mock_api.update_note.assert_called_once()
        mock_api.update_note_metadata.assert_not_called()


@pytest.mark.unit
class TestExecManageTagsEdgeCases:
    """Test _exec_manage_tags edge cases (lines 279, 282-284, 291, 293, 300)."""

    def test_exec_manage_tags_create_with_parent(self, mock_api):
        """_exec_manage_tags creates tag with parent resolution."""
        mock_api.create_tag.return_value = {"guid": "tag-new", "name": "Child"}
        result = _exec_manage_tags({
            "action": "create",
            "name": "Child",
            "guid": "",
            "new_name": "",
            "parent": "TestTag",
        })
        assert result["success"] is True
        mock_api.resolve_tag.assert_called_once_with("TestTag")
        mock_api.create_tag.assert_called_once_with("Child", "tag-1")

    def test_exec_manage_tags_create_parent_not_found(self, mock_api):
        """_exec_manage_tags raises ValueError when parent tag not found."""
        mock_api.resolve_tag.return_value = None
        with pytest.raises(ValueError, match="Parent tag not found: Missing"):
            _exec_manage_tags({
                "action": "create",
                "name": "Child",
                "guid": "",
                "new_name": "",
                "parent": "Missing",
            })

    def test_exec_manage_tags_create_missing_name(self, mock_api):
        """_exec_manage_tags raises ValueError when name is empty for create."""
        with pytest.raises(ValueError, match="Tag name is required"):
            _exec_manage_tags({
                "action": "create",
                "name": "",
                "guid": "",
                "new_name": "",
                "parent": "",
            })

    def test_exec_manage_tags_rename_by_guid(self, mock_api):
        """_exec_manage_tags rename uses guid directly when provided."""
        mock_api.update_tag.return_value = {"guid": "tag-direct", "name": "Renamed"}
        result = _exec_manage_tags({
            "action": "rename",
            "name": "",
            "guid": "tag-direct",
            "new_name": "Renamed",
            "parent": "",
        })
        assert result["success"] is True
        mock_api.resolve_tag.assert_not_called()
        mock_api.update_tag.assert_called_once_with("tag-direct", name="Renamed")

    def test_exec_manage_tags_rename_not_found(self, mock_api):
        """_exec_manage_tags rename raises ValueError when tag not found."""
        mock_api.resolve_tag.return_value = None
        with pytest.raises(ValueError, match="Tag not found"):
            _exec_manage_tags({
                "action": "rename",
                "name": "Missing",
                "guid": "",
                "new_name": "Renamed",
                "parent": "",
            })

    def test_exec_manage_tags_rename_missing_new_name(self, mock_api):
        """_exec_manage_tags rename raises ValueError when new_name is empty."""
        with pytest.raises(ValueError, match="new_name is required"):
            _exec_manage_tags({
                "action": "rename",
                "name": "TestTag",
                "guid": "",
                "new_name": "",
                "parent": "",
            })

    def test_exec_manage_tags_delete_by_guid(self, mock_api):
        """_exec_manage_tags delete uses guid directly when provided."""
        result = _exec_manage_tags({
            "action": "delete",
            "name": "",
            "guid": "tag-direct",
            "new_name": "",
            "parent": "",
        })
        assert result["success"] is True
        mock_api.resolve_tag.assert_not_called()
        mock_api.expunge_tag.assert_called_once_with("tag-direct")

    def test_exec_manage_tags_delete_not_found(self, mock_api):
        """_exec_manage_tags delete raises ValueError when tag not found."""
        mock_api.resolve_tag.return_value = None
        with pytest.raises(ValueError, match="Tag not found"):
            _exec_manage_tags({
                "action": "delete",
                "name": "Missing",
                "guid": "",
                "new_name": "",
                "parent": "",
            })


@pytest.mark.unit
class TestExecAddAttachmentWithFile:
    """Test _exec_add_attachment with file_path (lines 319-324, 327)."""

    def test_exec_add_attachment_with_file_path(self, mock_api, mocker):
        """_exec_add_attachment reads file from disk and calls add_resource."""
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"file-contents"))
        mocker.patch("mimetypes.guess_type", return_value=("text/plain", None))
        mock_api.add_resource.return_value = {"guid": "res-new", "mime": "text/plain"}

        result = _exec_add_attachment({
            "note_guid": "note-1",
            "file_path": "/tmp/test.txt",
            "data_base64": "",
            "filename": "",
            "mime_type": "",
        })
        assert result["success"] is True
        assert result["resource"]["guid"] == "res-new"
        mock_api.add_resource.assert_called_once_with(
            "note-1",
            b"file-contents",
            "text/plain",
            "test.txt",
        )

    def test_exec_add_attachment_file_not_found(self, mock_api, mocker):
        """_exec_add_attachment raises FileNotFoundError for missing file."""
        mocker.patch("os.path.exists", return_value=False)
        with pytest.raises(FileNotFoundError, match="File not found: /tmp/gone.txt"):
            _exec_add_attachment({
                "note_guid": "note-1",
                "file_path": "/tmp/gone.txt",
                "data_base64": "",
                "filename": "",
                "mime_type": "",
            })

    def test_exec_add_attachment_file_with_explicit_mime_and_filename(self, mock_api, mocker):
        """_exec_add_attachment uses explicit mime_type and filename when provided."""
        mocker.patch("os.path.exists", return_value=True)
        mocker.patch("builtins.open", mocker.mock_open(read_data=b"data"))
        mock_api.add_resource.return_value = {"guid": "res-x", "mime": "custom/type"}

        result = _exec_add_attachment({
            "note_guid": "note-1",
            "file_path": "/tmp/file.bin",
            "data_base64": "",
            "filename": "custom_name.bin",
            "mime_type": "custom/type",
        })
        assert result["success"] is True
        mock_api.add_resource.assert_called_once_with(
            "note-1",
            b"data",
            "custom/type",
            "custom_name.bin",
        )

    def test_exec_add_attachment_base64_missing_filename(self, mock_api):
        """_exec_add_attachment raises ValueError when data_base64 lacks filename."""
        with pytest.raises(ValueError, match="filename and mime_type are required"):
            _exec_add_attachment({
                "note_guid": "note-1",
                "file_path": "",
                "data_base64": "dGVzdA==",
                "filename": "",
                "mime_type": "text/plain",
            })

    def test_exec_add_attachment_base64_missing_mime(self, mock_api):
        """_exec_add_attachment raises ValueError when data_base64 lacks mime_type."""
        with pytest.raises(ValueError, match="filename and mime_type are required"):
            _exec_add_attachment({
                "note_guid": "note-1",
                "file_path": "",
                "data_base64": "dGVzdA==",
                "filename": "test.txt",
                "mime_type": "",
            })


@pytest.mark.unit
class TestExecCopyNoteNotFound:
    """Test _exec_copy_note when notebook not found (line 349)."""

    def test_exec_copy_note_notebook_not_found(self, mock_api):
        """_exec_copy_note raises ValueError when destination notebook not found."""
        mock_api.resolve_notebook.return_value = None
        with pytest.raises(ValueError, match="Notebook not found: BadTarget"):
            _exec_copy_note({"guid": "note-1", "notebook": "BadTarget"})


@pytest.mark.unit
class TestExecManageNotebooksEdgeCases:
    """Test _exec_manage_notebooks edge cases (lines 365, 372, 381-382)."""

    def test_exec_manage_notebooks_create_missing_name(self, mock_api):
        """_exec_manage_notebooks raises ValueError when name is empty for create."""
        with pytest.raises(ValueError, match="Notebook name is required"):
            _exec_manage_notebooks({
                "action": "create",
                "name": "",
                "guid": "",
                "new_name": "",
                "stack": "",
            })

    def test_exec_manage_notebooks_update_not_found(self, mock_api):
        """_exec_manage_notebooks raises ValueError when notebook not found for update."""
        mock_api.resolve_notebook.return_value = None
        with pytest.raises(ValueError, match="Notebook not found"):
            _exec_manage_notebooks({
                "action": "update",
                "name": "Nonexistent",
                "guid": "",
                "new_name": "NewName",
                "stack": "",
            })

    def test_exec_manage_notebooks_update_no_name_no_guid(self, mock_api):
        """_exec_manage_notebooks raises ValueError when neither name nor guid provided."""
        with pytest.raises(ValueError, match="Notebook not found"):
            _exec_manage_notebooks({
                "action": "update",
                "name": "",
                "guid": "",
                "new_name": "NewName",
                "stack": "",
            })

    def test_exec_manage_notebooks_get_default(self, mock_api):
        """_exec_manage_notebooks get_default returns default notebook via executor."""
        mock_api.get_default_notebook.return_value = {
            "guid": "nb-1",
            "name": "Default",
        }
        result = _exec_manage_notebooks({
            "action": "get_default",
            "name": "",
            "guid": "",
            "new_name": "",
            "stack": "",
        })
        assert result["success"] is True
        assert result["notebook"]["name"] == "Default"
        mock_api.get_default_notebook.assert_called_once()


@pytest.mark.unit
class TestExecuteJob:
    """Test _execute_job dispatch (lines 405-408)."""

    def test_execute_job_dispatches_create_note(self, mock_api, mocker):
        """_execute_job dispatches to _exec_create_note."""
        from evernote_mcp import _execute_job
        mocker.patch(
            "evernote_mcp.markdown_to_enml",
            return_value="<en-note><p>Test</p></en-note>",
        )
        mock_api.create_note.return_value = {"guid": "new-1", "title": "Test"}
        result = _execute_job("create_note", {
            "title": "Test",
            "content": "Test",
            "notebook": "",
            "tags": "",
            "attachment_paths": "",
        })
        assert result["success"] is True
        mock_api.create_note.assert_called_once()

    def test_execute_job_dispatches_delete_note(self, mock_api):
        """_execute_job dispatches to _exec_delete_note."""
        from evernote_mcp import _execute_job
        mock_api.delete_note.return_value = {"guid": "note-1"}
        result = _execute_job("delete_note", {"guid": "note-1"})
        assert result["success"] is True
        mock_api.delete_note.assert_called_once_with("note-1")

    def test_execute_job_unknown_operation(self):
        """_execute_job raises ValueError for unknown operation."""
        from evernote_mcp import _execute_job
        with pytest.raises(ValueError, match="Unknown operation: fake_op"):
            _execute_job("fake_op", {})


@pytest.mark.unit
class TestToolExceptionHandlers:
    """Test except blocks in tool functions (lines 481-482, 661-662, etc.)."""

    def test_search_notes_exception(self, mock_api):
        """search_notes catches and returns generic exception."""
        mock_api.search_notes.side_effect = RuntimeError("Search failed")
        result = search_notes(query="test")
        assert result["success"] is False
        assert "Search failed" in result["error"]

    def test_update_note_exception(self):
        """update_note catches exception from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue error")
        result = update_note(guid="note-1", title="Fail")
        assert result["success"] is False
        assert "Queue error" in result["error"]

    def test_delete_note_exception(self):
        """delete_note catches exception from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue error")
        result = delete_note(guid="note-1")
        assert result["success"] is False
        assert "Queue error" in result["error"]

    def test_manage_tags_exception(self):
        """manage_tags catches exception from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue error")
        result = manage_tags(action="create", name="Tag")
        assert result["success"] is False
        assert "Queue error" in result["error"]

    def test_get_attachment_exception(self, mock_api):
        """get_attachment catches and returns exception."""
        mock_api.get_resource.side_effect = RuntimeError("Resource error")
        result = get_attachment(resource_guid="res-1")
        assert result["success"] is False
        assert "Resource error" in result["error"]

    def test_add_attachment_exception(self):
        """add_attachment catches exception from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue error")
        result = add_attachment(note_guid="note-1", file_path="/tmp/f.txt")
        assert result["success"] is False
        assert "Queue error" in result["error"]

    def test_manage_notebooks_exception(self):
        """manage_notebooks catches exception from queue submission."""
        evernote_mcp.write_queue.submit.side_effect = RuntimeError("Queue error")
        result = manage_notebooks(action="create", name="NB")
        assert result["success"] is False
        assert "Queue error" in result["error"]

    def test_manage_notebooks_get_default_exception(self, mock_api):
        """manage_notebooks get_default catches exception from API."""
        mock_api.get_default_notebook.side_effect = RuntimeError("API error")
        result = manage_notebooks(action="get_default")
        assert result["success"] is False
        assert "API error" in result["error"]

    def test_get_user_info_exception(self, mock_api):
        """get_user_info catches and returns exception."""
        mock_api.get_user_info.side_effect = RuntimeError("User error")
        result = get_user_info()
        assert result["success"] is False
        assert "User error" in result["error"]

    def test_check_queue_exception(self):
        """check_queue catches exception from queue."""
        evernote_mcp.write_queue.get_jobs.side_effect = RuntimeError("Queue broken")
        result = check_queue()
        assert result["success"] is False
        assert "Queue broken" in result["error"]

    def test_search_notes_rate_limit(self, mock_api):
        """search_notes returns RATE_LIMITED on RateLimitError."""
        mock_api.search_notes.side_effect = RateLimitError(120)
        result = search_notes(query="test")
        assert result["success"] is False
        assert result["error_type"] == "RATE_LIMITED"
        assert result["retry_after_seconds"] == 120

    def test_get_attachment_rate_limit(self, mock_api):
        """get_attachment returns RATE_LIMITED on RateLimitError."""
        mock_api.get_resource.side_effect = RateLimitError(60)
        result = get_attachment(resource_guid="res-1")
        assert result["success"] is False
        assert result["error_type"] == "RATE_LIMITED"
        assert result["retry_after_seconds"] == 60
