"""Secrets in the macOS login Keychain, with the same functions as ``den_mail.secrets``.

Items are generic passwords under the service ``io.github.felsenuboot.DenMail`` with the
account name the Linux app uses as its ``account`` attribute, so the token, the assistant's
API keys and anything else the app keeps line up one to one. The login Keychain is
unlocked with the user's session, so start-up reads the token without a prompt.

Den Mail.app does not touch the Keychain itself: the Keychain admits code without an
Apple-issued certificate by the hash of that code, which changes with every build of the
app, so every rebuild asked for the login password again. The bundle carries a small helper
instead, `Den Mail Keychain` (packaging/macos/keychain-helper.c), whose hash stays from one
build to the next; this module runs it for each lookup, store and delete. Started from a
checkout, where there is no helper, the module calls the Keychain directly.
"""

from __future__ import annotations

import logging
import os
import subprocess  # nosec B404 - runs the helper inside this app's own bundle, without a shell
from pathlib import Path

log = logging.getLogger(__name__)

SERVICE = "io.github.felsenuboot.DenMail"
HELPER_NAME = "Den Mail Keychain"


def _helper() -> str | None:
    """The helper's path in Den Mail.app, or None when running from a checkout."""
    resources = os.environ.get("DEN_MAIL_BUNDLE")
    if not resources:
        return None
    path = Path(resources).parent / "MacOS" / HELPER_NAME
    return str(path) if os.access(path, os.X_OK) else None


def _run(*args: str, secret: str | None = None) -> subprocess.CompletedProcess | None:
    """Run the helper; None when there is none (the caller then calls the Keychain itself)."""
    helper = _helper()
    if helper is None:
        return None
    # No timeout: the Keychain may be waiting for the user to answer its dialog.
    return subprocess.run([helper, *args], input=(secret or "").encode("utf-8"),  # nosec B603
                          capture_output=True, check=False)


def _failed(what: str, result: subprocess.CompletedProcess) -> None:
    log.warning("keychain %s failed (helper exit %s): %s", what, result.returncode,
                result.stderr.decode("utf-8", "replace").strip())


def _query(account: str) -> dict:
    import Security

    return {
        Security.kSecClass: Security.kSecClassGenericPassword,
        Security.kSecAttrService: SERVICE,
        Security.kSecAttrAccount: account,
    }


def _lookup(account: str) -> str | None:
    result = _run("get", account)
    if result is not None:
        if result.returncode == 0:
            return result.stdout.decode("utf-8")
        if result.returncode != 1:          # 1: no such item
            _failed("lookup", result)
        return None
    import Security

    query = {**_query(account), Security.kSecReturnData: True, Security.kSecMatchLimit: Security.kSecMatchLimitOne}
    status, data = Security.SecItemCopyMatching(query, None)
    if status == Security.errSecItemNotFound:
        return None
    if status != 0 or data is None:
        log.warning("keychain lookup failed: OSStatus %s", status)
        return None
    return bytes(data).decode("utf-8")


def _store(account: str, secret: str, label: str) -> bool:
    result = _run("set", account, label, secret=secret)
    if result is not None:
        if result.returncode != 0:
            _failed("store", result)
        return result.returncode == 0
    import Foundation
    import Security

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
    result = _run("delete", account)
    if result is not None:
        if result.returncode != 0:
            _failed("delete", result)
        return
    import Security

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
