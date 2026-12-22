from typing import TYPE_CHECKING, Any, List

import graphene
import swapper
from django.db.models import Case, QuerySet, When
from django.utils.translation import gettext_lazy as _
from query_optimizer import DjangoConnectionField
from query_optimizer.optimizer import QueryOptimizer
from query_optimizer.typing import TModel

from baseapp_auth.graphql import PermissionsInterface
from baseapp_core.graphql import (
    DjangoObjectType,
    ThumbnailField,
    get_obj_relay_id,
    get_object_type_for_model,
    get_pk_from_relay_id,
)
from baseapp_core.graphql import Node as RelayNode
from baseapp_core.plugins import graphql_shared_interfaces, shared_services

from .filters import ChatRoomFilter, ChatRoomParticipantFilter

if TYPE_CHECKING:
    from django.db.models.fields.files import ImageFieldFile

Profile = swapper.load_model("baseapp_profiles", "Profile")
ChatRoom = swapper.load_model("baseapp_chats", "ChatRoom")
ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")
ChatRoomParticipantRoleTypesEnum = graphene.Enum.from_enum(
    ChatRoomParticipant.ChatRoomParticipantRoles
)
UnreadMessageCount = swapper.load_model("baseapp_chats", "UnreadMessageCount")
Message = swapper.load_model("baseapp_chats", "Message")


class BaseChatRoomParticipantObjectType:
    role = graphene.Field(ChatRoomParticipantRoleTypesEnum)

    class Meta:
        interfaces = (RelayNode,)
        model = ChatRoomParticipant
        fields = ("id", "has_archived_room", "profile", "role")
        filterset_class = ChatRoomParticipantFilter


class ChatRoomParticipantObjectType(BaseChatRoomParticipantObjectType, DjangoObjectType):
    class Meta(BaseChatRoomParticipantObjectType.Meta):
        pass


VerbsEnum = graphene.Enum.from_enum(Message.Verbs)
MessageTypeEnum = graphene.Enum.from_enum(Message.MessageType)


class BaseMessageObjectType:
    action_object = graphene.Field(RelayNode)
    verb = graphene.Field(VerbsEnum)
    message_type = graphene.Field(MessageTypeEnum)
    content = graphene.String(required=False, profile_id=graphene.ID(required=False))
    is_read = graphene.Boolean(profile_id=graphene.ID(required=False))

    class Meta:
        interfaces = graphql_shared_interfaces.get(RelayNode, "MentionsInterface")
        model = Message
        fields = (
            "id",
            "verb",
            "content",
            "message_type",
            "user",
            "profile",
            "created",
            "room",
            "action_object",
            "extra_data",
            "in_reply_to",
            "is_read",
            "deleted",
        )
        filter_fields = ("verb",)

    @classmethod
    def pre_optimization_hook(
        cls, queryset: QuerySet[TModel], optimizer: QueryOptimizer
    ) -> QuerySet[TModel]:
        """Preload three columns the optimizer would otherwise defer.

        - `room_id`: when `chatRoom.allMessages` is evaluated, Django's
          prefetch pipeline reads `message.room_id` to map children
          back to their parent. If it's not in `only_fields`, every
          message triggers `refresh_from_db(['room_id'])` (N round trips).
        - `deleted`, `message_type`: `resolve_content` branches on both
          before returning `root.content`. They live on the model but
          aren't surfaced through GraphQL, so they get deferred and
          each access fans out as a per-row `refresh_from_db`.

        All three are tiny scalars; loading them unconditionally costs
        a few bytes per row and is far cheaper than the AST-walk we'd
        need to gate on which fields the caller actually requested.
        """
        for field_name in ("room_id", "deleted", "message_type"):
            if field_name not in optimizer.only_fields:
                optimizer.only_fields.append(field_name)
        return super().pre_optimization_hook(queryset, optimizer)

    @classmethod
    def get_node(cls, info, id) -> "Message | None":
        try:
            message = cls._meta.model.objects.get(id=id)
            if not info.context.user.has_perm("baseapp_chats.view_message", message):
                return None
            return message
        except cls._meta.model.DoesNotExist:
            return None

    @staticmethod
    def get_profile_pk(info, profile_id=None) -> int | None:
        if profile_id:
            profile_pk = get_pk_from_relay_id(profile_id)
            if not Profile.objects.get_if_member(pk=profile_pk, user=info.context.user):
                return None
            else:
                return profile_pk
        elif hasattr(info.context.user, "current_profile") and hasattr(
            info.context.user.current_profile, "pk"
        ):
            return info.context.user.current_profile.pk
        elif hasattr(info.context.user, "profile") and hasattr(info.context.user.profile, "pk"):
            return info.context.user.profile.pk
        else:
            return None

    @staticmethod
    def get_replaced_profile_name(profile, profile_pk, replacement_text, include_verb=False) -> str:
        if not profile:
            return _("Profile Not Found")
        elif profile.id == profile_pk:
            return replacement_text if not include_verb else replacement_text + " are"
        else:
            return profile.name if not include_verb else profile.name + " is"

    @staticmethod
    def resolve_content(root, info, profile_id=None, **kwargs) -> str | None:
        profile_pk = BaseMessageObjectType.get_profile_pk(info, profile_id)
        if not profile_pk:
            return None
        if root.deleted:
            if profile_pk == root.profile.pk:
                return "You deleted this message"
            return "This message was deleted"
        if root.message_type == Message.MessageType.USER_MESSAGE:
            return root.content

        extra_data = root.extra_data or {}
        include_verb = extra_data.get("include_verb", False)

        linked_capital_name = BaseMessageObjectType.get_replaced_profile_name(
            root.content_linked_profile_actor, profile_pk, "You", include_verb=include_verb
        )
        replacement = "You" if include_verb else "you"
        linked_small_name = BaseMessageObjectType.get_replaced_profile_name(
            root.content_linked_profile_target, profile_pk, replacement, include_verb=include_verb
        )
        return root.content.format(
            content_linked_profile_actor=linked_capital_name,
            content_linked_profile_target=linked_small_name,
        )

    @staticmethod
    def resolve_is_read(root, info, profile_id=None, **kwargs) -> bool | None:
        profile_pk = BaseMessageObjectType.get_profile_pk(info, profile_id)
        if not profile_pk:
            return None

        message_status = root.statuses.filter(profile_id=profile_pk).first()
        return message_status and message_status.is_read


