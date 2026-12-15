FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend
WORKDIR /build
COPY package*.json ./
RUN npm ci --ignore-scripts
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
RUN npm run build

FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLCONFIGDIR=/tmp/matplotlib XDG_CACHE_HOME=/tmp/cache
ENV PATH="/opt/venv/bin:${PATH}" SHAPEOPS_REPORT_DIR=/app/.runtime/reports
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3.14 python3.14-venv libgl1 libglu1-mesa libxrender1 libxext6 libsm6 libgomp1 && rm -rf /var/lib/apt/lists/* && useradd --uid 10001 --create-home app && python3.14 -m venv /opt/venv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend
COPY --from=frontend /build/dist ./dist
RUN mkdir -p .runtime artifacts && chown -R 10001:10001 .runtime artifacts
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=30s --start-period=120s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=4)"
CMD ["uvicorn","backend.app:app","--host","0.0.0.0","--port","8000","--workers","1"]
