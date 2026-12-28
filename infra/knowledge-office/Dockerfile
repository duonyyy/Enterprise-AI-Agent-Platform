ARG PYTHON_BASE=python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${PYTHON_BASE} AS build
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp TMPDIR=/tmp \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
WORKDIR /opt/text
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir --report install-report.json --require-hashes --only-binary=:all: -r requirements.lock && \
    pip freeze --all > installed.txt && pip check && \
    dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' > os-packages.tsv
COPY code /opt/text/code
COPY assets /opt/text/assets
COPY entry.py text_entry.py qualification-profile.json build_runtime.py bake_tokenizer.py ./
RUN python -I bake_tokenizer.py
RUN python -I -c "import sys,resource,json; sys.path.insert(0,'/opt/text'); from text_entry import FixedCounter; c=FixedCounter(); n=c.count('passage: benign',special_tokens=True); print(json.dumps({'fixed_counter_peak_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,'synthetic_tokens':n}))"
RUN python -I build_runtime.py --app-root /opt/text
RUN chroot /runtime /usr/local/bin/python -I -c "import transformers, tokenizers, markdown_it, regex"
RUN test -f /runtime/opt/text/entry.py && test -f /runtime/opt/text/qualification-profile.json

FROM scratch
COPY --from=build /runtime/ /
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp TMPDIR=/tmp \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PATH=/usr/local/bin
LABEL eap.office.scope="qualification-candidate-production-disabled" eap.office.backend="fixed-ooxml-v1"
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-I", "/opt/text/entry.py"]
