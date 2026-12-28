ARG PYTHON_BASE=python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${PYTHON_BASE} AS build
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp TMPDIR=/tmp \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
WORKDIR /opt/pdf
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir --report /opt/pdf/install-report.json --require-hashes --only-binary=:all: -r requirements.lock && \
    pip freeze --all > /opt/pdf/installed.txt && pip check && \
    dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > /opt/pdf/os-packages.tsv
COPY entry.py /opt/pdf/entry.py
COPY pdfium-source.json overlay_pdfium.py /opt/pdf/
RUN python -I /opt/pdf/overlay_pdfium.py
COPY build_runtime.py /opt/pdf/build_runtime.py
RUN python -I /opt/pdf/build_runtime.py --app-root /opt/pdf
RUN chroot /runtime /usr/local/bin/python -I -c "import docling.backend.pypdfium2_backend; import pypdf"

FROM scratch
COPY --from=build /runtime/ /
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp TMPDIR=/tmp \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
    PATH=/usr/local/bin
LABEL eap.pdf.scope="qualification-candidate-production-disabled" \
    eap.pdf.backend="docling-2.155.0-pypdfium2-no-models"
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-I", "/opt/pdf/entry.py"]
