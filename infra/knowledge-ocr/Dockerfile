# C5 qualification candidate: raster OCR only, not the PDF/Docling renderer.
# Provision the two traineddata files + LICENSE separately in this build context.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS builder
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git cmake g++ make pkg-config libleptonica-dev && \
    rm -rf /var/lib/apt/lists/*
WORKDIR /src/tesseract
RUN git init . && git remote add origin https://github.com/tesseract-ocr/tesseract.git && \
    git fetch --depth 1 origin 4292f6890aa86ef64eba32090358f40f69dd6d28 && \
    git checkout --detach 4292f6890aa86ef64eba32090358f40f69dd6d28
RUN cmake -S . -B /build -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX=/opt/tesseract -DBUILD_TRAINING_TOOLS=OFF \
    -DBUILD_TESTS=OFF -DDISABLE_CURL=ON -DDISABLE_ARCHIVE=ON \
    -DGRAPHICS_DISABLED=ON -DOPENMP_BUILD=OFF -DDISABLED_LEGACY_ENGINE=ON && \
    cmake --build /build --parallel 2 && cmake --install /build

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends liblept5 && \
    rm -rf /var/lib/apt/lists/* && \
    mkdir -p /opt/ocr-data /usr/share/licenses/tesseract /usr/share/licenses/tessdata
COPY --from=builder /opt/tesseract /opt/tesseract
COPY --from=builder /src/tesseract/LICENSE /usr/share/licenses/tesseract/LICENSE
COPY eng.traineddata vie.traineddata /opt/ocr-data/
COPY LICENSE /usr/share/licenses/tessdata/LICENSE
RUN echo '7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2  /opt/ocr-data/eng.traineddata' | sha256sum -c - && \
    echo '79df64caf7bcfb2a27df5042ecb6121e196eada34da774956995747636d5bfa1  /opt/ocr-data/vie.traineddata' | sha256sum -c - && \
    dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /opt/os-packages.tsv
ENV LD_LIBRARY_PATH=/opt/tesseract/lib TESSDATA_PREFIX=/opt/ocr-data \
    OMP_THREAD_LIMIT=1 HOME=/tmp TMPDIR=/tmp
LABEL org.opencontainers.image.source="https://github.com/tesseract-ocr/tesseract" \
    org.opencontainers.image.revision="4292f6890aa86ef64eba32090358f40f69dd6d28" \
    org.opencontainers.image.version="5.5.5" \
    eap.ocr.assets.revision="87416418657359cb625c412a48b6e1d6d41c29bd" \
    eap.ocr.languages="vie+eng" \
    eap.ocr.scope="raster-qualification-candidate-not-production-enabled"
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["/opt/tesseract/bin/tesseract"]
CMD ["stdin", "stdout", "--tessdata-dir", "/opt/ocr-data", "--oem", "1", "--psm", "3", "-l", "vie+eng", "-c", "tessedit_create_tsv=1"]
