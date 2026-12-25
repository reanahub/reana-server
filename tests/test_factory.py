# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2018, 2020, 2021, 2024, 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Tests for the REANA Flask application factory."""

import copy
from unittest.mock import Mock, patch

import pytest
from flask import Flask, g
from limits.storage import MemoryStorage
from limits.util import parse
from marshmallow.exceptions import ValidationError
from werkzeug.exceptions import UnprocessableEntity

from reana_server.auth import discovery, sessions, tokens
from reana_server.auth.sessions import _refresh_lock_ttl
from reana_server.auth.config import get_auth_config
from reana_server.auth.provision import email_linking_allowed
from reana_server.auth.errors import AuthError, InvalidTokenError
from reana_server.config import APP_DEFAULT_SECURE_HEADERS
from reana_server.factory import (
    _rate_limit_key,
    _set_rate_limit,
    create_app,
    handle_args_validation_error,
)
from reana_server.rest.auth import _bff_active

_TEST_ORIGIN = "https://example.com:30443"
_GUEST_LIMIT = "1 per second"
_AUTHENTICATED_LIMIT = "2 per second"

_EXPECTED_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
    "Permissions-Policy": (
        "accelerometer=(), ambient-light-sensor=(), camera=(), "
        "display-capture=(), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), payment=(), usb=()"
    ),
}


def _make_app(config=None):
    """Create a minimal test app using the production factory."""
    app_config = {
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "REST_ENABLE_CORS": True,
        "CORS_ORIGINS": [_TEST_ORIGIN],
        "CORS_SEND_WILDCARD": False,
        "CORS_SUPPORTS_CREDENTIALS": False,
        "REANA_AUTH": {"issuer": "", "bff_enabled": True},
        "RATELIMIT_ENABLED": False,
        "RATELIMIT_STORAGE_URI": "memory://",
        "RATELIMIT_GUEST_USER": _GUEST_LIMIT,
        "RATELIMIT_AUTHENTICATED_USER": _AUTHENTICATED_LIMIT,
    }
    app_config.update(config or {})
    app = create_app(app_config)

    @app.route("/test")
    def test_route():
        return "OK"

    return app


def _render_args_validation_error(app, messages):
    """Return the message an argument-validation failure would produce."""
    error = UnprocessableEntity()
    error.exc = ValidationError(messages)
    with app.test_request_context():
        response, status_code = handle_args_validation_error(error)
    return response.get_json()["message"], status_code


def test_nested_argument_errors_render_the_actual_complaint():
    """Webargs namespaces messages per location; the leaf message must survive."""
    message, status_code = _render_args_validation_error(
        Flask(__name__), {"json": {"reana_specification": ["Unknown field."]}}
    )

    assert status_code == 400
    # Joining the nested dict directly used to render its keys instead, i.e.
    # "Field 'json': reana_specification".
    assert message == "Field 'reana_specification': Unknown field."


def test_deeply_nested_argument_errors_keep_their_field_path():
    """Nested schemas and collections keep an unambiguous field path."""
    message, _status_code = _render_args_validation_error(
        Flask(__name__),
        {"json": {"input_parameters": {"nested": ["Not a valid integer."]}}},
    )

    assert message == "Field 'input_parameters.nested': Not a valid integer."


def test_multiple_argument_errors_are_all_reported():
    """Every failing field is reported, not just the first one."""
    message, _status_code = _render_args_validation_error(
        Flask(__name__),
        {
            "query": {
                "status": ["Missing data for required field."],
                "size": ["Not a valid integer."],
            }
        },
    )

    assert "Field 'status': Missing data for required field." in message
    assert "Field 'size': Not a valid integer." in message


def test_argument_validation_handler_is_the_only_422_handler():
    """No other handler competes for argument-validation failures.

    Flask keeps one handler per exception class and scope, so a second
    registration (application-wide or on a blueprint) would make the response
    depend on registration order.
    """
    app = _make_app()

    handlers = {
        scope: code_handlers[422]
        for scope, code_handlers in app.error_handler_spec.items()
        if code_handlers.get(422)
    }

    assert handlers == {None: {UnprocessableEntity: handle_args_validation_error}}


def test_security_headers_on_normal_response():
    """Security headers are set on every response."""
    with _make_app().test_client() as client:
        res = client.get("/test")

    for header, value in _EXPECTED_SECURITY_HEADERS.items():
        assert res.headers.get(header) == value


def test_deprecated_xss_protection_header_not_sent():
    """The deprecated X-XSS-Protection header is not sent."""
    with _make_app().test_client() as client:
        res = client.get("/test")

    assert "X-XSS-Protection" not in res.headers


