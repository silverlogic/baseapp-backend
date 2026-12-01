"""The core GraphQL auth middlewares leave an already-authenticated request alone.

An earlier middleware (the allauth one, for example) may have authenticated the request with a
token these classes would reject as invalid, so they must not re-authenticate it.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.http import HttpRequest

from baseapp_core.graphql.middlewares import JWTAuthentication, TokenAuthentication

MIDDLEWARES = [JWTAuthentication, TokenAuthentication]


def _info(user) -> MagicMock:
    request = HttpRequest()
    request.user = user
    info = MagicMock()
    info.context = request
    return info


@pytest.mark.parametrize("middleware_class", MIDDLEWARES)
def test_skips_a_request_that_is_already_authenticated(middleware_class) -> None:
    middleware = middleware_class()
    user = MagicMock(is_authenticated=True)
    info = _info(user)
    next_ = MagicMock(return_value="result")

    with patch.object(middleware, "authenticate") as authenticate:
        result = middleware.resolve(next_, None, info)

    assert result == "result"
    authenticate.assert_not_called()
    assert info.context.user is user


@pytest.mark.parametrize("middleware_class", MIDDLEWARES)
def test_authenticates_an_anonymous_request(middleware_class) -> None:
    middleware = middleware_class()
    info = _info(MagicMock(is_authenticated=False))
    user = MagicMock(is_authenticated=True)

    with patch.object(middleware, "authenticate", return_value=(user, None)) as authenticate:
        middleware.resolve(MagicMock(), None, info)

    authenticate.assert_called_once_with(info.context)
    assert info.context.user is user


@pytest.mark.parametrize("middleware_class", MIDDLEWARES)
def test_authenticates_only_once_per_request(middleware_class) -> None:
    middleware = middleware_class()
    info = _info(MagicMock(is_authenticated=False))

    with patch.object(middleware, "authenticate", return_value=None) as authenticate:
        middleware.resolve(MagicMock(), None, info)
        middleware.resolve(MagicMock(), None, info)

    authenticate.assert_called_once()
