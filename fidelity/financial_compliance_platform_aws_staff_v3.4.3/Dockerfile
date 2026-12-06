FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1

WORKDIR /app

# FFmpeg/ffprobe power video decoding/transcription; Tesseract is OCR fallback.
RUN apt-get update && apt-get install -y --no-install-recommends \\
    gcc libpq-dev ffmpeg tesseract-ocr \\
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
COPY app ./app

# Set INSTALL_MULTIMODAL=0 to build a smaller API-only image.
ARG INSTALL_MULTIMODAL=1
RUN if [ "$INSTALL_MULTIMODAL" = "1" ]; then \\
      pip install --no-cache-dir ".[aws,multimodal,observability]"; \\
    else \\
      pip install --no-cache-dir ".[aws,observability]"; \\
    fi

COPY . .

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
