"""Real-provider E2E: generated PDF chart/table/diagram + generated video -> PG -> retriever.

Run only after `alembic upgrade head`, with PostgreSQL/pgvector, S3-independent parser
support, OpenAI credentials, and a real embedding/vision model configured:
RUN_MULTIMODAL_E2E=1 pytest -m integration -q tests/integration
"""
from __future__ import annotations
import asyncio
import os
import shutil
import subprocess
import uuid
from pathlib import Path
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_MULTIMODAL_E2E") != "1",
                      reason="requires configured real PostgreSQL and vision/embedding providers"),
]

def _draw_table(page, rows, *, x=45, y=70, widths=(160, 150, 130), row_h=32):
    import fitz
    xs = [x]
    for width in widths:
        xs.append(xs[-1] + width)
    for r in range(len(rows) + 1):
        yy = y + r * row_h
        page.draw_line((xs[0], yy), (xs[-1], yy), color=(0, 0, 0), width=0.8)
    for xx in xs:
        page.draw_line((xx, y), (xx, y + len(rows) * row_h), color=(0, 0, 0), width=0.8)
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            page.insert_text((xs[c] + 5, y + r * row_h + 21), str(value), fontsize=9)

def _build_pdf(path: Path):
    import fitz
    doc = fitz.open()
    # Page 1: vector chart with legible labels and values.
    p = doc.new_page()
    p.insert_text((45, 40), "Quarterly equity exposure trend", fontsize=16)
    p.insert_text((45, 65), "Exposure percent", fontsize=10)
    baseline = 450
    for i, (label, value) in enumerate((("Q1", 20), ("Q2", 30), ("Q3", 40))):
        x = 100 + i * 125
        top = baseline - value * 6
        p.draw_rect(fitz.Rect(x, top, x + 55, baseline), color=(0.1, 0.2, 0.7), fill=(0.3, 0.5, 0.8))
        p.insert_text((x + 12, baseline + 20), label)
        p.insert_text((x + 12, top - 8), f"{value}%")
    p.draw_line((65, baseline), (490, baseline), color=(0, 0, 0))

    # Pages 2-3: same compliance table split across pages with repeated header.
    header = ("Asset class", "Policy maximum", "Current exposure")
    p = doc.new_page(); p.insert_text((45, 40), "Policy exposure limits — part 1", fontsize=15)
    _draw_table(p, [header, ("Equity", "40 percent", "32 percent"),
                    ("Fixed income", "60 percent", "48 percent"),
                    ("Alternatives", "15 percent", "12 percent")])
    p = doc.new_page(); p.insert_text((45, 40), "Policy exposure limits — continuation", fontsize=15)
    _draw_table(p, [header, ("Private markets", "10 percent", "8 percent"),
                    ("Single issuer", "5 percent", "3 percent"),
                    ("Cash", "20 percent", "8 percent")])

    # Page 4: vector diagram with explicit directional connectors.
    p = doc.new_page(); p.insert_text((45, 40), "Compliance review workflow", fontsize=16)
    nodes = [(50, 130, "Policy Source"), (220, 130, "Compliance Review"), (405, 130, "Approval")]
    for x, y, label in nodes:
        p.draw_rect(fitz.Rect(x, y, x + 125, y + 55), color=(0, 0, 0), width=1.5)
        p.insert_text((x + 9, y + 31), label, fontsize=10)
    p.draw_line((175, 157), (220, 157), color=(0, 0, 0), width=2)
    p.draw_polyline([(212, 151), (220, 157), (212, 163)], color=(0, 0, 0), width=2)
    p.draw_line((345, 157), (405, 157), color=(0, 0, 0), width=2)
    p.draw_polyline([(397, 151), (405, 157), (397, 163)], color=(0, 0, 0), width=2)
    p.insert_text((50, 235), "Policy Source sends policy data to Compliance Review, then Approval.", fontsize=10)
    doc.save(path); doc.close()

def _build_video(path: Path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required")
    # 2 fps x 4 seconds = 8 frames. All eight must reach the vision model.
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=320x240:rate=2:duration=4",
        "-vf", "drawbox=x=20:y=20:w=100:h=60:color=red@0.8:t=fill",
        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-y", str(path),
    ], check=True)

