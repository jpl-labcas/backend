"""LDAP directory provider implementation."""

from __future__ import annotations

import logging
import random
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Sequence, TypeVar

from ldap3 import Connection, NONE, Server
from ldap3.core.exceptions import (
    LDAPBindError,
    LDAPCommunicationError,
    LDAPException,
    LDAPResponseTimeoutError,
    LDAPSocketReceiveError,
)

from ..config import Settings, get_settings
from .base import DirectoryProvider, DirectoryUnavailableError, DirectoryUser, epoch
from .biokey import is_pending as biokey_is_pending
from .biokey import parse_biokey
from .cache import TtlCache

LOG = logging.getLogger(__name__)

T = TypeVar("T")

_MAX_RETRY_DELAY_SECONDS = 2.0
_TRANSIENT_RESULT_CODES = frozenset({51, 52})  # busy, unavailable


class _TransientLdapError(RuntimeError):
    """Internal marker for transient LDAP result codes returned without raising."""


_RETRYABLE_EXCEPTIONS = (
    LDAPCommunicationError,
    LDAPResponseTimeoutError,
    _TransientLdapError,
)


@dataclass(frozen=True, slots=True)
class _UserProfile:
    groups: tuple[str, ...]
    pending: bool


_PROFILE_CACHE: TtlCache[_UserProfile] = TtlCache()


def clear_profile_cache() -> None:
    """Clear the module-level LDAP profile cache."""
    _PROFILE_CACHE.clear()


