"""ORM entities. Tenant-owned tables inherit ``TenantMixin`` (``org_id`` indexed, non-null)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (JSON, Boolean, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, TenantMixin, UTCDateTime, utcnow


def _created() -> Mapped[datetime]:
    return mapped_column(UTCDateTime, default=utcnow, nullable=False)


class Organization(IdMixin, Base):
    __tablename__ = "organizations"
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    created_at: Mapped[datetime] = _created()


class User(IdMixin, TenantMixin, Base):
    __tablename__ = "users"
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="member")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = _created()
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class UserSession(Base):
    """Server-side session record so tokens can be revoked (logout, password change)."""
    __tablename__ = "user_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # JWT jti
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(300), nullable=True)


class FileBlob(IdMixin, TenantMixin, Base):
    """Persistent file storage inside the database (used when STORAGE_BACKEND=database)."""
    __tablename__ = "file_blobs"
    key: Mapped[str] = mapped_column(String(200), unique=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class Document(IdMixin, TenantMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (Index("ix_documents_org_hash", "org_id", "sha256"),
                      Index("ix_documents_org_group", "org_id", "group_id"))
    owner_id: Mapped[str] = mapped_column(String(32))
    group_id: Mapped[str] = mapped_column(String(32))         # same logical doc across versions
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    original_name: Mapped[str] = mapped_column(String(200))
    storage_key: Mapped[str] = mapped_column(String(200))
    file_type: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|processing|indexed|failed|superseded
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    knowledge_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    classification_signals: Mapped[Any] = mapped_column(JSON, default=dict)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    injection_flags: Mapped[Any] = mapped_column(JSON, default=list)
    source_date: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)  # date written in the doc
    uploaded_at: Mapped[datetime] = _created()
    indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Chunk(IdMixin, TenantMixin, Base):
    """Chunk text lives in SQL (source inspection, BM25, index rebuilds); vectors live in Qdrant."""
    __tablename__ = "chunks"
    __table_args__ = (Index("ix_chunks_org_doc", "org_id", "document_id"),)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    section: Mapped[str | None] = mapped_column(String(300), nullable=True)
    knowledge_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    char_start: Mapped[int] = mapped_column(Integer, default=0)
    char_end: Mapped[int] = mapped_column(Integer, default=0)


class KnowledgeItem(IdMixin, TenantMixin, Base):
    """Extracted tacit knowledge. ``origin`` separates verbatim facts from AI interpretation."""
    __tablename__ = "knowledge_items"
    document_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(30))  # lesson|mistake|best_practice|troubleshooting|operational|experience
    title: Mapped[str] = mapped_column(String(300))
    statement: Mapped[str] = mapped_column(Text)               # what the knowledge says
    evidence_quote: Mapped[str] = mapped_column(Text, default="")  # verbatim text from the source
    origin: Mapped[str] = mapped_column(String(20), default="extracted")  # extracted|ai_interpretation|contributed
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _created()


class Decision(IdMixin, TenantMixin, Base):
    __tablename__ = "decisions"
    ref: Mapped[str] = mapped_column(String(60), default="")
    title: Mapped[str] = mapped_column(String(300))
    decided_on: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    author: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    context: Mapped[str] = mapped_column(Text, default="")
    problem: Mapped[str] = mapped_column(Text, default="")
    alternatives: Mapped[Any] = mapped_column(JSON, default=list)
    selected_solution: Mapped[str] = mapped_column(Text, default="")
    reasons: Mapped[str] = mapped_column(Text, default="")
    tradeoffs: Mapped[Any] = mapped_column(JSON, default=list)
    consequences: Mapped[str] = mapped_column(Text, default="")
    related_documents: Mapped[Any] = mapped_column(JSON, default=list)
    document_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    origin: Mapped[str] = mapped_column(String(20), default="extracted")  # extracted|manual
    missing_fields: Mapped[Any] = mapped_column(JSON, default=list)  # which ADR fields could not be found
    created_at: Mapped[datetime] = _created()


class KnowledgeGap(IdMixin, TenantMixin, Base):
    __tablename__ = "knowledge_gaps"
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    severity: Mapped[str] = mapped_column(String(10), default="medium")  # low|medium|high
    status: Mapped[str] = mapped_column(String(12), default="open")      # open|resolved|dismissed
    evidence: Mapped[Any] = mapped_column(JSON, default=dict)
    document_ids: Mapped[Any] = mapped_column(JSON, default=list)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")      # de-duplicates re-detections
    detected_by: Mapped[str] = mapped_column(String(20), default="rule")  # rule|llm|query
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = _created()
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    __table_args__ = (UniqueConstraint("org_id", "fingerprint", name="uq_gap_fingerprint"),)


class Entity(IdMixin, TenantMixin, Base):
    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("org_id", "name_key", "type", name="uq_entity"),)
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(30))  # person|team|system|technology|project|process|other
    mention_count: Mapped[int] = mapped_column(Integer, default=1)
    document_ids: Mapped[Any] = mapped_column(JSON, default=list)


class Relationship(IdMixin, TenantMixin, Base):
    __tablename__ = "relationships"
    source_id: Mapped[str] = mapped_column(ForeignKey("entities.id", ondelete="CASCADE"), index=True)
    target_id: Mapped[str] = mapped_column(ForeignKey("entities.id", ondelete="CASCADE"), index=True)
    relation: Mapped[str] = mapped_column(String(80))
    document_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    evidence: Mapped[str] = mapped_column(Text, default="")


class Conversation(IdMixin, TenantMixin, Base):
    __tablename__ = "conversations"
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(200), default="New conversation")
    # Conversation memory: rolling LLM summary of turns that fell out of the context window, how many messages it covers,
    # and the tracked state (topic, user_goal). See app/services/memory.py.
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    summary_upto: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    state: Mapped[Any] = mapped_column(JSON, default=dict, server_default="{}")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Message(IdMixin, TenantMixin, Base):
    __tablename__ = "messages"
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"),
                                                 index=True)
    role: Mapped[str] = mapped_column(String(12))
    content: Mapped[str] = mapped_column(Text)
    meta: Mapped[Any] = mapped_column(JSON, default=dict)  # citations, evidence signals, query type
    created_at: Mapped[datetime] = _created()


class Dataset(IdMixin, TenantMixin, Base):
    """An uploaded tabular dataset (one sheet of a CSV/Excel file)."""
    __tablename__ = "datasets"
    owner_id: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200))
    source_file: Mapped[str] = mapped_column(String(200))
    sheet: Mapped[str | None] = mapped_column(String(120), nullable=True)
    storage_key: Mapped[str] = mapped_column(String(200))  # parquet snapshot in storage
    sha256: Mapped[str] = mapped_column(String(64), default="")
    n_rows: Mapped[int] = mapped_column(Integer, default=0)
    n_cols: Mapped[int] = mapped_column(Integer, default=0)
    columns: Mapped[Any] = mapped_column(JSON, default=list)
    profile: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = _created()


class DBConnection(IdMixin, TenantMixin, Base):
    __tablename__ = "db_connections"
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_conn_name"),)
    name: Mapped[str] = mapped_column(String(120))
    dialect: Mapped[str] = mapped_column(String(20))  # postgresql|mysql|sqlite
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    database: Mapped[str] = mapped_column(String(500))
    username: Mapped[str | None] = mapped_column(String(200), nullable=True)
    password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)  # Fernet token
    allowed_schemas: Mapped[Any] = mapped_column(JSON, default=list)   # empty = default schema only
    allowed_tables: Mapped[Any] = mapped_column(JSON, default=list)    # empty = all tables in allowed schemas
    created_by: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="untested")
    last_tested_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = _created()


class QueryHistory(IdMixin, TenantMixin, Base):
    __tablename__ = "query_history"
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    source_type: Mapped[str] = mapped_column(String(12))  # connection|dataset
    source_id: Mapped[str] = mapped_column(String(32))
    question: Mapped[str] = mapped_column(Text, default="")
    sql: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(12), default="ok")  # ok|rejected|error
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = _created()


class Contribution(IdMixin, TenantMixin, Base):
    """Knowledge contribution workflow: draft -> pending -> approved (ingested) / rejected."""
    __tablename__ = "contributions"
    author_id: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(30), default="lesson")
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="pending")
    reviewer_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = _created()
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class AuditLog(IdMixin, Base):
    __tablename__ = "audit_log"
    org_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    target_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = _created()


class LLMUsage(IdMixin, Base):
    __tablename__ = "llm_usage"
    org_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(120))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    key_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = _created()


class OrgSetting(IdMixin, TenantMixin, Base):
    """Per-organization UI-adjustable settings (provider choice etc.). Never stores secrets."""
    __tablename__ = "org_settings"
    __table_args__ = (UniqueConstraint("org_id", "key", name="uq_org_setting"),)
    key: Mapped[str] = mapped_column(String(80))
    value: Mapped[Any] = mapped_column(JSON, default=dict)
