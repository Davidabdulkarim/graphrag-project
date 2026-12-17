"""Trusted graph publication contracts. Metadata alone grants no business access."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from neo4j import Session


@dataclass(frozen=True, slots=True, repr=False)
class ReaderResource:
    """The trusted provider attests the generation of the opened read-only session."""

    generation: UUID
    session: Session


class PublicationState(StrEnum):
    BUILDING = "building"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    PUBLISHED = "published"
    FAILED = "failed"
    RETIRED = "retired"


class PublicationError(ValueError):
    """Public failure shared by invalid metadata and unavailable publications."""

    def __init__(self) -> None:
        super().__init__("No eligible graph publication.")


def _token(value: str) -> None:
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
        raise PublicationError()


def _utc(value: datetime) -> datetime:
    if type(value) is datetime and value.tzinfo is not None:
        try:
            if value.utcoffset() is not None:
                return value.astimezone(UTC)
        except (OverflowError, TypeError, ValueError):
            pass
    raise PublicationError()


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Publication:
    """One controller snapshot. Target IDs are opaque registry keys, never connection strings."""

    publication_id: UUID
    namespace: str
    target_id: str
    schema_version: str
    input_sha256: str
    reference_date: date
    observed_at: datetime
    valid_until: datetime
    state: PublicationState
    verified_at: datetime | None = None
    published_at: datetime | None = None

    def __post_init__(self) -> None:
        if type(self.publication_id) is not UUID or not self.publication_id.int:
            raise PublicationError()
        for token in (self.namespace, self.target_id, self.schema_version):
            _token(token)
        if type(self.input_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", self.input_sha256):
            raise PublicationError()
        if type(self.reference_date) is not date or type(self.state) is not PublicationState:
            raise PublicationError()

        activated = self.state in (PublicationState.PUBLISHED, PublicationState.RETIRED)
        verified = activated or self.state is PublicationState.VERIFIED
        if activated != (self.published_at is not None) or verified != (self.verified_at is not None):
            raise PublicationError()
        # A verified candidate may have finished too late to activate.
        observed, expiry = _utc(self.observed_at), _utc(self.valid_until)
        if observed >= expiry:
            raise PublicationError()
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "valid_until", expiry)
        if self.verified_at is not None:
            verification = _utc(self.verified_at)
            if verification < observed:
                raise PublicationError()
            object.__setattr__(self, "verified_at", verification)
            if self.published_at is not None:
                activation = _utc(self.published_at)
                if not verification <= activation < expiry:
                    raise PublicationError()
                object.__setattr__(self, "published_at", activation)


class PublicationSource(Protocol):
    def current(self) -> Publication | None:
        """Read the authoritative active binding. Return None if it cannot be established."""
        ...


def require_publication(
    source: PublicationSource, *, namespace: str, schema_version: str,
    clock: Callable[[], datetime], pinned: Publication | None = None,
) -> Publication:
    """Select or recheck an immutable publication using integration-owned expectations."""
    _token(namespace)
    _token(schema_version)
    try:
        if pinned is not None:
            if type(pinned) is not Publication:
                raise PublicationError()
            pinned = replace(pinned)
        snapshot = source.current()
        if type(snapshot) is not Publication:
            raise PublicationError()
        # Revalidate at the source boundary and detach the pin from adapter-owned state.
        current = replace(snapshot)
        # A lookup may outlast the remaining business-data freshness window.
        now = _utc(clock())
    except Exception:
        pass
    else:
        if (
            current.state is PublicationState.PUBLISHED
            and current.namespace == namespace
            and current.schema_version == schema_version
            and current.published_at is not None
            and current.published_at <= now < current.valid_until
            and (pinned is None or current == pinned)
        ):
            return current
    # Do not retain source or clock exceptions in the public exception chain.
    raise PublicationError()
