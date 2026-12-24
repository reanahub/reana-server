# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Tests for JWT validation and JIT provisioning."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from authlib.jose import JsonWebKey
from authlib.jose import jwt as jose_jwt
from reana_db import database
from reana_db.database import Session
from reana_db.models import User
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import reana_server.auth.provision as provision_module
import reana_server.auth.tokens as tokens_module
from reana_server.auth.sessions import decode_expired_token
from reana_server.auth.errors import (
    AuthError,
    InvalidTokenError,
    IssuerMisconfiguredError,
    IssuerKeyUnavailableError,
    IssuerUnavailableError,
    MissingRoleError,
    ProvisioningError,
)
from reana_server.auth.provision import get_or_provision_user
from reana_server.utils import naive_utcnow
from reana_server.auth.tokens import require_role, validate_access_token

ISSUER = "https://auth.example.org/realms/reana"


def _generate_key():
    return JsonWebKey.generate_key("RSA", 2048, is_private=True)


def _jwks_response(*keys):
    response = Mock()
    response.raise_for_status = Mock()
    response.json = Mock(
        return_value={"keys": [k.as_dict(private=False) for k in keys]}
    )
    return response


_DEFAULT_KID = object()


def _make_token(key, token_kid=_DEFAULT_KID, algorithm="RS256", **claim_overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": "reana",
        "sub": "subject-1",
        "iat": now,
        "exp": now + 600,
    }
    claims.update(claim_overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    header = {"alg": algorithm}
    if token_kid is _DEFAULT_KID:
        header["kid"] = key.as_dict(private=False).get("kid")
    elif token_kid is not None:
        header["kid"] = token_kid
    return jose_jwt.encode(header, claims, key).decode()


@pytest.fixture
def signing_key():
    """RSA signing key whose public part is served as the issuer's JWKS."""
    return _generate_key()


@pytest.fixture
def auth_config(base_app, monkeypatch, signing_key):
    """Point REANA_AUTH at a fake issuer and serve its JWKS from a mock."""
    auth = base_app.config["REANA_AUTH"]
    monkeypatch.setitem(auth, "issuer", ISSUER)
    monkeypatch.setitem(auth, "audience", ["reana"])
    monkeypatch.setitem(auth, "jwks_url", f"{ISSUER}/jwks")
    monkeypatch.setitem(auth, "userinfo_url", f"{ISSUER}/userinfo")
    base_app.extensions.pop(tokens_module._JWKS_EXTENSION, None)
    with patch.object(
        tokens_module.requests,
        "get",
        return_value=_jwks_response(signing_key),
    ) as mocked_get, base_app.app_context():
        yield mocked_get


class TestValidateAccessToken:
    """Stateless validation against the trusted issuer."""

    def test_valid_token(self, auth_config, signing_key):
        claims = validate_access_token(_make_token(signing_key))
        assert claims["sub"] == "subject-1"
        assert claims["iss"] == ISSUER

    def test_wrong_issuer(self, auth_config, signing_key):
        token = _make_token(signing_key, iss="https://evil.example.org")
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)

    def test_wrong_audience(self, auth_config, signing_key):
        token = _make_token(signing_key, aud="not-reana")
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)

    def test_any_configured_audience_is_accepted(
        self, base_app, auth_config, signing_key, monkeypatch
    ):
        """Both web and CLI audiences remain valid when configured together."""
        monkeypatch.setitem(base_app.config["REANA_AUTH"], "audience", ["cli", "web"])
        assert validate_access_token(_make_token(signing_key, aud="web"))["sub"]
        for audience in ("other", None):
            with pytest.raises(InvalidTokenError):
                validate_access_token(_make_token(signing_key, aud=audience))

    def test_expired_cookie_uses_the_same_audience_set(
        self, base_app, auth_config, signing_key, monkeypatch
    ):
        """Refreshable cookies accept either configured access-token audience."""
        monkeypatch.setitem(base_app.config["REANA_AUTH"], "audience", ["cli", "web"])
        expired = int(time.time()) - 3600
        assert decode_expired_token(_make_token(signing_key, aud="cli", exp=expired))[
            "sub"
        ]
        for audience in ("other", None):
            with pytest.raises(InvalidTokenError):
                decode_expired_token(
                    _make_token(signing_key, aud=audience, exp=expired)
                )

    @pytest.mark.parametrize("payload", [{}, {"keys": []}, {"keys": "bad"}])
    def test_unusable_jwks_is_an_availability_error(
        self, auth_config, signing_key, payload
    ):
        """A broken issuer key set is not blamed on the user's browser session."""
        response = Mock()
        response.raise_for_status = Mock()
        response.json.return_value = payload
        auth_config.return_value = response
        with pytest.raises(IssuerKeyUnavailableError):
            validate_access_token(_make_token(signing_key))

    def test_unknown_rotated_key_during_outage_is_an_availability_error(
        self, auth_config, signing_key
    ):
        """A recoverable warm session survives a failed rotation lookup."""
        validate_access_token(_make_token(signing_key))
        auth_config.side_effect = tokens_module.requests.RequestException("issuer down")
        with pytest.raises(IssuerKeyUnavailableError):
            validate_access_token(_make_token(_generate_key()))

    def test_id_token_audience_is_rejected_as_an_access_token(
        self, auth_config, signing_key
    ):
        """A web-client ID token cannot be confused with an API access token."""
        token = _make_token(signing_key, aud="reana-server", nonce="nonce")
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)

    def test_expired_token(self, auth_config, signing_key):
        # One hour in the past, far beyond the 30 s leeway.
        token = _make_token(signing_key, exp=int(time.time()) - 3600)
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)

    def test_missing_sub(self, auth_config, signing_key):
        token = _make_token(signing_key, sub=None)
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)

    def test_same_kid_wrong_signature_does_not_refresh(self, auth_config, signing_key):
        """A bad signature under a known key id stays entirely local."""
        validate_access_token(_make_token(signing_key))
        other_key = _generate_key()
        token = _make_token(
            other_key,
            token_kid=signing_key.as_dict(private=False).get("kid"),
        )
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)
        assert auth_config.call_count == 1

    def test_missing_kid_does_not_refresh(self, auth_config, signing_key):
        """A kid-less token is checked against cached keys without a refetch."""
        validate_access_token(_make_token(signing_key))
        with pytest.raises(InvalidTokenError):
            validate_access_token(_make_token(_generate_key(), token_kid=None))
        assert auth_config.call_count == 1

    def test_disallowed_algorithm_does_not_fetch_keys(self, auth_config):
        """Algorithm confusion is rejected before JWKS lookup."""
        with pytest.raises(InvalidTokenError):
            validate_access_token("eyJhbGciOiJIUzI1NiJ9.e30.c2ln")
        auth_config.assert_not_called()

    def test_key_rotation_triggers_jwks_refetch(self, auth_config, signing_key):
        """A token signed with a rotated key validates after one refetch."""
        new_key = _generate_key()
        auth_config.side_effect = [
            _jwks_response(signing_key),
            _jwks_response(signing_key, new_key),
        ]
        auth_config.return_value = None
        claims = validate_access_token(_make_token(new_key))
        assert claims["sub"] == "subject-1"
        assert auth_config.call_count == 2

    def test_unknown_kid_is_negatively_cached(self, auth_config, signing_key):
        """Repeated tokens with one absent key id cause at most one refresh."""
        validate_access_token(_make_token(signing_key))
        unknown_key = _generate_key()
        token = _make_token(unknown_key)
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)
        calls_after_refresh = auth_config.call_count
        with pytest.raises(InvalidTokenError):
            validate_access_token(token)
        assert calls_after_refresh == 2
        assert auth_config.call_count == calls_after_refresh

    def test_expired_unknown_kids_are_pruned(self, auth_config, signing_key):
        """Expired negative-cache entries do not accumulate indefinitely."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._unknown_kids["expired"] = time.monotonic() - 1

        validate_access_token(_make_token(signing_key))

        assert "expired" not in cache._unknown_kids

    def test_global_unknown_kid_backoff_does_not_grow_cache(
        self, auth_config, signing_key
    ):
        """Random key ids during global backoff are transient and not retained."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache.get_key_set_for_kid("first-unknown")

        for index in range(100):
            with pytest.raises(IssuerKeyUnavailableError):
                cache.get_key_set_for_kid(f"random-{index}")

        assert set(cache._unknown_kids) == {"first-unknown"}
        assert auth_config.call_count == 2

    def test_rotated_key_during_unknown_kid_backoff_recovers_after_backoff(
        self, auth_config, signing_key
    ):
        """An ambiguous rotation is temporary, then gets a guarded refresh."""
        validate_access_token(_make_token(signing_key))
        unknown_key = _generate_key()
        with pytest.raises(InvalidTokenError):
            validate_access_token(_make_token(unknown_key))

        rotated_key = _generate_key()
        rotated_token = _make_token(rotated_key)
        with pytest.raises(IssuerKeyUnavailableError):
            validate_access_token(rotated_token)
        assert auth_config.call_count == 2

        cache = tokens_module._get_jwks_cache()
        cache._last_unknown_kid_refresh -= (
            tokens_module._MIN_UNKNOWN_KID_REFRESH_INTERVAL + 1
        )
        auth_config.return_value = _jwks_response(signing_key, rotated_key)

        assert validate_access_token(rotated_token)["sub"] == "subject-1"
        assert auth_config.call_count == 3

    def test_unknown_kid_cache_is_bounded_during_issuer_outage(
        self, auth_config, signing_key
    ):
        """A key-id flood while the issuer is down cannot grow without bound."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()

        # Every iteration finds a stale cache that cannot be refreshed, which
        # is the outage path that previously recorded one entry per request.
        for index in range(tokens_module._MAX_UNKNOWN_KIDS * 4):
            cache._fetched_at = time.monotonic() - cache.ttl - 1
            cache._last_unknown_kid_refresh = 0.0
            cache._refresh_failed_at = 0.0
            cache.get_key_set_for_kid(f"flood-{index}")

        assert len(cache._unknown_kids) <= tokens_module._MAX_UNKNOWN_KIDS

    def test_stale_jwks_unknown_kid_fetches_only_once(self, auth_config, signing_key):
        """A TTL refresh also serves as the unknown-key refresh attempt."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        token = _make_token(_generate_key())

        with pytest.raises(InvalidTokenError):
            validate_access_token(token)
        assert auth_config.call_count == 2

        with pytest.raises(InvalidTokenError):
            validate_access_token(token)
        assert auth_config.call_count == 2

    def test_id_and_expired_token_validation_do_not_refresh_bad_same_kid(
        self, auth_config, signing_key
    ):
        """The BFF validation sites share the unknown-kid-only refresh rule."""
        validate_access_token(_make_token(signing_key))
        other_key = _generate_key()
        known_kid = signing_key.as_dict(private=False).get("kid")
        id_token = _make_token(
            other_key,
            token_kid=known_kid,
            aud="reana-server",
            nonce="expected",
        )
        expired_cookie = _make_token(
            other_key,
            token_kid=known_kid,
            exp=int(time.time()) - 3600,
        )
        with pytest.raises(InvalidTokenError):
            tokens_module.validate_id_token(id_token, nonce="expected")
        with pytest.raises(InvalidTokenError):
            decode_expired_token(expired_cookie)
        assert auth_config.call_count == 1

    def test_decode_expired_token_reports_issuer_outage_distinctly(
        self, base_app, signing_key
    ):
        """A JWKS-fetch failure during expired-cookie decode is not "invalid".

        Regression test for the same misclassification already fixed in
        JWKSCache._fetch/_refresh (test_discovery_failure_does_not_wedge_
        refresh above): decode_expired_token's own broad ``except
        Exception`` previously reclassified IssuerUnavailableError as
        InvalidTokenError, which decorators.py's _authenticate then
        promotes to _TerminalSessionError -- clearing cookies over a
        transient, potentially self-healing issuer outage rather than
        surfacing it as an availability problem.
        """
        with base_app.app_context(), patch.object(
            tokens_module, "get_endpoint", side_effect=AuthError("unavailable")
        ):
            with pytest.raises(IssuerUnavailableError):
                decode_expired_token(_make_token(signing_key))

    def test_jwks_served_stale_on_issuer_outage(self, auth_config, signing_key):
        """Cached keys keep validating tokens while the issuer is down."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        auth_config.side_effect = tokens_module.requests.RequestException("issuer down")
        claims = validate_access_token(_make_token(signing_key))
        assert claims["sub"] == "subject-1"

    def test_jwks_stale_grace_has_a_hard_cutoff(self, auth_config, signing_key):
        """A removed signing key is not trusted throughout a prolonged outage."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - cache.stale_grace - 1
        auth_config.side_effect = tokens_module.requests.RequestException("issuer down")

        with pytest.raises(
            IssuerKeyUnavailableError, match="exceeded their stale grace"
        ):
            validate_access_token(_make_token(signing_key))
        assert cache.is_unavailable()

    def test_zero_stale_grace_disables_outage_fallback(
        self, base_app, auth_config, signing_key, monkeypatch
    ):
        """Zero grace fails closed as soon as the normal JWKS TTL elapses."""
        monkeypatch.setitem(base_app.config["REANA_AUTH"], "jwks_stale_grace", 0)
        base_app.extensions.pop(tokens_module._JWKS_EXTENSION, None)
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        auth_config.side_effect = tokens_module.requests.RequestException("issuer down")

        with pytest.raises(IssuerKeyUnavailableError):
            validate_access_token(_make_token(signing_key))

    def test_unconfigured_issuer_rejects(self, base_app, monkeypatch, signing_key):
        monkeypatch.setitem(base_app.config["REANA_AUTH"], "issuer", "")
        with base_app.app_context(), pytest.raises(InvalidTokenError):
            validate_access_token(_make_token(signing_key))

    def test_discovery_failure_does_not_wedge_refresh(self, base_app, signing_key):
        """A discovery error always releases refresh waiters and permits retry."""
        with base_app.app_context(), patch.object(
            tokens_module, "get_endpoint", side_effect=AuthError("unavailable")
        ):
            for _ in range(2):
                with pytest.raises(IssuerUnavailableError):
                    validate_access_token(_make_token(signing_key))
                cache = tokens_module._get_jwks_cache()
                assert cache._refresh_in_progress is False

    def test_misconfigured_jwks_endpoint_surfaces_with_warm_cache(
        self, auth_config, signing_key
    ):
        """A permanent JWKS misconfiguration surfaces, not a silent stale serve.

        Regression test: ``IssuerMisconfiguredError`` is-an ``AuthError`` and
        was previously caught by the same broad transport/decoding except
        clause as transient failures in ``JWKSCache._fetch``/``_refresh``.
        Once the cache held a key set, that misclassification made a
        permanent configuration defect (e.g. ``get_endpoint`` rejecting the
        configured/discovered JWKS URL) silently absorbed forever behind the
        "serve stale cached key set" fallback, instead of surfacing so an
        administrator can fix it.
        """
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        with patch.object(
            tokens_module,
            "get_endpoint",
            side_effect=IssuerMisconfiguredError(
                "jwks endpoint outside trust boundary"
            ),
        ):
            with pytest.raises(IssuerMisconfiguredError):
                cache.get_key_set()
        assert cache._refresh_in_progress is False
        # Unlike a transient issuer outage, this failure family must not be
        # silently absorbed: the stale key set is still there for other
        # callers to keep validating with, but *this* refresh must have
        # surfaced the defect rather than quietly returning it.
        assert cache._key_set is not None

    def test_misconfigured_jwks_surfaces_with_warm_cache_under_concurrent_refresh(
        self, auth_config, signing_key, base_app
    ):
        """Concurrent variant: single-flight bookkeeping also isn't wedged.

        Mirrors ``test_concurrent_discovery_refresh_makes_one_issuer_call`` in
        ``tests/test_auth_discovery.py``: a second caller arriving while the
        first is mid-refresh must reuse the still-cached (stale) key set
        rather than duplicate the failing refresh, and the failing refresh
        itself must still release ``_refresh_in_progress`` for the next
        caller instead of wedging it.
        """
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        original_key_set = cache._key_set

        fetch_started = threading.Event()
        release_fetch = threading.Event()

        def slow_get_endpoint(*args, **kwargs):
            fetch_started.set()
            # Hold the "network" open so the second caller must coordinate
            # through the single-flight refresh instead of issuing its own.
            release_fetch.wait(timeout=5)
            raise IssuerMisconfiguredError("jwks endpoint outside trust boundary")

        results = {}

        def worker(name):
            with base_app.app_context():
                try:
                    results[name] = cache.get_key_set()
                except Exception as error:  # noqa: BLE001
                    results[name] = error

        with patch.object(tokens_module, "get_endpoint", side_effect=slow_get_endpoint):
            first = threading.Thread(target=worker, args=("first",))
            first.start()
            assert fetch_started.wait(timeout=5)
            second = threading.Thread(target=worker, args=("second",))
            second.start()
            # Let the second caller reach the in-flight fast path before the
            # first's fetch raises.
            time.sleep(0.1)
            release_fetch.set()
            first.join(timeout=5)
            second.join(timeout=5)

        assert isinstance(results["first"], IssuerMisconfiguredError)
        assert results["second"] is original_key_set
        assert cache._refresh_in_progress is False
        assert cache._refresh_failed_at > 0

    def test_misconfigured_jwks_surfaces_to_a_later_sequential_caller(
        self, auth_config, signing_key
    ):
        """A permanent defect is remembered, not just discovered once.

        Regression test for the reopened half of PR789-48:
        ``test_misconfigured_jwks_endpoint_surfaces_with_warm_cache`` above
        already proves the refreshing caller itself sees
        ``IssuerMisconfiguredError``. That only fixed the caller that
        performs the failing refresh. A *sequential* caller -- arriving
        after that refresh has already completed, during the five-second
        failure backoff -- only saw a bare timestamp
        (``cache._refresh_failed_at``), not the reason, and fell into
        ``_serve_stale_or_raise`` returning the stale-but-present key set
        instead of the permanent error.
        """
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        with patch.object(
            tokens_module,
            "get_endpoint",
            side_effect=IssuerMisconfiguredError(
                "jwks endpoint outside trust boundary"
            ),
        ):
            with pytest.raises(IssuerMisconfiguredError):
                cache.get_key_set()

        assert cache._refresh_in_progress is False
        assert cache._permanent_error is not None

        # A later, unrelated caller arriving within the failure backoff
        # window must also see the permanent error, not the still-cached
        # (stale) key set from before the misconfiguration was detected.
        with pytest.raises(IssuerMisconfiguredError):
            cache.get_key_set()

    def test_recovery_probe_does_not_bypass_remembered_jwks_error(
        self, auth_config, signing_key
    ):
        """Post-backoff waiters must not reuse stale keys after a verdict."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        cache._refresh_failed_at = time.monotonic() - min(5, cache.ttl) - 1
        cache._permanent_error = "JWKS endpoint remains misconfigured"
        cache._refresh_in_progress = True

        with pytest.raises(IssuerMisconfiguredError) as first:
            cache.get_key_set()
        with pytest.raises(IssuerMisconfiguredError) as second:
            cache.get_key_set()

        assert first.value is not second.value

    def test_fresh_jwks_precedes_old_permanent_verdict(self, auth_config, signing_key):
        """Normal-TTL key hits remain available during a recovery probe."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._permanent_error = "older failed refresh"
        cache._refresh_in_progress = True

        assert cache.get_key_set() is cache._key_set

    def test_transient_jwks_failure_after_permanent_one_is_not_masked(
        self, auth_config, signing_key
    ):
        """The most recent refresh attempt's classification always wins.

        A permanent misconfiguration must not stay "sticky" forever: once
        an operator fixes the issuer and a later refresh attempt instead
        hits an ordinary transient failure, that attempt's outcome
        (stale-serve) must apply -- not a stale permanent-error
        classification from an earlier attempt.
        """
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        original_key_set = cache._key_set
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        with patch.object(
            tokens_module,
            "get_endpoint",
            side_effect=IssuerMisconfiguredError(
                "jwks endpoint outside trust boundary"
            ),
        ):
            with pytest.raises(IssuerMisconfiguredError):
                cache.get_key_set()
        assert cache._permanent_error is not None

        # Clear the backoff window and let the next attempt hit a transient
        # network failure instead. ``_fetched_at`` is untouched: the earlier
        # failed refresh never updated it, so the key set is still exactly
        # as stale (and still within its grace window) as for that attempt.
        cache._refresh_failed_at = 0.0
        with patch.object(
            tokens_module,
            "get_endpoint",
            side_effect=AuthError("issuer temporarily unreachable"),
        ):
            result = cache.get_key_set()

        assert result is original_key_set
        assert cache._permanent_error is None

    def test_local_only_validation_accepts_a_known_kid(self, auth_config, signing_key):
        """The rate-limited (allow_remote=False) path accepts a cached kid."""
        validate_access_token(_make_token(signing_key))
        claims = validate_access_token(_make_token(signing_key), allow_remote=False)
        assert claims["sub"] == "subject-1"

    def test_local_only_validation_rejects_an_unknown_kid(
        self, auth_config, signing_key
    ):
        """The rate-limited path never fetches, so an unseen kid is rejected."""
        validate_access_token(_make_token(signing_key))
        unseen_key_token = _make_token(_generate_key())
        with pytest.raises(InvalidTokenError, match="not locally cached"):
            validate_access_token(unseen_key_token, allow_remote=False)
        assert auth_config.call_count == 1

    def test_local_only_validation_rejects_a_stale_cache(
        self, auth_config, signing_key
    ):
        """The rate-limited path never refreshes, even for a TTL-expired cache."""
        validate_access_token(_make_token(signing_key))
        cache = tokens_module._get_jwks_cache()
        cache._fetched_at = time.monotonic() - cache.ttl - 1
        with pytest.raises(InvalidTokenError, match="No locally cached"):
            validate_access_token(_make_token(signing_key), allow_remote=False)
        assert auth_config.call_count == 1


