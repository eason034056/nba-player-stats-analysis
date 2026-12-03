"""Mask passwords in database URLs before they are printed or logged."""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit, urlunsplit

_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
# Stop at &, #, or whitespace so `password=secret&sslmode=require` keeps sslmode.
# Longer keys are listed first so `password=` is not read as `pass=`.
_KEYWORD_PASSWORD = re.compile(
    r"(?i)(\b(?:password|passwd|pwd|pass|token|api_key|api-key)=)([^&\s#]+)"
)
# urlsplit treats an unencoded `/` in the password as the start of the path.
# This still masks `scheme://user:p/ss@host` when parts.password is None.
_USERINFO_PASSWORD = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)[^@\s]+@"
)
# `user:password@host` with no scheme. The password stops before `/` so a
# path after the host is kept.
_SCHEMELESS_USERINFO = re.compile(r"([A-Za-z0-9._%+-]+):([^@\s/]+)@")


def mask_database_url(url: str | None) -> str:
    """Replace the password in a database URL with ``***``.

    The scheme, username, host, port, path, and query stay in place, so an
    ``sslmode=verify-full&sslrootcert=...`` query is unchanged. A URL with no
    password is returned unchanged. ``None`` and ``""`` return ``""``.

    A password that contains an unencoded ``/`` is still masked. A
    ``password=``, ``pwd=``, ``pass=``, ``passwd=``, ``token=``, or
    ``api_key=`` value in the query is masked too, and the rest of the query
    is kept. Matching is case-insensitive.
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


def redact_secrets(text: str | None, secrets: tuple[str, ...] = ()) -> str:
    """Mask URL passwords and known secret strings inside a log message.

    Args:
        text: Exception or log text. It may contain a full DSN.
        secrets: Extra secret values to replace. Passwords shorter than 4
            characters are ignored here so a one-character password cannot
            blank out the rest of the message. Those short passwords are still
            masked when they appear inside a URL.

    Returns:
        The text with passwords replaced by ``***``. A scheme-less
        ``user:password@host`` is masked the same way as a URL. ``pwd=``,
        ``pass=``, ``passwd=``, ``token=``, and ``api_key=`` are masked
        case-insensitively, along with ``password=``.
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

    masked = _URL_IN_TEXT.sub(_replace, text)
    masked = _SCHEMELESS_USERINFO.sub(r"\1:***@", masked)
    masked = _KEYWORD_PASSWORD.sub(r"\1***", masked)
    for secret in secrets:
        if secret and secret != "***" and len(secret) >= 4:
            masked = masked.replace(secret, "***")
    return masked
