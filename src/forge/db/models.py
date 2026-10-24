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


class Outcome(StrEnum):
    SOLVED = "solved"
    ONGOING = "ongoing"
    FAILED = "failed"
    ABANDONED = "abandoned"
    LEARNED = "learned"
    UNKNOWN = "unknown"


class ArtifactKind(StrEnum):
    REPO = "repo"
    COMMIT = "commit"
    PULL_REQUEST = "pull_request"
    ISSUE = "issue"
    FILE = "file"
    URL = "url"
    NOTE = "note"


class EntityKind(StrEnum):
    PERSON = "person"
    PROJECT = "project"
    TECHNOLOGY = "technology"
    SKILL = "skill"
    CONCEPT = "concept"
    COMPANY = "company"
    INTERVIEW_QUESTION = "interview_question"


class EntityRelation(StrEnum):
    USED = "used"
    FIXED = "fixed"
    LEARNED = "learned"
    FAILED_AT = "failed_at"
    REVIEWED = "reviewed"
    CONTRIBUTED_TO = "contributed_to"
    BLOCKED_BY = "blocked_by"


class EntityLinkStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
