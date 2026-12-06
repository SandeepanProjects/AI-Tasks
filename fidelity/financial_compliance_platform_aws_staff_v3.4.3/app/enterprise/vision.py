"""Vision-model adapter for chart, diagram, image and video-frame understanding.

Uses OpenAI-compatible chat completions with a base64 image payload. The adapter
returns grounded descriptions and explicitly asks the model to distinguish visible
facts from uncertainty. Never use model output as a numeric source of truth without
human/source verification.
"""
from __future__ import annotations
import base64
from openai import AsyncOpenAI
from app.config import settings


def _normalize_image(image: bytes, media_type: str, max_edge: int = 2048) -> tuple[bytes, str]:
    """Normalize/decompress source images to bounded JPEG payloads for vision APIs."""
    import io
    from PIL import Image
    with Image.open(io.BytesIO(image)) as source:
        source = source.convert("RGB")
        source.thumbnail((max_edge, max_edge))
        output = io.BytesIO()
        source.save(output, format="JPEG", quality=88, optimize=True)
        return output.getvalue(), "jpeg"

class VisionProvider:
    async def describe_image(self, image: bytes, media_type: str, *, context: str = "") -> str:
        raise NotImplementedError

    async def describe_video_clip(self, frames: list[tuple[bytes, float]], *, context: str = "") -> str:
        raise NotImplementedError

    async def summarize_video_timeline(self, summaries: list[tuple[float, float, str]], *, context: str = "") -> str:
        raise NotImplementedError

class OpenAIVisionProvider(VisionProvider):
    def __init__(self):
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required for vision interpretation")
        self.client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=60, max_retries=2)
        self.model = settings.vision_model

    async def describe_image(self, image: bytes, media_type: str, *, context: str = "") -> str:
        normalized, fmt = _normalize_image(image, media_type)
        data_url = f"data:image/{fmt};base64,{base64.b64encode(normalized).decode('ascii')}"
        prompt = (
            "Analyze this image for enterprise financial-compliance document retrieval. "
            "Describe charts (title, axes, units, legend, series, trends, visible values and caveats), "
            "diagrams (entities, components, arrows, direction, relationships and flow), "
            "tables/figures, labels, visual warnings and material context. Preserve exact visible "
            "numbers and units; do not infer unreadable values. State uncertainty explicitly. "
            "For a video frame, describe the scene, people/objects only by visible role, actions, "
            "on-screen text, transitions and relevant context. Return concise structured prose."
        )
        if context:
            prompt += f"\nSource context: {context}"
        response = await self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role":"user","content":[{"type":"text","text":prompt},
                       {"type":"image_url","image_url":{"url":data_url,"detail":"high"}}]}],
            max_tokens=1200,
        )
        return (response.choices[0].message.content or "").strip()

    async def describe_video_clip(self, frames: list[tuple[bytes, float]], *, context: str = "") -> str:
        """Interpret ordered frames together so temporal changes are described."""
        content = [{"type": "text", "text": (
            "These are all chronologically ordered frames in this video batch. "
            "Describe the scene and temporal progression across the sequence: setting, "
            "visible entities by role, actions, interactions, transitions, diagrams/charts, "
            "on-screen text and any financial/compliance-relevant visual evidence. "
            "Distinguish what is directly visible from inference; do not invent events "
            "between sampled frames. Include the frame timestamps in the explanation. "
            + (f"Source context: {context}" if context else "")
        )}]
        for image, timestamp in frames:
            data_url = f"data:image/jpeg;base64,{base64.b64encode(image).decode('ascii')}"
            content.append({"type": "text", "text": f"Frame timestamp: {timestamp:.2f}s"})
            content.append({"type": "image_url", "image_url": {"url": data_url, "detail": "high"}})
        response = await self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role": "user", "content": content}], max_tokens=1800,
        )
        return (response.choices[0].message.content or "").strip()

    async def summarize_video_timeline(self, summaries: list[tuple[float, float, str]], *, context: str = "") -> str:
        timeline = "\n".join(
            f"[{start:.2f}s-{end:.2f}s] {description}"
            for start, end, description in summaries)
        response = await self.client.chat.completions.create(
            model=self.model, temperature=0,
            messages=[{"role": "user", "content": (
                "Synthesize these ordered visual-analysis segments into one coherent video timeline. "
                "Describe scene changes, actions, entities by visible role, interactions, on-screen "
                "text, and financial/compliance-relevant evidence. Preserve time ranges, distinguish "
                "observations from inference, identify uncertainty, and do not invent events.\n"
                + context + "\n" + timeline)}],
            max_tokens=2400,
        )
        return (response.choices[0].message.content or "").strip()

