import hashlib
from typing import Any, Optional

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import models
from django.db.models.fields.files import FieldFile
from django.utils.crypto import constant_time_compare, salted_hmac

from .registry import ProtectedFileSpec, UserType
from .services import file_version, is_stored


class ProtectedDownloadTicket:
    """
    A short-lived download link bound to the user who minted it.

    The payload names the file (``k`` key, ``o`` object id, ``n`` the stored name and ``v``
    a digest of its size and modified time, so replacing the file kills the link, even under
    the same name), the user (``u``, plus ``h``, a fragment derived from the user's session
    auth hash, so a password change kills it) and the profile the user was acting as (``p``;
    the link dies when the user may no longer use it). The ticket view re-runs the access
    check as that user, acting as that profile, on every use.

    A link minted while nothing was stored (``n`` empty) is pinned, on the use that first
    finds a stored file (the one ``ensure`` saves), to that file in the cache: later
    replacements kill it too.
    """

    SALT = "baseapp_files.protected_download"
    AUTH_SALT = "baseapp_files.protected_download.auth"
    VERSION_SALT = "baseapp_files.protected_download.version"
    PIN_CACHE_PREFIX = "baseapp_files.protected_download.pin:"

    @classmethod
    def max_age(cls) -> int:
        """Lifetime in seconds (``BASEAPP_FILES_DOWNLOAD_TICKET_MAX_AGE``)."""
        return int(getattr(settings, "BASEAPP_FILES_DOWNLOAD_TICKET_MAX_AGE", 300))

    @classmethod
    def auth_fragment(cls, user: UserType) -> Optional[str]:
        """A fragment of the user's session auth hash; None for anonymous users."""
        if not getattr(user, "is_authenticated", False):
            return None
        return salted_hmac(cls.AUTH_SALT, user.get_session_auth_hash()).hexdigest()[:16]

    @classmethod
    def mint(
        cls,
        spec: ProtectedFileSpec,
        obj: models.Model,
        user: UserType,
        *,
        stored: Optional[bool] = None,
    ) -> str:
        """
        Sign a ticket for ``user`` to download ``obj``'s file once its access was checked.
        ``stored`` is whether the file is in storage, when the caller already checked it.
        Keys are stored as strings, so UUID primary keys serialize too.
        """
        authenticated = getattr(user, "is_authenticated", False)
        profile = getattr(user, "current_profile", None) if authenticated else None
        profile_pk = getattr(profile, "pk", None)
        name = cls.stored_name(spec, obj, stored=stored)
        return signing.dumps(
            {
                "k": spec.key,
                "o": spec.get_lookup_value(obj),
                "u": str(user.pk) if authenticated else None,
                "h": cls.auth_fragment(user),
                "p": str(profile_pk) if profile_pk is not None else None,
                "n": name,
                "v": cls.version_digest(spec.get_field_file(obj)) if name else None,
            },
            salt=cls.SALT,
            compress=True,
        )

    @classmethod
    def stored_name(
        cls, spec: ProtectedFileSpec, obj: models.Model, *, stored: Optional[bool] = None
    ) -> str:
        """The name of the file stored for ``obj``; empty when none is (yet)."""
        field_file = spec.get_field_file(obj)
        if stored is None:
            stored = is_stored(field_file)
        return field_file.name if stored else ""

    @classmethod
    def version_digest(cls, field_file: FieldFile) -> str:
        """A short digest of ``field_file``'s stored version (``file_version``)."""
        return salted_hmac(cls.VERSION_SALT, file_version(field_file)).hexdigest()[:16]

    @classmethod
    def _pin_key(cls, ticket: str) -> str:
        return cls.PIN_CACHE_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()

    @classmethod
    def _version(cls, field_file: FieldFile) -> str:
        return f"{field_file.name}|{cls.version_digest(field_file)}"

    @classmethod
    def _pin(cls, key: str, field_file: FieldFile) -> bool:
        """Pin ``key`` to ``field_file`` unless pinned already; whether it is pinned to it."""
        version = cls._version(field_file)
        cache.add(key, version, timeout=cls.max_age())
        pinned = cache.get(key)
        return pinned is None or constant_time_compare(pinned, version)

    @classmethod
    def check_file(
        cls, ticket: str, payload: dict[str, Any], field_file: FieldFile, *, stored: bool
    ) -> bool:
        """
        Whether ``field_file`` is the file the link stands for.

        A link that named a file at minting needs the same name, and while that file is
        stored, the same version. A link pinned to a file (see below) needs that file. A link
        minted while nothing was stored gets pinned to the first stored file it meets, for
        its remaining lifetime. A file gone from storage has no version to compare: what
        serves it then is ``ensure`` (or a 404), and ``pin_rebuilt`` pins the link to what
        ``ensure`` stored.
        """
        minted_name = payload.get("n") or ""
        if minted_name and (field_file.name or "") != minted_name:
            return False
        if not stored:
            return True
        key = cls._pin_key(ticket)
        pinned = cache.get(key)
        if pinned is not None:
            return constant_time_compare(pinned, cls._version(field_file))
        if minted_name:
            minted_version = payload.get("v")
            return minted_version is None or constant_time_compare(
                minted_version, cls.version_digest(field_file)
            )
        return cls._pin(key, field_file)

    @classmethod
    def pin_rebuilt(cls, ticket: str, field_file: FieldFile) -> None:
        """
        After serving a link whose file was missing: pin it to the file ``ensure`` stored, so
        its later uses serve that file, and not a later replacement. A rebuild replaces an
        earlier pin, since the link was just served from it.
        """
        if is_stored(field_file):
            cache.set(cls._pin_key(ticket), cls._version(field_file), timeout=cls.max_age())

    @classmethod
    def load(cls, ticket: str) -> dict[str, Any]:
        """
        The ticket's payload.

        Raises:
            signing.SignatureExpired: older than ``max_age``.
            signing.BadSignature: tampered with or not a ticket.
        """
        return signing.loads(ticket, salt=cls.SALT, max_age=cls.max_age())

    @classmethod
    def auth_matches(cls, payload: dict[str, Any], user: UserType) -> bool:
        expected = payload.get("h")
        actual = cls.auth_fragment(user)
        if expected is None or actual is None:
            return expected is None and actual is None
        return constant_time_compare(expected, actual)