def _make_app_with_embeddable_route(config=None):
    """Test app whose ``/embeddable`` route opts in to same-origin framing."""
    app = _make_app(config)

    @app.route("/embeddable")
    def embeddable_route():
        g.reana_allow_same_origin_framing = True
        return "OK"

    return app


def _frame_ancestors_config(*sources):
    """Deployment configuration with a customised frame-ancestors list.

    Without sources the directive is dropped altogether, as a deployment
    relying on X-Frame-Options alone would have it.
    """
    secure_headers = copy.deepcopy(APP_DEFAULT_SECURE_HEADERS)
    policy = secure_headers["content_security_policy"]
    if sources:
        policy["frame-ancestors"] = list(sources)
    else:
        del policy["frame-ancestors"]
    return {"APP_DEFAULT_SECURE_HEADERS": secure_headers}


def test_same_origin_framing_only_when_view_opts_in():
    """Opted-in responses may be embedded by REANA's own pages only."""
    app = _make_app_with_embeddable_route()

    with app.test_client() as client:
        embeddable = client.get("/embeddable")
        default = client.get("/test")

    assert embeddable.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert embeddable.headers["Content-Security-Policy"] == _EXPECTED_SECURITY_HEADERS[
        "Content-Security-Policy"
    ].replace("frame-ancestors 'none'", "frame-ancestors 'self'")
    assert default.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in default.headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    "sources",
    [
        ("https://portal.example.org",),
        ("'self'", "https://portal.example.org"),
    ],
)
def test_same_origin_framing_keeps_configured_frame_ancestors(sources):
    """A deployment's own frame-ancestors allow-list is never broadened.

    Browsers enforce frame-ancestors over X-Frame-Options, so an allow-list
    without REANA's own origin keeps blocking the PDF preview: opting into
    it has to remain the deployment's explicit choice.
    """
    app = _make_app_with_embeddable_route(_frame_ancestors_config(*sources))

    with app.test_client() as client:
        res = client.get("/embeddable")

    assert res.headers["Content-Security-Policy"] == _EXPECTED_SECURITY_HEADERS[
        "Content-Security-Policy"
    ].replace("frame-ancestors 'none'", f"frame-ancestors {' '.join(sources)}")
    assert res.headers["X-Frame-Options"] == "DENY"


def test_user_html_sandbox_only_when_view_opts_in():
    """Opted-in responses get the sandboxed policy for user HTML."""
    app = _make_app()

    @app.route("/user-html")
    def user_html_route():
        g.reana_sandbox_user_html = True
        return "OK"

    with app.test_client() as client:
        sandboxed = client.get("/user-html")
        default = client.get("/test")

    policy = sandboxed.headers["Content-Security-Policy"]
    assert policy == app.config["USER_HTML_CONTENT_SECURITY_POLICY"]
    assert policy.startswith("sandbox allow-scripts ")
    assert "allow-same-origin" not in policy
    assert "allow-modals" not in policy
    assert "frame-ancestors 'none'" in policy
    assert sandboxed.headers["X-Frame-Options"] == "DENY"
    assert (
        default.headers["Content-Security-Policy"]
        == _EXPECTED_SECURITY_HEADERS["Content-Security-Policy"]
    )


def test_same_origin_framing_without_configured_frame_ancestors():
    """Without a frame-ancestors directive only X-Frame-Options is relaxed."""
    app = _make_app_with_embeddable_route(_frame_ancestors_config())

    with app.test_client() as client:
        res = client.get("/embeddable")

    assert res.headers["Content-Security-Policy"] == _EXPECTED_SECURITY_HEADERS[
        "Content-Security-Policy"
    ].replace("frame-ancestors 'none'; ", "")
    assert res.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_factory_auth_override_reaches_all_auth_subsystems():
    """Factory auth overrides configure every runtime consumer and cache."""
    issuer = "https://override.example.org/realms/reana"
    redis_client = Mock()
    app = _make_app(
        {
            "REANA_AUTH": {
                "issuer": issuer,
                "bff_enabled": True,
                "jwks_ttl": 17,
                "redis_url": "redis://override.example.org/1",
                "redis_socket_connect_timeout": 1.25,
                "redis_socket_timeout": 2.5,
                "redis_health_check_interval": 9,
                "email_linking_enabled": True,
            }
        }
    )

    with app.app_context(), patch.object(
        sessions.redis.Redis,
        "from_url",
        return_value=redis_client,
    ) as from_url:
        assert get_auth_config()["issuer"] == issuer
        assert discovery.get_openid_configuration_url().startswith(issuer)
        assert tokens._claims_options()["iss"]["value"] == issuer
        assert tokens._get_jwks_cache().ttl == 17
        assert sessions.get_redis() is redis_client
        from_url.assert_called_once_with(
            "redis://override.example.org/1",
            decode_responses=True,
            socket_connect_timeout=1.25,
            socket_timeout=2.5,
            health_check_interval=9,
        )
        assert _bff_active()
        assert email_linking_allowed(
            issuer,
            "user@example.org",
            {"email_verified": True},
        )

    with patch("reana_server.rest.config.REANAConfig.load", return_value={}):
        response = app.test_client().get("/api/config")
    assert response.json["auth"]["bff_enabled"] is True


