"""Unit and endpoint tests for LDAP retry, timeout, caching, and 503 handling."""

from __future__ import annotations

import base64
import socket
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from ldap3.core.exceptions import (
    LDAPBindError,
    LDAPCommunicationError,
    LDAPResponseTimeoutError,
    LDAPSessionTerminatedByServerError,
    LDAPSocketReceiveError,
)

from jpl.labcas.backend.auth.dependencies import get_directory_provider, get_jwt_manager
from jpl.labcas.backend.auth.jwt_manager import JwtManager
from jpl.labcas.backend.config.settings import Settings
from jpl.labcas.backend.directory import DirectoryUnavailableError, DirectoryUser
from jpl.labcas.backend.directory import cache as cache_mod
from jpl.labcas.backend.directory import ldap as ldap_mod
from jpl.labcas.backend.directory.base import epoch
from jpl.labcas.backend.directory.ldap import LdapDirectoryProvider, clear_profile_cache
from jpl.labcas.backend.main import create_app
from jpl.labcas.backend.services.query import get_query_service

USER_DN = "uid=alice,ou=users,dc=example,dc=com"
GROUP_DN = "cn=researchers,ou=groups,dc=example,dc=com"


@pytest.fixture(autouse=True)
def _reset_cache_and_sleep(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_profile_cache()
    monkeypatch.setattr(ldap_mod.time, "sleep", lambda _delay: None)
    yield
    clear_profile_cache()


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "ldap_uri": "ldaps://ldap.example.com",
        "ldap_bind_dn": "cn=admin,dc=example,dc=com",
        "ldap_password": "secret",
        "ldap_user_base": "ou=users,dc=example,dc=com",
        "ldap_group_base": "ou=groups,dc=example,dc=com",
        "ldap_connect_timeout_seconds": 5.0,
        "ldap_receive_timeout_seconds": 10,
        "ldap_retry_attempts": 3,
        "ldap_retry_base_delay_seconds": 0.25,
        "ldap_cache_ttl_seconds": 60.0,
        "ldap_cache_stale_seconds": 900.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_entry(dn: str, attrs: dict[str, object] | None = None) -> MagicMock:
    entry = MagicMock()
    entry.entry_dn = dn
    data = attrs or {}
    entry.__getitem__.side_effect = lambda key: data.get(key)
    return entry


def _make_profile_connection(
    groups: list[str] | None = None,
    description: str | None = '@@biokey={"pending":"false"}',
) -> MagicMock:
    conn = MagicMock()
    conn.bind.return_value = True
    conn.result = {"result": 0, "description": "success"}
    conn.entries = []
    group_entries = [_make_entry(g) for g in (groups if groups is not None else [GROUP_DN])]
    desc_entries = [_make_entry(USER_DN, {"description": SimpleNamespace(value=description)})]

    def _search(*, search_base: str, search_filter: str, attributes: list[str]) -> bool:
        if "cn" in attributes:
            conn.entries = group_entries
        elif "description" in attributes:
            conn.entries = desc_entries
        else:
            conn.entries = []
        return True

    conn.search.side_effect = _search
    return conn


def _make_failing_connection(exc: Exception) -> MagicMock:
    conn = MagicMock()
    conn.bound = False
    conn.bind.return_value = True
    conn.search.side_effect = exc
    return conn


def test_retries_once_and_succeeds_on_transient_error() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=3))
    user = DirectoryUser(username="alice", dn=USER_DN)
    failing = _make_failing_connection(LDAPSessionTerminatedByServerError("session terminated"))
    succeeding = _make_profile_connection(groups=[GROUP_DN])

    with patch.object(ldap_mod, "Connection", side_effect=[failing, succeeding]) as mock_conn:
        groups = provider.get_groups(user)

    assert groups == [GROUP_DN]
    assert mock_conn.call_count == 2
    assert succeeding.search.call_count == 2  # groups + description on one admin connection


def test_raises_directory_unavailable_after_all_retries_exhausted() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=3))
    user = DirectoryUser(username="alice", dn=USER_DN)
    conns = [_make_failing_connection(LDAPSessionTerminatedByServerError("terminated")) for _ in range(3)]

    with patch.object(ldap_mod, "Connection", side_effect=conns) as mock_conn:
        with pytest.raises(DirectoryUnavailableError) as exc_info:
            provider.get_groups(user)

    assert mock_conn.call_count == 3
    assert exc_info.value.operation == "get_groups"
    assert isinstance(exc_info.value.__cause__, LDAPSessionTerminatedByServerError)


def test_admin_bind_busy_is_retried_and_invalid_credentials_is_not() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=3))
    user = DirectoryUser(username="alice", dn=USER_DN)

    busy_conn = MagicMock()
    busy_conn.bind.return_value = False
    busy_conn.result = {"result": 51, "description": "busy"}
    ok_conn = _make_profile_connection(groups=[GROUP_DN])

    with patch.object(ldap_mod, "Connection", side_effect=[busy_conn, ok_conn]) as mock_conn:
        assert provider.get_groups(user) == [GROUP_DN]
    assert mock_conn.call_count == 2

    clear_profile_cache()
    bad_admin = MagicMock()
    bad_admin.bind.return_value = False
    bad_admin.result = {"result": 49, "description": "invalidCredentials"}

    with patch.object(ldap_mod, "Connection", side_effect=[bad_admin]) as mock_conn:
        assert provider.get_groups(user) == []
    assert mock_conn.call_count == 1


