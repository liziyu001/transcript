FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /uvx /bin/
# Use Tsinghua mirror for faster apt downloads in China
RUN sed -i 's/deb.debian.org/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list.d/debian.sources \
    && sed -i 's/security.debian.org/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 \
    TC_LOCAL_DATA_DIR=/data HOST=0.0.0.0 PORT=8787 PYTHONPATH=/app/cloud/src \
    UV_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple/
# Dependency layer does not depend on panel source or documentation changes.
COPY audio-scraper /app/audio-scraper
COPY cloud/pyproject.toml cloud/uv.lock /app/cloud/
RUN uv sync --project cloud --frozen --no-dev --extra ingest --no-install-project \
    && useradd --uid 10001 --create-home studio \
    && mkdir -p /data && chown -R studio:studio /data /app
COPY --chown=studio:studio cloud/src /app/cloud/src
USER studio
EXPOSE 8787
CMD ["/app/cloud/.venv/bin/python", "-c", "from transcript_cloud.local import main; main()"]
