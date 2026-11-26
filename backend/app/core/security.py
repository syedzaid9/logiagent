import hashlib
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional, Union, Any, Dict
import bcrypt
from jose import jwt, JWTError
from app.core.config import settings

_LEGACY_SALT = "logiagent_secure_salt_"
_REVOKED_TOKENS: Dict[str, float] = {}
_REVOKED_LOCK = threading.Lock()

def get_password_hash(password: str) -> str:
    """Hash a password with per-user salted bcrypt."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify bcrypt hashes and allow legacy SHA-256 verification for migration on login."""
    if not plain_password or not hashed_password:
        return False
    if hashed_password.startswith("$2"):
        try:
            return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
        except ValueError:
            return False
    if len(hashed_password) == 64:
        legacy_digest = hashlib.sha256((_LEGACY_SALT + plain_password).encode("utf-8")).hexdigest()
        return secrets.compare_digest(legacy_digest, hashed_password)
    return False

def is_legacy_password_hash(hashed_password: Optional[str]) -> bool:
    return bool(hashed_password and not hashed_password.startswith("$2") and len(hashed_password) == 64)

def generate_activation_token() -> str:
    return secrets.token_urlsafe(32)

def create_access_token(
    subject: Union[str, Any],
    role: str,
    driver_id: Optional[int] = None,
    expires_delta: Optional[timedelta] = None
) -> str:
    now = datetime.utcnow()
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode = {
        "exp": expire,
        "iat": now,
        "jti": str(uuid.uuid4()),
        "sub": str(subject),
        "role": role
    }
    if driver_id:
        to_encode["driver_id"] = driver_id

    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt

def decode_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return payload
    except JWTError:
        return None

def revoke_token_jti(jti: Optional[str], exp_timestamp: Optional[float] = None) -> None:
    """Revoke a JWT token ID until its natural expiration."""
    if not jti:
        return
    now = time.time()
    ttl_expiry = exp_timestamp if (exp_timestamp and exp_timestamp > now) else (now + settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    with _REVOKED_LOCK:
        expired_keys = [k for k, v in _REVOKED_TOKENS.items() if v <= now]
        for k in expired_keys:
            del _REVOKED_TOKENS[k]
        _REVOKED_TOKENS[jti] = ttl_expiry

def is_token_revoked(jti: Optional[str]) -> bool:
    if not jti:
        return False
    now = time.time()
    with _REVOKED_LOCK:
        exp = _REVOKED_TOKENS.get(jti)
        if exp is None:
            return False
        if exp <= now:
            del _REVOKED_TOKENS[jti]
            return False
        return True
