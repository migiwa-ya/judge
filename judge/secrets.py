"""Detect common secret patterns in input text."""
import re

SECRET_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----', r'AKIA[0-9A-Z]{16}',
    r'gh[pousr]_[A-Za-z0-9]{36,}', r'sk-[A-Za-z0-9]{20,}',
    r'xox[baprs]-[A-Za-z0-9-]{10,}'))


def suspected_secret(value):
    return any(pattern.search(value) for pattern in SECRET_PATTERNS)