@pytest.mark.asyncio
async def test_pdf_and_video_are_retrievable_with_page_parent_and_time_provenance(tmp_path):
    from app.config import settings
    from app.db.session import Session
    from app.security.tenant_context import set_tenant_context
    from app.enterprise.documents import DocumentIntake
    from app.retrieval.postgres_hierarchy import PostgresParentChildIngestor
    from app.retrieval.ingestion import get_embedder
    from app.retrieval.strategies import ParentChildVectorRetriever

    if settings.vision_provider.lower() == "openai" and not settings.openai_api_key:
        pytest.skip("Configure OPENAI_API_KEY for the vision provider")
    if settings.embedding_provider.lower() == "openai" and not settings.openai_api_key:
        pytest.skip("Configure OPENAI_API_KEY for the embedding provider")
    pdf_path, video_path = tmp_path / "policy-evidence.pdf", tmp_path / "training.mp4"
    _build_pdf(pdf_path); _build_video(video_path)
    tenant = "e2e-" + uuid.uuid4().hex
    settings.video_frame_mode = "all"
    settings.video_vision_batch_frames = 4
    intake = DocumentIntake()
    real_vision = intake.vision
    if real_vision is None:
        pytest.skip("Configured vision provider is unavailable")
    class CountingVision:
        def __init__(self, delegate):
            self.delegate = delegate
            self.frames_sent = 0
        async def describe_image(self, image, media_type, *, context=""):
            return await self.delegate.describe_image(image, media_type, context=context)
        async def describe_video_clip(self, frames, *, context=""):
            self.frames_sent += len(frames)
            return await self.delegate.describe_video_clip(frames, context=context)
        async def summarize_video_timeline(self, summaries, *, context=""):
            return await self.delegate.summarize_video_timeline(summaries, context=context)
    counting_vision = CountingVision(real_vision)
    intake.vision = counting_vision
    parsed_pdf = await intake.parse(pdf_path.read_bytes(), pdf_path.name, "application/pdf")
    parsed_video = await intake.parse(video_path.read_bytes(), video_path.name, "video/mp4")
    assert counting_vision.frames_sent == 8, "all 8 decoded video frames must reach the vision model"
    assert parsed_pdf.page_count == 4
    assert any(s.kind == "table" and s.page in (2, 3) for s in parsed_pdf.segments)
    assert any(s.kind == "image_understanding" and s.page == 1 for s in parsed_pdf.segments)
    assert any(s.kind == "image_understanding" and s.page == 4 for s in parsed_pdf.segments)
    assert any(s.kind == "video_scene" and s.timestamp_seconds is not None for s in parsed_video.segments)

    ingestor = PostgresParentChildIngestor()
    async with Session() as db:
        async with db.begin():
            await set_tenant_context(db, tenant)
            await ingestor.ingest(db, tenant_id=tenant, logical_document_id="policy-pdf",
                filename=pdf_path.name, object_uri="test://policy-pdf", parsed=parsed_pdf)
            await ingestor.ingest(db, tenant_id=tenant, logical_document_id="training-video",
                filename=video_path.name, object_uri="test://training-video", parsed=parsed_video)

    retriever = ParentChildVectorRetriever(get_embedder())
    async with Session() as db:
        async with db.begin():
            await set_tenant_context(db, tenant)
            chart_hits = await retriever.retrieve(db, tenant,
                "Describe the quarterly equity exposure chart and its rising percentage trend", limit=12)
            table_hits = await retriever.retrieve(db, tenant,
                "What is the policy maximum and current exposure for the equity asset class?", limit=12)
            diagram_hits = await retriever.retrieve(db, tenant,
                "Explain the directional workflow from Policy Source through Compliance Review to Approval", limit=12)
            video_hits = await retriever.retrieve(db, tenant,
                "Describe the chronological visual sequence in the compliance training video", limit=12)

    assert any(hit.page == 1 and hit.parent_text for hit in chart_hits)
    assert any(hit.page in (2, 3) and hit.segment_kind == "table" for hit in table_hits)
    assert any(hit.page == 4 and hit.segment_kind == "image_understanding" for hit in diagram_hits)
    assert any(hit.segment_kind == "video_scene" and hit.timestamp_seconds is not None
               and hit.timestamp_end_seconds is not None and hit.parent_text for hit in video_hits)
