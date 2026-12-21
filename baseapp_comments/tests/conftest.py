from collections.abc import Generator

import pytest
from celery import current_app

from baseapp_core.graphql.testing.fixtures import *  # noqa
from baseapp_core.plugins.tests.fixtures import with_disabled_apps  # noqa: F401
from baseapp_core.tests.fixtures import *  # noqa

# Apply Django's CELERY_* settings (including CELERY_TASK_ALWAYS_EAGER=True) to the
# Celery default_app so .delay() runs synchronously in tests. Must run at module level
# — a fixture would only configure the app instance on the main thread's task stack,
# which worker threads (spawned by database_sync_to_async in async tests) can't see.
current_app.config_from_object("django.conf:settings", namespace="CELERY")


@pytest.fixture
def private_pages() -> Generator[None, None, None]:
    """Every page's comments are private (`is_comments_private`), with the default backend.

    Registers the service the way a project does, and puts the previous one back afterwards.
    """
    from baseapp_core.plugins import shared_services

    from .helpers import PrivatePagesMetadataService

    original = shared_services.get("commentable_metadata")
    shared_services.register(PrivatePagesMetadataService())
    yield
    shared_services.register(original)
