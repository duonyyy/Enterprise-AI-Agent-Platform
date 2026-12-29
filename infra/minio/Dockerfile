# Dev/CI only. Both image digests are from the PGSTY 20261226 release.
# https://silo.pgsty.com/compatibility/versions/
FROM pgsty/mc@sha256:20164e69395ae07edfb81e9a5160cda33e36e86cdfabba6f11b7c3b8e5b5c8af AS client
FROM pgsty/silo@sha256:4689ceceda2aa0fd266c3c25036442a5c3af47abff78598a29c6df567c0942b8 AS server
FROM cgr.dev/chainguard/wolfi-base@sha256:046a67617955321254c25dcffa15f1e0d237249e244286edebf0e3a4ea526a22

COPY --from=server /usr/bin/silo /usr/local/bin/silo
COPY --from=server /licenses/LICENSE /licenses/NOTICE /licenses/CREDITS /licenses/silo/
COPY --from=client /usr/bin/mc /usr/local/bin/mc
COPY --from=client /licenses/ /licenses/mc/
LABEL org.opencontainers.image.source="https://github.com/pgsty/silo" \
      org.opencontainers.image.revision="a5b4d63c3efe730caec33d0293b0bcc2d9197385" \
      org.opencontainers.image.version="RELEASE.2026-12-26T00-00-00Z"
ENV MINIO_UPDATE=off
EXPOSE 9000 9001
VOLUME ["/data"]
ENTRYPOINT ["silo"]
CMD ["server", "/data", "--console-address", ":9001"]
