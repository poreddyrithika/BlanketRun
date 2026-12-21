"""
Authentication and authorization utilities for Blanket Run.

Supports:
1. Local HS256 JWT tokens (pure Python standard library, no external deps)
   for local development and automated testing.
2. AWS Cognito JWT claim verification (compatible with API Gateway HTTP API
   JWT Authorizer, which validates signatures before invoking Lambda and passes
   claims under event["requestContext"]["authorizer"]["jwt"]["claims"]).
3. Secure password hashing using stdlib hashlib.scrypt with random per-user salt.
4. Strict role separation:
   - Organization accounts cannot self-register publicly.
   - Volunteer endpoints require an authenticated AND verified volunteer identity.
   - Protected routes never trust client-supplied phone numbers or roles.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


DEFAULT_TOKEN_TTL_SECONDS = int(os.environ.get("TOKEN_TTL_SECONDS", "28800"))  # 8 hours
_LOCAL_SECRET_FILE = Path(__file__).resolve().parent.parent / "data" / ".jwt_secret"
_CACHED_SECRET: Optional[bytes] = None


def _get_jwt_secret() -> bytes:
    """
    Return signing secret from env, or persist a generated local dev secret
    under backend/data/.jwt_secret so local tokens remain valid across Flask
    restarts and debug auto-reloads.
    """
    global _CACHED_SECRET
    secret = os.environ.get("BLANKET_RUN_JWT_SECRET") or os.environ.get("JWT_SECRET")
    if secret:
        return secret.encode("utf-8")
    if _CACHED_SECRET is not None:
        return _CACHED_SECRET

    try:
        if _LOCAL_SECRET_FILE.exists():
            existing = _LOCAL_SECRET_FILE.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                _CACHED_SECRET = existing.encode("utf-8")
                return _CACHED_SECRET
        _LOCAL_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_hex(32)
        _LOCAL_SECRET_FILE.write_text(generated, encoding="utf-8")
        _CACHED_SECRET = generated.encode("utf-8")
        return _CACHED_SECRET
    except OSError:
        _CACHED_SECRET = secrets.token_hex(32).encode("utf-8")
        return _CACHED_SECRET


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


# ---------------------------------------------------------------------------
# Password hashing (scrypt via stdlib)
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 6:
        raise ValueError("Password must be at least 6 characters long.")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${_b64url_encode(salt)}${_b64url_encode(derived)}"


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    if not password or not stored_hash or not stored_hash.startswith("scrypt$"):
        return False
    try:
        _, salt_b64, hash_b64 = stored_hash.split("$", 2)
        salt = _b64url_decode(salt_b64)
        expected = _b64url_decode(hash_b64)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=2**14,
            r=8,
            p=1,
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def generate_verification_code() -> str:
    """Generate a readable one-time code issued by an org upon verifying a volunteer."""
    raw = secrets.token_hex(4).upper()
    return f"{raw[:4]}-{raw[4:]}"


# ---------------------------------------------------------------------------
# HS256 JWT (for local auth & unit tests)
# ---------------------------------------------------------------------------

def create_access_token(
    subject: str,
    role: str,
    email: str = "",
    name: str = "",
    volunteer_id: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload: Dict[str, Any] = {
        "sub": subject,
        "role": role,
        "email": email,
        "name": name,
        "iat": now,
        "exp": now + ttl_seconds,
        "iss": "blanket-run-local",
    }
    if volunteer_id:
        payload["volunteerId"] = volunteer_id
    if extra_claims:
        payload.update(extra_claims)

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def verify_local_token(token: str) -> Dict[str, Any]:
    if not token or token.count(".") != 2:
        raise AuthError("Invalid or malformed authorization token.", status_code=401)
    header_b64, payload_b64, sig_b64 = token.split(".")
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        alg = str(header.get("alg") or "").upper()
        if alg != "HS256":
            raise AuthError(
                f"Token uses '{alg or 'unknown'}' signing, which is incompatible with the local Flask backend. "
                "If this is an AWS Cognito session, please sign in using Local Organization Login while running in local mode.",
                status_code=401,
            )
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise AuthError("Invalid token signature.", status_code=401)
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except AuthError:
        raise
    except Exception as exc:
        raise AuthError("Unable to parse authorization token.", status_code=401) from exc

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= int(time.time()):
        raise AuthError("Authorization token has expired. Please sign in again.", status_code=401)
    return payload


def extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


# ---------------------------------------------------------------------------
# Cognito group / role helpers (for API Gateway HTTP API JWT Authorizer)
# ---------------------------------------------------------------------------

def parse_cognito_groups(claims: Dict[str, Any]) -> list[str]:
    groups = claims.get("cognito:groups")
    if isinstance(groups, list):
        return [str(g).strip().lower() for g in groups]
    if isinstance(groups, str):
        cleaned = groups.strip().strip("[]")
        if not cleaned:
            return []
        return [g.strip().strip("'\"").lower() for g in cleaned.split(",") if g.strip()]
    return []


def claims_from_apigw_event(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract verified JWT claims injected by API Gateway HTTP API JWT authorizer."""
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
        if isinstance(claims, dict) and claims:
            return claims
    except (KeyError, TypeError):
        pass
    try:
        claims = event["requestContext"]["authorizer"]["claims"]
        if isinstance(claims, dict) and claims:
            return claims
    except (KeyError, TypeError):
        pass
    return None


