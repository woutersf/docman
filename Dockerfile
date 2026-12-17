FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-nld tesseract-ocr-fra tesseract-ocr-eng \
      poppler-utils ffmpeg \
      libreoffice-writer libreoffice-calc libreoffice-impress fonts-liberation \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY docman ./docman
RUN pip install .
ENV DATA_DIR=/data
VOLUME /data
CMD ["uvicorn", "docman.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