def test_ldap_bind_error_is_not_retried() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=3))

    user_conn = MagicMock()
    user_conn.bind.side_effect = LDAPBindError("invalid credentials")

    resolve_conn = MagicMock()
    resolve_conn.bind.return_value = True
    resolve_conn.entries = []

    with patch.object(ldap_mod, "Connection", side_effect=[user_conn, resolve_conn]) as mock_conn:
        result = provider.authenticate("alice", "wrong")

    assert result is None
    assert mock_conn.call_count == 2  # once for constructed DN bind, once for DN search (no retries)
    assert user_conn.bind.call_count == 1


def test_authenticate_raises_on_persistent_socket_receive_error() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=2))
    conns = []
    for _ in range(2):
        conn = MagicMock()
        conn.bound = False
        conn.bind.side_effect = LDAPSocketReceiveError("reset")
        conns.append(conn)

    with patch.object(ldap_mod, "Connection", side_effect=conns) as mock_conn:
        with pytest.raises(DirectoryUnavailableError) as exc_info:
            provider.authenticate("alice", "secret")

    assert mock_conn.call_count == 2
    assert exc_info.value.operation == "authenticate"


def test_timeouts_passed_to_server_and_connection() -> None:
    provider = LdapDirectoryProvider(
        settings=_make_settings(ldap_connect_timeout_seconds=3.5, ldap_receive_timeout_seconds=7)
    )
    user = DirectoryUser(username="alice", dn=USER_DN)
    ok_conn = _make_profile_connection()

    with (
        patch.object(ldap_mod, "Server") as mock_server,
        patch.object(ldap_mod, "Connection", return_value=ok_conn) as mock_conn,
    ):
        provider.get_groups(user)

    assert mock_server.call_args.kwargs["connect_timeout"] == 3.5
    assert mock_conn.call_args.kwargs["receive_timeout"] == 7
    assert isinstance(mock_conn.call_args.kwargs["receive_timeout"], int)


@pytest.fixture
def reset_ldap_port() -> Iterator[int]:
    """Yield the port of a local TCP listener that accepts and immediately closes connections."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    stop = threading.Event()

    def _serve() -> None:
        server.settimeout(0.1)
        while not stop.is_set():
            try:
                client, _ = server.accept()
            except (TimeoutError, OSError):
                continue
            client.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1]
    finally:
        stop.set()
        thread.join(timeout=1)
        server.close()


def test_real_ldap3_socket_open_accepts_configured_timeouts(reset_ldap_port: int) -> None:
    """Exercise ldap3's real socket setup, which rejects a non-integer receive_timeout on Linux and macOS."""
    provider = LdapDirectoryProvider(
        settings=_make_settings(ldap_uri=f"ldap://127.0.0.1:{reset_ldap_port}", ldap_retry_attempts=2)
    )

    with pytest.raises(DirectoryUnavailableError) as exc_info:
        provider.authenticate("alice", "secret")

    assert isinstance(exc_info.value.__cause__, LDAPCommunicationError)


def test_cache_hit_makes_no_ldap_call_and_shares_profile() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_cache_ttl_seconds=60.0))
    user = DirectoryUser(username="alice", dn=USER_DN)
    ok_conn = _make_profile_connection(groups=[GROUP_DN], description='@@biokey={"pending":"false"}')

    with patch.object(ldap_mod, "Connection", side_effect=[ok_conn]) as mock_conn:
        assert provider.is_pending(user) is False
        assert provider.get_groups(user) == [GROUP_DN]
        # A brand-new provider instance shares the module-level cache.
        other_provider = LdapDirectoryProvider(settings=_make_settings(ldap_cache_ttl_seconds=60.0))
        assert other_provider.get_groups(user) == [GROUP_DN]

    assert mock_conn.call_count == 1


def test_stale_cache_served_when_ldap_down(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    now = 1000.0
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: now)

    provider = LdapDirectoryProvider(
        settings=_make_settings(
            ldap_retry_attempts=2,
            ldap_cache_ttl_seconds=60.0,
            ldap_cache_stale_seconds=900.0,
        )
    )
    user = DirectoryUser(username="alice", dn=USER_DN)
    ok_conn = _make_profile_connection(groups=[GROUP_DN], description='@@biokey={"pending":"false"}')

    with patch.object(ldap_mod, "Connection", side_effect=[ok_conn]):
        assert provider.get_groups(user) == [GROUP_DN]

    # Advance past TTL, still within stale window.
    now = 1200.0
    failing = [_make_failing_connection(LDAPResponseTimeoutError("timeout")) for _ in range(2)]

    with caplog.at_level("WARNING", logger=ldap_mod.__name__):
        with patch.object(ldap_mod, "Connection", side_effect=failing) as mock_conn:
            assert provider.get_groups(user) == [GROUP_DN]

    assert mock_conn.call_count == 2
    assert any("stale cached profile" in rec.message for rec in caplog.records)


