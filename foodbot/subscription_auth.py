from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import math
import os
import secrets
import stat
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import httpx
from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Signature import pkcs1_15

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
RESOURCE = "https://api.openai.com/v1"
DIRECT_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {DIRECT_SCOPE}"


class AuthError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _private_parent(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise AuthError("unsafe_credential_directory")


def _read(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError:
        raise AuthError("unsafe_credential_file") from None
    with os.fdopen(fd) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AuthError("unsafe_credential_file")
        try:
            value = json.loads(handle.read(131073))
        except (ValueError, UnicodeError):
            raise AuthError("invalid_credential_file") from None
    if not isinstance(value, dict):
        raise AuthError("invalid_credential_file")
    return value


def _save(path: Path, value: dict):
    _private_parent(path)
    fd, temporary = tempfile.mkstemp(prefix=".chatgpt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


async def _post_tokens(client: httpx.AsyncClient, data: dict) -> dict:
    try:
        response = await client.post(TOKEN_URL, data=data, timeout=30, follow_redirects=False)
        if response.status_code >= 400:
            raise AuthError("login_required" if response.status_code in {400, 401, 403} else "auth_unavailable")
        if response.status_code != 200 or len(response.content) > 131072:
            raise AuthError("invalid_token_response")
        result = response.json()
        if not isinstance(result, dict):
            raise AuthError("invalid_token_response")
        return result
    except (httpx.HTTPError, ValueError):
        raise AuthError("auth_unavailable") from None


def _token_record(old: dict, result: dict, *, require_scope: bool = False) -> dict:
    try:
        expiry = float(result["expires_in"])
        token = result["access_token"]
        kind = result["token_type"]
        refresh = result.get("refresh_token", old.get("refresh_token"))
        scope = result.get("scope")
        scopes = scope.split() if isinstance(scope, str) else ([] if require_scope else old.get("scopes", []))
        if not isinstance(token, str) or not token or kind.casefold() != "bearer":
            raise ValueError
        if not isinstance(refresh, str) or not refresh or not 0 < expiry <= 86400:
            raise ValueError
        if DIRECT_SCOPE not in scopes:
            raise AuthError("plan_permission_required")
        now = time.time()
        return {**old, "access_token": token, "refresh_token": refresh, "token_type": "Bearer",
                "expires_in": expiry, "expires_at": now + expiry, "saved_at": now, "scopes": scopes}
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AuthError("invalid_token_response") from None


async def verify_id_token(client: httpx.AsyncClient, token: str, client_id: str,
                          *, nonce: str | None = None, subject: str | None = None) -> dict:
    try:
        if not isinstance(token, str) or len(token) > 65536:
            raise ValueError
        header_part, payload_part, signature = token.split(".")
        header = json.loads(_unb64(header_part))
        claims = json.loads(_unb64(payload_part))
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError
        response = await client.get(JWKS_URL, timeout=20, follow_redirects=False)
        if response.status_code != 200 or len(response.content) > 262144:
            raise AuthError("auth_unavailable")
        keys = response.json()["keys"]
        key = next(key for key in keys if key.get("kid") == header["kid"] and key.get("kty") == "RSA"
                   and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256")
        public = RSA.construct((int.from_bytes(_unb64(key["n"]), "big"),
                                int.from_bytes(_unb64(key["e"]), "big")))
        pkcs1_15.new(public).verify(SHA256.new(f"{header_part}.{payload_part}".encode()), _unb64(signature))
        audience = claims.get("aud")
        if claims.get("iss") != ISSUER or client_id not in ([audience] if isinstance(audience, str) else audience or []):
            raise ValueError
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client_id:
            raise ValueError
        now = time.time()
        expiry, not_before = float(claims.get("exp", 0)), float(claims.get("nbf", 0))
        if not math.isfinite(expiry) or not math.isfinite(not_before) or expiry <= now or not_before > now + 30:
            raise ValueError
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError
        if nonce is not None and not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise ValueError
        if subject is not None and claims["sub"] != subject:
            raise ValueError
        return claims
    except AuthError:
        raise
    except httpx.HTTPError:
        raise AuthError("auth_unavailable") from None
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        raise AuthError("invalid_id_token") from None


class CredentialStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.registration_path = self.path.with_name(self.path.name + ".registration.json")
        self.refresh_path = self.path.with_name(self.path.name + ".refresh.json")

    def read(self) -> dict:
        return _read(self.path)

    def save(self, value: dict):
        _save(self.path, value)

    @asynccontextmanager
    async def locked(self):
        _private_parent(self.path)
        lock_path = self.path.with_name(self.path.name + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            deadline = time.monotonic() + 60
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AuthError("auth_busy") from None
                    await asyncio.sleep(0.05)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    async def access_token(self, client: httpx.AsyncClient) -> str:
        async with self.locked():
            current = self.read()
            if not current.get("subject") or current.get("issuer") != ISSUER:
                raise AuthError("login_required")
            if not isinstance(current.get("scopes"), list) or DIRECT_SCOPE not in current["scopes"]:
                raise AuthError("plan_permission_required")
            staged = _read(self.refresh_path)
            if staged:
                if any(staged.get(key) != current.get(key) for key in ("client_id", "subject", "issuer")):
                    raise AuthError("invalid_refresh_stage")
                await verify_id_token(client, staged.get("id_token"), current["client_id"],
                                      subject=current["subject"])
                self.save(staged)
                self.refresh_path.unlink()
                current = staged
            try:
                expiry = float(current.get("expires_at", 0))
            except (TypeError, ValueError):
                raise AuthError("invalid_credential_file") from None
            if not math.isfinite(expiry):
                raise AuthError("invalid_credential_file")
            if current.get("access_token") and expiry > time.time() + 90:
                return current["access_token"]
            client_id = current.get("client_id")
            if not client_id or client_id == "dynamic_agent_client" or not current.get("refresh_token"):
                raise AuthError("login_required")
            result = await _post_tokens(client, {"grant_type": "refresh_token", "client_id": client_id,
                "refresh_token": current["refresh_token"], "resource": RESOURCE})
            updated = _token_record(current, result)
            if result.get("id_token"):
                updated["id_token"] = result["id_token"]
                _save(self.refresh_path, updated)
                await verify_id_token(client, result["id_token"], client_id, subject=current["subject"])
            self.save(updated)
            if self.refresh_path.exists():
                self.refresh_path.unlink()
            return updated["access_token"]


@dataclass(repr=False)
class AuthorizationAttempt:
    authorize_url: str = field(repr=False)
    state: str = field(repr=False)
    nonce: str = field(repr=False)
    verifier: str = field(repr=False)
    redirect_uri: str
    client_id: str
    host_id: str
    subject: str | None
    created_at: float
    consumed: bool = False


def prepare_authorization(store: CredentialStore, port: int) -> AuthorizationAttempt:
    if not 1 <= port <= 65535:
        raise AuthError("invalid_callback_port")
    current = store.read()
    registration = _read(store.registration_path)
    host_id = current.get("ext_agent_host_id") or registration.get("ext_agent_host_id") or f"urn:uuid:{uuid.uuid4()}"
    client_id = current.get("client_id") or registration.get("client_id") or "dynamic_agent_client"
    _save(store.registration_path, {"ext_agent_host_id": host_id,
                                  **({"client_id": client_id} if client_id != "dynamic_agent_client" else {})})
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    redirect = f"http://127.0.0.1:{port}/auth/callback"
    params = {"client_id": client_id, "ext_agent_host_id": host_id, "response_type": "code",
              "redirect_uri": redirect, "scope": SCOPES, "resource": RESOURCE, "state": state, "nonce": nonce,
              "code_challenge_method": "S256", "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest())}
    if client_id == "dynamic_agent_client":
        params["agent_name_hint"] = "Merka"
    else:
        if current.get("id_token"):
            params["id_token_hint"] = current["id_token"]
        if current.get("email"):
            params["login_hint"] = current["email"]
    return AuthorizationAttempt(f"{AUTHORIZE_URL}?{urlencode(params)}", state, nonce, verifier, redirect,
                                client_id, host_id, current.get("subject"), time.time())


async def complete_authorization(store: CredentialStore, attempt: AuthorizationAttempt,
                                 params: dict, client: httpx.AsyncClient) -> dict:
    if not isinstance(params.get("state"), str) or not secrets.compare_digest(params["state"], attempt.state):
        raise AuthError("invalid_oauth_state")
    if attempt.consumed or time.time() - attempt.created_at > 600:
        raise AuthError("authorization_expired")
    attempt.consumed = True
    if params.get("error"):
        raise AuthError("authorization_denied")
    issued_id = params.get("client_id", attempt.client_id)
    if not issued_id or issued_id == "dynamic_agent_client":
        raise AuthError("registration_incomplete")
    if attempt.client_id != "dynamic_agent_client" and issued_id != attempt.client_id:
        raise AuthError("client_identity_mismatch")
    if not params.get("code"):
        raise AuthError("authorization_code_missing")
    async with store.locked():
        _save(store.registration_path, {"ext_agent_host_id": attempt.host_id, "client_id": issued_id})
        result = await _post_tokens(client, {"grant_type": "authorization_code", "client_id": issued_id,
            "code": params["code"], "code_verifier": attempt.verifier,
            "redirect_uri": attempt.redirect_uri, "resource": RESOURCE})
        claims = await verify_id_token(client, result.get("id_token"), issued_id,
                                       nonce=attempt.nonce, subject=attempt.subject)
        current = store.read()
        if current.get("subject") and current["subject"] != claims["sub"]:
            raise AuthError("account_identity_mismatch")
        value = _token_record({"issuer": ISSUER, "subject": claims["sub"], "email": claims.get("email", ""),
            "client_id": issued_id, "ext_agent_host_id": attempt.host_id, "id_token": result["id_token"]},
            result, require_scope=True)
        store.save(value)
        if store.refresh_path.exists():
            store.refresh_path.unlink()
        return {"authenticated": True, "plan_usage": True}
