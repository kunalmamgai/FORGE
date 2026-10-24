"""SQLModel database schema for Forge's engineering evidence graph."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def new_id() -> str:
    """Generate a compact 12-character hex ID."""
    return uuid.uuid4().hex[:12]


class MemoryType(StrEnum):
    COMMIT = "commit"
    PR = "pr"
    BUG = "bug"
    DECISION = "decision"
    LEARNING = "learning"
    DSA_ATTEMPT = "dsa_attempt"
    INTERVIEW_NOTE = "interview_note"
    PROJECT_UPDATE = "project_update"


class SourceType(StrEnum):
    CLI = "cli"
    GIT = "git"
    GITHUB = "github"
    MARKDOWN = "markdown"
    BROWSER = "browser"
    MOBILE = "mobile"
    MCP = "mcp"


class MemoryStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    ARCHIVED = "archived"


class Visibility(StrEnum):
    SHAREABLE = "shareable"
    PRIVATE = "private"
    SENSITIVE = "sensitive"
