"""Validate relative paths in set sources."""

import re


SECRET_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"(^|/)\.env(\..*)?$",
    r"(^|/)\.?(secret|secrets|credential|credentials)(/|\.|$)",
    r"(^|/)\.(aws|ssh|gnupg)/",
    r"(^|/)\.netrc$",
    r"(^|/)\.htpasswd$",
    r"(^|/)id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$",
    r"\.(pem|key|p12|pfx|jks|keystore|kdbx)$",
    r"(^|/)service[-_]?account.*\.json$",
))


def invalid_path_reason(path):
    """Return a stable reason for an unsafe repository-relative path."""
    if not isinstance(path, str) or not path.strip():
        return "empty"
    if path.startswith("/"):
        return "absolute"
    if path.endswith("/"):
        return "trailing-slash"
    if any(part == "" for part in path.split("/")):
        return "empty-component"
    if any(part in (".", "..") for part in path.split("/")):
        return "dot-component"
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return "control-character"
    return None


def is_secret(path):
    return any(pattern.search(path) for pattern in SECRET_PATTERNS)
