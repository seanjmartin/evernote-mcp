"""Shared fixtures for Evernote MCP tests."""

import sys
import os
import inspect

# Fix import shadowing — same as source files.
# The project root contains a legacy evernote.py that shadows the SDK package.
_tests_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(_tests_dir)
_src_dir = os.path.join(_project_root, "src")
sys.path = [p for p in sys.path if os.path.abspath(p) != _project_root]
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

if not hasattr(inspect, "getargspec"):
    inspect.getargspec = inspect.getfullargspec

import pytest
from unittest.mock import MagicMock


@pytest.fixture
def mock_note_store():
    """MagicMock mimicking the Evernote NoteStore client."""
    return MagicMock()


@pytest.fixture
def mock_user_store():
    """MagicMock mimicking the Evernote UserStore client."""
    return MagicMock()


@pytest.fixture
def evernote_api(mocker, mock_note_store, mock_user_store):
    """EvernoteAPI instance with mocked SDK stores.

    Patches load_token and EvernoteClient so no real network calls happen.
    """
    mocker.patch("evernote_client.load_token", return_value={
        "access_token": "fake-token-for-testing",
        "created": 0,
        "expires": 999999999999999,
    })

    mock_client = MagicMock()
    mock_client.get_note_store.return_value = mock_note_store
    mock_client.get_user_store.return_value = mock_user_store
    mocker.patch("evernote_client.EvernoteClient", return_value=mock_client)

    from evernote_client import EvernoteAPI
    api = EvernoteAPI(token_file="fake-token.json")
    return api


@pytest.fixture
def mock_api():
    """Fully mocked EvernoteAPI for MCP tool-level tests.

    Returns a MagicMock with sensible defaults for common methods.
    """
    mock = MagicMock()
    mock.list_notebooks.return_value = [
        {"guid": "nb-1", "name": "Default", "stack": None, "defaultNotebook": True}
    ]
    mock.list_tags.return_value = [
        {"guid": "tag-1", "name": "TestTag", "parentGuid": None, "path": "TestTag"}
    ]
    mock.resolve_notebook.return_value = "nb-1"
    mock.resolve_tag.return_value = "tag-1"
    mock.search_notes.return_value = {
        "notes": [{"guid": "note-1", "title": "Test Note"}],
        "totalNotes": 1,
        "offset": 0,
        "hasMore": False,
    }
    mock.get_note.return_value = {
        "guid": "note-1",
        "title": "Test Note",
        "content_enml": "<en-note><p>Hello world</p></en-note>",
        "notebookGuid": "nb-1",
        "notebookName": "Default",
        "tags": ["TestTag"],
        "tagGuids": ["tag-1"],
        "created": "2026-01-01T00:00:00",
        "updated": "2026-01-01T00:00:00",
        "attributes": {},
        "resources": [],
    }
    return mock


@pytest.fixture
def write_queue_file(tmp_path):
    """Temporary queue file path for write queue tests."""
    return str(tmp_path / "test-queue.json")