class BedrockVisionProvider(VisionProvider):
    """Claude multimodal vision through Amazon Bedrock Converse API."""
    def __init__(self):
        from app.config import settings
        from app.aws.clients import client
        self.settings = settings
        self.runtime = client("bedrock-runtime")
        self.model = settings.aws_bedrock_chat_model_id

    async def _converse(self, content: list[dict], max_tokens: int) -> str:
        import asyncio
        def invoke():
            return self.runtime.converse(modelId=self.model,
                messages=[{"role": "user", "content": content}],
                inferenceConfig={"temperature": 0, "maxTokens": max_tokens})
        response = await asyncio.to_thread(invoke)
        blocks = response.get("output", {}).get("message", {}).get("content", [])
        return "\n".join(block.get("text", "") for block in blocks if block.get("text")).strip()

    async def describe_image(self, image: bytes, media_type: str, *, context: str = "") -> str:
        raw, fmt = _normalize_image(image, media_type)
        prompt = (
            "Analyze this financial-compliance source image. Explain chart title, axes, units, "
            "legend, series, visible values and trends; diagram components, arrows and relationships; "
            "and all material labels/warnings. Preserve visible numbers exactly and mark unreadable "
            "values as uncertain. Distinguish direct observation from inference. " + (f"Context: {context}" if context else "")
        )
        return await self._converse([{"text": prompt}, {"image": {"format": fmt, "source": {"bytes": raw}}}], 1400)

    async def describe_video_clip(self, frames: list[tuple[bytes, float]], *, context: str = "") -> str:
        content = [{"text": (
            "Interpret all supplied chronologically ordered frames as one complete video batch. Describe setting, "
            "visible entities by role, actions, interactions, scene transitions, charts/diagrams, "
            "on-screen text and financial/compliance evidence. Include timestamps, distinguish "
            "observations from inference, and do not invent events between sampled frames. " + context
        )}]
        for image, timestamp in frames:
            raw, fmt = _normalize_image(image, "image/jpeg")
            content.append({"text": f"Frame timestamp: {timestamp:.2f}s"})
            content.append({"image": {"format": fmt, "source": {"bytes": raw}}})
        return await self._converse(content, 2000)

    async def summarize_video_timeline(self, summaries: list[tuple[float, float, str]], *, context: str = "") -> str:
        timeline = "\n".join(
            f"[{start:.2f}s-{end:.2f}s] {description}"
            for start, end, description in summaries)
        prompt = (
            "Synthesize these ordered visual-analysis segments into one coherent video timeline. "
            "Describe scene changes, actions, visible entities by role, interactions, on-screen "
            "text and financial/compliance evidence. Preserve time ranges, distinguish observation "
            "from inference, state uncertainty, and do not invent events.\n"
            + context + "\n" + timeline)
        return await self._converse([{"text": prompt}], 2400)


def create_vision_provider():
    from app.config import settings
    provider = settings.vision_provider.lower()
    if provider == "bedrock":
        return BedrockVisionProvider()
    if provider == "openai":
        return OpenAIVisionProvider()
    raise RuntimeError("VISION_PROVIDER must be 'openai' or 'bedrock'")
