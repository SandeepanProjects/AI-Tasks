"""Regression: default video mode must send every decoded frame to vision."""
import shutil
import subprocess
from pathlib import Path
import pytest

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg/ffprobe are required for generated-video regression",
)

@pytest.mark.asyncio
async def test_all_mode_sends_every_decoded_frame_in_order(tmp_path, monkeypatch):
    for key, value in {
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "SYNC_DATABASE_URL": "postgresql://test:test@localhost/test",
        "REDIS_URL": "redis://localhost:6379/0",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "CELERY_RESULT_BACKEND": "redis://localhost:6379/1",
        "JWT_SECRET": "0123456789abcdef0123456789abcdef",
    }.items():
        monkeypatch.setenv(key, value)
    from app.config import settings
    monkeypatch.setattr(settings, "video_frame_mode", "all")
    monkeypatch.setattr(settings, "video_vision_batch_frames", 3)
    monkeypatch.setattr(settings, "max_video_frames", 100)

    from app.enterprise.documents import DocumentIntake
    video = tmp_path / "four-fps.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc=size=320x240:rate=4:duration=2", "-pix_fmt", "yuv420p",
        "-c:v", "libx264", "-y", str(video),
    ], check=True)

    class RecordingVision:
        def __init__(self):
            self.frames = []
        async def describe_video_clip(self, frames, *, context=""):
            self.frames.extend(timestamp for _, timestamp in frames)
            return f"Chronological visual analysis for {len(frames)} frames."
        async def describe_image(self, *_args, **_kwargs):
            return "Image description."
        async def summarize_video_timeline(self, summaries, *, context=""):
            return "Full chronological video timeline: " + " then ".join(x[2] for x in summaries)

    vision = RecordingVision()
    parsed = await DocumentIntake(vision=vision).parse(video.read_bytes(), video.name, "video/mp4")
    assert len(vision.frames) == 8
    assert vision.frames == sorted(vision.frames)
    assert len([s for s in parsed.segments if s.kind == "video_scene"]) == 3
    assert any("frames=0-2" in (s.source or "") for s in parsed.segments)
    assert any(s.kind == "video_timeline_summary" for s in parsed.segments)

@pytest.mark.asyncio
async def test_all_mode_fails_closed_when_frame_limit_is_exceeded(tmp_path, monkeypatch):
    for key, value in {
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "SYNC_DATABASE_URL": "postgresql://test:test@localhost/test",
        "REDIS_URL": "redis://localhost:6379/0",
        "CELERY_BROKER_URL": "redis://localhost:6379/0",
        "CELERY_RESULT_BACKEND": "redis://localhost:6379/1",
        "JWT_SECRET": "0123456789abcdef0123456789abcdef",
    }.items():
        monkeypatch.setenv(key, value)
    from app.config import settings
    monkeypatch.setattr(settings, "video_frame_mode", "all")
    monkeypatch.setattr(settings, "video_vision_batch_frames", 2)
    monkeypatch.setattr(settings, "max_video_frames", 3)
    from app.enterprise.documents import DocumentIntake
    video = tmp_path / "five-frames.mp4"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc=size=320x240:rate=5:duration=1", "-pix_fmt", "yuv420p",
        "-c:v", "libx264", "-y", str(video),
    ], check=True)
    class RecordingVision:
        async def describe_video_clip(self, frames, *, context=""):
            return "visual batch"
        async def describe_image(self, *_args, **_kwargs):
            return "visual"
    with pytest.raises(ValueError, match="MAX_VIDEO_FRAMES"):
        await DocumentIntake(vision=RecordingVision()).parse(video.read_bytes(), video.name, "video/mp4")
