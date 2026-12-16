from __future__ import annotations

import base64
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from app.core.config import get_settings

KEY_VERSION = 1
TOKEN_PREFIX = f"v{KEY_VERSION}:"
_KDF_SALT = b"funpay-pilot-secret-v1"
_KDF_ITERATIONS = 100_000


class SecurityError(Exception):
    """Базовая ошибка шифрования секретов."""


class SecurityConfigError(SecurityError, ValueError):
    """Не задан или некорректно настроен ключ шифрования."""


class SecretDecryptionError(SecurityError):
    """Токен повреждён, создан другим ключом или имеет неизвестную версию."""


class SecretCipher:
    """Аутентифицированное шифрование секретов через Fernet.

    Ключ Fernet детерминированно выводится из APP_SECRET_KEY через PBKDF2-HMAC-SHA256.
    Каждый вызов encrypt создаёт новый случайный nonce (встроен в токен Fernet).
    Префикс версии ``v1:`` позволяет выполнять ротацию ключей.
    """

    __slots__ = ("_fernet", "_key_version")

    def __init__(self, secret_key: str) -> None:
        if not isinstance(secret_key, str) or not secret_key.strip():
            raise ValueError("APP_SECRET_KEY must be a non-empty string")
        key = base64.urlsafe_b64encode(self._derive_key(secret_key))
        self._fernet = Fernet(key)
        self._key_version = KEY_VERSION

    @staticmethod
    def _derive_key(secret_key: str) -> bytes:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=_KDF_SALT,
            iterations=_KDF_ITERATIONS,
        )
        return kdf.derive(secret_key.encode("utf-8"))

    @property
    def key_version(self) -> int:
        return self._key_version

    def encrypt(self, value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Secret value must be a non-empty string")
        token = self._fernet.encrypt(value.encode("utf-8")).decode("ascii")
        return f"{TOKEN_PREFIX}{token}"

    def decrypt(self, token: str) -> str:
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            raise SecretDecryptionError("Unsupported or malformed secret token")
        raw_token = token[len(TOKEN_PREFIX) :]
        if not raw_token:
            raise SecretDecryptionError("Malformed secret token")
        try:
            plaintext = self._fernet.decrypt(raw_token.encode("ascii"))
            return plaintext.decode("utf-8")
        except (InvalidToken, ValueError, TypeError, UnicodeError) as exc:
            raise SecretDecryptionError(
                "Secret token cannot be decrypted with the configured key"
            ) from exc

    def __repr__(self) -> str:
        return f"SecretCipher(key_version={self._key_version})"


@lru_cache(maxsize=16)
def _cipher_for_secret(secret_key: str) -> SecretCipher:
    return SecretCipher(secret_key)


def _resolve_cipher(secret_key: str | None) -> SecretCipher:
    if secret_key is None:
        secret_key = get_settings().app_secret_key
    if not secret_key or not secret_key.strip():
        raise SecurityConfigError("APP_SECRET_KEY is not configured")
    return _cipher_for_secret(secret_key)


def encrypt_secret(value: str, secret_key: str | None = None) -> str:
    return _resolve_cipher(secret_key).encrypt(value)


def decrypt_secret(token: str, secret_key: str | None = None) -> str:
    return _resolve_cipher(secret_key).decrypt(token)


def encrypt_golden_key(golden_key: str, secret_key: str | None = None) -> str:
    return encrypt_secret(golden_key, secret_key)


def decrypt_golden_key(token: str, secret_key: str | None = None) -> str:
    return decrypt_secret(token, secret_key)


def encrypt_proxy(proxy_url: str, secret_key: str | None = None) -> str:
    return encrypt_secret(proxy_url, secret_key)


def decrypt_proxy(token: str, secret_key: str | None = None) -> str:
    return decrypt_secret(token, secret_key)
