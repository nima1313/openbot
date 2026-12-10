# ManaBot on the trace server: the upstream OpenBot image + Python for the gateway and Mana shims.
# The app overlay baked in below is only a fallback: run-container.sh always mounts /opt/manabot-host/overlay/current
# over it, and check-overlay.sh refuses overlays without the WebRTC patch. Build through the proxy, e.g.
#   docker build --build-arg PROXY=http://127.0.0.1:10808 -t manabot:<version>-<commit> .   (after copying an overlay into ./overlay)
FROM ghcr.io/nightly-labs/openbot:0.87.0
USER root
ARG PROXY=http://127.0.0.1:10808
RUN apt-get -o Acquire::http::Proxy=$PROXY -o Acquire::https::Proxy=$PROXY update -qq \
 && apt-get -o Acquire::http::Proxy=$PROXY -o Acquire::https::Proxy=$PROXY install -y -qq --no-install-recommends \
      python3 python3-venv python3-aiohttp python3-requests python3-yaml jq rsync sqlite3 \
 && rm -rf /var/lib/apt/lists/*
# Same paths as in Mana, so the agents' folders and scripts keep working; uid 1500 (the host's 1000 is a sudo user).
RUN usermod -u 1500 openbot && groupmod -g 1500 openbot \
 && usermod -d /workspace/manabot/home openbot \
 && mkdir -p /workspace/manabot /workspace/.venv/bin /run/openbot && chown -R openbot:openbot /run/openbot /workspace \
 && ln -s /usr/bin/python3 /workspace/.venv/bin/python && ln -s /usr/bin/python3 /workspace/.venv/bin/python3
COPY overlay/app.asar /opt/OpenBot/app/resources/app.asar
COPY overlay/app.asar.unpacked /opt/OpenBot/app/resources/app.asar.unpacked
COPY entry.sh /usr/local/bin/manabot-entry
RUN chmod 0755 /usr/local/bin/manabot-entry && chmod 0644 /opt/OpenBot/app/resources/app.asar && chmod -R a+rX /opt/OpenBot/app/resources/app.asar.unpacked
ENV HOME=/workspace/manabot/home XDG_RUNTIME_DIR=/run/openbot MANABOT_HOME=/workspace/manabot \
    PATH=/workspace/manabot/bin:${PATH}:/workspace/manabot/home/.local/bin PYTHONPATH=/workspace/manabot/shims
USER openbot
WORKDIR /workspace/manabot/home
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/manabot-entry"]
