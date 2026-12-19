FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CACHE_HOME=/tmp/.cache

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 bot \
    && useradd --uid 10001 --gid bot --create-home bot \
    && mkdir -p /data/soundboard \
    && chown bot:bot /data/soundboard

WORKDIR /app

COPY --from=denoland/deno:bin-2.9.9 /deno /usr/local/bin/deno

COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

RUN mkdir -p /data/playlists /data/recordings \
    && chown bot:bot /data/playlists /data/recordings

COPY --chown=bot:bot main.py ./
COPY --chown=bot:bot src ./src

USER bot

STOPSIGNAL SIGTERM

CMD ["python", "-m", "src"]