@pytest.mark.parametrize(
    ("auth_config", "message"),
    [
        (
            {"issuer": "http://idp.example.org/realms/reana"},
            "issuer must use HTTPS",
        ),
        (
            {
                "issuer": "https://idp.example.org/realms/reana",
                "backchannel_allow_http": True,
            },
            "cannot be enabled without",
        ),
        (
            {
                "issuer": "https://idp.example.org/realms/reana",
                "backchannel_base_url": (
                    "http://reana-keycloak:8080/keycloak/realms/reana"
                ),
            },
            "must use HTTPS",
        ),
        (
            {
                "issuer": "https://idp.example.org/realms/reana",
                "backchannel_base_url": "https://idp.internal/realms/reana",
                "backchannel_allow_http": True,
            },
            "base uses HTTPS",
        ),
        (
            {
                "issuer": "https://idp.example.org/realms/reana",
                "backchannel_base_url": "http://attacker.example/realms/reana",
                "backchannel_allow_http": True,
            },
            "must use HTTPS",
        ),
    ],
)
def test_factory_rejects_inconsistent_backchannel_policy(auth_config, message):
    """Invalid transport policy fails at process startup, not first login."""
    with pytest.raises(AuthError, match=message):
        _make_app({"REANA_AUTH": auth_config})


def test_factory_accepts_explicit_local_backchannel_policy():
    """The current bundled-Keycloak development configuration starts."""
    app = _make_app(
        {
            "REANA_AUTH": {
                "issuer": "https://localhost:30443/keycloak/realms/reana",
                "backchannel_base_url": (
                    "http://reana-keycloak:8080/keycloak/realms/reana"
                ),
                "backchannel_allow_http": True,
                "openid_config_url": (
                    "http://reana-keycloak:8080/keycloak/realms/reana/"
                    ".well-known/openid-configuration"
                ),
            }
        }
    )
    assert app.config["REANA_AUTH"]["backchannel_allow_http"] is True


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("audience", "access-token audience"),
        ("roles_claim", "roles claim"),
        ("required_role", "required role"),
        ("cli_client_id", "CLI client id"),
        ("web_client_id", "web client id"),
    ],
)
def test_factory_rejects_empty_authentication_contract_values(key, message):
    """Authentication cannot start with token validation gates disabled."""
    auth = {"issuer": "https://idp.example.org/realms/reana", key: ""}
    with pytest.raises(AuthError, match=message):
        _make_app({"REANA_AUTH": auth})


@pytest.mark.parametrize("requested", [None, "", "reana-web", "reana-cli"])
def test_factory_accepts_requested_audience_from_accepted_list(requested):
    """Either accepted audience can be requested, or the option can stay unset."""
    app = _make_app(
        {
            "REANA_AUTH": {
                "issuer": "https://idp.example.org/realms/reana",
                "audience": ["reana-web", "reana-cli"],
                "requested_audience": requested,
            }
        }
    )
    assert app.config["REANA_AUTH"]["requested_audience"] == requested


@pytest.mark.parametrize(
    "requested", ["other-service", "reana", "reana-web,reana-cli", ["reana-web"], True]
)
def test_factory_rejects_invalid_requested_audience(requested):
    """The requested audience must be one exact accepted string, not a list."""
    with pytest.raises(AuthError, match="requested audience"):
        _make_app(
            {
                "REANA_AUTH": {
                    "issuer": "https://idp.example.org/realms/reana",
                    "audience": ["reana-web", "reana-cli"],
                    "requested_audience": requested,
                }
            }
        )


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("", None),
        ("  ", None),
        (None, None),
        ("8899", 8899),
        (" 8899 ", 8899),
        (8899, 8899),
        ("1", 1),
        ("65535", 65535),
    ],
)
def test_factory_normalizes_cli_loopback_port(setting, expected):
    """The optional CLI login callback port is parsed once at startup."""
    app = _make_app(
        {
            "REANA_AUTH": {
                "issuer": "https://idp.example.org/realms/reana",
                "cli_loopback_port": setting,
            }
        }
    )
    assert app.config["REANA_AUTH"]["cli_loopback_port"] == expected


