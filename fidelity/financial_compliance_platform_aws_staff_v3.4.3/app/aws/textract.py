"""Textract asynchronous PDF OCR adapter for documents already uploaded to S3."""
from __future__ import annotations
import asyncio
import time
from app.aws.clients import client
from app.config import settings


class TextractS3OCRProvider:
    async def extract_s3(self, bucket: str, key: str) -> str:
        textract = client("textract")
        started = await asyncio.to_thread(textract.start_document_text_detection,
            DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}})
        job_id = started["JobId"]
        deadline = time.monotonic() + settings.aws_textract_max_wait_seconds
        next_token = None
        lines: list[str] = []
        while time.monotonic() < deadline:
            kwargs = {"JobId": job_id}
            if next_token:
                kwargs["NextToken"] = next_token
            result = await asyncio.to_thread(textract.get_document_text_detection, **kwargs)
            status = result.get("JobStatus")
            if status == "FAILED":
                raise RuntimeError("Textract document text detection failed")
            if status == "IN_PROGRESS":
                await asyncio.sleep(settings.aws_textract_poll_seconds)
                continue
            lines.extend(block.get("Text", "") for block in result.get("Blocks", [])
                         if block.get("BlockType") == "LINE" and block.get("Text"))
            next_token = result.get("NextToken")
            if not next_token:
                return "\n".join(lines)
        raise TimeoutError("Textract job exceeded AWS_TEXTRACT_MAX_WAIT_SECONDS")


    async def extract_image(self, content: bytes, media_type: str = "image/png") -> str:
        """OCR an image with Textract; normalize BMP/TIFF to PNG for the sync API."""
        if not content:
            raise ValueError("empty image")
        payload = content
        if media_type not in {"image/jpeg", "image/png"}:
            try:
                from PIL import Image
                import io
                image = Image.open(io.BytesIO(content))
                image.seek(0)
                output = io.BytesIO()
                image.convert("RGB").save(output, format="PNG")
                payload = output.getvalue()
            except Exception as exc:
                raise ValueError("Unable to convert BMP/TIFF image for Textract OCR") from exc
        if len(payload) > 10_000_000:
            raise ValueError("Textract synchronous image OCR supports images up to 10 MB")
        result = await asyncio.to_thread(
            client("textract").detect_document_text, Document={"Bytes": payload}
        )
        return "\n".join(
            block.get("Text", "") for block in result.get("Blocks", [])
            if block.get("BlockType") == "LINE" and block.get("Text")
        )
