"""Optional integration tests against the real Evernote API.

Skipped unless EVERNOTE_INTEGRATION=1 environment variable is set.
Requires a valid .evernote-token.json in the project root.
"""

import os
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("EVERNOTE_INTEGRATION") != "1",
        reason="Set EVERNOTE_INTEGRATION=1 to run integration tests",
    ),
]


def test_list_notebooks_integration():
    from evernote_client import EvernoteAPI
    api = EvernoteAPI()
    notebooks = api.list_notebooks()
    assert isinstance(notebooks, list)
    assert len(notebooks) > 0
    assert "guid" in notebooks[0]
    assert "name" in notebooks[0]


def test_search_and_get_note_roundtrip():
    from evernote_client import EvernoteAPI
    api = EvernoteAPI()
    results = api.search_notes(max_results=1)
    assert results["totalNotes"] > 0
    note = api.get_note(results["notes"][0]["guid"])
    assert note["guid"] == results["notes"][0]["guid"]
    assert note["content_enml"] is not None


def test_get_user_info_integration():
    from evernote_client import EvernoteAPI
    api = EvernoteAPI()
    info = api.get_user_info()
    assert "username" in info
    assert "syncState" in info
