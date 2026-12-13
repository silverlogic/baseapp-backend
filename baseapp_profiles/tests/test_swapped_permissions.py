"""
Shared screens name profile permissions with BaseApp's own app label
(`baseapp_profiles.change_profileuserrole`), but every project swaps `Profile` and
`ProfileUserRole` into its own app (the testproject into `profiles`). `hasPerm` reads such a
name as the same permission of the swapped model.
"""

from typing import Callable

import pytest
import swapper
from django.test import override_settings

from baseapp_core.swapper import get_swapped_models, get_swapped_permission
from baseapp_core.tests.factories import UserFactory

from .factories import ProfileFactory, ProfileUserRoleFactory

pytestmark = pytest.mark.django_db

Profile = swapper.load_model("baseapp_profiles", "Profile")
ProfileUserRole = swapper.load_model("baseapp_profiles", "ProfileUserRole")
profile_label = Profile._meta.app_label
role_label = ProfileUserRole._meta.app_label

MEMBERS_SCREEN_PERMS = """
    query Profile($id: ID!) {
        profile(id: $id) {
            canChangeRole: hasPerm(perm: "baseapp_profiles.change_profileuserrole")
            canAddMember: hasPerm(perm: "baseapp_profiles.add_profileuserrole")
            canDeleteMember: hasPerm(perm: "baseapp_profiles.delete_profileuserrole")
            canUse: hasPerm(perm: "baseapp_profiles.use_profile")
        }
    }
"""


def test_the_testproject_swaps_both_models_out_of_baseapp_profiles() -> None:
    # The premise of every test below: the BaseApp label is not the models' label.
    assert profile_label != "baseapp_profiles"
    assert role_label != "baseapp_profiles"
    assert get_swapped_models("baseapp_profiles") == {
        "profile": Profile,
        "profileuserrole": ProfileUserRole,
    }


@pytest.mark.parametrize("action", ["add", "change", "delete", "view"])
def test_a_default_permission_takes_the_swapped_models_label(action) -> None:
    assert (
        get_swapped_permission(f"baseapp_profiles.{action}_profileuserrole")
        == f"{role_label}.{action}_{ProfileUserRole._meta.model_name}"
    )
    assert (
        get_swapped_permission(f"baseapp_profiles.{action}_profile")
        == f"{profile_label}.{action}_{Profile._meta.model_name}"
    )


@pytest.mark.parametrize("codename", ["use_profile", "view_profile_invitations"])
def test_a_declared_permission_keeps_its_codename(codename) -> None:
    assert get_swapped_permission(f"baseapp_profiles.{codename}") == f"{profile_label}.{codename}"


@pytest.mark.parametrize(
    "perm",
    [
        # Already the swapped model's own name.
        f"{role_label}.change_profileuserrole",
        # Neither a default nor a declared permission of a swapped model.
        "baseapp_profiles.view_profile_members",
        "baseapp_profiles.change_somethingelse",
        # Not a permission name at all.
        "change_profileuserrole",
        "baseapp_profiles.",
        ".change_profileuserrole",
        # An app with no swapped models.
        "baseapp_unknown.change_profileuserrole",
    ],
)
def test_anything_else_is_left_alone(perm) -> None:
    assert get_swapped_permission(perm) == perm


def test_the_swapped_models_own_name_is_used_when_it_differs() -> None:
    # A project may name its replacement differently; the default permission then carries
    # that model's name, not BaseApp's.
    user_model = UserFactory._meta.model
    with override_settings(BASEAPP_PROFILES_PROFILEUSERROLE_MODEL=user_model._meta.label):
        assert (
            get_swapped_permission("baseapp_profiles.change_profileuserrole")
            == f"{user_model._meta.app_label}.change_{user_model._meta.model_name}"
        )


def test_a_setting_naming_a_missing_model_is_ignored() -> None:
    with override_settings(BASEAPP_PROFILES_PROFILEUSERROLE_MODEL="nowhere.Missing"):
        assert "profileuserrole" not in get_swapped_models("baseapp_profiles")
        assert (
            get_swapped_permission("baseapp_profiles.change_profileuserrole")
            == "baseapp_profiles.change_profileuserrole"
        )


@pytest.fixture
def members_screen_perms(django_client, graphql_client) -> Callable[..., dict]:
    """What the members screen asks about `profile`, answered for `user`."""

    def read(user, profile) -> dict:
        django_client.force_login(user)
        response = graphql_client(MEMBERS_SCREEN_PERMS, variables={"id": profile.relay_id})
        content = response.json()
        assert "errors" not in content, content
        return content["data"]["profile"]

    return read


def test_the_owner_keeps_the_members_screen_actions(members_screen_perms) -> None:
    profile = ProfileFactory()

    assert members_screen_perms(profile.owner, profile) == {
        "canChangeRole": True,
        "canAddMember": True,
        "canDeleteMember": True,
        "canUse": True,
    }


def test_an_active_admin_gets_the_members_screen_actions(members_screen_perms) -> None:
    profile = ProfileFactory()
    admin = ProfileUserRoleFactory(profile=profile, role=ProfileUserRole.ProfileRoles.ADMIN)

    assert members_screen_perms(admin.user, profile) == {
        "canChangeRole": True,
        "canAddMember": True,
        "canDeleteMember": True,
        "canUse": True,
    }


def test_the_answer_is_never_wider_than_the_swapped_permission(members_screen_perms) -> None:
    # A manager can use the profile but not manage its members, exactly as when the
    # permission is named with the swapped label.
    profile = ProfileFactory()
    manager = ProfileUserRoleFactory(profile=profile, role=ProfileUserRole.ProfileRoles.MANAGER)
    stranger = UserFactory()

    assert members_screen_perms(manager.user, profile) == {
        "canChangeRole": False,
        "canAddMember": False,
        "canDeleteMember": False,
        "canUse": True,
    }
    assert not any(members_screen_perms(stranger, profile).values())
    for perm in ("add", "change", "delete"):
        assert not manager.user.has_perm(f"{role_label}.{perm}_profileuserrole", profile)
