from typing import TYPE_CHECKING

import swapper
from graphene_django.filter import DjangoFilterConnectionField

from baseapp.content_feed.graphql.filters import (
    ContentPostFilter,
    ContentPostImageFilter,
)
from baseapp_auth.graphql import PermissionsInterface
from baseapp_core.graphql import DjangoObjectType
from baseapp_core.graphql import Node as RelayNode
from baseapp_core.graphql.fields import ThumbnailField
from baseapp_core.plugins import (
    apply_if_installed,
    graphql_shared_interfaces,
    shared_services,
)

if TYPE_CHECKING:
    from django.db.models import QuerySet

ContentPost = swapper.load_model(
    "baseapp_content_feed", "ContentPost", required=False, require_ready=False
)

ContentPostImage = swapper.load_model(
    "baseapp_content_feed", "ContentPostImage", required=False, require_ready=False
)


class ContentPostImageObjectType(DjangoObjectType):
    image = ThumbnailField(required=False)

    class Meta:
        interfaces = (RelayNode,)
        model = ContentPostImage
        fields = ("pk", "post", "image")
        filterset_class = ContentPostImageFilter


class ContentPostObjectType(DjangoObjectType):
    images = DjangoFilterConnectionField(lambda: ContentPostImageObjectType)

    class Meta:
        interfaces = graphql_shared_interfaces.get(
            RelayNode,
            PermissionsInterface,
            "MentionsInterface",
            "ReactionsInterface",
            "CommentsInterface",
            "ReportsInterface",
        )
        model = ContentPost
        fields = (
            "pk",
            "user",
            *apply_if_installed("baseapp_profiles", ["profile"]),
            "content",
            "images",
            "created",
            "modified",
        )
        filterset_class = ContentPostFilter

    def resolve_images(self, info, **kwargs) -> "QuerySet":
        return ContentPostImage.objects.filter(post=self.pk)

    @classmethod
    def get_queryset(cls, queryset, info) -> "QuerySet":
        # Annotate reactable metadata so the ReactionsInterface resolvers
        # (`reactions_count`, `is_reactions_enabled`) don't N+1 per post.
        if service := shared_services.get("reactable_metadata"):
            queryset = service.annotate_queryset(queryset)
        # Same for CommentsInterface (`comments_count`, `is_comments_enabled`).
        if service := shared_services.get("commentable_metadata"):
            queryset = service.annotate_queryset(queryset)
        # Same for ReportsInterface (`reportsCount`, `myReport`).
        if service := shared_services.get("reportable_metadata"):
            queryset = service.annotate_queryset(queryset)
            queryset = service.annotate_my_report_queryset(queryset, info.context.user)
        return queryset
