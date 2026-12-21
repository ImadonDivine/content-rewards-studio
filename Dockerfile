FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    espeak-ng \
    nodejs \
    ca-certificates \
    curl \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Hugging Face Spaces runs containers as non-root UID 1000
RUN useradd -m -u 1000 user

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /opt/models /tmp/cr_studio_data && \
    chown -R user:user /app /opt/models /tmp/cr_studio_data

USER user

ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    HF_HOME=/opt/models \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/tmp/cr_studio_data \
    PORT=7860

# Pre-bake Whisper tiny.en model as UID 1000 so cache & locks are natively writable
RUN python3 -c "from faster_whisper import WhisperModel; WhisperModel('tiny.en', device='cpu', compute_type='int8')"

COPY --chown=user:user backend ./backend
COPY --chown=user:user static ./static

EXPOSE 7860

CMD ["sh", "-c", "uvicorn backend.app:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1"]
