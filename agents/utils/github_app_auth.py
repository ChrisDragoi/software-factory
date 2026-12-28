"""Mint short-lived GitHub App installation tokens for the review publisher."""

import base64
import json
import os
import re
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from .github_client import (
    _API,
    _NoRedirects,
    _configured_repository,
    _http_failure,
    GitHubAuthenticationError,
    GitHubNetworkError,
    GitHubResponseError,
)

_REFRESH_MARGIN = timedelta(minutes=1)
_TIMEOUT = 15
_TOKEN = re.compile(r"[A-Za-z0-9._-]+")


def _identifier(name: str) -> str:
    value = os.environ.get(name, "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise GitHubAuthenticationError(f"{name} must be a positive numeric ID")
    return value


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _base64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


class GitHubAppAuth:
    """Cache a repository-scoped installation token in memory and renew it on demand."""

    def __init__(self) -> None:
        self.repository = _configured_repository()
        self._app_id = _identifier("GITHUB_APP_ID")
        self._installation_id = _identifier("GITHUB_APP_INSTALLATION_ID")
        path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH", "")
        if not path.strip():
            raise GitHubAuthenticationError("GITHUB_APP_PRIVATE_KEY_PATH is required")
        self._key_path = Path(path)
        self._token = ""
        self._expires_at = datetime.min.replace(tzinfo=timezone.utc)
        self._lock = Lock()
        self._opener = build_opener(_NoRedirects())

    def _jwt(self) -> str:
        # Keep the optional signer out of the dry-run and Coding Agent import paths.
        try:
            from cryptography.exceptions import UnsupportedAlgorithm
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding, rsa
        except ImportError:
            raise GitHubAuthenticationError("Install the pinned GitHub App signing dependency") from None

        now = int(_utc_now().timestamp())
        header = _base64url(b'{"alg":"RS256","typ":"JWT"}')
        claims = _base64url(json.dumps(
            {"iat": now - 60, "exp": now + 540, "iss": self._app_id}, separators=(",", ":"),
        ).encode("ascii"))
        signing_input = header + b"." + claims
        try:
            key = serialization.load_pem_private_key(self._key_path.read_bytes(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
                raise ValueError("An RSA private key of at least 2048 bits is required")
            signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
            pass
        else:
            return (signing_input + b"." + _base64url(signature)).decode("ascii")
        raise GitHubAuthenticationError("Unable to sign with the GitHub App private key")

    def _exchange(self) -> tuple[str, datetime]:
        request = Request(
            f"{_API}/app/installations/{self._installation_id}/access_tokens",
            method="POST",
            data=json.dumps({
                "repositories": [self.repository.split("/")[1]],
                "permissions": {"pull_requests": "write"},
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._jwt()}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "software-factory",
            },
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT) as response:
                raw = response.read(65_537)
                if len(raw) > 65_536:
                    raise ValueError("Oversized token response")
                data = json.loads(raw)
                token = data.get("token") if isinstance(data, dict) else None
                if not isinstance(token, str) or not _TOKEN.fullmatch(token):
                    raise ValueError("Invalid token")
                expires_at = datetime.fromisoformat(data.get("expires_at", ""))
                if expires_at.utcoffset() is None or expires_at <= _utc_now() + _REFRESH_MARGIN:
                    raise ValueError("Invalid expiration")
                return token, expires_at
        except HTTPError as error:
            with error:
                failure = _http_failure(error)
        except (URLError, OSError, HTTPException):
            failure = GitHubNetworkError("GitHub App token request failed")
        except (ValueError, TypeError, RecursionError):
            failure = GitHubResponseError("Invalid GitHub App token response")
        raise failure

    def resolve_bot_id(self) -> int:
        """Resolve the authenticated App's bot for manual review without a configured ID."""
        def read(path: str, *, authenticate: bool = False) -> dict:
            headers = {"Accept": "application/vnd.github+json", "User-Agent": "software-factory"}
            if authenticate:
                headers["Authorization"] = f"Bearer {self._jwt()}"
            try:
                with self._opener.open(Request(_API + path, headers=headers), timeout=_TIMEOUT) as response:
                    data = json.loads(response.read(65_537))
                if isinstance(data, dict):
                    return data
            except HTTPError as error:
                with error:
                    failure = _http_failure(error)
                raise failure
            except (URLError, OSError, HTTPException):
                raise GitHubNetworkError("GitHub App identity lookup failed") from None
            except (ValueError, RecursionError):
                pass
            raise GitHubResponseError("Invalid GitHub App identity response")

        app = read("/app", authenticate=True)
        slug = app.get("slug")
        if (type(app.get("id")) is not int or app["id"] != int(self._app_id)
                or not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", slug)):
            raise GitHubResponseError("Unexpected authenticated GitHub App")
        login = f"{slug}[bot]"
        bot = read("/users/" + quote(login, safe=""))
        if (bot.get("type") != "Bot" or bot.get("login") != login
                or type(bot.get("id")) is not int or not 0 < bot["id"] <= 2**63 - 1):
            raise GitHubResponseError("Unexpected GitHub App bot identity")
        return bot["id"]

    def get_token(self) -> str:
        with self._lock:
            if self._expires_at <= _utc_now() + _REFRESH_MARGIN:
                self._token, self._expires_at = self._exchange()
            return self._token