@pytest.mark.parametrize(
    "setting",
    ["0", 0, "-1", "65536", "70000", "not-a-port", "88.99", "1e3", "+8899", True, 1.5],
)
def test_factory_rejects_invalid_cli_loopback_port(setting):
    """An invalid CLI login callback port is a clear startup error."""
    with pytest.raises(AuthError, match="CLI loopback port"):
        _make_app(
            {
                "REANA_AUTH": {
                    "issuer": "https://idp.example.org/realms/reana",
                    "cli_loopback_port": setting,
                }
            }
        )


def test_factory_reads_cli_loopback_port_from_environment(monkeypatch):
    """The raw environment value is kept as text until startup validation."""
    import importlib

    import reana_server.config as server_config

    monkeypatch.setenv("REANA_AUTH_CLI_LOOPBACK_PORT", "not-a-port")
    try:
        importlib.reload(server_config)
        assert server_config.REANA_AUTH["cli_loopback_port"] == "not-a-port"
    finally:
        monkeypatch.delenv("REANA_AUTH_CLI_LOOPBACK_PORT")
        importlib.reload(server_config)
    assert server_config.REANA_AUTH["cli_loopback_port"] == ""


@pytest.mark.parametrize(
    ("configured", "issuer_value", "expected"),
    [
        (None, None, None),
        ("8899", None, 8899),
        ("8899", 1234, 8899),
        (None, 1234, None),
    ],
)
def test_openid_configuration_advertises_cli_loopback_port(
    configured, issuer_value, expected
):
    """REANA owns the advertised CLI login callback port."""
    issuer = "https://idp.example.org/realms/reana"
    document = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/auth",
        "token_endpoint": f"{issuer}/token",
    }
    if issuer_value is not None:
        document["reana_cli_loopback_port"] = issuer_value
    app = _make_app({"REANA_AUTH": {"issuer": issuer, "cli_loopback_port": configured}})
    with patch(
        "reana_server.rest.auth.get_openid_configuration", return_value=document
    ):
        response = app.test_client().get("/api/.well-known/openid-configuration")
    assert response.status_code == 200
    assert response.json["reana_cli_client_id"] == "reana-cli"
    if expected is None:
        assert "reana_cli_loopback_port" not in response.json
    else:
        assert response.json["reana_cli_loopback_port"] == expected
        assert isinstance(response.json["reana_cli_loopback_port"], int)


@pytest.mark.parametrize(
    ("configured", "issuer_value", "expected"),
    [
        (None, None, None),
        ("reana", None, "reana"),
        ("reana", "issuer-choice", "reana"),
        ("", "issuer-choice", None),
    ],
)
def test_openid_configuration_advertises_requested_audience(
    configured, issuer_value, expected
):
    """Only REANA configuration determines the requested audience for clients."""
    issuer = "https://idp.example.org/realms/reana"
    document = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/auth",
        "token_endpoint": f"{issuer}/token",
    }
    if issuer_value is not None:
        document["reana_requested_audience"] = issuer_value
    app = _make_app(
        {"REANA_AUTH": {"issuer": issuer, "requested_audience": configured}}
    )
    with patch(
        "reana_server.rest.auth.get_openid_configuration", return_value=document
    ):
        response = app.test_client().get("/api/.well-known/openid-configuration")
    assert response.status_code == 200
    if expected is None:
        assert "reana_requested_audience" not in response.json
    else:
        assert response.json["reana_requested_audience"] == expected
    # Extending the response must not mutate the cached issuer document.
    assert document.get("reana_requested_audience") == issuer_value


@pytest.mark.parametrize(
    "setting", ["0", "-1", "not-a-number", "", True, 1.5, None, "1e100"]
)
def test_factory_rejects_unusable_gitlab_webhook_lifetime(setting):
    """An unusable webhook lifetime is one startup error, not an import crash."""
    import reana_server.config as server_config

    assert server_config._positive_seconds_or_none(setting) is None
    with pytest.raises(ValueError, match="positive whole number of seconds"):
        _make_app(
            {
                "REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME": setting,
            }
        )


def test_get_rate_limit_warns_only_on_an_explicit_invalid_override(monkeypatch, caplog):
    """Unset is silent (the common case); an explicit bad value warns."""
    import logging as logging_module

    import reana_server.config as server_config

    monkeypatch.delenv("REANA_RATELIMIT_GUEST_USER", raising=False)
    with caplog.at_level(logging_module.WARNING):
        result = server_config._get_rate_limit(
            "REANA_RATELIMIT_GUEST_USER", "20 per second"
        )
    assert result == "20 per second"
    assert caplog.text == ""

    monkeypatch.setenv("REANA_RATELIMIT_GUEST_USER", "not-a-valid-limit")
    caplog.clear()
    with caplog.at_level(logging_module.WARNING):
        result = server_config._get_rate_limit(
            "REANA_RATELIMIT_GUEST_USER", "20 per second"
        )
    assert result == "20 per second"
    assert "REANA_RATELIMIT_GUEST_USER" in caplog.text
    assert "not-a-valid-limit" in caplog.text