class MessageObjectType(BaseMessageObjectType, DjangoObjectType):
    class Meta(BaseMessageObjectType.Meta):
        pass


class BaseChatRoomObjectType:
    all_messages = DjangoConnectionField(get_object_type_for_model(Message))
    participants = DjangoConnectionField(get_object_type_for_model(ChatRoomParticipant))
    unread_messages = graphene.Field(
        get_object_type_for_model(UnreadMessageCount), profile_id=graphene.ID(required=False)
    )
    image = ThumbnailField(required=False)
    is_archived = graphene.Boolean(profile_id=graphene.ID(required=False))
    other_participant = graphene.Field(get_object_type_for_model(ChatRoomParticipant))
    is_sole_admin = graphene.Boolean()
    participant_ids = graphene.List(graphene.ID)
    is_participant = graphene.Boolean(
        profile_id=graphene.ID(required=True),
        description="Whether the given profile is a participant of this room.",
    )

    @classmethod
    def get_node(cls, info, id) -> "ChatRoom | None":
        try:
            room = cls._meta.model.objects.get(id=id)
            if not info.context.user.has_perm("baseapp_chats.view_chatroom", room):
                return None
            return room

        except cls._meta.model.DoesNotExist:
            return None

    @staticmethod
    def get_other_participant(room, info) -> "ChatRoomParticipant | None":
        current_profile = (
            info.context.user.current_profile
            if hasattr(info.context.user, "current_profile")
            else (info.context.user.profile if hasattr(info.context.user, "profile") else None)
        )

        if not current_profile:
            return None

        return room.participants.exclude(profile_id=current_profile.pk).first()

    def resolve_all_messages(self, info, **kwargs) -> QuerySet:
        if self.is_group:
            profile = (
                info.context.user.current_profile
                if hasattr(info.context.user, "current_profile")
                else (
                    info.context.user.profile.pk if hasattr(info.context.user, "profile") else None
                )
            )
            participant = self.participants.filter(profile=profile).first()
            if participant:
                return self.messages.filter(created__gte=participant.accepted_at).order_by(
                    "-created"
                )
        return self.messages.all().order_by("-created")

    def resolve_participants(self, info, **kwargs) -> QuerySet:
        if self.is_group:
            profile = (
                info.context.user.current_profile
                if hasattr(info.context.user, "current_profile")
                else (info.context.user.profile if hasattr(info.context.user, "profile") else None)
            )
            participant = self.participants.filter(profile=profile).first()
            if participant:
                return self.participants.all().order_by(
                    Case(When(id=participant.id, then=0), default=1),
                    "-role",
                    "profile__name",
                )
        return self.participants.all()

    def resolve_is_archived(self, info, profile_id=None, **kwargs) -> bool | None:
        if profile_id:
            profile_pk = get_pk_from_relay_id(profile_id)
            profile = Profile.objects.get_if_member(pk=profile_pk, user=info.context.user)
            if not profile:
                return None
        else:
            profile_pk = (
                info.context.user.current_profile.pk
                if hasattr(info.context.user, "current_profile")
                and hasattr(info.context.user.current_profile, "pk")
                else (
                    info.context.user.profile.pk
                    if hasattr(info.context.user, "profile")
                    and hasattr(info.context.user.profile, "pk")
                    else None
                )
            )
        return self.participants.filter(profile_id=profile_pk, has_archived_room=True).exists()

    def resolve_unread_messages(
        self, info, profile_id=None, **kwargs
    ) -> "UnreadMessageCount | None":
        if profile_id:
            profile_pk = get_pk_from_relay_id(profile_id)
            profile = Profile.objects.get_if_member(pk=profile_pk, user=info.context.user)
            if not profile:
                return None

        if hasattr(info.context.user, "current_profile"):
            profile_pk = info.context.user.current_profile.pk
        else:
            return None

        unread_messages = UnreadMessageCount.objects.filter(
            room=self,
            profile_id=profile_pk,
        ).first()

        return unread_messages

    def resolve_other_participant(self, info, **kwargs) -> "ChatRoomParticipant | None":
        if self.is_group:
            return None

        return BaseChatRoomObjectType.get_other_participant(self, info)

    def resolve_is_sole_admin(self, info, **kwargs) -> bool:
        if not self.is_group:
            return False

        current_profile = (
            info.context.user.current_profile
            if hasattr(info.context.user, "current_profile")
            else (info.context.user.profile if hasattr(info.context.user, "profile") else None)
        )

        if not current_profile:
            return False

        current_participant = self.participants.filter(profile_id=current_profile.pk).first()
        if (
            not current_participant
            or current_participant.role != ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
        ):
            return False

        admin_count = self.participants.filter(
            role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
        ).count()

        return admin_count == 1

    def resolve_title(self, info, **kwargs) -> str | None:
        if self.is_group:
            return self.title

        other_participant = BaseChatRoomObjectType.get_other_participant(self, info)
        if other_participant and other_participant.profile:
            return other_participant.profile.name

    def resolve_image(self, info, **kwargs) -> "ImageFieldFile | None":
        if self.is_group:
            return self.image

        other_participant = BaseChatRoomObjectType.get_other_participant(self, info)
        if other_participant and other_participant.profile:
            return other_participant.profile.image

    def resolve_participant_ids(
        self, info: graphene.ResolveInfo, **kwargs: Any
    ) -> List[str]:  # NOSONAR

        profiles = Profile.objects.filter(
            id__in=self.participants.values_list("profile_id", flat=True)
        )
        return [get_obj_relay_id(profile) for profile in profiles]

    def resolve_is_participant(
        self, info: graphene.ResolveInfo, profile_id: str, **kwargs: Any
    ) -> bool | None:
        # The relay id decode can hit the database (public-id strategy) and the
        # argument is the same for every row of a listing, so memoize the decoded
        # pk on the request.
        cache = getattr(info.context, "_chats_relay_pk_cache", None)
        if cache is None:
            cache = {}
            info.context._chats_relay_pk_cache = cache
        if profile_id not in cache:
            cache[profile_id] = get_pk_from_relay_id(profile_id)
        profile_pk = cache[profile_id]
        if not profile_pk:
            return None
        return self.participants.filter(profile_id=profile_pk).exists()

    @classmethod
    def pre_optimization_hook(
        cls, queryset: QuerySet[TModel], optimizer: QueryOptimizer
    ) -> QuerySet[TModel]:
        queryset = super().pre_optimization_hook(queryset, optimizer)
        # Annotate reportable metadata and the viewer's report so ReportsInterface's
        # reportsCount and myReport don't N+1 on room lists.
        if service := shared_services.get("reportable_metadata"):
            queryset = service.annotate_queryset(queryset)
            user = getattr(getattr(optimizer.info, "context", None), "user", None)
            queryset = service.annotate_my_report_queryset(queryset, user)
        return queryset

    class Meta:
        interfaces = graphql_shared_interfaces.get(
            RelayNode, PermissionsInterface, "ReportsInterface"
        )
        model = ChatRoom
        fields = (
            "id",
            "last_message_time",
            "last_message",
            "participants",
            "participants_count",
            "title",
            "image",
            "is_group",
            "other_participant",
            "is_sole_admin",
            "participant_ids",
            "is_participant",
        )
        filterset_class = ChatRoomFilter


class ChatRoomObjectType(BaseChatRoomObjectType, DjangoObjectType):
    class Meta(BaseChatRoomObjectType.Meta):
        pass


class BaseUnreadMessageObjectType:
    class Meta:
        interfaces = (RelayNode,)
        model = UnreadMessageCount
        fields = ("count", "marked_unread")


class UnreadMessageObjectType(BaseUnreadMessageObjectType, DjangoObjectType):
    class Meta(BaseUnreadMessageObjectType.Meta):
        pass
