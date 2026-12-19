FROM python:3.11-slim

WORKDIR /app

# Two memory arenas instead of one per thread keep memory flat under concurrent requests (see perf.py).
ENV MALLOC_ARENA_MAX=2 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8000}"]
