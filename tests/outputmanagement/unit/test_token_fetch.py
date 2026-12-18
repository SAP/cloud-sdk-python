# SPDX-FileCopyrightText: 2024 SAP SE or an SAP affiliate company
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OAuth token retrieval in the Output Management service client."""

import base64
import os
from unittest.mock import Mock, patch

import pytest
import requests

from sap_cloud_sdk.outputmanagement._service_client import OutputManagementServiceClient

MODULE = "sap_cloud_sdk.outputmanagement._service_client"
TOKEN_URL = "https://auth.example.com/oauth/token"


def _make_client(token_url=TOKEN_URL):
    destination = Mock()
    destination.properties = {
        "tokenServiceURL": token_url,
        "clientId": "client-id",
        "tokenService.KeyStoreLocation": "my-cert",
        "tokenService.body.app_tid": "tenant-1",
    }
    return OutputManagementServiceClient(
        base_url="https://api.example.com", destination=destination
    )


def _response(status_code, json_body=None, headers=None):
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    response.text = ""
    response.json.return_value = json_body or {}
    return response


@pytest.fixture
def mocked_certificates():
    """Patch the certificate lookup and PKCS12 parsing."""
    cert = Mock()
    cert.public_bytes.return_value = b"CERT"
    key = Mock()
    key.private_bytes.return_value = b"KEY"

    certificate_client = Mock()
    certificate_client.get_subaccount_certificate.return_value = Mock(
        content=base64.b64encode(b"pkcs12").decode()
    )

    with (
        patch(f"{MODULE}.create_certificate_client", return_value=certificate_client),
        patch(
            f"{MODULE}.pkcs12.load_key_and_certificates", return_value=(key, cert, [])
        ),
    ):
        yield


class TestFetchOAuthTokenFromDestination:
    def test_success_returns_access_token(self, mocked_certificates):
        client = _make_client()
        with patch(
            f"{MODULE}.requests.post",
            return_value=_response(200, {"access_token": "abc"}),
        ) as post:
            assert client._fetch_oauth_token_from_destination() == "abc"

        post.assert_called_once()
        _, kwargs = post.call_args
        assert kwargs["allow_redirects"] is False
        assert kwargs["verify"] is True

    def test_cross_host_redirect_is_not_followed(self, mocked_certificates):
        client = _make_client()
        redirect = _response(
            307, headers={"Location": "https://evil.example.org/collect?x=1"}
        )
        with patch(f"{MODULE}.requests.post", return_value=redirect) as post:
            assert client._fetch_oauth_token_from_destination() is None

        # Exactly one request, and the client never follows the Location header
        assert post.call_count == 1
        assert post.call_args.kwargs["allow_redirects"] is False

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_any_3xx_returns_none_and_does_not_log_location(
        self, mocked_certificates, status, caplog
    ):
        client = _make_client()
        redirect = _response(
            status, headers={"Location": "https://evil.example.org/?secret=1"}
        )
        with patch(f"{MODULE}.requests.post", return_value=redirect):
            with caplog.at_level("DEBUG"):
                assert client._fetch_oauth_token_from_destination() is None

        assert str(status) in caplog.text
        assert "evil.example.org" not in caplog.text
        assert "secret=1" not in caplog.text

    @pytest.mark.parametrize(
        "url",
        [
            "http://auth.example.com/oauth/token",
            "ftp://auth.example.com/oauth/token",
            "https:///oauth/token",
            "auth.example.com/oauth/token",
            "https://",
        ],
    )
    def test_invalid_token_url_is_rejected_before_any_request(self, url):
        client = _make_client(token_url=url)
        with (
            patch(f"{MODULE}.requests.post") as post,
            patch(f"{MODULE}.create_certificate_client") as cert_client,
        ):
            assert client._fetch_oauth_token_from_destination() is None

        post.assert_not_called()
        cert_client.assert_not_called()

    def test_temp_files_deleted_when_post_raises(self, mocked_certificates):
        client = _make_client()
        seen = {}

        def boom(url, **kwargs):
            seen["cert"] = kwargs["cert"]
            assert all(os.path.exists(p) for p in kwargs["cert"])
            raise requests.ConnectionError("network down")

        with patch(f"{MODULE}.requests.post", side_effect=boom):
            assert client._fetch_oauth_token_from_destination() is None

        assert seen["cert"]
        assert not any(os.path.exists(p) for p in seen["cert"])

    def test_temp_files_deleted_after_success(self, mocked_certificates):
        client = _make_client()
        seen = {}

        def ok(url, **kwargs):
            seen["cert"] = kwargs["cert"]
            return _response(200, {"access_token": "abc"})

        with patch(f"{MODULE}.requests.post", side_effect=ok):
            assert client._fetch_oauth_token_from_destination() == "abc"

        assert not any(os.path.exists(p) for p in seen["cert"])

    def test_temp_files_deleted_when_key_file_creation_fails(self, mocked_certificates):
        client = _make_client()
        created = []
        real_mkstemp = __import__("tempfile").mkstemp

        def flaky_mkstemp(*args, **kwargs):
            if created:
                raise OSError("disk full")
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        with (
            patch(f"{MODULE}.tempfile.mkstemp", side_effect=flaky_mkstemp),
            patch(f"{MODULE}.requests.post") as post,
        ):
            assert client._fetch_oauth_token_from_destination() is None

        post.assert_not_called()
        assert created
        assert not os.path.exists(created[0])
