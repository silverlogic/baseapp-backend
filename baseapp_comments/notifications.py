import swapper
from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from baseapp_core.plugins import shared_services
from baseapp_notifications.push import (
    get_object_url_path,
    get_profile_relay_id,
    truncate_snippet,
)

Comment = swapper.load_model("baseapp_comments", "Comment")
User = get_user_model()


@shared_task
def send_reply_created_notification(comment_pk) -> None:
    if service := shared_services.get("notifications"):
        comment = Comment.objects.get(pk=comment_pk)
        sender = getattr(comment, "profile", None) or comment.user
        service.send_notification(
            add_to_history=True,
            send_push=True,
            send_email=getattr(settings, "BASEAPP_COMMENTS_NOTIFICATION_REPLY_EMAIL", True),
            sender=sender,
            recipient=comment.in_reply_to.user,
            verb="COMMENTS.COMMENT_REPLY_CREATED",
            action_object=comment,
            target=comment.in_reply_to,
            level="info",
            description=_("{user} replied to your comment.").format(
                user=str(sender),
            ),
            notification_url=get_object_url_path(comment),
            profile_id=get_profile_relay_id(comment.in_reply_to),
            push_title=str(sender),
            push_description=format_lazy(
                _('Replied: "{snippet}"'), snippet=truncate_snippet(comment.body)
            ),
        )


@shared_task
def send_comment_created_notification(comment_pk, recipient_id) -> None:
    if service := shared_services.get("notifications"):
        comment = Comment.objects.get(pk=comment_pk)
        recipient = User.objects.get(pk=recipient_id)
        sender = getattr(comment, "profile", None) or comment.user
        service.send_notification(
            add_to_history=True,
            send_push=True,
            send_email=getattr(settings, "BASEAPP_COMMENTS_NOTIFICATION_CREATED_EMAIL", True),
            sender=sender,
            recipient=recipient,
            verb="COMMENTS.COMMENT_CREATED",
            action_object=comment,
            target=comment.target,
            level="info",
            description=_("{user} left a new comment.").format(
                user=str(sender),
            ),
            notification_url=get_object_url_path(comment.target),
            profile_id=get_profile_relay_id(comment.target),
            push_title=str(sender),
            push_description=format_lazy(
                _('Commented: "{snippet}"'), snippet=truncate_snippet(comment.body)
            ),
        )
