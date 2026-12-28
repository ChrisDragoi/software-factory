"""Verify repository-scoped GitHub App authentication without network calls."""

import base64
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agents.utils.github_app_auth import GitHubAppAuth
from agents.utils.github_client import (
    GitHubAuthenticationError,
    GitHubClient,
    GitHubError,
    GitHubNetworkError,
    GitHubResponseError,
)

_NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
_TOKEN = "ghs_synthetic.jwt.signature"
_SHA = "a" * 40


def _response(data):
    response = io.BytesIO(json.dumps(data).encode("utf-8"))
    response.headers = Message()
    return response


def _decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class GitHubAppAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "generated-test-key.pem"
        path.write_bytes(self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_APP_ID": "123", "GITHUB_APP_INSTALLATION_ID": "456",
            "GITHUB_APP_PRIVATE_KEY_PATH": str(path), "GITHUB_REPOSITORY": "owner/site",
            "GITHUB_TOKEN": "synthetic-coding-pat",
        }))
        self.open = self.enterContext(patch("urllib.request.OpenerDirector.open", autospec=True))
        self.clock = self.enterContext(patch("agents.utils.github_app_auth._utc_now", return_value=_NOW))
        self.auth = GitHubAppAuth()

    def test_bot_resolution_uses_app_identity_without_forwarding_credentials(self):
        self.open.side_effect = [
            _response({"id": 123, "slug": "factory-review"}),
            _response({"id": 17, "login": "factory-review[bot]", "type": "Bot"}),
        ]
        self.assertEqual(self.auth.resolve_bot_id(), 17)
        app, user = [call.args[1] for call in self.open.call_args_list]
        self.assertEqual(app.full_url, "https://api.github.com/app")
        self.assertTrue(app.get_header("Authorization").startswith("Bearer "))
        self.assertEqual(user.full_url, "https://api.github.com/users/factory-review%5Bbot%5D")
        self.assertIsNone(user.get_header("Authorization"))

    def test_signed_jwt_and_scoped_exchange(self):
        self.open.return_value = _response({
            "token": _TOKEN, "expires_at": (_NOW + timedelta(hours=1)).isoformat(),
        })
        self.assertEqual(self.auth.get_token(), _TOKEN)
        request = self.open.call_args.args[1]
        self.assertEqual(request.full_url, "https://api.github.com/app/installations/456/access_tokens")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {
            "repositories": ["site"], "permissions": {"pull_requests": "write"},
        })
        scheme, jwt = request.get_header("Authorization").split()
        self.assertEqual(scheme, "Bearer")
        header, claims, signature = jwt.split(".")
        self.assertEqual(json.loads(_decode(header)), {"alg": "RS256", "typ": "JWT"})
        now = int(_NOW.timestamp())
        self.assertEqual(json.loads(_decode(claims)), {"iat": now - 60, "exp": now + 540, "iss": "123"})
        self.key.public_key().verify(
            _decode(signature), f"{header}.{claims}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256(),
        )
        self.assertGreater(self.open.call_args.kwargs["timeout"], 0)

    def test_reuses_token_and_renews_before_expiry(self):
        self.open.side_effect = [
            _response({"token": _TOKEN, "expires_at": (_NOW + timedelta(hours=1)).isoformat()}),
            _response({"token": "ghs_renewed", "expires_at": (_NOW + timedelta(hours=2)).isoformat()}),
        ]
        self.assertEqual(self.auth.get_token(), _TOKEN)
        self.clock.return_value += timedelta(minutes=58)
        self.assertEqual(self.auth.get_token(), _TOKEN)
        self.open.assert_called_once()
        self.clock.return_value += timedelta(minutes=1)
        self.assertEqual(self.auth.get_token(), "ghs_renewed")
        self.assertEqual(self.open.call_count, 2)

    def test_invalid_configuration_or_unreadable_key_fails_before_network(self):
        for name, value in (
            ("GITHUB_APP_ID", ""), ("GITHUB_APP_INSTALLATION_ID", "../123"),
            ("GITHUB_APP_PRIVATE_KEY_PATH", ""), ("GITHUB_REPOSITORY", "https://example.invalid"),
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises((ValueError, GitHubAuthenticationError)):
                    GitHubAppAuth()
        with patch.dict(os.environ, {"GITHUB_APP_PRIVATE_KEY_PATH": "sensitive-missing-key.pem"}):
            with self.assertRaisesRegex(GitHubAuthenticationError, "^Unable to sign"):
                GitHubAppAuth().get_token()
        self.open.assert_not_called()

    def test_invalid_or_expiring_response_hides_secrets(self):
        for response in (
            {"token": _TOKEN, "expires_at": "bad"},
            {"token": _TOKEN, "expires_at": (_NOW + timedelta(seconds=30)).isoformat()},
            {"token": _TOKEN + "\n", "expires_at": (_NOW + timedelta(hours=1)).isoformat()},
        ):
            with self.subTest(response=response):
                self.open.return_value = _response(response)
                with self.assertRaises(GitHubResponseError) as caught:
                    self.auth.get_token()
                self.assertNotIn(_TOKEN, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_exchange_errors_and_redirects_do_not_leak_credentials(self):
        headers = Message()
        headers["Location"] = "https://example.invalid"
        for error, expected in (
            (HTTPError("https://api.github.com", 302, _TOKEN, headers, io.BytesIO()), GitHubError),
            (HTTPError("https://api.github.com", 401, _TOKEN, Message(), io.BytesIO()), GitHubAuthenticationError),
            (URLError(_TOKEN), GitHubNetworkError),
        ):
            with self.subTest(error=type(error)):
                self.open.reset_mock()
                self.open.side_effect = error
                with self.assertRaises(expected) as caught:
                    self.auth.get_token()
                self.assertNotIn(_TOKEN, str(caught.exception))
                self.assertIsNone(caught.exception.__context__)
                self.open.assert_called_once()

    def test_review_request_uses_dynamic_token_and_ignores_pat(self):
        self.open.side_effect = [
            _response({"token": _TOKEN, "expires_at": (_NOW + timedelta(hours=1)).isoformat()}),
            _response({"id": 17, "state": "APPROVED", "commit_id": _SHA}),
        ]
        client = GitHubClient(token_provider=self.auth.get_token)
        self.assertEqual(client.submit_review(2, "APPROVE", "Reviewed", _SHA).id, 17)
        request = self.open.call_args.args[1]
        self.assertEqual(request.full_url, "https://api.github.com/repos/owner/site/pulls/2/reviews")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {_TOKEN}")
        self.assertEqual(json.loads(request.data)["commit_id"], _SHA)

    def test_invalid_provider_does_not_fall_back_to_pat(self):
        client = GitHubClient(token_provider=lambda: "")
        with self.assertRaises(GitHubAuthenticationError):
            client.submit_review(2, "APPROVE", "Reviewed", _SHA)
        self.open.assert_not_called()