def test_expired_entry_beyond_stale_max_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: now)

    provider = LdapDirectoryProvider(
        settings=_make_settings(
            ldap_retry_attempts=2,
            ldap_cache_ttl_seconds=60.0,
            ldap_cache_stale_seconds=900.0,
        )
    )
    user = DirectoryUser(username="alice", dn=USER_DN)
    ok_conn = _make_profile_connection(groups=[GROUP_DN])

    with patch.object(ldap_mod, "Connection", side_effect=[ok_conn]):
        assert provider.get_groups(user) == [GROUP_DN]

    # Advance past stale max (1000 + 900 = 1900).
    now = 2000.0
    failing = [_make_failing_connection(LDAPSessionTerminatedByServerError("terminated")) for _ in range(2)]

    with patch.object(ldap_mod, "Connection", side_effect=failing):
        with pytest.raises(DirectoryUnavailableError):
            provider.is_pending(user)


def test_get_last_modified_retries_and_falls_back_to_epoch() -> None:
    provider = LdapDirectoryProvider(settings=_make_settings(ldap_retry_attempts=2))
    user = DirectoryUser(username="alice", dn=USER_DN)

    failing = _make_failing_connection(LDAPSessionTerminatedByServerError("terminated"))
    succeeding = MagicMock()
    succeeding.bind.return_value = True
    succeeding.entries = [_make_entry(USER_DN, {"modifyTimestamp": "20260102030405Z"})]

    with patch.object(ldap_mod, "Connection", side_effect=[failing, succeeding]):
        ts = provider.get_last_modified(user)
    assert ts == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    all_fail = [_make_failing_connection(LDAPSessionTerminatedByServerError("terminated")) for _ in range(2)]
    with patch.object(ldap_mod, "Connection", side_effect=all_fail):
        assert provider.get_last_modified(user) == epoch()


# Endpoint tests -------------------------------------------------------


class _UnavailableDirectory:
    def authenticate(self, username: str, password: str) -> DirectoryUser | None:
        raise DirectoryUnavailableError("ldap unreachable", operation="authenticate")

    def get_groups(self, user: DirectoryUser) -> list[str]:
        raise DirectoryUnavailableError("ldap unreachable", operation="get_groups")

    def get_last_modified(self, user: DirectoryUser) -> datetime:
        return epoch()

    def is_pending(self, user: DirectoryUser) -> bool:
        raise DirectoryUnavailableError("ldap unreachable", operation="is_pending")


class _StubQueryService:
    async def query_collections(self, *, security, params):  # noqa: ANN001
        return {"response": {"docs": [], "numFound": 0, "start": 0}}

    async def query_files(self, *, security, params):  # noqa: ANN001
        return {"response": {"docs": [], "numFound": 0, "start": 0}}


def _build_unavailable_client() -> TestClient:
    jwt_manager = MagicMock(spec=JwtManager)
    jwt_manager.verify_token.return_value = {"sub": USER_DN}
    app = create_app()
    app.dependency_overrides[get_directory_provider] = lambda: _UnavailableDirectory()
    app.dependency_overrides[get_jwt_manager] = lambda: jwt_manager
    app.dependency_overrides[get_query_service] = lambda: _StubQueryService()
    return TestClient(app)


def test_endpoints_return_503_when_directory_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    client = _build_unavailable_client()
    bearer = {"Authorization": "Bearer valid-token"}
    cookie = {"Cookie": "token=valid-token"}
    basic_creds = base64.b64encode(b"alice:secret").decode("utf-8")
    basic = {"Authorization": f"Basic {basic_creds}"}

    with caplog.at_level("WARNING", logger="jpl.labcas.backend.main"):
        # Browse endpoint (get_security_context) with Bearer JWT, cookie JWT, and Basic auth.
        for resp in (
            client.get("/collections/select", params={"q": "*:*"}, headers=bearer),
            client.get("/collections/select", params={"q": "*:*"}, headers=cookie),
            client.get("/collections/select", params={"q": "*:*"}, headers=basic),
            # Authenticated endpoint (require_authenticated_user).
            client.get("/files/select", params={"q": "*:*"}, headers=bearer),
            client.get("/files/select", params={"q": "*:*"}, headers=cookie),
            client.get("/files/select", params={"q": "*:*"}, headers=basic),
            # /auth endpoint.
            client.post("/auth", data={"username": "alice", "password": "secret"}),
        ):
            assert resp.status_code == 503
            assert resp.json() == {"detail": "Directory temporarily unavailable"}
            assert "Retry-After" in resp.headers

    # Anonymous browse should still succeed without contacting LDAP.
    anon = client.get("/collections/select", params={"q": "*:*"})
    assert anon.status_code == 200
