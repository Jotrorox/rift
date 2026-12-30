# Build in an extracted Linux release or a checkout with matching Linux binaries.
# docker build -f examples/Dockerfile -t rift:local .
FROM debian:bookworm-slim
LABEL org.opencontainers.image.title="Rift" \
      org.opencontainers.image.description="Minecraft Java Edition proxy in Gyr" \
      org.opencontainers.image.licenses="BSD-2-Clause"
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /srv/rift \
    && chown 10001:10001 /srv/rift
# The RiftPerms jar is optional in a checkout and part of each release.
COPY --chmod=0755 rift rift-component rift-database rift-luajit RiftPerms-*.jar /usr/local/bin/
USER 10001:10001
WORKDIR /srv/rift
ENV HOME=/srv/rift
EXPOSE 25565/tcp
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/rift"]
CMD ["--config", "rift.lua", "--watch"]
