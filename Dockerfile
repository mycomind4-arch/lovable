FROM python:3.11-slim

# bubblewrap gives shell commands a real filesystem boundary.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap git curl ca-certificates \
 && apt-get clean

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium

COPY . .
RUN mkdir -p data workspace public

ENV HOST=0.0.0.0 \
    PORT=8000 \
    SANDBOX=on \
    ALLOWED_HOSTS=*

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["python", "-m", "app"]