class TestRequireRole:
    """The reana:user role gate."""

    def test_role_in_claims(self, base_app, monkeypatch):
        monkeypatch.setitem(
            base_app.config["REANA_AUTH"], "required_role", "reana:user"
        )
        with base_app.app_context():
            require_role({"reana_roles": ["reana:user"]})

    def test_role_in_userinfo_is_not_an_authorization_source(
        self, base_app, monkeypatch
    ):
        monkeypatch.setitem(
            base_app.config["REANA_AUTH"], "required_role", "reana:user"
        )
        with base_app.app_context(), pytest.raises(MissingRoleError):
            require_role({})

    def test_missing_role(self, base_app, monkeypatch):
        monkeypatch.setitem(
            base_app.config["REANA_AUTH"], "required_role", "reana:user"
        )
        with base_app.app_context(), pytest.raises(MissingRoleError):
            require_role({"reana_roles": ["something-else"]})

    def test_disabled_gate(self, base_app, monkeypatch):
        monkeypatch.setitem(base_app.config["REANA_AUTH"], "required_role", "")
        with base_app.app_context():
            require_role({})


class TestJITProvisioning:
    """Just-in-time user provisioning from userinfo."""

    @pytest.fixture
    def userinfo(self):
        return {
            "sub": "subject-jit",
            "email": "jane.doe@example.org",
            "email_verified": True,
            "name": "Jane Doe",
            "preferred_username": "jdoe",
            "reana_roles": ["reana:user"],
        }

    @pytest.fixture
    def claims(self):
        return {
            "iss": ISSUER,
            "sub": "subject-jit",
            "reana_roles": ["reana:user"],
        }

    def test_creates_user_once(self, app, session, claims, userinfo):
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as mocked_userinfo:
            user, is_new = get_or_provision_user(claims, "token")
            assert is_new is True
            assert user.email == "jane.doe@example.org"
            assert user.idp_issuer == ISSUER
            assert user.idp_subject == "subject-jit"
            assert user.full_name == "Jane Doe"
            assert user.username == "jdoe"
            # Second call resolves by (iss, sub) without userinfo.
            again, is_new = get_or_provision_user(claims, "token")
            assert again.id_ == user.id_
            assert is_new is False
            assert mocked_userinfo.call_count == 1

    def test_strips_control_characters_from_issuer_claims(
        self, app, session, claims, userinfo
    ):
        """A malicious/misconfigured issuer must not be able to inject via claims.

        ``email``, ``name`` and ``preferred_username`` come verbatim from the
        issuer's userinfo response; without sanitization a CR/LF or ANSI
        escape sequence embedded there would reach application logs (and, via
        ``reana-admin export-users``, a CSV writer) unescaped.
        """
        userinfo["name"] = "Jane\r\nFAKE LOG LINE Doe"
        userinfo["preferred_username"] = "jdoe\x1b[31m"
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert "\r" not in user.full_name
        assert "\n" not in user.full_name
        assert "\x1b" not in user.username

    def test_refuses_oversized_email(self, app, session, claims, userinfo):
        """An oversized email is rejected, not left to crash as a DataError."""
        userinfo["email"] = "a" * 250 + "@example.org"
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError, match="maximum allowed length"):
                get_or_provision_user(claims, "token")

    def test_truncates_oversized_display_name(self, app, session, claims, userinfo):
        """Presentation-only fields are truncated, not rejected outright."""
        userinfo["name"] = "A" * 300
        userinfo["preferred_username"] = "B" * 300
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert len(user.full_name) == 255
        assert len(user.username) == 255

    def _provision(self, session, claims, userinfo, last_active_on=None):
        """Provision the test user and set its last active date."""
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        session.query(User).filter_by(id_=user.id_).update(
            {User.last_active_on: last_active_on}, synchronize_session=False
        )
        session.commit()
        return user

    def test_records_activity_without_touching_updated(
        self, app, session, claims, userinfo
    ):
        """The day's first request records the date, not a profile change."""
        today = naive_utcnow().date()
        user = self._provision(
            session, claims, userinfo, last_active_on=today - timedelta(days=1)
        )
        updated = user.updated

        get_or_provision_user(claims, "token")
        session.refresh(user)

        assert user.last_active_on == today
        assert user.updated == updated

    def test_records_activity_at_most_once_a_day(self, app, session, claims, userinfo):
        """Later requests on the same day do not write to the database."""
        user = self._provision(
            session, claims, userinfo, last_active_on=naive_utcnow().date()
        )

        with patch.object(Session, "execute") as execute:
            again, _is_new = get_or_provision_user(claims, "token")

        assert again.id_ == user.id_
        execute.assert_not_called()

    def test_first_login_records_activity_when_saving_the_user(
        self, app, session, claims, userinfo
    ):
        """A new account gets its active date in the provisioning commit."""
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ), patch("reana_server.auth.provision.record_user_activity") as refresh:
            user, is_new = get_or_provision_user(claims, "token")

        assert is_new is True
        assert user.last_active_on == naive_utcnow().date()
        refresh.assert_not_called()

    def test_activity_recording_failure_keeps_user_authenticated(
        self, app, session, claims, userinfo, caplog
    ):
        """A database error while recording activity is logged, not raised."""
        user = self._provision(session, claims, userinfo)

        with patch.object(
            Session, "execute", side_effect=SQLAlchemyError("read-only database")
        ):
            again, is_new = get_or_provision_user(claims, "token")

        assert again.id_ == user.id_
        assert is_new is False
        assert "Could not record activity" in caplog.text

    def test_refuses_non_string_email(self, app, session, claims, userinfo):
        """A non-string email is rejected cleanly, not left to crash.

        fetch_userinfo() itself already guarantees email is a string, so
        this only matters for a caller that supplies userinfo directly
        (test injection here mirrors that path) -- but the type check must
        exist regardless, matching _validated_identity_claim's treatment
        of sub/iss.
        """
        userinfo["email"] = ["not-a-string@example.org"]
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError, match="missing or not a string"):
                get_or_provision_user(claims, "token")

    def test_treats_non_string_display_name_as_absent(
        self, app, session, claims, userinfo
    ):
        """A non-string presentation field is dropped, not left to crash.

        Unlike the identity-key claims (email/sub/iss), a malformed
        presentation-only field doesn't need to be rejected outright --
        provisioning still succeeds, just without that field.
        """
        userinfo["name"] = ["not", "a", "string"]
        userinfo["preferred_username"] = {"not": "a string"}
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert user.full_name is None
        assert user.username is None

    def test_refuses_oversized_subject_claim(self, app, session, claims, userinfo):
        """An oversized token subject is rejected before any I/O."""
        claims["sub"] = "s" * 256
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as fetch_userinfo:
            with pytest.raises(ProvisioningError, match="maximum allowed length"):
                get_or_provision_user(claims, "token")
        fetch_userinfo.assert_not_called()

    def test_refuses_non_string_subject_claim(self, app, session, claims, userinfo):
        """A numeric (or otherwise non-string) token subject is rejected.

        JWT validation only enforces that ``sub`` is *present*
        (``tokens.py``'s ``"sub": {"essential": True}``), not that it is a
        string. A signed token with e.g. a numeric subject must not reach
        ``len(value)`` and raise an uncaught ``TypeError``.
        """
        claims["sub"] = 12345
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as fetch_userinfo:
            with pytest.raises(ProvisioningError, match="missing or not a string"):
                get_or_provision_user(claims, "token")
        fetch_userinfo.assert_not_called()

    def test_refuses_oversized_issuer_claim(self, app, session, claims, userinfo):
        """An oversized token issuer is rejected before any I/O."""
        claims["iss"] = "https://" + "a" * 256
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as fetch_userinfo:
            with pytest.raises(ProvisioningError, match="maximum allowed length"):
                get_or_provision_user(claims, "token")
        fetch_userinfo.assert_not_called()

    def test_links_existing_unlinked_user_by_verified_email(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        userinfo["email"] = default_user.email
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert user.id_ == default_user.id_
        assert user.idp_subject == "subject-jit"
        assert user.last_active_on is not None

    def test_linking_keeps_a_later_active_date(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        """Linking never moves an account's active date backwards."""
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        userinfo["email"] = default_user.email
        # As if an overlapping login after midnight had already stored its date.
        later = naive_utcnow().date() + timedelta(days=1)
        default_user.last_active_on = later
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        session.refresh(user)

        assert user.idp_subject == "subject-jit"
        assert user.last_active_on == later

    def test_email_linking_is_disabled_by_default(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", False)
        userinfo["email"] = default_user.email
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError):
                get_or_provision_user(claims, "token")
        assert default_user.idp_subject is None

    def test_refuses_link_without_verified_email(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        userinfo["email"] = default_user.email
        userinfo["email_verified"] = False
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError):
                get_or_provision_user(claims, "token")
        assert default_user.idp_subject is None

    def test_links_existing_user_via_assume_verified_issuer(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        """An issuer that never emits ``email_verified`` can still be trusted.

        Some institutional issuers (e.g. CERN Keycloak) never emit the
        standard OIDC ``email_verified`` claim at all, even though their
        email is verified out-of-band. An administrator can explicitly
        attest to that for one issuer via ``email_linking_assume_verified_issuers``
        without weakening the check for any other issuer.
        """
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        monkeypatch.setitem(
            app.config["REANA_AUTH"],
            "email_linking_assume_verified_issuers",
            [ISSUER],
        )
        userinfo["email"] = default_user.email
        del userinfo["email_verified"]
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert user.id_ == default_user.id_
        assert user.idp_subject == "subject-jit"

    @pytest.mark.parametrize("unverified_value", [False, None, 0, "false", [], {}])
    def test_refuses_link_for_assumed_issuer_with_explicit_unverified_email(
        self,
        app,
        session,
        monkeypatch,
        default_user,
        claims,
        userinfo,
        unverified_value,
    ):
        """The assume-verified escape hatch only covers an absent claim.

        ``email_linking_assume_verified_issuers`` exists for issuers that
        never emit ``email_verified`` at all. An issuer on that list that
        explicitly asserts ``email_verified: false`` for one address is
        saying something concrete about that address -- it must not be
        treated the same as simply omitting the claim.
        """
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        monkeypatch.setitem(
            app.config["REANA_AUTH"],
            "email_linking_assume_verified_issuers",
            [ISSUER],
        )
        userinfo["email"] = default_user.email
        userinfo["email_verified"] = unverified_value
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError):
                get_or_provision_user(claims, "token")
        assert default_user.idp_subject is None

    def test_refuses_link_for_unassumed_issuer_without_verified_email(
        self, app, session, monkeypatch, default_user, claims, userinfo
    ):
        """The escape hatch is per-issuer, not global."""
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        monkeypatch.setitem(
            app.config["REANA_AUTH"],
            "email_linking_assume_verified_issuers",
            ["https://a-different-issuer.example.org/realms/reana"],
        )
        userinfo["email"] = default_user.email
        del userinfo["email_verified"]
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError):
                get_or_provision_user(claims, "token")
        assert default_user.idp_subject is None

    def test_links_existing_user_with_email_in_other_letter_case(
        self, app, session, monkeypatch, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        existing = User(email="Jane.Doe@example.org")
        session.add(existing)
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, is_new = get_or_provision_user(claims, "token")
        assert is_new is True
        assert user.id_ == existing.id_
        assert user.email == "Jane.Doe@example.org"
        assert user.idp_subject == "subject-jit"
        assert (
            session.query(User).filter(User.email.ilike("jane.doe@example.org")).count()
            == 1
        )

    def test_links_existing_user_with_exactly_the_same_email_first(
        self, app, session, monkeypatch, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        other = User(email="Jane.Doe@example.org")
        exact = User(email="jane.doe@example.org")
        session.add_all([other, exact])
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            user, _is_new = get_or_provision_user(claims, "token")
        assert user.id_ == exact.id_
        session.refresh(other)
        assert other.idp_subject is None

    def test_refuses_link_to_several_emails_in_other_letter_case(
        self, app, session, monkeypatch, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        first = User(email="Jane.Doe@example.org")
        second = User(email="JANE.DOE@example.org")
        session.add_all([first, second])
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError, match="contact the administrators"):
                get_or_provision_user(claims, "token")
        session.refresh(first)
        session.refresh(second)
        assert first.idp_subject is None
        assert second.idp_subject is None
        assert (
            session.query(User).filter(User.email.ilike("jane.doe@example.org")).count()
            == 2
        )

    def test_refuses_new_account_for_email_in_other_letter_case(
        self, app, session, monkeypatch, claims, userinfo
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", False)
        existing = User(email="Jane.Doe@example.org")
        session.add(existing)
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(ProvisioningError, match="already exists"):
                get_or_provision_user(claims, "token")
        session.refresh(existing)
        assert existing.idp_subject is None
        assert (
            session.query(User).filter(User.email.ilike("jane.doe@example.org")).count()
            == 1
        )

    @pytest.mark.parametrize(
        "stored_email", ["jane.doe@example.org", "Jane.Doe@example.org"]
    )
    def test_refuses_link_to_already_linked_email(
        self, app, session, monkeypatch, claims, userinfo, stored_email
    ):
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        existing = User(
            email=stored_email, idp_issuer=ISSUER, idp_subject="someone-else"
        )
        session.add(existing)
        session.commit()
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ):
            with pytest.raises(
                ProvisioningError, match="already linked to a different identity"
            ):
                get_or_provision_user(claims, "token")
        session.refresh(existing)
        assert existing.idp_issuer == ISSUER
        assert existing.idp_subject == "someone-else"
        assert (
            session.query(User).filter(User.email.ilike("jane.doe@example.org")).count()
            == 1
        )

    @pytest.mark.parametrize(
        "linked_subject", ["subject-jit", "someone-else"], ids=["reuse", "refusal"]
    )
    def test_releases_account_lock_after_email_lookup(
        self, app, session, monkeypatch, claims, userinfo, linked_subject
    ):
        """The account lock taken by the email lookup ends with provisioning.

        Simulate a concurrent first sign-in that has just linked the account,
        either to the same identity, which is reused, or to another one,
        which is refused. Another connection, such as the workflow controller
        adding a workflow of this user, must then be able to lock the account.
        """
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        existing = User(
            email="Jane.Doe@example.org",
            idp_issuer=ISSUER,
            idp_subject=linked_subject,
            last_active_on=naive_utcnow().date(),
        )
        session.add(existing)
        session.commit()
        user_id = existing.id_
        monkeypatch.setattr(
            provision_module, "get_user_by_idp_identity", lambda sub, iss: None
        )

        if linked_subject == "subject-jit":
            user, is_new = get_or_provision_user(claims, "token", userinfo)
            assert (user.id_, is_new) == (user_id, False)
        else:
            with pytest.raises(
                ProvisioningError, match="already linked to a different identity"
            ):
                get_or_provision_user(claims, "token", userinfo)

        with database.engine.connect() as connection:
            locked = connection.execute(
                select(User.id_)
                .where(User.id_ == user_id)
                .with_for_update(read=True, key_share=True, nowait=True)
            ).scalar_one()
        assert locked == user_id

    def test_links_existing_user_to_only_one_of_concurrent_identities(
        self, app, session, monkeypatch, userinfo
    ):
        """Concurrent first sign-ins of two identities link the account once.

        Each sign-in waits briefly for the other one after finding the
        account. Without a row lock, both find it unlinked and the second
        commit replaces the first link. With the lock, the second sign-in
        waits for the first one to commit and then sees the account linked.
        """
        monkeypatch.setitem(app.config["REANA_AUTH"], "email_linking_enabled", True)
        existing = User(email="Jane.Doe@example.org")
        session.add(existing)
        session.commit()
        both_found = threading.Barrier(2)
        original_check = provision_module.email_linking_allowed

        def email_linking_allowed_after_both_found(*args, **kwargs):
            try:
                both_found.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            return original_check(*args, **kwargs)

        monkeypatch.setattr(
            provision_module,
            "email_linking_allowed",
            email_linking_allowed_after_both_found,
        )

        def sign_in(subject, email):
            claims = {"iss": ISSUER, "sub": subject, "reana_roles": ["reana:user"]}
            with app.app_context():
                try:
                    get_or_provision_user(
                        claims, "token", {**userinfo, "sub": subject, "email": email}
                    )
                    return subject
                except ProvisioningError as error:
                    return error
                finally:
                    Session.remove()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    sign_in,
                    ["subject-one", "subject-two"],
                    ["Jane.Doe@example.org", "jane.doe@example.org"],
                )
            )

        linked = [result for result in results if isinstance(result, str)]
        refused = [r for r in results if isinstance(r, ProvisioningError)]
        assert len(linked) == 1
        assert len(refused) == 1
        assert "already linked to a different identity" in str(refused[0])
        session.refresh(existing)
        assert existing.idp_subject == linked[0]

    def test_role_gate_blocks_before_any_write(
        self, app, session, monkeypatch, claims, userinfo
    ):
        from reana_db.models import User

        monkeypatch.setitem(app.config["REANA_AUTH"], "required_role", "reana:user")
        claims["reana_roles"] = []
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as fetch_userinfo:
            with pytest.raises(MissingRoleError):
                get_or_provision_user(claims, "token")
        fetch_userinfo.assert_not_called()
        assert (
            session.query(User).filter_by(email="jane.doe@example.org").one_or_none()
            is None
        )

    def test_userinfo_only_role_is_rejected_before_remote_io(
        self, app, session, claims, userinfo
    ):
        """A profile claim cannot substitute for the access-token entitlement."""
        claims["reana_roles"] = []
        userinfo["reana_roles"] = ["reana:user"]
        with patch(
            "reana_server.auth.provision.fetch_userinfo",
            return_value=userinfo,
        ) as fetch_userinfo:
            with pytest.raises(MissingRoleError):
                get_or_provision_user(claims, "token")
        fetch_userinfo.assert_not_called()

    def test_non_identity_constraint_race_reuses_identity_winner(
        self, app, session, claims, userinfo, default_user
    ):
        """A concurrent winner is reused regardless of surfaced constraint."""
        default_user.idp_issuer = ISSUER
        default_user.idp_subject = claims["sub"]
        session.commit()
        original_error = SimpleNamespace(
            diag=SimpleNamespace(constraint_name="user__email_key")
        )
        conflict = IntegrityError("INSERT", {}, original_error)
        with patch(
            "reana_server.auth.provision.get_user_by_idp_identity",
            side_effect=[None, default_user],
        ), patch(
            "reana_server.auth.provision.fetch_userinfo", return_value=userinfo
        ), patch.object(
            Session, "commit", side_effect=conflict
        ):
            user, is_new = get_or_provision_user(claims, "token")
        assert user.id_ == default_user.id_
        assert is_new is False

    def test_integrity_error_without_identity_winner_is_controlled(
        self, app, session, claims, userinfo
    ):
        """An unrelated uniqueness failure is exposed as a safe auth error."""
        original_error = SimpleNamespace(
            diag=SimpleNamespace(constraint_name="user__email_key")
        )
        conflict = IntegrityError("INSERT", {}, original_error)
        with patch(
            "reana_server.auth.provision.get_user_by_idp_identity",
            side_effect=[None, None],
        ) as get_by_identity, patch(
            "reana_server.auth.provision.fetch_userinfo", return_value=userinfo
        ), patch.object(
            Session, "commit", side_effect=conflict
        ):
            with pytest.raises(ProvisioningError) as raised:
                get_or_provision_user(claims, "token")
        assert "could not be linked safely" in str(raised.value)
        assert get_by_identity.call_count == 2