def resolve_role_from_claims(claims: Dict[str, Any]) -> str:
    """Resolve logical role ('organization' or 'volunteer') from local or Cognito claims."""
    explicit_role = str(claims.get("role", "")).strip().lower()
    if explicit_role in ("organization", "volunteer"):
        return explicit_role

    groups = parse_cognito_groups(claims)
    org_group = os.environ.get("COGNITO_ORG_GROUP", "organization").strip().lower()
    vol_group = os.environ.get("COGNITO_VOLUNTEER_GROUP", "volunteer").strip().lower()

    if org_group in groups or "organizations" in groups or "admin" in groups:
        return "organization"
    if vol_group in groups or "volunteers" in groups:
        return "volunteer"

    # Backward compatibility for existing Cognito organization staff pool:
    # if a token came from the org Cognito issuer and has no volunteer group,
    # treat as organization ONLY when ALLOW_LEGACY_ORG_POOL is enabled (default true in Lambda).
    if claims.get("iss", "").startswith("https://cognito-idp.") and os.environ.get(
        "ALLOW_LEGACY_ORG_POOL", "true"
    ).lower() == "true":
        return "organization"

    return ""


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def authenticate_request(
    auth_header: Optional[str],
    apigw_claims: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Authenticate an incoming request using either:
    - API Gateway verified Cognito JWT claims (AWS Lambda deployment), OR
    - Local HS256 Bearer JWT token (local Flask / tests).
    """
    if apigw_claims:
        role = resolve_role_from_claims(apigw_claims)
        return {
            "sub": str(apigw_claims.get("sub", "")),
            "email": str(apigw_claims.get("email", "")).strip().lower(),
            "name": str(
                apigw_claims.get("name")
                or apigw_claims.get("cognito:username")
                or apigw_claims.get("email", "")
            ),
            "role": role,
            "volunteerId": apigw_claims.get("custom:volunteer_id") or apigw_claims.get("volunteerId"),
            "phone": apigw_claims.get("phone_number", ""),
            "source": "cognito",
            "rawClaims": apigw_claims,
        }

    token = extract_bearer_token(auth_header)
    if not token:
        raise AuthError("Authentication required. Please sign in.", status_code=401)

    payload = verify_local_token(token)
    role = resolve_role_from_claims(payload)
    return {
        "sub": str(payload.get("sub", "")),
        "email": str(payload.get("email", "")).strip().lower(),
        "name": str(payload.get("name", "")),
        "role": role,
        "volunteerId": payload.get("volunteerId"),
        "phone": str(payload.get("phone", "")),
        "source": "local",
        "rawClaims": payload,
    }


def require_organization(principal: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    if principal.get("role") != "organization":
        return False, "Organization authorization required."
    return True, None
