FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    AGENT_HUB_DB=/data/hub.db AGENT_HUB_LISTEN=0.0.0.0
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --no-create-home --user-group hub \
    && install -d -m 0700 -o hub -g hub /data

COPY agent_hub/ ./agent_hub/
COPY site/watch.sh site/watch.ps1 site/route-tasks.py site/route-tasks.zsh site/route-tasks.ps1 site/hub-files.zsh site/hub-files.ps1 ./site/
USER hub
EXPOSE 8826
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8826/', timeout=3).close()"]
CMD ["python", "-m", "agent_hub.server", "8826"]
