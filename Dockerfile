FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_DIR=/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --system --uid 10001 --home-dir /app bridge \
 && mkdir -p /data && chown bridge /data

COPY alphabridge ./alphabridge

USER bridge
VOLUME /data

# The main loop touches /data/heartbeat at least every 5 minutes.
HEALTHCHECK --interval=2m --timeout=5s --start-period=1m \
  CMD python -c "import os,sys,time; sys.exit(time.time()-os.path.getmtime('/data/heartbeat')>600)"

ENTRYPOINT ["python", "-m", "alphabridge"]
CMD ["run"]
