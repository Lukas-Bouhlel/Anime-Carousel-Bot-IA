"""One-time TikTok OAuth2 + PKCE helper for TIKTOK_ACCESS_TOKEN & TIKTOK_REFRESH_TOKEN.

Usage:
    python scripts/tiktok_auth.py
"""

from __future__ import annotations

import hashlib
import os
import secrets
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import httpx
from dotenv import load_dotenv

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"


def _generate_pkce_pair() -> tuple[str, str]:
    """Return `(code_verifier, code_challenge)` per TikTok Desktop spec (hex SHA-256)."""
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = hashlib.sha256(verifier.encode("ascii")).hexdigest()
    return verifier, challenge


def _extract_code(raw_input: str) -> str:
    """Accept either the raw `code` value or the full redirect URL."""
    cleaned = raw_input.strip()
    if cleaned.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(cleaned).query)
        values = qs.get("code")
        if values:
            return values[0].strip()
    return unquote(cleaned)


def main() -> None:
    load_dotenv()
    client_key = os.getenv("TIKTOK_CLIENT_KEY", "").strip()
    client_secret = os.getenv("TIKTOK_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("TIKTOK_REDIRECT_URI", "http://localhost:8080/callback").strip()

    if not client_key or not client_secret:
        raise SystemExit("Set TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET in .env first.")

    state = secrets.token_urlsafe(16)
    code_verifier, code_challenge = _generate_pkce_pair()
    params = {
        "client_key": client_key,
        "scope": "video.upload",
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    print("\n1) Ouvre cette URL dans ton navigateur et autorise ton app TikTok :\n")
    print(f"{AUTH_URL}?{urlencode(params)}\n")
    raw_input = input(
        "2) Colle ici soit le `code`, soit l'URL complète de redirection : "
    ).strip()
    code = _extract_code(raw_input)
    if not code:
        raise SystemExit("Code vide, abandon.")

    response = httpx.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
        timeout=20.0,
    )
    response.raise_for_status()
    payload = response.json()
    if "access_token" not in payload:
        raise SystemExit(f"Erreur TikTok : {payload}")

    print("\n3) Colle ces deux lignes dans ton .env (ne les partage jamais) :\n")
    print(f"TIKTOK_ACCESS_TOKEN={payload.get('access_token', '')}")
    print(f"TIKTOK_REFRESH_TOKEN={payload.get('refresh_token', '')}")


if __name__ == "__main__":
    main()
