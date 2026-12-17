# ============================================================
# ClipGenius AI — Render/Docker image
# Stage 1 builds the React app · Stage 2 is Python + FFmpeg
# ============================================================

# ---------- Stage 1: build the React frontend ----------
FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---------- Stage 2: Python + FFmpeg runtime ----------
FROM python:3.12-slim

# FFmpeg (cutting/rendering) + shared libs OpenCV links against
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OMP_NUM_THREADS=2

WORKDIR /app

# dependencies first (layer caching)
COPY backend/requirements.txt ./backend/
RUN pip install --no-cache-dir -r backend/requirements.txt

# app code — layout matters: config.py walks up from backend/app/ to /app
COPY backend/ ./backend/
COPY --from=web /web/dist ./frontend/dist

# Bake the Whisper model into the image so cold starts never wait on a download.
# (Uses the same path the app uses: uploads/whisper_models. If you set DATA_DIR
#  to a persistent disk, the model will instead download on first analysis.)
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8', download_root='/app/uploads/whisper_models')"

EXPOSE 8000

WORKDIR /app/backend
# Render injects $PORT — bind 0.0.0.0 or it reports "no response detected"
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
