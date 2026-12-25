# syntax=docker/dockerfile:1
#
# Torrent Manager as a container. One volume, /data, holds everything it
# keeps: the database, its encryption key (generated on first run, next to
# it), and the posters. Back the volume up with the key in it, or keep the
# key elsewhere and give it through TM_SECURITY_SECRET_KEY.

ARG PYTHON=3.13

FROM python:${PYTHON}-slim AS build
# A virtualenv, so the runtime stage takes one folder and nothing of pip's.
RUN python -m venv /opt/tm
COPY pyproject.toml README.md /src/
COPY tm /src/tm
RUN /opt/tm/bin/pip install --no-cache-dir /src

FROM python:${PYTHON}-slim
ARG REVISION=none
ARG VERSION=dev
LABEL org.opencontainers.image.title="torrent-manager" \
      org.opencontainers.image.description="One view and one control plane over torrents across qBittorrent instances and trackers" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

# Its own user, uid 1000 like most hosts' first user, so a bind-mounted
# /data is writable without a chown; `--user` overrides it.
RUN groupadd --gid 1000 tm \
    && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home --shell /usr/sbin/nologin tm \
    && mkdir /data && chown tm:tm /data

COPY --from=build /opt/tm /opt/tm

ENV PATH="/opt/tm/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # A container is reached from outside it: listen on every interface.
    # Put it behind a reverse proxy that terminates TLS.
    TM_SERVER_LISTEN=0.0.0.0:8080 \
    TM_DATABASE_PATH=/data/tm.db \
    TM_BUILD_REVISION=${REVISION}

USER tm
WORKDIR /data
VOLUME /data
EXPOSE 8080

# Alive and its database answering; instances being reachable is not asked.
# In bash: starting a Python with an HTTP client takes 0.2 s of processor time,
# every 30 s.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/8080 && printf 'GET /api/v1/healthz HTTP/1.0\\r\\n\\r\\n' >&3 && read -r -t 4 _ status _ <&3 && [ \"$status\" = 200 ]"]

ENTRYPOINT ["tm"]
CMD ["serve"]
