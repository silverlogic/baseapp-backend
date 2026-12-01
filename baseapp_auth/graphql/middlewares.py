from typing import Any

from baseapp_auth.rest_framework.authentication import AllAuthJWTTokenAuthentication
from baseapp_core.graphql.middlewares import JWTAuthentication as SimpleJWTAuthentication


class AllauthJWTTokenAuthentication(AllAuthJWTTokenAuthentication):
    """GraphQL middleware that authenticates allauth headless JWTs and SimpleJWT access tokens.

    allauth tokens are tried first. A Bearer token allauth doesn't recognise is handed to
    SimpleJWT, so clients still on the SimpleJWT strategy keep resolving ``me`` while allauth
    is the default, as they do over REST. A token neither accepts is rejected with SimpleJWT's
    error, on every field, like the core ``JWTAuthentication`` middleware. Other schemes (for
    example DRF's ``Token``) pass through untouched to the next middleware.
    """

    def resolve(self, next, root, info, **kwargs) -> Any:
        context = info.context

        if not getattr(context, "_allauth_jwt_checked", False):
            auth = self.authenticate(context) or SimpleJWTAuthentication().authenticate(context)
            if auth:
                user, _ = auth
                if user and user.is_authenticated:
                    context.user = user
            context._allauth_jwt_checked = True

        return next(root, info, **kwargs)
