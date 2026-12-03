"""Mask passwords in database URLs before they are printed or logged."""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit, urlunsplit

_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
# Stop at &, #, or whitespace so `password=secret&sslmode=require` keeps sslmode.
_KEYWORD_PASSWORD = re.compile(r"(?i)(\bpassword=)([^&\s#]+)")
# urlsplit treats an unencoded `/` in the password as the start of the path.
# This still masks `scheme://user:p/ss@host` when parts.password is None.
_USERINFO_PASSWORD = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)[^@\s]+@"
)
# ``user:password@host`` with no scheme. The user must start with a letter,
# so ``12:30@venue`` does not match.
_SCHEMELESS_USERINFO = re.compile(
    r"(?P<user>[A-Za-z_][A-Za-z0-9_.%-]*):(?P<password>[^@\s/:]+)@"
)


def mask_database_url(url: str | None) -> str:
    """Replace the password in a database URL with ``***``.

    The scheme, username, host, port, path, and query stay in place, so an
    ``sslmode=verify-full&sslrootcert=...`` query is unchanged. A URL with no
    password is returned unchanged. ``None`` and ``""`` return ``""``.

    A password that contains an unencoded ``/`` is still masked. A ``password=``
    value in the query is masked too, and the rest of the query is kept.
    Percent-encode ``@``, ``:``, ``/``, and ``%`` before putting a password in
    a DSN.

    Args:
        url: A libpq or Redis URL, for example
            ``postgresql://user:secret@host:5432/db?sslmode=verify-full``.

    Returns:
        The same URL with the password replaced by ``***``.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme and parts.password is not None:
        hostname = parts.hostname or ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        username = quote(parts.username or "", safe="")
        netloc = f"{username}:***"
        if hostname:
            netloc = f"{netloc}@{hostname}"
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        masked = urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
        )
    elif parts.scheme:
        masked = _USERINFO_PASSWORD.sub(r"\1***@", url, count=1)
    else:
        masked = url
    return _KEYWORD_PASSWORD.sub(r"\1***", masked)


def _mask_schemeless_userinfo(match: re.Match[str]) -> str:
    """Replace a scheme-less DSN password.

    A digit-only password is a clock or a jersey (``12:30@``, ``player:23@``).
    A letter-only password in front of a dotted host with no port and no
    path is an address (``Alice:bob@example.com``, ``mailto:user@host``).
    """
    password = match.group("password")
    if password.isdigit():
        return match.group(0)
    rest = match.string[match.end() :]
    host_match = re.match(r"[A-Za-z0-9.-]+", rest)
    host = host_match.group(0) if host_match else ""
    tail = rest[len(host) :]
    has_port_or_path = tail.startswith((":", "/"))
    if password.isalpha() and "." in host and not has_port_or_path:
        return match.group(0)
    return f"{match.group('user')}:***@"


def mask_schemeless_userinfo(text: str) -> str:
    """Mask ``user:password@host`` when the text has no URL scheme.

    Clocks, jersey numbers, and ``name:name@host`` addresses are kept.
    A password that is not all digits and not a letter-only mailbox is
    replaced, and the host stays.
    """
    return _SCHEMELESS_USERINFO.sub(_mask_schemeless_userinfo, text)


def redact_scheme_secrets(text: str | None, secrets: tuple[str, ...] = ()) -> str:
    """Mask scheme-URL passwords and ``password=`` only.

    Scheme-less ``user:password@host`` stays. ``str()`` of an output path
    uses this so the opened path and ``str(path)`` still agree for
    ``pass=3``, ``token=abc``, and ``user:pw@host``.

    Args:
        text: Exception or log text. It may contain a full DSN.
        secrets: Extra secret values to replace. Passwords shorter than 4
            characters are ignored here so a one-character password cannot
            blank out the rest of the message. Those short passwords are still
            masked when they appear inside a URL.

    Returns:
        The text with scheme-URL passwords replaced by ``***``.
    """
    if not text:
        return ""

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        suffix = ""
        while raw and raw[-1] in ".,);":
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        return mask_database_url(raw) + suffix

    masked = _KEYWORD_PASSWORD.sub(r"\1***", _URL_IN_TEXT.sub(_replace, text))
    for secret in secrets:
        if secret and secret != "***" and len(secret) >= 4:
            masked = masked.replace(secret, "***")
    return masked


def redact_secrets(text: str | None, secrets: tuple[str, ...] = ()) -> str:
    """Mask URL passwords and known secret strings inside a log message.

    This is :func:`redact_scheme_secrets` plus a scheme-less
    ``user:password@host``. A clock (``12:30@venue``), a jersey
    (``player:23@team``), and an address (``Alice:bob@example.com``) stay.
    ``pass=`` and ``token=`` stay here; recorded commands mask those
    separately. A failed ``--out`` write prints this form so
    ``user:password@host`` does not reach stderr.

    Args:
        text: Exception or log text. It may contain a full DSN.
        secrets: Extra secret values to replace. Same length rule as
            :func:`redact_scheme_secrets`.

    Returns:
        The text with passwords replaced by ``***``.
    """
    if not text:
        return ""
    return mask_schemeless_userinfo(redact_scheme_secrets(text, secrets))
