"""Credentials for iCloud: Apple ID + app-specific password, kept in the macOS Keychain.

Resolution order for each value: environment variable, then Keychain.
  ICLOUD_USERNAME      Apple ID email (e.g. you@icloud.com)
  ICLOUD_APP_PASSWORD  app-specific password from https://account.apple.com
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import keyring
import keyring.errors

KEYRING_SERVICE = "icloud-mcp"
_USERNAME_KEY = "__username__"


class CredentialsMissing(RuntimeError):
    pass


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str


def _keyring_get(account: str) -> str | None:
    try:
        return keyring.get_password(KEYRING_SERVICE, account)
    except keyring.errors.KeyringError:  # e.g. no backend inside a Linux container
        return None


def load_credentials() -> Credentials:
    username = os.environ.get("ICLOUD_USERNAME") or _keyring_get(_USERNAME_KEY)
    if not username:
        raise CredentialsMissing(
            "No iCloud username configured. Run `icloud-mcp setup` in a terminal, "
            "or set ICLOUD_USERNAME and ICLOUD_APP_PASSWORD."
        )
    password = os.environ.get("ICLOUD_APP_PASSWORD") or _keyring_get(username)
    if not password:
        raise CredentialsMissing(
            f"No app-specific password stored for {username}. Run `icloud-mcp setup` in a terminal."
        )
    return Credentials(username=username, password=password.replace(" ", ""))


def store_credentials(username: str, password: str) -> None:
    keyring.set_password(KEYRING_SERVICE, _USERNAME_KEY, username)
    keyring.set_password(KEYRING_SERVICE, username, password.replace(" ", ""))