def test_factory_normalizes_gitlab_webhook_lifetime_override():
    """Runtime consumers receive the validated factory override as an integer."""
    app = _make_app({"REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME": "17"})

    assert app.config["REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME"] == 17


def test_factory_accepts_helm_scientific_notation_lifetime():
    """Helm renders large unquoted YAML numbers in scientific notation.

    ``2592000`` becomes ``"2.592e+06"``; startup must accept that whole-second
    value instead of crashing, and normalise it to an integer.
    """
    app = _make_app({"REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME": "2.592e+06"})

    assert app.config["REANA_GITLAB_WEBHOOK_SECRET_MAX_LIFETIME"] == 2592000


def test_refresh_wait_timeout_tracks_the_issuer_timeout():
    """The concurrent-refresh wait is derived from, and below, the lock TTL."""
    import reana_server.config as server_config

    assert server_config._AUTH_REFRESH_WAIT_TIMEOUT == min(
        15.0, max(5.0, float(server_config._AUTH_HTTP_TIMEOUT))
    )
    app = _make_app()
    auth_config = app.config["REANA_AUTH"]
    assert auth_config["refresh_wait_timeout"] <= _refresh_lock_ttl(auth_config)


def test_auth_runtime_state_is_isolated_between_apps():
    """Discovery, JWKS, and Redis state belongs to one Flask application."""
    first = _make_app(
        {
            "REANA_AUTH": {
                "issuer": "https://first.example.org",
                "jwks_ttl": 11,
                "redis_url": "redis://first.example.org/1",
            }
        }
    )
    second = _make_app(
        {
            "REANA_AUTH": {
                "issuer": "https://second.example.org",
                "jwks_ttl": 22,
                "redis_url": "redis://second.example.org/1",
            }
        }
    )

    with first.app_context(), patch.object(
        sessions.redis.Redis, "from_url", return_value=Mock()
    ):
        first_discovery = discovery._get_discovery_state()
        first_jwks = tokens._get_jwks_cache()
        first_redis = sessions.get_redis()
    with second.app_context(), patch.object(
        sessions.redis.Redis, "from_url", return_value=Mock()
    ):
        second_discovery = discovery._get_discovery_state()
        second_jwks = tokens._get_jwks_cache()
        second_redis = sessions.get_redis()

    assert first.config["REANA_AUTH"]["issuer"].startswith("https://first")
    assert second.config["REANA_AUTH"]["issuer"].startswith("https://second")
    assert first_discovery is not second_discovery
    assert first_jwks is not second_jwks
    assert first_redis is not second_redis


def test_hsts_header_on_secure_response():
    """HSTS is set when Flask sees a secure request."""
    with _make_app().test_client() as client:
        res = client.get("/test", base_url="https://localhost")

    assert (
        res.headers.get("Strict-Transport-Security")
        == "max-age=31536000; includeSubDomains"
    )


def test_security_header_configuration_is_preserved():
    """Deployment overrides are still passed through to Flask-Talisman."""
    app = _make_app(
        {
            "APP_DEFAULT_SECURE_HEADERS": {
                "force_https": False,
                "frame_options": "SAMEORIGIN",
            }
        }
    )
    with app.test_client() as client:
        res = client.get("/test")

    assert res.headers["X-Frame-Options"] == "SAMEORIGIN"


def test_cors_matching_origin_echoed_back():
    """A request from the allowed origin gets Access-Control-Allow-Origin echoed."""
    with _make_app().test_client() as client:
        res = client.get("/test", headers={"Origin": _TEST_ORIGIN})

    assert res.headers.get("Access-Control-Allow-Origin") == _TEST_ORIGIN


def test_cors_non_matching_origin_rejected():
    """A request from a different origin does not get Access-Control-Allow-Origin."""
    with _make_app().test_client() as client:
        res = client.get("/test", headers={"Origin": "https://example.com"})

    assert "Access-Control-Allow-Origin" not in res.headers


def test_valid_bearer_uses_authenticated_rate_limit():
    """A locally validated JWT receives the authenticated bucket."""
    app = _make_app()
    with app.test_request_context(
        headers={"Authorization": "Bearer signed-jwt"}
    ), patch(
        "reana_server.factory.validate_access_token",
        return_value={"sub": "user"},
    ) as validate:
        assert _set_rate_limit() == _AUTHENTICATED_LIMIT
    validate.assert_called_once_with("signed-jwt", allow_remote=False)


