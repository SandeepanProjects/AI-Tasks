import pytest
import asyncio

from app.enterprise.documents import DocumentIntake


def test_html_extracts_text_and_table_rows():
    html = b"""
    <html><body><h1>Investment Policy</h1>
    <p>Maximum exposure is 10 percent.</p>
    <table><tr><th>Asset</th><th>Limit</th></tr>
    <tr><td>Equity</td><td>60%</td></tr></table>
    </body></html>
    """
    parsed = asyncio.run(DocumentIntake().parse(html, "policy.html", "text/html"))
    assert "Maximum exposure" in parsed.text
    assert "Asset | Limit" in parsed.text
    assert "Equity | 60%" in parsed.text
    assert any(segment.kind == "table" for segment in parsed.segments)


def test_plain_text_extraction_and_segment_aware_chunking():
    content = ("Investment policy rules. " * 300).encode()
    parsed = asyncio.run(DocumentIntake().parse(content, "policy.txt", "text/plain"))
    chunks = DocumentIntake.chunk(parsed, chunk_size=500, overlap=50)
    assert chunks
    assert all(chunk.source_hash == parsed.sha256 for chunk in chunks)
    assert all(chunk.section == "text" for chunk in chunks)
    assert all(chunk.text.startswith("[TEXT]") for chunk in chunks)


def test_unsupported_media_type_is_rejected():
    async def run():
        with pytest.raises(ValueError, match="unsupported media type"):
            await DocumentIntake().parse(b"abc", "x.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    asyncio.run(run())


def test_pdf_table_extraction_keeps_cells_structured():
    fitz = pytest.importorskip("fitz")
    document = fitz.open()
    page = document.new_page()
    x0, y0, cell_w, cell_h = 50, 50, 180, 35
    for row in range(4):
        page.draw_line((x0, y0 + row * cell_h), (x0 + 2 * cell_w, y0 + row * cell_h))
    for col in range(3):
        page.draw_line((x0 + col * cell_w, y0), (x0 + col * cell_w, y0 + 3 * cell_h))
    for row, values in enumerate((("Asset", "Limit"), ("Equity", "60%"), ("Debt", "40%"))):
        for col, value in enumerate(values):
            page.insert_text((x0 + col * cell_w + 5, y0 + row * cell_h + 22), value)
    content = document.tobytes()
    document.close()

    parsed = asyncio.run(DocumentIntake().parse(content, "limits.pdf", "application/pdf"))
    table_segments = [segment for segment in parsed.segments if segment.kind == "table"]
    assert parsed.page_count == 1
    assert table_segments
    assert "Equity | 60%" in table_segments[0].text


def test_image_ocr_uses_injected_provider():
    class FakeOCR:
        async def extract(self, content, media_type):
            assert media_type == "image/png"
            return "Detected policy heading and 10 percent limit"

    class FakeVision:
        async def describe_image(self, content, media_type, *, context=""):
            assert media_type == "image/png"
            return "Chart description: exposure rises from 10% to 20%; x-axis is quarter."

    parsed = asyncio.run(
        DocumentIntake(ocr=FakeOCR(), vision=FakeVision()).parse(
            b"fake-image-bytes", "scan.png", "image/png")
    )
    assert "10 percent limit" in parsed.text
    assert any(s.kind == "image_ocr" for s in parsed.segments)
    assert any(s.kind == "image_understanding" for s in parsed.segments)
    assert "x-axis" in parsed.text


def test_image_requires_vision_provider_for_semantic_interpretation():
    async def run():
        with pytest.raises(ValueError, match="vision provider"):
            await DocumentIntake(ocr=type("OCR", (), {"extract": lambda *a: asyncio.sleep(0, result="text")})()).parse(
                b"fake-image-bytes", "chart.png", "image/png")
    asyncio.run(run())


def test_pdf_vector_diagram_is_rendered_for_vision_interpretation():
    fitz = pytest.importorskip("fitz")
    document = fitz.open()
    page = document.new_page()
    # Vector-only flow diagram: no raster image xrefs.
    page.draw_rect(fitz.Rect(50, 50, 160, 100))
    page.draw_rect(fitz.Rect(250, 50, 360, 100))
    page.draw_line((160, 75), (250, 75), color=(0, 0, 0), width=2)
    page.insert_text((70, 80), "Input")
    page.insert_text((270, 80), "Review")
    content = document.tobytes()
    document.close()

    class FakeVision:
        async def describe_image(self, image, media_type, *, context=""):
            assert media_type == "image/png"
            assert "page 1" in context
            return "Diagram relationship: Input flows to Review."

    parsed = asyncio.run(DocumentIntake(vision=FakeVision()).parse(
        content, "flow.pdf", "application/pdf"))
    assert any(s.kind == "image_understanding" and "Input flows to Review" in s.text
               for s in parsed.segments)
