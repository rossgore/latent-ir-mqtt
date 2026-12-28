# Acceptance harness. The broker is a separate, unmodified image in compose.yaml.
# Python 3.12 slim, pinned by the digest of its multi-architecture index.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN useradd --uid 10001 --create-home harness
WORKDIR /app
COPY --chown=harness:harness . .
USER harness

# The image does not build unless the broker-free tests pass.
RUN python3 -m unittest discover -s tests -t .

ENTRYPOINT ["python3", "/app/run_acceptance.py", "--output-dir", "/out"]
CMD ["--suite", "all"]