def test_lowercase_bearer_uses_authenticated_rate_limit():
    """Rate classification follows case-insensitive HTTP auth semantics."""
    app = _make_app()
    with app.test_request_context(
        headers={"Authorization": "bearer signed-jwt"}
    ), patch(
        "reana_server.factory.validate_access_token",
        return_value={"sub": "user"},
    ) as validate:
        assert _set_rate_limit() == _AUTHENTICATED_LIMIT
    validate.assert_called_once_with("signed-jwt", allow_remote=False)


def test_fake_bearer_uses_guest_rate_limit():
    """Credential-shaped garbage cannot select the authenticated bucket."""
    app = _make_app()
    with app.test_request_context(headers={"Authorization": "Bearer fake"}), patch(
        "reana_server.factory.validate_access_token",
        side_effect=InvalidTokenError("invalid"),
    ):
        assert _set_rate_limit() == _GUEST_LIMIT


def test_auth_backend_error_uses_guest_rate_limit():
    """Authentication cache failures do not turn rate selection into a 500."""
    app = _make_app()
    with app.test_request_context(headers={"Authorization": "Bearer token"}), patch(
        "reana_server.factory.validate_access_token",
        side_effect=AuthError("issuer unavailable"),
    ):
        assert _set_rate_limit() == _GUEST_LIMIT


def test_rate_limit_classification_never_fetches_oidc_metadata():
    """A credential-shaped request cannot trigger discovery or JWKS I/O."""
    app = _make_app({"REANA_AUTH": {"issuer": "https://auth.example.org"}})
    token = "eyJhbGciOiJSUzI1NiIsImtpZCI6ImFueSJ9.e30.c2ln"
    with app.test_request_context(
        headers={"Authorization": f"Bearer {token}"}
    ), patch.object(tokens.requests, "get") as jwks_get, patch.object(
        discovery.requests, "get"
    ) as discovery_get:
        assert _set_rate_limit() == _GUEST_LIMIT
    jwks_get.assert_not_called()
    discovery_get.assert_not_called()


def test_fake_cookie_uses_guest_rate_limit():
    """An invalid BFF cookie remains in the guest bucket."""
    app = _make_app()
    with app.test_request_context(headers={"Cookie": "reana_at=fake"}), patch(
        "reana_server.factory.validate_access_token",
        side_effect=InvalidTokenError("invalid"),
    ):
        assert _set_rate_limit() == _GUEST_LIMIT


def test_guest_rate_limit_key_ignores_user_agent():
    """Changing an untrusted header cannot select a new guest bucket."""
    app = _make_app()
    with app.test_request_context(
        headers={"User-Agent": "first"}, environ_base={"REMOTE_ADDR": "192.0.2.1"}
    ):
        first = _rate_limit_key()
    with app.test_request_context(
        headers={"User-Agent": "second"}, environ_base={"REMOTE_ADDR": "192.0.2.1"}
    ):
        second = _rate_limit_key()

    assert first == second == "ip:192.0.2.1"


def test_authenticated_requests_key_by_identity_not_shared_address():
    """Two subjects behind one address do not share the authenticated counter."""
    app = _make_app()
    claims_by_token = {
        "token-a": {"iss": "https://auth.example.org", "sub": "alice"},
        "token-b": {"iss": "https://auth.example.org", "sub": "bob"},
    }
    with patch(
        "reana_server.factory.validate_access_token",
        side_effect=lambda token, allow_remote=False: claims_by_token[token],
    ):
        with app.test_request_context(
            headers={"Authorization": "Bearer token-a"},
            environ_base={"REMOTE_ADDR": "192.0.2.1"},
        ):
            key_a = _rate_limit_key()
        with app.test_request_context(
            headers={"Authorization": "Bearer token-b"},
            environ_base={"REMOTE_ADDR": "192.0.2.1"},
        ):
            key_b = _rate_limit_key()

    assert key_a == "user:https://auth.example.org:alice"
    assert key_b == "user:https://auth.example.org:bob"
    assert key_a != key_b


def test_proxyfix_selects_client_address_from_one_trusted_proxy():
    """Per-client limiting sees the address supplied by the chart ingress."""
    app = _make_app({"PROXYFIX_CONFIG": {"x_for": 1, "x_proto": 1}})

    @app.route("/client-address")
    def client_address():
        return _rate_limit_key()

    with app.test_client() as client:
        response = client.get(
            "/client-address",
            headers={"X-Forwarded-For": "192.0.2.44"},
            environ_base={"REMOTE_ADDR": "10.0.0.8"},
        )

    assert response.text == "ip:192.0.2.44"


