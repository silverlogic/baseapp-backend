from typing import TYPE_CHECKING

import swapper
from django.apps import apps
from django.conf import settings
from django.db import models
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from baseapp_core.graphql import RelayModel
from baseapp_core.models import DocumentIdMixin, random_name_in

if TYPE_CHECKING:
    from baseapp_core.graphql import DjangoObjectType

inheritances = []

if apps.is_installed("baseapp_profiles"):

    class ProfileMixin(models.Model):
        profile = models.ForeignKey(
            swapper.get_model_name("baseapp_profiles", "Profile"),
            verbose_name=_("profile"),
            related_name="content_posts",
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
        )

        class Meta:
            abstract = True

    inheritances.append(ProfileMixin)


class AbstractContentPost(*inheritances, DocumentIdMixin, RelayModel, TimeStampedModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_("user"),
        related_name="content_posts",
        on_delete=models.CASCADE,
    )
    content = models.TextField(_("content"))

    class Meta:
        abstract = True
        swappable = swapper.swappable_setting("baseapp_content_feed", "ContentPost")
        verbose_name = _("content post")
        verbose_name_plural = _("content posts")

    def __str__(self) -> str:
        # Shown in admin (e.g. as a report's target): the author and the start of the post.
        author = getattr(self, "profile", None) or self.user
        return _("%(author)s: %(content)s") % {
            "author": author,
            "content": Truncator(self.content).chars(50),
        }

    @classmethod
    def get_graphql_object_type(cls) -> type["DjangoObjectType"]:
        from .graphql.object_types import ContentPostObjectType

        return ContentPostObjectType


class AbstractContentPostImage(DocumentIdMixin, RelayModel):
    image = models.ImageField(
        _("image"), upload_to=random_name_in("content_feed_images"), blank=True, null=True
    )
    post = models.ForeignKey(
        swapper.get_model_name("baseapp_content_feed", "ContentPost"),
        verbose_name=_("post"),
        related_name="images",
        on_delete=models.CASCADE,
    )

    class Meta:
        abstract = True
        swappable = swapper.swappable_setting("baseapp_content_feed", "ContentPostImage")
        verbose_name = _("content post image")
        verbose_name_plural = _("content post images")

    @classmethod
    def get_graphql_object_type(cls) -> type["DjangoObjectType"]:
        from .graphql.object_types import ContentPostImageObjectType

        return ContentPostImageObjectType
