import logging
import os

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError, PyJWKSetError

log = logging.getLogger(__name__)

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")      # fail fast at import time
JWKS_URL = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json"
ISSUER = f"{SUPABASE_URL}/auth/v1"
AUDIENCE = "authenticated"
ALGORITHMS = ["ES256", "RS256"]                            # explicit list — never taken from the token header

_jwks = PyJWKClient(JWKS_URL, cache_keys=True, timeout=5)
_bearer = HTTPBearer(auto_error=True)

_UNAUTHORIZED = HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})
_UNAVAILABLE = HTTPException(503, "Auth provider unavailable")


def verify_token(token: str) -> str:
    """Return `sub` (user_id). 401 = bad token, 503 = token cannot be verified right now."""
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
    except PyJWKClientConnectionError:          # BEFORE PyJWKClientError — it is a subclass
        log.warning("JWKS unreachable")
        raise _UNAVAILABLE
    except PyJWKSetError:                        # no usable keys (e.g. an HS256-only project)
        log.error("JWKS has no usable keys")
        raise _UNAVAILABLE
    except PyJWKClientError as e:
        log.warning("token rejected (key): %s: %s", type(e).__name__, e)
        raise _UNAUTHORIZED
    except jwt.PyJWTError as e:
        log.warning("token rejected (header): %s: %s", type(e).__name__, e)
        raise _UNAUTHORIZED

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=ALGORITHMS,
            audience=AUDIENCE,
            issuer=ISSUER,
            leeway=30,                       # client/server clock skew (s)
            options={"require": ["exp", "sub", "aud", "iss"]},
        )
    except jwt.PyJWTError as e:
        log.info("token rejected: %s", type(e).__name__)     # type only, never the token
        raise _UNAUTHORIZED
    return claims["sub"]


def get_current_user(
    cred: HTTPAuthorizationCredentials = Depends(_bearer),
) -> str:
    """FastAPI dependency. `def`, NOT `async def` — fetching JWKS is blocking HTTP."""
    return verify_token(cred.credentials)