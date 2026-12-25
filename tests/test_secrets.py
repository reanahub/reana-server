# -*- coding: utf-8 -*-
#
# This file is part of REANA.
# Copyright (C) 2026 CERN.
#
# REANA is free software; you can redistribute it and/or modify it
# under the terms of the MIT License; see LICENSE file for more details.

"""Test secrets endpoints."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bravado_core.spec import Spec
from bravado_core.validate import validate_object
from flask import url_for
from jsonschema.exceptions import ValidationError
import pytest


def test_get_secrets_returns_names_and_types(app, user1, auth_headers):
    """Secret types are plain strings, so that new types can be added."""
    secrets = Mock()
    secrets.get_secrets.return_value = [
        SimpleNamespace(name="username", type_="env"),
        SimpleNamespace(name=".keytab", type_="file"),
        SimpleNamespace(name="future", type_="other"),
    ]
    with patch(
        "reana_server.rest.secrets.UserSecretsStore.fetch", return_value=secrets
    ), app.test_client() as client:
        response = client.get(
            url_for("secrets.get_secrets"),
            headers=auth_headers(user1),
        )

    assert response.status_code == 200
    assert sorted(response.json, key=lambda secret: secret["name"]) == [
        {"name": ".keytab", "type": "file"},
        {"name": "future", "type": "other"},
        {"name": "username", "type": "env"},
    ]
    spec_path = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    spec_dict = json.loads(spec_path.read_text())
    schema = spec_dict["paths"]["/api/secrets"]["get"]["responses"]["200"]["schema"]
    spec = Spec.from_dict(spec_dict)
    validate_object(spec, schema, response.json)
    for malformed in (["username"], [{"name": "username", "value": "secret"}]):
        with pytest.raises(ValidationError):
            validate_object(spec, schema, malformed)
