import graphene
from django.utils.translation import gettext_lazy as _

from baseapp_auth.utils.normalize_permission import normalize_permission
from baseapp_core.graphql import Node as RelayNode
from baseapp_core.swapper import get_swapped_permission


class PermissionsInterface(RelayNode):
    has_perm = graphene.Boolean(
        perm=graphene.String(required=True),
        description=_("Determine if the logged in user has a specific permission for this object."),
    )

    def resolve_has_perm(self, info, perm, **kwargs) -> bool:
        # Builds a permission string of the form "<app_label>.<perm>_<model_name>"; a permission
        # named with BaseApp's own label ("baseapp_profiles.change_profileuserrole") is read
        # as the same permission of the model the project swapped in.
        perm = get_swapped_permission(normalize_permission(perm, self))
        return info.context.user.has_perm(perm, self)
