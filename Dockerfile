FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
COPY static ./static

# Uploaded images + database live here — mount a persistent volume on /app/data
RUN mkdir -p /app/data/uploads
VOLUME ["/app/data"]
ENV STORAGE_DIR=/app/data/uploads DB_PATH=/app/data/images.db PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT}"]
