"""Tenant-scoped document identity, versioning and duplicate detection.

A content hash identifies byte-identical uploads. A normalized text hash detects
same-content documents whose container metadata differs. Chunk fingerprints are
deduplicated independently from document provenance.
"""
from __future__ import annotations
from dataclasses import dataclass
from hashlib import sha256
from typing import Iterable
import re
import unicodedata

def _digest(value: bytes | str) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return sha256(value).hexdigest()

def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", text).strip()

@dataclass(frozen=True)
class DocumentIdentity:
    tenant_id: str
    document_id: str
    raw_sha256: str
    normalized_sha256: str
    version: int
    is_exact_duplicate: bool
    is_content_duplicate: bool
    canonical_document_id: str | None = None

@dataclass
class _SeenDocument:
    document_id: str
    raw_sha256: str
    normalized_sha256: str
    version: int

class DocumentIdentityRegistry:
    """In-memory reference implementation; production persistence is PostgreSQL.

    Exact duplicate: same original bytes. Content duplicate: same normalized
    extracted text. New content for the same logical document_id creates a version.
    """
    def __init__(self):
        self._by_tenant: dict[str, list[_SeenDocument]] = {}

    def register(self, tenant_id: str, document_id: str, raw: bytes, extracted_text: str) -> DocumentIdentity:
        if not tenant_id or not document_id:
            raise ValueError("tenant_id and document_id are required")
        rows = self._by_tenant.setdefault(tenant_id, [])
        raw_hash = _digest(raw)
        normalized_hash = _digest(normalize_text(extracted_text))
        exact = next((r for r in rows if r.raw_sha256 == raw_hash), None)
        content = next((r for r in rows if r.normalized_sha256 == normalized_hash), None)
        same_logical = [r for r in rows if r.document_id == document_id]
        if exact and exact.document_id == document_id:
            return DocumentIdentity(tenant_id, document_id, raw_hash, normalized_hash,
                                    exact.version, True, True, document_id)
        if content and content.document_id == document_id:
            return DocumentIdentity(tenant_id, document_id, raw_hash, normalized_hash,
                                    content.version, False, True, document_id)
        # A different logical document with identical content is an alias, not a
        # discarded upload: persist its metadata/provenance while reusing embeddings.
        if exact or content:
            canonical = exact or content
            version = max((r.version for r in same_logical), default=0) + 1
            rows.append(_SeenDocument(document_id, raw_hash, normalized_hash, version))
            return DocumentIdentity(tenant_id, document_id, raw_hash, normalized_hash,
                                    version, bool(exact), True, canonical.document_id)
        version = max((r.version for r in same_logical), default=0) + 1
        rows.append(_SeenDocument(document_id, raw_hash, normalized_hash, version))
        return DocumentIdentity(tenant_id, document_id, raw_hash, normalized_hash, version, False, False, None)

@dataclass(frozen=True)
class ChunkFingerprint:
    fingerprint: str
    normalized_text: str

class ChunkDeduplicator:
    """Stable content identity; retain a separate provenance link per source chunk."""
    @staticmethod
    def fingerprint(text: str) -> ChunkFingerprint:
        normalized = normalize_text(text)
        if not normalized:
            raise ValueError("empty chunk")
        return ChunkFingerprint(_digest(normalized), normalized)

    @staticmethod
    def unique(chunks: Iterable[str]) -> list[str]:
        seen: set[str] = set()
        result = []
        for chunk in chunks:
            fp = ChunkDeduplicator.fingerprint(chunk)
            if fp.fingerprint not in seen:
                seen.add(fp.fingerprint)
                result.append(chunk)
        return result