def _make_rate_limited_app(login_limit):
    """Create an app enforcing ``login_limit`` on the browser login flow."""
    return _make_app(
        {
            "RATELIMIT_ENABLED": True,
            "RATELIMIT_GUEST_USER": "1000 per minute",
            "RATELIMIT_PER_ENDPOINT": {
                "auth.login": login_limit,
                "auth.oauth_callback": login_limit,
                "auth.logout": login_limit,
            },
        }
    )


def test_browser_login_endpoints_use_login_rate_limit():
    """Starting and completing a browser login carry the group-login budget."""
    import reana_server.config as server_config

    assert parse(server_config.REANA_RATELIMIT_LOGIN) == parse("120 per minute")
    app = _make_app({"RATELIMIT_PER_ENDPOINT": server_config.RATELIMIT_PER_ENDPOINT})
    for path in ("/api/login", "/api/oauth/callback"):
        with app.test_request_context(path):
            assert _set_rate_limit() == server_config.REANA_RATELIMIT_LOGIN
    with app.test_request_context("/api/logout", method="POST"):
        assert _set_rate_limit() == server_config.REANA_RATELIMIT_SLOWER


def test_shared_address_login_budget_counts_each_endpoint_separately():
    """One address gets the full budget for the login start and the callback."""
    group_size = 5
    app = _make_rate_limited_app(f"{group_size} per minute")
    shared_address = {"REMOTE_ADDR": "192.0.2.1"}

    # Everybody starts a login and returns from the identity provider: two
    # requests per person, each counted against its own endpoint budget.
    for _ in range(group_size):
        with app.test_client() as client:
            start = client.get("/api/login", environ_base=shared_address)
            callback = client.get("/api/oauth/callback", environ_base=shared_address)
        # Browser login is disabled in this app (no issuer). Only the limiter
        # is under test, and it runs before the view.
        assert start.status_code == 404
        assert callback.status_code == 404

    with app.test_client() as client:
        # Requests beyond the budget stay limited for that address ...
        assert client.get("/api/login", environ_base=shared_address).status_code == 429
        assert (
            client.get("/api/oauth/callback", environ_base=shared_address).status_code
            == 429
        )
        # ... without affecting other addresses or other endpoints.
        other_address = {"REMOTE_ADDR": "192.0.2.2"}
        assert client.get("/api/login", environ_base=other_address).status_code != 429
        assert (
            client.post("/api/logout", environ_base=shared_address).status_code != 429
        )


def test_login_rate_limit_key_ignores_client_supplied_flow_values():
    """A fresh OAuth state or cookie cannot select a fresh login counter."""
    app = _make_rate_limited_app("2 per minute")
    shared_address = {"REMOTE_ADDR": "192.0.2.1"}
    statuses = []
    for attempt in range(4):
        with app.test_client() as client:
            client.set_cookie("reana_oauth_state", f"cookie-{attempt}", path="/api")
            response = client.get(
                "/api/oauth/callback",
                query_string={"state": f"state-{attempt}", "code": "code"},
                headers={"User-Agent": f"agent-{attempt}"},
                environ_base=shared_address,
            )
        statuses.append(response.status_code)

    # Browser login is disabled in this app (no issuer), so the view answers
    # 404 until the limiter, which runs before it, starts answering 429.
    assert statuses == [404, 404, 429, 429]

    with app.test_request_context("/api/oauth/callback", environ_base=shared_address):
        assert _rate_limit_key() == "ip:192.0.2.1:auth.oauth_callback"
    with app.test_request_context("/api/login", environ_base=shared_address):
        assert _rate_limit_key() == "ip:192.0.2.1:auth.login"


@pytest.mark.parametrize(
    "backends,caps,missing",
    [
        (["kubernetes"], {}, None),
        (["kubernetes", "htcondorcern"], {"htcondorcern": 3}, None),
        # An explicit 0 deliberately closes the backend and is accepted.
        (["kubernetes", "htcondorcern"], {"htcondorcern": 0}, None),
        (["kubernetes", "htcondorcern", "slurmcern"], {"htcondorcern": 3}, "slurmcern"),
    ],
)
def test_enabled_backend_without_concurrency_limit(backends, caps, missing):
    """An enabled external backend without a concurrency limit stops the start."""
    with patch(
        "reana_server.factory.REANA_MAX_CONCURRENT_BATCH_WORKFLOWS_PER_BACKEND", caps
    ):
        if missing is None:
            _make_app({"SUPPORTED_COMPUTE_BACKENDS": backends})
        else:
            with pytest.raises(ValueError, match=missing):
                _make_app({"SUPPORTED_COMPUTE_BACKENDS": backends})


