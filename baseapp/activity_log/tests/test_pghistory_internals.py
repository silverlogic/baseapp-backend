"""Guards for the pghistory internals that `ActivityLogService.set_private_activity` relies on.

`set_private_activity` reads the current context's metadata from `pghistory.runtime._tracker`,
which is not public API. `django-pghistory` is pinned in `pyproject.toml` for that reason; if a
bump moves the internal, these tests fail before the private-activity guarantee silently breaks.
"""

import threading

import pghistory
import pytest
from pghistory import runtime

from baseapp.activity_log.models import VisibilityTypes
from baseapp.activity_log.services import (
    PRIVATE_ACTIVITY_KEY,
    ActivityLogService,
    _current_context_metadata,
)

pytestmark = pytest.mark.django_db


def test_pghistory_tracker_is_a_thread_local() -> None:
    assert isinstance(runtime._tracker, threading.local)


def test_pghistory_tracker_holds_the_entered_context_metadata() -> None:
    assert getattr(runtime._tracker, "value", None) is None

    with pghistory.context(key="value") as context:
        assert runtime._tracker.value is context
        assert runtime._tracker.value.metadata == {"key": "value"}
        # Calling context() without entering it adds to the entered context.
        pghistory.context(other="value")
        assert runtime._tracker.value.metadata == {"key": "value", "other": "value"}

    assert getattr(runtime._tracker, "value", None) is None


def test_current_context_metadata_reads_the_tracker() -> None:
    assert _current_context_metadata() == {}

    with pghistory.context(verb="test"):
        assert _current_context_metadata() == {"verb": "test"}


def test_set_private_activity_wins_over_a_later_set_public_activity() -> None:
    service = ActivityLogService()

    with pghistory.context():
        service.set_public_activity(verb="first")
        assert _current_context_metadata()["visibility"] == VisibilityTypes.PUBLIC

        service.set_private_activity()
        service.set_public_activity(verb="second")

        metadata = _current_context_metadata()
        assert metadata["visibility"] is None
        assert metadata[PRIVATE_ACTIVITY_KEY] is True
        assert metadata["verb"] == "first"
