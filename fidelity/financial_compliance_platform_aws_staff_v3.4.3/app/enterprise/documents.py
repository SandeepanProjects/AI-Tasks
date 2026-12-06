"""Multimodal document parsing and provenance-aware chunking.

Optional parsers are loaded lazily. Install the ``multimodal`` extra and system
FFmpeg/Tesseract binaries for full local image/video support. Production OCR can
be injected through OCRProvider (for example an AWS Textract adapter).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Protocol
import asyncio
import io
import logging
import structlog
import re
import subprocess
import tempfile
import time

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ExtractedSegment:
    kind: str                 # text | table | image_ocr | image_understanding | video_transcript | video_scene | video_timeline_summary | video_frame_ocr
    text: str
    page: int | None = None
    timestamp_seconds: float | None = None
    source: str | None = None
    timestamp_end_seconds: float | None = None


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    media_type: str
    sha256: str
    page_count: int
    classification: str
    segments: tuple[ExtractedSegment, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DocumentChunk:
    chunk_id: str
    text: str
    page: int | None
    section: str | None
    source_hash: str
    start_char: int
    end_char: int


class OCRProvider(Protocol):
    async def extract(self, content: bytes, media_type: str) -> str: ...


class DocumentIntake:
    """Extract readable content from text, HTML, PDF, images and video.

    PDF extraction combines native text, detected tables and embedded-image OCR.
    Images/PDF figures are interpreted with a configured vision provider. Video
    audio is transcribed when faster-whisper is installed, while ordered frames
    are interpreted together in short temporal batches. OCR remains a separate
    extraction channel and is never mislabeled as visual understanding.
    """
    ALLOWED = {
        "text/plain", "text/html", "application/pdf",
        "image/png", "image/jpeg", "image/tiff", "image/bmp",
        "video/mp4", "video/quicktime", "video/x-matroska", "video/webm",
    }
    VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/x-matroska", "video/webm"}
    IMAGE_TYPES = {"image/png", "image/jpeg", "image/tiff", "image/bmp"}

    def __init__(self, *, max_bytes: int = 100_000_000,
                 ocr: OCRProvider | None = None, vision=None, video_frame_interval: int = 1):
        self.max_bytes, self.ocr = max_bytes, ocr
        self.vision = vision
        self.video_frame_interval = max(1, video_frame_interval)
        if self.vision is None:
            try:
                from app.enterprise.vision import create_vision_provider
                from app.config import settings
                if settings.vision_provider.lower() == "bedrock" or settings.openai_api_key:
                    self.vision = create_vision_provider()
            except Exception:
                logger.warning("vision_provider_not_configured")

    async def parse(self, content: bytes, filename: str, media_type: str) -> ExtractedDocument:
        started = time.perf_counter()
        if not content or len(content) > self.max_bytes:
            raise ValueError("empty document or size limit exceeded")
        if media_type not in self.ALLOWED:
            raise ValueError(f"unsupported media type: {media_type}")
        digest = sha256(content).hexdigest()
        segments: list[ExtractedSegment] = []
        pages = 1
        logger.info("document_parse_started", file_extension=Path(filename).suffix.lower(),
                    media_type=media_type, bytes=len(content), document_hash=digest[:16])

        try:
            if media_type == "text/plain":
                text = content.decode("utf-8-sig", errors="strict")
                segments.append(ExtractedSegment("text", text))
            elif media_type == "text/html":
                text, html_segments = self._parse_html(content)
                segments.extend(html_segments)
            elif media_type == "application/pdf":
                pages, pdf_segments = await self._parse_pdf(content)
                segments.extend(pdf_segments)
            elif media_type in self.IMAGE_TYPES:
                if not self.vision:
                    raise ValueError("Image interpretation requires a configured vision provider (OPENAI_API_KEY / VISION_MODEL)")
                try:
                    text = await self._extract_image_text(content, media_type)
                except ValueError:
                    if not self.vision:
                        raise
                    logger.warning("image_ocr_unavailable_vision_will_continue", filename=filename)
                    text = ""
                if text.strip():
                    segments.append(ExtractedSegment("image_ocr", text, source=filename))
                if self.vision:
                    visual = await self.vision.describe_image(content, media_type, context=filename)
                    if visual:
                        segments.append(ExtractedSegment("image_understanding", visual, source=filename))
            elif media_type in self.VIDEO_TYPES:
                if not self.vision:
                    raise ValueError("Video scene understanding requires a configured vision provider (OPENAI_API_KEY / VISION_MODEL)")
                segments.extend(await self._parse_video(content, filename))
            text = self._join_segments(segments)
            if not text.strip():
                raise ValueError(
                    "No readable content extracted. For scanned PDFs/images configure OCR; "
                    "for videos install FFmpeg and faster-whisper."
                )
            result = ExtractedDocument(text, media_type, digest, pages,
                                       self.classify(text, filename), tuple(segments))
            logger.info("document_parse_completed", file_extension=Path(filename).suffix.lower(),
                        media_type=media_type, pages=pages, segments=len(segments),
                        characters=len(text),
                        duration_ms=round((time.perf_counter()-started)*1000, 2))
            return result
        except Exception:
            logger.exception("document_parse_failed", file_extension=Path(filename).suffix.lower(),
                             media_type=media_type, document_hash=digest[:16])
            raise

    async def _parse_pdf(self, content: bytes) -> tuple[int, list[ExtractedSegment]]:
        segments: list[ExtractedSegment] = []
        pages = 0
        try:
            import fitz  # PyMuPDF: native text + embedded image extraction
            doc = fitz.open(stream=content, filetype="pdf")
            pages = len(doc)
            for page_index, page in enumerate(doc, start=1):
                table_regions = []
                try:
                    tables = page.find_tables()
                    for table_index, table in enumerate(tables.tables, start=1):
                        rows = table.extract()
                        table_text = self._table_to_text(rows)
                        # PyMuPDF can mistake connected flowchart boxes for a table.
                        # Require at least two rows with multiple populated cells.
                        meaningful_rows = [row for row in (rows or [])
                                            if sum(bool(str(cell or "").strip()) for cell in row) >= 2]
                        if table_text and len(meaningful_rows) >= 2:
                            segments.append(ExtractedSegment(
                                "table", table_text, page=page_index,
                                source=f"page-{page_index}-table-{table_index}"))
                            table_regions.append(table.bbox)
                except Exception as exc:
                    logger.debug("pdf_table_extraction_unavailable",
                                 page=page_index, error_type=type(exc).__name__)

                # Exclude text blocks inside detected table rectangles so table cells
                # are not embedded twice (once as page text and once as a table).
                if table_regions:
                    text_blocks = []
                    for block in page.get_text("blocks"):
                        if len(block) < 5 or not str(block[4]).strip():
                            continue
                        cx, cy = (block[0] + block[2]) / 2, (block[1] + block[3]) / 2
                        if any(x0 <= cx <= x1 and y0 <= cy <= y1
                               for x0, y0, x1, y1 in table_regions):
                            continue
                        text_blocks.append(str(block[4]).strip())
                    page_text = "\n".join(text_blocks).strip()
                else:
                    page_text = page.get_text("text").strip()
                if page_text:
                    segments.append(ExtractedSegment("text", page_text, page=page_index))
                # Charts and flow diagrams are often vector drawings, not embedded
                # raster images. Render pages with meaningful non-table vector artwork.
                try:
                    drawings = page.get_drawings()
                    visual_drawings = []
                    for drawing in drawings:
                        rect = drawing.get("rect")
                        if rect is None:
                            continue
                        cx, cy = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2
                        in_table = any(x0 <= cx <= x1 and y0 <= cy <= y1
                                       for x0, y0, x1, y1 in table_regions)
                        if not in_table:
                            visual_drawings.append(drawing)
                    if len(visual_drawings) >= 2:
                        if not self.vision:
                            raise ValueError("PDF contains vector charts/diagrams but no vision provider is configured")
                        pixmap = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
                        page_image = pixmap.tobytes("png")
                        visual = await self.vision.describe_image(page_image, "image/png",
                            context=f"PDF page {page_index}; vector chart/diagram rendering")
                        if visual:
                            segments.append(ExtractedSegment("image_understanding", visual,
                                page=page_index, source=f"page-{page_index}-vector-render"))
                except ValueError:
                    raise
                except Exception as exc:
                    logger.warning("pdf_vector_visual_analysis_failed", page=page_index,
                                   error_type=type(exc).__name__)
                page_images = page.get_images(full=True)
                if page_images and not self.vision:
                    raise ValueError("PDF contains embedded images but no vision provider is configured; configure OPENAI_API_KEY / VISION_MODEL")
                for image_index, image_info in enumerate(page_images, start=1):
                    xref = image_info[0]
                    try:
                        image_bytes = doc.extract_image(xref).get("image", b"")
                        if image_bytes:
                            image_type = "image/png" if image_bytes.startswith(b"\x89PNG") else "image/jpeg"
                            image_source = f"page-{page_index}-image-{image_index}"
                            try:
                                image_text = await self._extract_image_text(image_bytes, image_type)
                            except ValueError:
                                if not self.vision:
                                    raise
                                logger.warning("pdf_image_ocr_unavailable_vision_will_continue",
                                               page=page_index, image_index=image_index)
                                image_text = ""
                            if image_text.strip():
                                segments.append(ExtractedSegment("image_ocr", image_text, page=page_index, source=image_source))
                            if self.vision:
                                visual = await self.vision.describe_image(image_bytes, image_type, context=f"PDF {image_source}")
                                if visual:
                                    segments.append(ExtractedSegment("image_understanding", visual, page=page_index, source=image_source))
                    except Exception as exc:
                        logger.warning("pdf_embedded_image_ocr_failed",
                                       page=page_index, error_type=type(exc).__name__)
            doc.close()
        except ImportError:
            # Fallback native PDF text extraction; table/image extraction requires PyMuPDF.
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content), strict=True)
            pages = len(reader.pages)
            for index, page in enumerate(reader.pages, start=1):
                value = (page.extract_text() or "").strip()
                if value:
                    segments.append(ExtractedSegment("text", value, page=index))
        except Exception as exc:
            raise ValueError("PDF parsing failed; verify the PDF is valid and not encrypted") from exc

        # Scanned documents often have no text layer. Delegate the original PDF to OCR.
        if not any(s.text.strip() for s in segments) and self.ocr:
            ocr_text = await self.ocr.extract(content, "application/pdf")
            if ocr_text.strip():
                segments.append(ExtractedSegment("text", ocr_text, source="document_ocr"))
        return pages, segments

    async def _extract_image_text(self, content: bytes, media_type: str) -> str:
        if self.ocr:
            try:
                return await self.ocr.extract(content, media_type)
            except Exception:
                logger.exception("configured_image_ocr_failed")
        try:
            from PIL import Image
            import pytesseract
            return await asyncio.to_thread(
                pytesseract.image_to_string, Image.open(io.BytesIO(content)))
        except ImportError as exc:
            raise ValueError(
                "Image OCR requires an injected OCR provider or install Pillow, "
                "pytesseract and the Tesseract system binary"
            ) from exc
        except Exception as exc:
            raise ValueError("Image OCR failed; verify the image format and Tesseract installation") from exc

    @staticmethod
    def _parse_html(content: bytes) -> tuple[str, list[ExtractedSegment]]:
        from html.parser import HTMLParser

        class Extractor(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts, self.tables, self.table_rows = [], [], []
                self.in_table = False
                self.current_row = []
                self.current_cell = []
                self.in_cell = False
            def handle_starttag(self, tag, attrs):
                if tag == "img":
                    alt = dict(attrs).get("alt", "").strip()
                    if alt:
                        self.parts.append(f"Image description (alt text): {alt}")
                if tag == "table":
                    self.in_table = True
                elif tag == "tr" and self.in_table:
                    self.current_row = []
                elif tag in ("td", "th") and self.in_table:
                    self.current_cell, self.in_cell = [], True
            def handle_data(self, data):
                if self.in_cell:
                    self.current_cell.append(data.strip())
                else:
                    self.parts.append(data.strip())
            def handle_endtag(self, tag):
                if tag in ("td", "th") and self.in_cell:
                    self.current_row.append(" ".join(x for x in self.current_cell if x))
                    self.in_cell = False
                elif tag == "tr" and self.in_table and self.current_row:
                    self.table_rows.append(self.current_row)
                elif tag == "table" and self.in_table:
                    self.tables.append(self.table_rows)
                    self.table_rows, self.in_table = [], False
        parser = Extractor()
        parser.feed(content.decode("utf-8", errors="strict"))
        segments = []
        body = " ".join(x for x in parser.parts if x)
        if body:
            segments.append(ExtractedSegment("text", body))
        for i, rows in enumerate(parser.tables, start=1):
            value = DocumentIntake._table_to_text(rows)
            if value:
                segments.append(ExtractedSegment("table", value, source=f"html-table-{i}"))
        return DocumentIntake._join_segments(segments), segments

    @staticmethod
    def _table_to_text(rows) -> str:
        lines = []
        for row in rows or []:
            cells = [re.sub(r"\s+", " ", str(cell or "")).strip() for cell in (row or [])]
            if any(cells):
                lines.append(" | ".join(cells))
        return "\n".join(lines)

    @staticmethod
    def _join_segments(segments: list[ExtractedSegment]) -> str:
        return "\n\n".join(
            f"[{s.kind.upper()}" +
            (f" page={s.page}" if s.page is not None else "") +
            (f" time={s.timestamp_seconds:.2f}-{s.timestamp_end_seconds:.2f}s" if s.timestamp_seconds is not None and s.timestamp_end_seconds is not None else (f" time={s.timestamp_seconds:.2f}s" if s.timestamp_seconds is not None else "")) +
            (f" source={s.source}" if s.source else "") +
            f"]\n{s.text.strip()}"
            for s in segments if s.text and s.text.strip()
        )

    async def _parse_video(self, content: bytes, filename: str) -> list[ExtractedSegment]:
        """Analyse every decoded frame by default, in bounded chronological batches.

        VIDEO_FRAME_MODE=all means no cadence or scene-cut sampling: each decoded
        frame is included in a vision batch. VIDEO_FRAME_MODE=interval is an explicit
        opt-in cost trade-off. A hard frame ceiling fails closed rather than silently
        skipping frames. Audio transcription is kept as a separate timestamped stream.
        """
        segments: list[ExtractedSegment] = []
        video_batch_summaries: list[tuple[float, float, str]] = []
        from app.config import settings
        mode = settings.video_frame_mode.lower()
        if mode not in {"all", "interval"}:
            raise ValueError("VIDEO_FRAME_MODE must be 'all' or 'interval'")
        with tempfile.TemporaryDirectory(prefix="compliance-video-") as tmp:
            source = str(Path(tmp) / (Path(filename).stem + Path(filename).suffix))
            Path(source).write_bytes(content)
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", source],
                    capture_output=True, text=True, check=True, timeout=30)
            except FileNotFoundError as exc:
                raise ValueError("Video parsing requires FFmpeg (ffmpeg and ffprobe) on PATH") from exc
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                raise ValueError("Unable to read video metadata; verify the file and codec") from exc
            duration = float(probe.stdout.strip() or 0)
            if duration <= 0 or duration > settings.max_video_duration_seconds:
                raise ValueError(f"Video duration must be between 1 second and {settings.max_video_duration_seconds} seconds")

            # Extract audio and transcribe it independently from the visual stream.
            try:
                from faster_whisper import WhisperModel
                audio_path = str(Path(tmp) / "audio.wav")
                audio_extract = subprocess.run(
                    ["ffmpeg", "-y", "-i", source, "-vn", "-ac", "1", "-ar", "16000", audio_path],
                    capture_output=True, text=True, timeout=max(60, int(duration * 2)))
                if audio_extract.returncode == 0 and Path(audio_path).exists():
                    model = WhisperModel("base", device="cpu", compute_type="int8")
                    transcript, _ = model.transcribe(audio_path, vad_filter=True)
                    for item in transcript:
                        if item.text.strip():
                            segments.append(ExtractedSegment(
                                "video_transcript", item.text.strip(),
                                timestamp_seconds=float(item.start), source=filename,
                                timestamp_end_seconds=float(item.end)))
                else:
                    logger.info("video_has_no_extractable_audio", filename=filename)
            except ImportError:
                logger.warning("video_transcription_skipped_install_faster_whisper")
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                logger.warning("video_audio_extraction_failed", error_type=type(exc).__name__)

            try:
                import cv2
                capture = cv2.VideoCapture(source)
                if not capture.isOpened():
                    capture.release()
                    raise ValueError("OpenCV could not decode the uploaded video")
                fps = capture.get(cv2.CAP_PROP_FPS) or 1.0
                frame_count_hint = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                if frame_count_hint > settings.max_video_frames and mode == "all":
                    capture.release()
                    raise ValueError(
                        f"Video contains approximately {frame_count_hint} frames; configured ceiling is "
                        f"MAX_VIDEO_FRAMES={settings.max_video_frames}. Increase the ceiling or explicitly "
                        "select VIDEO_FRAME_MODE=interval. No frames were silently dropped.")
                frame_no = 0
                step = 1 if mode == "all" else max(1, int(fps * self.video_frame_interval))
                batch: list[tuple[bytes, float]] = []
                batch_frame_numbers: list[int] = []
                previous_ocr = None

                async def flush_batch():
                    if not batch:
                        return
                    start_ts, end_ts = batch[0][1], batch[-1][1]
                    description = await self.vision.describe_video_clip(
                        batch,
                        context=(f"Video {filename}; chronological frames "
                                 f"{batch_frame_numbers[0]}-{batch_frame_numbers[-1]}; "
                                 f"timestamps {start_ts:.3f}s-{end_ts:.3f}s; "
                                 f"all frames in this interval are supplied in source order."))
                    if description:
                        segments.append(ExtractedSegment(
                            "video_scene", description, timestamp_seconds=start_ts,
                            timestamp_end_seconds=end_ts,
                            source=(f"{filename}#frames={batch_frame_numbers[0]}-"
                                    f"{batch_frame_numbers[-1]}")))
                        video_batch_summaries.append((start_ts, end_ts, description))
                    batch.clear()
                    batch_frame_numbers.clear()

                try:
                    while True:
                        ok, frame = capture.read()
                        if not ok:
                            break
                        position_ms = capture.get(cv2.CAP_PROP_POS_MSEC)
                        timestamp = (position_ms / 1000.0) if position_ms and position_ms > 0 else frame_no / fps
                        if frame_no >= settings.max_video_frames:
                            raise ValueError(
                                f"Decoded video exceeds MAX_VIDEO_FRAMES={settings.max_video_frames}; "
                                "increase the configured ceiling or shorten/re-encode the source. "
                                "Ingestion will not silently truncate the video.")
                        if frame_no % step == 0:
                            ok, encoded = cv2.imencode(
                                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                            if not ok:
                                raise RuntimeError(f"Could not encode video frame {frame_no}")
                            frame_bytes = encoded.tobytes()
                            # OCR is applied to every processed frame in all mode. Repeated
                            # adjacent OCR strings are collapsed to avoid bloating the index.
                            try:
                                import pytesseract
                                frame_text = pytesseract.image_to_string(frame).strip()
                                if frame_text and frame_text != previous_ocr:
                                    segments.append(ExtractedSegment(
                                        "video_frame_ocr", frame_text,
                                        timestamp_seconds=timestamp,
                                        timestamp_end_seconds=timestamp,
                                        source=f"{filename}#frame={frame_no}"))
                                previous_ocr = frame_text
                            except ImportError:
                                pass
                            except Exception as exc:
                                logger.warning("video_frame_ocr_failed", frame=frame_no,
                                               error_type=type(exc).__name__)
                            batch.append((frame_bytes, timestamp))
                            batch_frame_numbers.append(frame_no)
                            if len(batch) >= settings.video_vision_batch_frames:
                                await flush_batch()
                        frame_no += 1
                    await flush_batch()
                finally:
                    capture.release()
                if mode == "all" and frame_count_hint and frame_no != frame_count_hint:
                    raise ValueError(
                        "Could not verify exhaustive video decoding: container metadata reports "
                        f"{frame_count_hint} frames but decoder returned {frame_no}. "
                        "Verify/re-encode the source before indexing it.")
                # Reduce the batch-level scene analyses into a document-level timeline.
                # Original per-batch segments remain searchable with precise timestamps.
                if video_batch_summaries and hasattr(self.vision, "summarize_video_timeline"):
                    timeline = list(video_batch_summaries)
                    while len(timeline) > 40:
                        reduced = []
                        for offset in range(0, len(timeline), 40):
                            group = timeline[offset:offset + 40]
                            summary = await self.vision.summarize_video_timeline(
                                group, context=f"Video {filename}; chronological segment summaries")
                            reduced.append((group[0][0], group[-1][1], summary))
                        timeline = reduced
                    final_summary = await self.vision.summarize_video_timeline(
                        timeline, context=f"Video {filename}; complete chronological timeline")
                    if final_summary.strip():
                        segments.append(ExtractedSegment(
                            "video_timeline_summary", final_summary,
                            timestamp_seconds=0.0, timestamp_end_seconds=duration,
                            source=f"{filename}#full-timeline"))
                logger.info("video_frame_analysis_completed", filename=filename,
                            mode=mode, decoded_frames=frame_no,
                            analysed_frames=(frame_no if mode == "all" else (frame_no + step - 1) // step),
                            vision_batches=len(video_batch_summaries),
                            timeline_summary_created=any(s.kind == "video_timeline_summary" for s in segments))
            except ImportError as exc:
                raise ValueError("Video frame understanding requires opencv-python-headless") from exc
        return segments

    @staticmethod
    def classify(text: str, filename: str = "") -> str:
        sample = (filename + " " + text[:5000]).casefold()
        if any(x in sample for x in ("investment policy", "compliance policy", "regulatory requirement")):
            return "policy"
        if any(x in sample for x in ("portfolio", "holdings", "asset allocation", "ticker")):
            return "portfolio_statement"
        if any(x in sample for x in ("marketing material", "performance claim", "investment recommendation")):
            return "advisory_communication"
        return "unclassified"

    @staticmethod
    def chunk(document: ExtractedDocument, *, chunk_size: int = 1800,
              overlap: int = 250) -> list[DocumentChunk]:
        if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
            raise ValueError("invalid chunk configuration")
        # Chunk segment-by-segment to avoid blending table rows or separate video timestamps.
        chunks: list[DocumentChunk] = []
        offset, index = 0, 0
        for segment in document.segments or (ExtractedSegment("text", document.text),):
            text = segment.text
            start = 0
            while start < len(text):
                end = min(start + chunk_size, len(text))
                if end < len(text):
                    # Prefer row/paragraph/sentence boundaries; keep table rows intact
                    # whenever a single row fits within the target chunk size.
                    candidates = [text.rfind("\n", start, end), text.rfind(". ", start, end), text.rfind("; ", start, end)]
                    boundary = max(candidates)
                    if boundary > start + chunk_size // 2:
                        end = boundary + (1 if text[boundary:boundary+1] in {".", ";"} else 0)
                piece = text[start:end].strip()
                if piece:
                    provenance = f"[{segment.kind.upper()}"
                    if segment.page is not None:
                        provenance += f" page={segment.page}"
                    if segment.timestamp_seconds is not None:
                        provenance += f" time={segment.timestamp_seconds:.2f}s"
                    if segment.source:
                        provenance += f" source={segment.source}"
                    provenance += "]\\n"
                    chunks.append(DocumentChunk(
                        f"{document.sha256[:12]}-{index}", provenance + piece, segment.page,
                        segment.kind, document.sha256, offset + start, offset + end))
                    index += 1
                if end >= len(text):
                    break
                start = max(end - overlap, start + 1)
            offset += len(text) + 2
        return chunks
