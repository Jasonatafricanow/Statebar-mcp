FROM python:3.12-slim
LABEL io.modelcontextprotocol.server.name="io.github.Jasonatafricanow/statebar-mcp"
LABEL org.opencontainers.image.source="https://github.com/Jasonatafricanow/Statebar-mcp"
LABEL org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 statebar \
    && useradd --uid 10001 --gid 10001 --home-dir /var/lib/statebar --shell /usr/sbin/nologin statebar \
    && mkdir -p /var/lib/statebar \
    && chown -R statebar:statebar /var/lib/statebar

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY statebar_mcp ./statebar_mcp

RUN pip install --no-cache-dir .

ENV TZ=Asia/Shanghai \
    STATEBAR_TIMEZONE=Asia/Shanghai \
    DSH_USER_STATE_DB=/var/lib/statebar/user_state.db \
    DSH_USER_STATE_SERVE_HOST=0.0.0.0 \
    DSH_USER_STATE_SERVE_PORT=8765

VOLUME ["/var/lib/statebar"]
EXPOSE 8765

USER statebar

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import json, os, sys, urllib.request; port = os.environ.get('DSH_USER_STATE_SERVE_PORT', '8765'); tok = os.environ.get('DSH_USER_STATE_SERVE_TOKEN', '').strip(); headers = {'Authorization': f'Bearer {tok}'} if tok else {}; req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/health', headers=headers); opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); resp = opener.open(req, timeout=4); data = json.loads(resp.read().decode('utf-8')); sys.exit(0 if resp.status == 200 and data.get('status') == 'ok' else 1)"

ENTRYPOINT ["statebar-mcp"]
CMD ["serve"]
