"""Parent-child chunking with deterministic IDs and provenance offsets."""
from __future__ import annotations
from dataclasses import dataclass
from hashlib import sha256
import re
from app.retrieval.document_lifecycle import normalize_text

@dataclass(frozen=True)
class ParentChunk:
    parent_id: str
    document_id: str
    document_version: int
    text: str
    start_char: int
    end_char: int

@dataclass(frozen=True)
class ChildChunk:
    child_id: str
    parent_id: str
    document_id: str
    document_version: int
    text: str
    start_char: int
    end_char: int
    content_fingerprint: str
    source_text: str | None = None

@dataclass(frozen=True)
class HierarchicalChunks:
    parents: tuple[ParentChunk, ...]
    children: tuple[ChildChunk, ...]

class ParentChildChunker:
    def __init__(self, parent_size: int = 2400, parent_overlap: int = 200,
                 child_size: int = 600, child_overlap: int = 80):
        if min(parent_size, child_size) <= 0 or min(parent_overlap, child_overlap) < 0:
            raise ValueError("chunk sizes must be positive and overlaps non-negative")
        if parent_overlap >= parent_size or child_overlap >= child_size or child_size > parent_size:
            raise ValueError("invalid parent/child size and overlap configuration")
        self.parent_size, self.parent_overlap = parent_size, parent_overlap
        self.child_size, self.child_overlap = child_size, child_overlap

    @staticmethod
    def _windows(text: str, size: int, overlap: int):
        start = 0
        while start < len(text):
            end = min(start + size, len(text))
            if end < len(text):
                boundary = max(text.rfind("\n", start, end), text.rfind(". ", start, end))
                if boundary > start + size // 2:
                    end = boundary + (1 if text[boundary:boundary+1] == "." else 0)
            if end <= start:
                end = min(start + size, len(text))
            yield start, end, text[start:end].strip()
            if end >= len(text):
                break
            start = max(end - overlap, start + 1)

    def split(self, text: str, document_id: str, version: int = 1) -> HierarchicalChunks:
        if not text.strip():
            raise ValueError("document text is empty")
        parents, children = [], []
        doc_key = sha256(f"{document_id}:{version}".encode()).hexdigest()[:12]
        for pidx, (ps, pe, ptext) in enumerate(self._windows(text, self.parent_size, self.parent_overlap)):
            if not ptext:
                continue
            parent_id = f"{doc_key}:p:{pidx}"
            parents.append(ParentChunk(parent_id, document_id, version, ptext, ps, pe))
            for cidx, (rel_s, rel_e, ctext) in enumerate(self._windows(ptext, self.child_size, self.child_overlap)):
                if not ctext:
                    continue
                start, end = ps + rel_s, ps + rel_e
                fp = sha256(normalize_text(ctext).encode()).hexdigest()
                children.append(ChildChunk(f"{parent_id}:c:{cidx}", parent_id, document_id,
                                            version, ctext, start, end, fp, ctext))
        return HierarchicalChunks(tuple(parents), tuple(children))

def expand_child_hits(child_hits, parent_lookup, max_parents: int = 5):
    """Expand child-level hits to unique parent context, preserving hit order."""
    result, seen = [], set()
    for hit in child_hits:
        parent_id = hit.parent_id if hasattr(hit, "parent_id") else hit["parent_id"]
        if parent_id in seen:
            continue
        seen.add(parent_id)
        parent = parent_lookup(parent_id)
        if parent is not None:
            result.append(parent)
        if len(result) >= max_parents:
            break
    return result
