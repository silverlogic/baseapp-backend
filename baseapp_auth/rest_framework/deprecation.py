import logging
import warnings

logger = logging.getLogger(__name__)


def warn_deprecated_endpoint(message: str) -> None:
    """Report a call to a legacy auth endpoint.

    ``DeprecationWarning`` is hidden by default outside tests, so the message is also logged as a
    warning where operators can see which clients still use the old endpoints.
    """
    warnings.warn(message, DeprecationWarning, stacklevel=3)
    logger.warning(message)
