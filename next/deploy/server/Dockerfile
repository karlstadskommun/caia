# CAIA as a container image. Build context: next/ (see ../../.dockerignore).
# One image for every municipality; the profile and the settings come from
# outside, so the image holds no municipality's data and no secrets.
# Guide: next/SERVER.md. deploy/server/caia_server.py builds and runs it.
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt requirements-server.txt ./
RUN pip install -r requirements-server.txt

COPY src ./src
COPY tools/ny_kommun.py ./tools/ny_kommun.py
COPY deploy/server/kontroll.py ./kontroll.py
# The file system is read-only when the app runs, so compile now. COPY keeps the
# checkout's permissions, and a server with umask 027 or 077 clones files only
# root can read, so open them for the user below.
RUN python -m compileall -q src tools kontroll.py && chmod -R a+rX /app

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin caia
USER 10001

# Where caia_server.py mounts the municipality's profile, read-only.
ENV CAIA_KOMMUN_DIR=/kommun
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --start-interval=2s --retries=3 \
  CMD ["python", "/app/kontroll.py", "--halsa"]

# The same flags as the systemd service in INSTALL.md step 6 (a test holds the
# two together); only the address differs, since the proxy is another container.
CMD ["gunicorn", "--pythonpath", "src", "--workers", "1", "--threads", "16", "--timeout", "310", "--no-control-socket", "--access-logfile", "-", "--bind", "0.0.0.0:8000", "caia.web.app:app"]
