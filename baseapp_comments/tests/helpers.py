import swapper

from baseapp_comments.services import CommentableMetadataService

Page = swapper.load_model("baseapp_pages", "Page")


class PrivatePagesMetadataService(CommentableMetadataService):
    """The comments of every page are private; other targets keep the defaults."""

    def is_comments_private(self, obj) -> bool:
        return isinstance(obj, Page)
