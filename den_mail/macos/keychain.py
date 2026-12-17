"""Secrets in the macOS login Keychain, with the same functions as ``den_mail.secrets``.

Items are generic passwords under the service ``io.github.felsenuboot.DenMail`` with the
account name the Linux app uses as its ``account`` attribute, so the token, the assistant's
API keys and anything else the app keeps line up one to one. The login Keychain is
unlocked with the user's session, so start-up reads the token without a prompt.
"""

from __future__ import annotations

import logging
import os

import Foundation
import Security

log = logging.getLogger(__name__)

SERVICE = "io.github.felsenuboot.DenMail"


def _query(account: str) -> dict:
    return {
        Security.kSecClass: Security.kSecClassGenericPassword,
        Security.kSecAttrService: SERVICE,
        Security.kSecAttrAccount: account,
    }


def _lookup(account: str) -> str | None:
    query = {**_query(account), Security.kSecReturnData: True, Security.kSecMatchLimit: Security.kSecMatchLimitOne}
    status, data = Security.SecItemCopyMatching(query, None)
    if status == Security.errSecItemNotFound:
        return None
    if status != 0 or data is None:
        log.warning("keychain lookup failed: OSStatus %s", status)
        return None
    return bytes(data).decode("utf-8")


def _store(account: str, secret: str, label: str) -> bool:
    data = Foundation.NSData.dataWithBytes_length_(secret.encode("utf-8"), len(secret.encode("utf-8")))
    status = Security.SecItemUpdate(_query(account), {Security.kSecValueData: data, Security.kSecAttrLabel: label})
    if status == Security.errSecItemNotFound:
        status, _ = Security.SecItemAdd({**_query(account), Security.kSecValueData: data,
                                         Security.kSecAttrLabel: label}, None)
    if status != 0:
        log.error("keychain store failed: OSStatus %s", status)
        return False
    return True


def _clear(account: str) -> None:
    status = Security.SecItemDelete(_query(account))
    if status not in (0, Security.errSecItemNotFound):
        log.warning("keychain delete failed: OSStatus %s", status)


def load_token(account: str = "default") -> str | None:
    return os.environ.get("DEN_MAIL_TOKEN") or _lookup(account)


def store_token(token: str, account: str = "default") -> bool:
    return _store(account, token, f"Den Mail API token ({account})")


def load_secret(account: str) -> str | None:
    return _lookup(account)


def store_secret(account: str, secret: str, label: str) -> bool:
    return _store(account, secret, label)


def clear_secret(account: str) -> None:
    _clear(account)


def clear_token(account: str = "default") -> None:
    _clear(account)
