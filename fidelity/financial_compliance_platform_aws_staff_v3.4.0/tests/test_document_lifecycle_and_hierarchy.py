from app.retrieval.document_lifecycle import DocumentIdentityRegistry, ChunkDeduplicator
from app.retrieval.hierarchical_chunking import ParentChildChunker, expand_child_hits

def test_tenant_scoped_exact_and_content_duplicate_detection():
    registry = DocumentIdentityRegistry()
    first = registry.register("tenant-a", "policy-1", b"raw-one", "Policy   says no guarantee.")
    exact = registry.register("tenant-a", "policy-2", b"raw-one", "Policy   says no guarantee.")
    content = registry.register("tenant-a", "policy-3", b"raw-two", "Policy says no guarantee.")
    other_tenant = registry.register("tenant-b", "policy-1", b"raw-one", "Policy says no guarantee.")
    assert first.version == 1 and not first.is_content_duplicate
    assert exact.is_exact_duplicate
    assert content.is_content_duplicate
    assert not other_tenant.is_content_duplicate

def test_logical_document_new_content_increments_version():
    registry = DocumentIdentityRegistry()
    one = registry.register("t", "same-logical-id", b"one", "first version")
    two = registry.register("t", "same-logical-id", b"two", "second version")
    assert (one.version, two.version) == (1, 2)

def test_chunk_dedup_normalizes_whitespace_and_case():
    unique = ChunkDeduplicator.unique(["Fees are disclosed.", " FEES  ARE DISCLOSED. ", "Different clause"])
    assert len(unique) == 2

def test_parent_child_chunking_retains_provenance_and_parent_expansion():
    text = ("Section 1. This is a compliance policy clause. " * 120)
    result = ParentChildChunker(parent_size=900, parent_overlap=100, child_size=240, child_overlap=40).split(text, "doc-1", 2)
    assert result.parents and result.children
    assert all(c.parent_id in {p.parent_id for p in result.parents} for c in result.children)
    assert all(text[c.start_char:c.end_char].strip() == c.text for c in result.children)
    class Hit:
        def __init__(self, parent_id): self.parent_id = parent_id
    parents = {p.parent_id: p for p in result.parents}
    expanded = expand_child_hits([Hit(result.children[0].parent_id), Hit(result.children[0].parent_id)],
                                 parents.get, max_parents=5)
    assert len(expanded) == 1


import pytest
from app.retrieval.multi_document_ingestion import MultiDocumentIngestion, IngestionItem

class Extractor:
    async def extract(self, content, filename, media_type):
        if media_type != "text/plain":
            raise ValueError("unsupported media type")
        return content.decode()

class Sink:
    def __init__(self): self.saved = []
    async def persist(self, tenant_id, identity, hierarchy, unique_children):
        self.saved.append((identity, hierarchy, unique_children))
    async def link_duplicate(self, tenant_id, identity):
        self.saved.append(("alias", identity.document_id, identity.canonical_document_id))

@pytest.mark.asyncio
async def test_multi_document_batch_isolates_failures_and_skips_exact_duplicate():
    sink = Sink()
    pipeline = MultiDocumentIngestion(Extractor(), sink)
    items = [
        IngestionItem("one.txt", "text/plain", b"Section A. " * 100, "doc-a"),
        IngestionItem("one-copy.txt", "text/plain", b"Section A. " * 100, "doc-a"),
        IngestionItem("bad.txt", "unsupported", b"ignored", "doc-b"),
    ]
    results = await pipeline.ingest("tenant", items)
    assert [r.status for r in results] == ["ingested", "duplicate_skipped", "failed"]
    assert len(sink.saved) == 1


@pytest.mark.asyncio
async def test_same_content_different_logical_document_links_provenance():
    sink = Sink()
    pipeline = MultiDocumentIngestion(Extractor(), sink)
    items = [
        IngestionItem("policy.txt", "text/plain", b"Same policy text " * 30, "policy-a"),
        IngestionItem("copy.txt", "text/plain", b"Same policy text " * 30, "policy-b"),
    ]
    results = await pipeline.ingest("tenant", items)
    assert [r.status for r in results] == ["ingested", "duplicate_linked"]
    assert sink.saved[-1] == ("alias", "policy-b", "policy-a")
