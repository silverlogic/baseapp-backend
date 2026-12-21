import graphene
import swapper
from django.conf import settings
from django.db import models
from django.http import HttpRequest
from query_optimizer import DjangoConnectionField
from query_optimizer.typing import GQLInfo

from baseapp_auth.graphql import PermissionsInterface
from baseapp_core.graphql import (
    ConnectionFieldNodeExtractor,
    DjangoObjectType,
    NestedConnectionInfoProxy,
    get_object_type_for_model,
    resolve_document_content_object,
    skip_ast_walker,
)
from baseapp_core.graphql import Node as RelayNode
from baseapp_core.graphql.optimizer import NESTED_INFO_PROXY_HINT
from baseapp_core.plugins import (
    apply_if_installed,
    graphql_shared_interfaces,
    shared_services,
)

from ..models import CommentStatus, default_comments_count
from .filters import CommentFilter

Comment = swapper.load_model("baseapp_comments", "Comment")
app_label = Comment._meta.app_label

CommentStatusEnum = graphene.Enum.from_enum(CommentStatus)


def create_object_type_from_dict(name, d) -> type[graphene.ObjectType]:
    fields = {}
    for key_name in d.keys():
        fields[key_name] = graphene.Int(required=False)
    return type(name, (graphene.ObjectType,), fields)


CommentsCount = create_object_type_from_dict("CommentsCount", default_comments_count())


def _can_view_target_comments(target: models.Model, info: GQLInfo) -> bool:
    """Whether the current user may read the comments of `target` (see the README).

    The comments of a comment belong to its root target, which every comment with the same
    `target_document_id` shares. Over HTTP the answer is kept for the request, so the replies of
    each row of a comments list don't walk the same chain again. A subscription's context lives
    as long as the subscription, so it is not cached there.
    """
    perm = f"{app_label}.view_target_comments"
    if not (
        isinstance(target, Comment)
        and target.target_document_id
        and isinstance(info.context, HttpRequest)
    ):
        return info.context.user.has_perm(perm, target)
    cache = getattr(info.context, "_baseapp_view_target_comments", None)
    if cache is None:
        cache = {}
        setattr(info.context, "_baseapp_view_target_comments", cache)
    if target.target_document_id not in cache:
        cache[target.target_document_id] = info.context.user.has_perm(perm, target)
    return cache[target.target_document_id]


def viewable_comment(obj: models.Model | None, info: GQLInfo) -> models.Model | None:
    """Return `obj`, or `None` when it is a comment the current user may not `view_comment`.

    For fields that return a comment without going through `get_node`, such as a foreign key or
    a mutation payload. Other objects are returned unchanged.
    """
    if isinstance(obj, Comment) and not info.context.user.has_perm(
        f"{app_label}.view_comment", obj
    ):
        return None
    return obj


class CommentsInterface(RelayNode):
    comments_count = graphene.Field(CommentsCount, required=True)
    comments = DjangoConnectionField(get_object_type_for_model(Comment))
    is_comments_enabled = graphene.Boolean(required=True)

    class Meta:
        model = Comment

    def resolve_comments_count(root, info: GQLInfo, **kwargs) -> dict:
        if not _can_view_target_comments(root, info):
            return default_comments_count()
        if service := shared_services.get("commentable_metadata"):
            return service.get_comments_count(root)
        return default_comments_count()

    def resolve_is_comments_enabled(root, info: GQLInfo, **kwargs) -> bool:
        if service := shared_services.get("commentable_metadata"):
            return service.is_comments_enabled(root)
        return True

    def resolve_comments(root, info: GQLInfo, **kwargs) -> models.QuerySet:
        # if root is a comment and is attached to a target use root.comments so it can be filtered
        # by using ForeignKey related field
        # if not then assume its another object type, like a post
        # this is used in the tests because we treat those comment as the target for other comments
        # so we can test the package without having to create a new model
        service = shared_services.get("commentable_metadata")
        if service and not service.is_comments_enabled(root):
            return skip_ast_walker(Comment.objects.none())

        CAN_ANONYMOUS_VIEW_COMMENTS = getattr(
            settings, "BASEAPP_COMMENTS_CAN_ANONYMOUS_VIEW_COMMENTS", True
        )
        if not CAN_ANONYMOUS_VIEW_COMMENTS and not info.context.user.is_authenticated:
            return skip_ast_walker(Comment.objects.none())

        if not _can_view_target_comments(root, info):
            return skip_ast_walker(Comment.objects.none())

        is_root_a_comment = isinstance(root, Comment)
        if is_root_a_comment:
            qs = Comment.objects_visible.filter(
                models.Q(in_reply_to_id=root.id)
                | models.Q(
                    target_document__content_type__app_label=app_label,
                    target_document__content_type__model=Comment._meta.model_name,
                    target_document__object_id=root.id,
                    in_reply_to__isnull=True,
                )
            )

            # When the root is a comment used as a target, the AST walker can't handle the
            # nested comments -> comments structure with the regular info.  Stash a
            # NestedConnectionInfoProxy on the queryset hints so the patched
            # OptimizationCompilerPatch (in baseapp_core.graphql.optimizer) picks it up
            # when the DjangoConnectionField compiles the optimisation.  This avoids calling
            # optimize() eagerly, which would evaluate the queryset and break pagination.
            queryset_field_nodes = ConnectionFieldNodeExtractor(info).get_sliced_field_nodes()
            info_proxy = NestedConnectionInfoProxy(info, queryset_field_nodes=queryset_field_nodes)
            qs._hints[NESTED_INFO_PROXY_HINT] = info_proxy
        else:
            qs = Comment.objects_visible.for_target(root, root_only=True)

        if service := shared_services.get("blocks.lookup"):
            qs = service.exclude_blocked_from_foreign_queryset(qs, info)

        # Return the un-evaluated queryset so the DjangoConnectionField handles both
        # optimization and pagination (first/after slicing).
        return qs


