# BaseApp Comments

Reusable app to handle comments threads.

## How to install:

Install the package with `pip install baseapp-backend`.

If you want to develop, [install using this other guide](#how-to-develop).

## How to setup:

1 - **Make sure** to have [GraphQL websocket enabled](../baseapp-core/baseapp_core/graphql/README.md#enable-websockets) in your project

2 - Add `baseapp_comments` to your project's `INSTALLED_APPS` and run `./manage.py migrate` as any other django model:

```python
INSTALLED_APPS = [
    # ...
    "baseapp_comments",
    # ...
]
```

3 - Add `CommentsPermissionsBackend` to the `AUTHENTICATION_BACKENDS` list in your django settings file.

```python
AUTHENTICATION_BACKENDS = [
    # ...
    *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_comments"),
    # ...
]
```

4 - Make sure to add the task routing for the notifications:

```python
CELERY_TASK_ROUTES = {
    "baseapp_comments.notifications.send_reply_created_notification": {
        "exchange": "default",
        "routing_key": "default",
    },
    "baseapp_comments.notifications.send_comment_created_notification": {
        "exchange": "default",
        "routing_key": "default",
    }
}
```

5 - Make sure your graphql.py main file is loading queries, mutations and subscriptions from plugin_registry.

## How to use

You can customize some settings, bellow are the default values:

```python
BASEAPP_COMMENTS_CAN_ANONYMOUS_VIEW_COMMENTS = True  # default True
BASEAPP_COMMENTS_ENABLE_GRAPHQL_SUBSCRIPTIONS = True  # default True
BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS = True  # default True
BASEAPP_COMMENTS_MAX_PINS_PER_THREAD = None  # default None
# Whether the "comment created" notification is also sent by email.
BASEAPP_COMMENTS_NOTIFICATION_CREATED_EMAIL = True  # default True
# Whether the "reply created" notification is also sent by email.
BASEAPP_COMMENTS_NOTIFICATION_REPLY_EMAIL = True  # default True
```

You need to make sure to add `CommentsInterface` to your ObjectType's interfaces like:

### CommentsInterface

`CommentsInterface` is a GraphQL interface that can be used to query for comments. It has the following fields:

- `isCommentsEnabled` return the active `URLPath`
- `commentsCount` return `CommentsCount` objectType with the following fields:
    - `total`
    - `main`
    - `replies`
    - `pinned`
- `comments` list of comments attached to this object

```python
from baseapp_core.graphql import DjangoObjectType, Node as RelayNode
from baseapp_core.plugins import graphql_shared_interfaces


class MyModelObjectType(DjangoObjectType):
    class Meta:
        model = MyModel
        interfaces = graphql_shared_interfaces.get(
            RelayNode, "CommentsInterface"
        )

```

### Adding writable fields to a swapped Comment

`commentCreate` and `commentUpdate` save the input through a form, `CommentForm` (`body` only) by
default. When your swapped `Comment` model has more columns, subclass the mutations, extend their
`Input`, return your form from `get_form_class()`, and keep the GraphQL names with `Meta.name`, so
the BaseApp frontend's `CommentCreateInput` / `CommentUpdateInput` keep working:

```python
import graphene

from baseapp_comments.graphql.mutations import CommentCreate, CommentForm, CommentUpdate


class MyCommentForm(CommentForm):
    class Meta(CommentForm.Meta):
        fields = ("body", "kind")


class MyCommentCreate(CommentCreate):
    class Input(CommentCreate.Input):
        kind = graphene.String(required=False)

    class Meta:
        name = "CommentCreatePayload"  # also names the input CommentCreateInput

    @classmethod
    def get_form_class(cls):
        return MyCommentForm


class MyCommentUpdate(CommentUpdate):
    class Input(CommentUpdate.Input):
        kind = graphene.String(required=True)

    class Meta:
        name = "CommentUpdatePayload"

    @classmethod
    def get_form_class(cls):
        return MyCommentForm
```

Then declare them on your root `Mutation`, after the plugin mutations, so they replace the default
fields:

```python
class Mutation(graphene.ObjectType, *mutations):
    comment_create = MyCommentCreate.Field()
    comment_update = MyCommentUpdate.Field()
```

The form is a `ModelForm` bound to the input, so on update a field left out of the input is
cleared. Make update-only fields required, or keep the instance's value in the form's `clean()`.

### Signals

There are some signals that handles stuff like updating comments count, notify users when a comment is created and send a GraphQL subscription when a comment is created, updated or deleted. You can find all signals in `baseapp_comments.signals`.

You could disconnect the signals and connect your own handlers if you want to customize the behavior.

```python
import swapper
from django.db.models.signals import post_save
from baseapp_comments.signals import notify_on_comment_created

Comment = swapper.load_model("baseapp_comments", "Comment")

post_save.disconnect(notify_on_comment_created, dispatch_uid="notify_on_comment_created")


def my_custom_notify_on_comment_created(sender, instance, created, **kwargs):
    # your custom code here
    pass
post_save.connect(notify_on_comment_created, sender=Comment, dispatch_uid="notify_on_comment_created")
```

## Permissions

`hasPerm(perm: "report")` on a comment (`<app_label>.report_comment`) is true for any
signed-in user except the comment's author, including when the comment was posted as
the profile they are acting as. It needs `baseapp_reports` installed. The comment type
implements `ReportsInterface` (`reportsCount`, `myReport`, `reports`) when
`baseapp_reports` is installed. Comment lists annotate `reportsCount` and the viewer's
report, so selecting `myReport` costs one query for the whole list, not one per comment.

In can inherit `baseapp_comments.permissions.CommentsPermissionsBackend` to customize the permissions.

```python
from baseapp_comments.permissions import CommentsPermissionsBackend


class MyCommentsPermissionsBackend(CommentsPermissionsBackend):
    def has_perm(self, user_obj, perm, obj=None):
        if perm == "baseapp_comments.add_comment_with_profile":
            return obj.owner_id == user.id  # only the profile's owner can use

        return super().has_perm(user_obj, perm, obj)
```

Then in the `AUTHENTICATION_BACKENDS` in your django settings file, comment the plugin_registry insertion and add the new one to the list.

```python
AUTHENTICATION_BACKENDS = [
    # ...
    # *plugin_registry.get("AUTHENTICATION_BACKENDS", "baseapp_comments"),
    "myapp.permissions.MyCommentsPermissionsBackend",
    # ...
]

```

### Restricting who sees comments on a target

By default anyone who can see a target can read its comments.
`BASEAPP_COMMENTS_CAN_ANONYMOUS_VIEW_COMMENTS = False` hides the comments list and the subscription
from anonymous users, as before.

#### Private comments: `is_comments_private`

To keep the comments of some targets private, for example internal notes on a record, override
`is_comments_private(obj)` on the `commentable_metadata` service, next to `is_comments_enabled`. It
returns `False` by default. Register your subclass in your app's `AppConfig.ready()`; registering
under the same service name replaces the default, so list your app after `baseapp_comments` in
`INSTALLED_APPS`:

```python
from baseapp_comments.services import CommentableMetadataService


class MyCommentableMetadataService(CommentableMetadataService):
    def is_comments_private(self, obj) -> bool:
        return isinstance(obj, Account)


class MyAppConfig(AppConfig):
    def ready(self):
        from baseapp_core.plugins import shared_services

        shared_services.register(MyCommentableMetadataService())
```

The default `CommentsPermissionsBackend` derives both comment permissions from this one hook, so they
can't drift apart:

| Permission (`obj` = the target) | `is_comments_private(obj)` is `False` | `is_comments_private(obj)` is `True` |
| --- | --- | --- |
| `baseapp_comments.view_target_comments` | granted | granted only with `baseapp_comments.view_all_comments` (the moderation permission; superusers have it) |
| `baseapp_comments.publish_comment_activity` | granted | denied: the comment's activity stays out of the public activity log |

The app label follows your swapped `Comment` model. Both permission names stay override points: a
backend subclass can answer either one differently (see below).

When `obj` is a comment (the target of a comment on a comment, at any depth), the default backend
walks up the `target` chain to the first target that is not a comment and asks again with it. A
comment nested on a private target is therefore as private as that root target. The hook only ever
receives non-comment targets. A chain that can't be resolved (its target object is gone, it loops,
or it is deeper than `MAX_TARGET_CHAIN_DEPTH`) is treated like a private target.

A reply (`inReplyTo`) follows its own `target`, which the client chooses: a reply posted to a public
target in reply to a private comment is public, but its `inReplyTo` returns `null` to users who may
not read the private comment, and only those who may read it can post such a reply.

`view_target_comments` applies to:

- `CommentsInterface.comments`, which returns no comments, and `commentsCount`, which returns zeros.
- `node(id)` / `comment(id)` of a comment, which returns `null`, because `view_comment` also requires
  `view_target_comments` on the comment's target.
- Every field that returns a comment without going through `node(id)`: `Comment.inReplyTo`,
  `Comment.target` (when the target is a comment), `Report.target` and the `commentDelete` payload
  return `null` for a comment the user may not `view_comment`. These fields apply `view_comment` but
  not the blocks filter, which only `node(id)` and the comment lists apply: they can return a comment
  by a user who blocked, or was blocked by, the viewer.
- `commentCreate`: `add_comment` on a comment and `reply_comment` also require `view_comment` on
  it, so a hidden comment can't be replied to or commented on.
- `reactionToggle` and `reportCreate`, which resolve their target with `node(id)` and refuse a
  target that returns `null`.
- `onCommentChange(targetObjectId: ...)`, which joins no group, and every notification is checked
  again with `view_comment` for each subscriber, so a permission revoked after subscribing, or a
  subscriber of every comment (`view_all_comments`), does not receive it.
- The "new comment" and "reply" notifications, which are not sent to a recipient without
  `view_target_comments` on the comment's target.

It does not apply to `allComments`, which lists every comment to users with
`<app_label>.view_all_comments` (a moderation permission).

Query cost: while nothing can deny `view_target_comments`, which is the default (the service doesn't
override `is_comments_private` and the backend is not a subclass), `view_comment`
doesn't load the comment's target, so `node(id)`, `inReplyTo` and `target` cost nothing extra. Once
something can deny it, `view_comment` loads the target, and walks a comment target up to its root:
up to two queries per comment returned by `node(id)`, `inReplyTo`, `target` or a subscription
notification, more for a deeper chain. The comments lists check once per target instead. A
subclass that never restricts either permission can return `False` from
`can_restrict_target_comments()` to keep the cheaper path.

#### Overriding the permissions in a backend subclass

For a rule that depends on the user and not only on the target, answer the permission in a subclass
of the backend. Your `has_perm` is called first with whatever `obj` the caller passed, a comment
included. Match only the targets you restrict and pass everything else, comments in particular, to
`super()`: the base class resolves a comment to its root target and asks every backend again with
it, so your rule then applies to nested comments without walking the chain. An allow-list that
grants on a comment obj itself (`return getattr(obj, "is_public", True)`) would skip that:

```python
from baseapp_comments.permissions import CommentsPermissionsBackend


class MyCommentsPermissionsBackend(CommentsPermissionsBackend):
    def has_perm(self, user_obj, perm, obj=None):
        if perm == "baseapp_comments.view_target_comments" and isinstance(obj, Account):
            return user_obj.is_staff
        return super().has_perm(user_obj, perm, obj)
```

Django grants a permission when any backend does, so replace the default backend with your subclass
in `AUTHENTICATION_BACKENDS` (see above) instead of adding a second one.

A subclass that restricts `view_target_comments` must keep the activity of those targets private
too. The simplest way is to also mark them private with `is_comments_private`, which denies
`publish_comment_activity` for them; otherwise deny `publish_comment_activity` in the subclass.

To also hide comment counts and comment nodes from anonymous users, return
`user_obj.is_authenticated` for `view_target_comments`.

### Keeping comment activity private

With `baseapp.activity_log` installed, `commentCreate`, `commentUpdate` and `commentPin` log their
activity as public, so anyone can list it in `activityLogs`: the entry, the change diff of the
comment and the comment itself through `NodeLogEvent.obj`. They log it as public only when
`baseapp_comments.publish_comment_activity` is granted on the comment's target, which the default
backend denies wherever `is_comments_private` is `True`. It is asked of the backends directly,
without Django's superuser shortcut, so a superuser's note on a private target, or on a comment
under one, stays private too, and only after the mutation's own permission checks pass. A request
that changes a private comment keeps its whole activity entry private (see `set_private_activity` in
`baseapp.activity_log`), even if it also runs public mutations.

`NodeLogEvent.obj` does not check `view_target_comments` itself, so keeping the activity private is
what keeps a private comment out of it.

### Upgrading: private comments

No migrations. Every new permission, hook and setting defaults to the previous behaviour, except:

- `OnCommentChange.subscribe` is now `async` (its permission checks run through
  `database_sync_to_async`). A project that subclasses `OnCommentChange` and calls
  `super().subscribe(...)` must now `await` it, and make its own `subscribe` `async`.
- Subscribing to `onCommentChange` without a `targetObjectId` now checks
  `<app_label>.view_all_comments` (the permission `allComments` uses) instead of the misspelled
  `baseapp_comments.view_all_comment`, and `publish` skips a comment the subscriber may not
  `view_comment` (for example an update to a soft-deleted comment).
- Replying to, or commenting on, a comment the user may not `view_comment` is refused, and
  `reactionToggle` / `reportCreate` refuse a target that `node(id)` hides.
- A project that walked comment objs up to their target in its own backend can drop that code, as
  long as it passes comment objs to `super()`: the base class asks again with the root target.
- A `commentable_metadata` service that doesn't subclass `CommentableMetadataService` keeps working:
  without `is_comments_private`, no target is private.

## How to Develop

General development instructions can be found in the [main README](../README.md#how-to-develop).

### Prerequisites When Activating `baseapp_comments`

Whenever you activate `baseapp_comments`, you need to create a corresponding app to implement the concrete models. We suggest creating an app at `apps/social/comments/`. Then, inside `apps/social/comments/models.py`, you must implement:

```python
from baseapp_comments.models import AbstractComment, AbstractCommentableMetadata


class Comment(AbstractComment):
    class Meta(AbstractComment.Meta):
        pass


class CommentableMetadata(AbstractCommentableMetadata):
    class Meta(AbstractCommentableMetadata.Meta):
        pass
```

After that, use swapper to identify these models as the comment models. You can then customize these models as needed, but we strongly recommend reviewing any customizations with the current CoP members to determine if they are necessary.

```python
# In your settings.py or settings/base.py, add:
BASEAPP_COMMENTS_COMMENT_MODEL = "comments.Comment"
BASEAPP_COMMENTS_COMMENTABLEMETADATA_MODEL = "comments.CommentableMetadata"
```

### Overriding `pghistory` Events

If you need to modify the default `pghistory` events registered for the concrete Comment model (see where `pghistory_register_default_track` is used in `baseapp_comments/models.py`), you can use our custom decorator `baseapp_core.pghelpers.pghistory_register_track` as shown below:

```python
from baseapp_comments.models import AbstractComment
from baseapp_core.pghelpers import pghistory_register_track


@pghistory_register_track(
    pghistory.InsertEvent(),
    pghistory.UpdateEvent(),
    pghistory.DeleteEvent(),
    exclude=["reactions_count", "modified", "extra_field_1"],
)
class Comment(AbstractComment):
    class Meta(AbstractComment.Meta):
        pass
```