def _post_slow_requests(paths, slow_limit="1/5 second"):
    """Send ``(method, path)`` requests of one user, return their statuses."""
    import reana_server.config as server_config

    app = _make_app(
        {
            "RATELIMIT_ENABLED": True,
            "REANA_RATELIMIT_SLOW": slow_limit,
            "RATELIMIT_PER_ENDPOINT": {
                endpoint: slow_limit
                for endpoint, limit in server_config.RATELIMIT_PER_ENDPOINT.items()
                if limit == server_config.REANA_RATELIMIT_SLOW
            },
        }
    )
    claims = {"iss": "https://idp.example.org", "sub": "alice"}
    with patch(
        "reana_server.factory._validated_rate_limit_claims", return_value=claims
    ), app.test_client() as client:
        # No credentials are sent, so authentication answers 401 after the
        # limiter has counted the request; only the limiter is under test.
        return [client.open(path, method=method).status_code for method, path in paths]


def test_workflow_start_after_creation_is_not_rate_limited():
    """``reana-client run`` can create and start a workflow in one slow window."""
    statuses = _post_slow_requests(
        [("POST", "/api/workflows"), ("POST", "/api/workflows/my-analysis/start")]
    )

    assert statuses == [401, 401]


def test_default_slow_limit_allows_running_workflows_in_a_row():
    """A script can run several workflows right after each other."""
    import reana_server.config as server_config

    statuses = _post_slow_requests(
        [
            ("POST", "/api/workflows"),
            ("POST", "/api/workflows/first-analysis/start"),
            ("POST", "/api/workflows"),
            ("POST", "/api/workflows/second-analysis/start"),
        ],
        slow_limit=server_config.REANA_RATELIMIT_SLOW,
    )

    assert statuses == [401, 401, 401, 401]


def test_workflow_starts_share_one_rate_limit_counter():
    """Both ways to start a workflow stay limited by one slow-limit slot."""
    statuses = _post_slow_requests(
        [
            ("POST", "/api/workflows/my-analysis/start"),
            ("PUT", "/api/workflows/my-analysis/status?status=start"),
            ("POST", "/api/workflows/my-analysis/start"),
        ]
    )

    assert statuses == [401, 429, 429]


def test_validation_job_endpoints_keep_one_shared_rate_limit_counter():
    """Creation, validation and restart share the validation Job budget."""
    statuses = _post_slow_requests(
        [
            ("POST", "/api/workflows"),
            ("POST", "/api/workflows/validate"),
            ("POST", "/api/workflows/my-analysis/restart"),
        ]
    )

    assert statuses == [401, 429, 429]


def test_rate_limit_counters_use_shared_redis_by_default():
    """Rate-limit counters use the Redis of the browser sessions."""
    import reana_server.config as server_config

    auth_config = server_config.REANA_AUTH
    assert server_config.RATELIMIT_STORAGE_URI == auth_config["redis_url"]
    assert server_config.RATELIMIT_STORAGE_OPTIONS == {
        "socket_connect_timeout": auth_config["redis_socket_connect_timeout"],
        "socket_timeout": auth_config["redis_socket_timeout"],
        "health_check_interval": auth_config["redis_health_check_interval"],
    }
    assert server_config.RATELIMIT_KEY_PREFIX
    assert server_config.RATELIMIT_IN_MEMORY_FALLBACK_ENABLED is True
    assert server_config.RATELIMIT_SWALLOW_ERRORS is True


def test_rate_limit_budget_is_shared_by_server_processes():
    """Independent app instances with the same storage share one budget."""
    shared_storage = MemoryStorage()
    with patch(
        "flask_limiter.extension.storage_from_string",
        return_value=shared_storage,
    ):
        first_process = _make_rate_limited_app("2 per minute")
        second_process = _make_rate_limited_app("2 per minute")
    address = {"REMOTE_ADDR": "192.0.2.1"}

    with first_process.test_client() as client:
        for _ in range(2):
            assert client.get("/api/login", environ_base=address).status_code == 404
    with second_process.test_client() as client:
        assert client.get("/api/login", environ_base=address).status_code == 429


def test_rate_limit_falls_back_to_memory_when_redis_is_unavailable():
    """A Redis outage neither fails requests nor removes the limits."""
    app = _make_app(
        {
            "RATELIMIT_ENABLED": True,
            # Nothing listens on port 1, so every Redis call fails at once.
            "RATELIMIT_STORAGE_URI": "redis://127.0.0.1:1/0",
            "RATELIMIT_STORAGE_OPTIONS": {"socket_connect_timeout": 0.5},
            "RATELIMIT_GUEST_USER": "1000 per minute",
            "RATELIMIT_PER_ENDPOINT": {"auth.login": "2 per minute"},
        }
    )
    address = {"REMOTE_ADDR": "192.0.2.1"}

    with app.test_client() as client:
        for _ in range(2):
            assert client.get("/api/login", environ_base=address).status_code == 404
        assert client.get("/api/login", environ_base=address).status_code == 429