class LdapDirectoryProvider(DirectoryProvider):
    """Directory provider backed by an LDAP server."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

        if not self.settings.ldap_uri:
            msg = "LDAP_URI configuration is required for the LDAP directory provider."
            raise ValueError(msg)

        self._use_ssl = self.settings.ldap_uri.startswith("ldaps")

    def _make_server(self) -> Server:
        """Return an isolated server handle for a single LDAP connection."""
        return Server(
            self.settings.ldap_uri,
            get_info=NONE,
            use_ssl=self._use_ssl,
            connect_timeout=self.settings.ldap_connect_timeout_seconds,
        )

    def _with_retry(self, op_name: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` with full-jitter exponential backoff on transient LDAP errors."""
        attempts = max(1, int(self.settings.ldap_retry_attempts))
        base_delay = float(self.settings.ldap_retry_base_delay_seconds)
        last_exc: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except _RETRYABLE_EXCEPTIONS as exc:
                last_exc = exc
                if attempt >= attempts:
                    break
                cap = min(_MAX_RETRY_DELAY_SECONDS, base_delay * (2 ** (attempt - 1)))
                delay = random.uniform(0.0, cap)
                LOG.debug(
                    "LDAP %s failed on attempt %d/%d (%s); retrying in %.3fs",
                    op_name,
                    attempt,
                    attempts,
                    exc,
                    delay,
                )
                time.sleep(delay)

        msg = f"LDAP {op_name} failed after {attempts} attempt(s): {last_exc}"
        raise DirectoryUnavailableError(msg, operation=op_name) from last_exc

    def _constructed_user_dn(self, username: str) -> str | None:
        if not self.settings.ldap_user_base:
            return None
        return f"uid={username},{self.settings.ldap_user_base}"

    def _try_bind(self, user_dn: str, password: str) -> bool:
        """Attempt a user bind on a dedicated connection; return True when credentials are accepted."""
        conn = Connection(
            self._make_server(),
            user=user_dn,
            password=password,
            auto_bind=False,
            check_names=False,
            receive_timeout=self.settings.ldap_receive_timeout_seconds,
        )
        try:
            if conn.bind(read_server_info=False):
                return True
        except LDAPBindError:
            return False
        except LDAPSocketReceiveError:
            if conn.bound:
                return True
            raise
        finally:
            try:
                conn.unbind()
            except LDAPException:
                pass

        return False

    def authenticate(self, username: str, password: str) -> DirectoryUser | None:
        """Authenticate a user and return a directory user."""
        if not username or not password:
            return None

        constructed_dn = self._constructed_user_dn(username)
        if constructed_dn and self._with_retry("authenticate", lambda: self._try_bind(constructed_dn, password)):
            return DirectoryUser(username=username, dn=constructed_dn)

        user_dn = self._resolve_user_dn(username)
        if not user_dn:
            return None

        if self._with_retry("authenticate", lambda: self._try_bind(user_dn, password)):
            return DirectoryUser(username=username, dn=user_dn)

        LOG.debug("LDAP bind failed for user %s (invalid credentials)", username)
        return None

    def get_groups(self, user: DirectoryUser) -> list[str]:
        """Return the groups associated with the user."""
        if not self.settings.ldap_group_base:
            return []

        try:
            return list(self._get_profile(user.dn, op_name="get_groups").groups)
        except DirectoryUnavailableError:
            raise
        except Exception:  # noqa: BLE001
            LOG.warning("Failed to retrieve LDAP groups for %s", user.dn, exc_info=True)
            return []

    def get_last_modified(self, user: DirectoryUser) -> datetime:
        """Return the last modification timestamp for the user."""
        if not self.settings.ldap_user_base:
            return epoch()

        def _search() -> datetime:
            with self._admin_connection() as conn:
                conn.search(
                    search_base=user.dn,
                    search_filter="(objectClass=*)",
                    attributes=["modifyTimestamp"],
                )

                if not conn.entries:
                    return epoch()

                timestamp = conn.entries[0]["modifyTimestamp"]
                if timestamp:
                    return self._parse_timestamp(str(timestamp))
            return epoch()

        try:
            return self._with_retry("get_last_modified", _search)
        except DirectoryUnavailableError as exc:
            LOG.warning("Failed to read modifyTimestamp for %s: %s", user.dn, exc)
        except Exception:  # noqa: BLE001
            LOG.warning("Failed to read modifyTimestamp for %s", user.dn, exc_info=True)

        return epoch()

    def is_pending(self, user: DirectoryUser) -> bool:
        """Return True when the account is pending approval based on LDAP biokey metadata.

        Fail closed on non-transient read/parse errors; transient LDAP outages raise
        ``DirectoryUnavailableError`` once retries and any stale cache entry are exhausted.
        """
        try:
            return self._get_profile(user.dn, op_name="is_pending").pending
        except DirectoryUnavailableError:
            raise
        except Exception:  # noqa: BLE001
            LOG.warning("Failed to read description for %s; treating as pending", user.dn, exc_info=True)
            return True

    # Internal helpers -------------------------------------------------

    def _get_profile(self, user_dn: str, *, op_name: str) -> _UserProfile:
        """Return the user's cached profile, fetching from LDAP on miss and falling back to stale on outage."""
        cached = _PROFILE_CACHE.get_fresh(user_dn, self.settings.ldap_cache_ttl_seconds)
        if cached is not None:
            return cached

        try:
            profile = self._with_retry(op_name, lambda: self._fetch_profile(user_dn))
        except DirectoryUnavailableError as exc:
            stale = _PROFILE_CACHE.get_stale(user_dn, self.settings.ldap_cache_stale_seconds)
            if stale is not None:
                stale_profile, age = stale
                LOG.warning(
                    "LDAP %s failed (%s); serving stale cached profile for %s (age=%.1fs)",
                    op_name,
                    exc,
                    user_dn,
                    age,
                )
                return stale_profile
            raise

        _PROFILE_CACHE.set(user_dn, profile)
        return profile

    def _fetch_profile(self, user_dn: str) -> _UserProfile:
        """Fetch group membership and pending status using a single admin connection."""
        with self._admin_connection() as conn:
            groups: list[str] = []
            if self.settings.ldap_group_base:
                conn.search(
                    search_base=self.settings.ldap_group_base,
                    search_filter=f"(uniqueMember={user_dn})",
                    attributes=["cn"],
                )
                groups = [entry.entry_dn for entry in conn.entries]

            conn.search(
                search_base=user_dn,
                search_filter="(objectClass=*)",
                attributes=["description"],
            )
            description = self._extract_description(conn.entries)

        return _UserProfile(groups=tuple(groups), pending=biokey_is_pending(parse_biokey(description)))

    @staticmethod
    def _extract_description(entries: Sequence[Any]) -> str | None:
        """Extract the first non-empty description attribute value from LDAP search entries."""
        if not entries:
            return None

        value = entries[0]["description"]
        if value is None:
            return None
        # ldap3 may expose multi-valued attributes; take the first non-empty string.
        raw = value.value if hasattr(value, "value") else value
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if item:
                    return str(item)
            return None
        if raw is None or raw == "":
            return None
        return str(raw)

    def _resolve_user_dn(self, username: str) -> str | None:
        if not self.settings.ldap_user_base:
            return None

        search_filter = f"(uid={username})"

        def _search() -> str | None:
            with self._admin_connection() as conn:
                conn.search(
                    search_base=self.settings.ldap_user_base,
                    search_filter=search_filter,
                    attributes=[],  # Only need the DN, which is available via entry_dn
                )
                if conn.entries:
                    return conn.entries[0].entry_dn
            return None

        try:
            return self._with_retry("resolve_user_dn", _search)
        except DirectoryUnavailableError:
            raise
        except Exception:  # noqa: BLE001
            LOG.exception("Failed to resolve DN for user %s", username)
        return None

    @contextmanager
    def _admin_connection(self) -> Iterator[Connection]:
        """Yield a connection bound with admin credentials."""
        if not self.settings.ldap_bind_dn or not self.settings.ldap_password:
            msg = "Admin bind credentials are required for LDAP operations."
            raise ValueError(msg)

        conn = Connection(
            self._make_server(),
            user=self.settings.ldap_bind_dn,
            password=self.settings.ldap_password,
            auto_bind=False,
            check_names=False,
            receive_timeout=self.settings.ldap_receive_timeout_seconds,
        )
        try:
            if not conn.bind(read_server_info=False):
                result = conn.result
                result_code = result.get("result") if isinstance(result, dict) else None
                if result_code in _TRANSIENT_RESULT_CODES:
                    description = result.get("description", "unavailable")
                    msg = f"Admin LDAP bind transiently failed (code={result_code}, {description})."
                    raise _TransientLdapError(msg)
                msg = "Admin LDAP bind failed."
                raise RuntimeError(msg)
            yield conn
        finally:
            try:
                conn.unbind()
            except LDAPException:
                pass

    @staticmethod
    def _parse_timestamp(value: str) -> datetime:
        try:
            # LDAP timestamps are typically in the format YYYYmmddHHMMSSZ
            return datetime.strptime(value, "%Y%m%d%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            LOG.warning("Unparseable LDAP timestamp %s", value)
            return epoch()