class BaseCommentObjectType:
    target = graphene.Field(CommentsInterface)
    status = graphene.Field(CommentStatusEnum)

    class Meta:
        interfaces = graphql_shared_interfaces.get(
            RelayNode,
            CommentsInterface,
            PermissionsInterface,
            "ReactionsInterface",
            "MentionsInterface",
            "NodeActivityLogInterface",
            "FilesInterface",
            "ReportsInterface",
        )
        model = Comment
        fields = (
            "pk",
            "user",
            *apply_if_installed("baseapp_profiles", ["profile"]),
            "body",
            "created",
            "modified",
            "is_edited",
            "is_pinned",
            "target",
            "in_reply_to",
            "language",
            "status",
        )
        filterset_class = CommentFilter

    @classmethod
    def get_node(cls, info: GQLInfo, node_id: str) -> "Comment | None":
        node = super().get_node(info, node_id)
        if not info.context.user.has_perm(f"{app_label}.view_comment", node):
            return None
        return node

    def resolve_target(root, info, **kwargs) -> models.Model | None:
        if not root.target_document_id:
            return None
        target = resolve_document_content_object(
            root.target_document, info, cache_attr="_comment_target_cache"
        )
        # A comment can be the target of other comments, and the client picks the target.
        return viewable_comment(target, info)

    def resolve_in_reply_to(root, info, **kwargs) -> "Comment | None":
        # Foreign keys don't go through get_node, so check the parent here.
        if not root.in_reply_to_id:
            return None
        return viewable_comment(root.in_reply_to, info)

    @classmethod
    def pre_optimization_hook(cls, queryset, optimizer) -> models.QuerySet:
        queryset = super().pre_optimization_hook(queryset, optimizer)
        queryset = queryset.select_related("target_document", "target_document__content_type")

        # Required for CommentsInterface.resolve_comments checks (no longer a column), and
        # for the author checks behind hasPerm (change / delete / report) — without the
        # author columns each comment's permission check reloads the row.
        required_fields = [
            "id",
            "target_document_id",
            "in_reply_to_id",
            "status",
            "user_id",
            *apply_if_installed("baseapp_profiles", ["profile_id"]),
        ]
        optimizer.only_fields.extend(required_fields)
        if "comments" in optimizer.prefetch_related:
            required_fields_set = set(
                [*optimizer.prefetch_related["comments"].only_fields, "status"]
            )
            optimizer.prefetch_related["comments"].only_fields = list(required_fields_set)

        # Annotate commentable metadata (includes replies_count_total for CommentFilter).
        if service := shared_services.get("commentable_metadata"):
            queryset = service.annotate_queryset(queryset)

        # Annotate reactable metadata (includes reactions_count_total for CommentFilter).
        if service := shared_services.get("reactable_metadata"):
            queryset = service.annotate_queryset(queryset)

        # Annotate files metadata so FilesInterface resolvers don't N+1.
        if service := shared_services.get("files_metadata"):
            queryset = service.annotate_queryset(queryset)

        # Annotate reportable metadata and the viewer's report so ReportsInterface's
        # reportsCount and myReport don't N+1.
        if service := shared_services.get("reportable_metadata"):
            queryset = service.annotate_queryset(queryset)
            user = getattr(getattr(optimizer.info, "context", None), "user", None)
            queryset = service.annotate_my_report_queryset(queryset, user)

        return queryset

    @classmethod
    def get_queryset(cls, queryset, info) -> models.QuerySet:
        if service := shared_services.get("blocks.lookup"):
            return service.exclude_blocked_from_foreign_queryset(queryset, info)

        return queryset


class CommentObjectType(BaseCommentObjectType, DjangoObjectType):
    class Meta(BaseCommentObjectType.Meta):
        pass
