"""Deterministic secret and PII redaction prior to database persistence."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field


@dataclass
class RedactionResult:
    """Output of redacting a text payload."""

    text: str
    redacted_counts: dict[str, int] = field(default_factory=dict)

    @property
    def total_redactions(self) -> int:
        """Total number of redacted spans."""
        return sum(self.redacted_counts.values())


_PLACEHOLDER_RE = re.compile(
    r"^(?:\[REDACTED:[^\]]+\]|<[^>]+>|\*{3,}|your[_-].*|example[_-]?.*|changeme|dummy|placeholder)$",
    re.IGNORECASE,
)

# Pure hex strings (e.g. 7-64 char git commit SHAs) are NOT secrets on their own.
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

_PATTERN_RULES: list[tuple[str, re.Pattern[str], str | None]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (
        "API_KEY",
        re.compile(r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,})\b"),
        "[REDACTED:API_KEY]",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        "[REDACTED:GITHUB_TOKEN]",
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_ACCESS_KEY]",
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "[REDACTED:GOOGLE_API_KEY]",
    ),
    (
        "SLACK_TOKEN",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        "[REDACTED:SLACK_TOKEN]",
    ),
    (
        "PYPI_TOKEN",
        re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED:PYPI_TOKEN]",
    ),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        "DB_URI",
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^:@/\s]+):([^@/\s]+)@([^\s]+)"),
        None,  # Custom replacement preserving scheme & host
    ),
    (
        "AUTH_HEADER",
        re.compile(
            r"(?i)((?:authorization|x-api-key)\s*[:=]\s*(?:bearer|basic|token)?\s*)([^\s\"',;]{8,})"
        ),
        None,  # Preserves header key prefix
    ),
    (
        "PRIVATE_URL",
        re.compile(
            r"https?://(?:"
            r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"192\.168\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r")(?::\d+)?(?:/[^\s\"')>]*)?"
        ),
        "[REDACTED:PRIVATE_URL]",
    ),
    (
        "EMAIL",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED:EMAIL]",
    ),
    (
        "PHONE",
        re.compile(r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\w)"),
        "[REDACTED:PHONE]",
    ),
]

_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api_key|apikey|access_token|refresh_token|"
    r"auth_token|client_secret|private_key|secret_key)\b(\s*[:=]\s*)([\"']?)([^\s\"',;\n]{6,})\3"
)

_HIGH_ENTROPY_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/=_-]{32,}\b")


def _shannon_entropy(value: str) -> float:
    """Compute Shannon entropy in bits per character."""
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


class SecretRedactor:
    """Deterministic redactor for secrets, tokens, private URLs, and PII."""

    def __init__(self, enabled: bool = True, allowlist: list[str] | None = None) -> None:
        self.enabled = enabled
        self.allowlist = set(allowlist or [])

    def _is_allowed(self, token: str) -> bool:
        if token in self.allowlist:
            return True
        if _PLACEHOLDER_RE.match(token):
            return True
        return False

    def redact(self, text: str | None) -> RedactionResult:
        """Redact sensitive values from text and return counts by category."""
        if not text or not self.enabled:
            return RedactionResult(text=text or "")

        counts: dict[str, int] = {}
        current = text

        def _bump(category: str) -> None:
            counts[category] = counts.get(category, 0) + 1

        for category, pattern, replacement in _PATTERN_RULES:
            if category == "DB_URI":

                def _replace_uri(match: re.Match[str], cat: str = category) -> str:
                    full = match.group(0)
                    if self._is_allowed(full):
                        return full
                    _bump(cat)
                    return f"{match.group(1)}[REDACTED:CREDENTIALS]@{match.group(4)}"

                current = pattern.sub(_replace_uri, current)
            elif category == "AUTH_HEADER":

                def _replace_auth(match: re.Match[str], cat: str = category) -> str:
                    val = match.group(2)
                    if self._is_allowed(val):
                        return match.group(0)
                    _bump(cat)
                    return f"{match.group(1)}[REDACTED:AUTH_TOKEN]"

                current = pattern.sub(_replace_auth, current)
            else:
                assert replacement is not None

                def _replace_simple(
                    match: re.Match[str], cat: str = category, repl: str = replacement
                ) -> str:
                    token = match.group(0)
                    if self._is_allowed(token):
                        return token
                    # Preserve GitHub noreply addresses if present in text
                    if cat == "EMAIL" and token.lower().endswith("@users.noreply.github.com"):
                        return token
                    _bump(cat)
                    return repl

                current = pattern.sub(_replace_simple, current)

        def _replace_secret_assign(match: re.Match[str]) -> str:
            key, sep, quote, val = match.groups()
            if self._is_allowed(val):
                return match.group(0)
            _bump("SECRET_ASSIGNMENT")
            return f"{key}{sep}{quote}[REDACTED:SECRET]{quote}"

        current = _SECRET_ASSIGN_RE.sub(_replace_secret_assign, current)

        def _replace_entropy(match: re.Match[str]) -> str:
            token = match.group(0)
            if self._is_allowed(token) or _HEX_SHA_RE.match(token):
                return token
            # Skip normal identifiers or module paths lacking mixed character classes
            has_upper = any(c.isupper() for c in token)
            has_lower = any(c.islower() for c in token)
            has_digit = any(c.isdigit() for c in token)
            if not (has_upper and has_lower and has_digit):
                return token
            if _shannon_entropy(token) >= 4.2:
                _bump("HIGH_ENTROPY_SECRET")
                return "[REDACTED:SECRET]"
            return token

        current = _HIGH_ENTROPY_CANDIDATE_RE.sub(_replace_entropy, current)

        return RedactionResult(text=current, redacted_counts=counts)
