# Clean-room HERMES-02 test image — minimal Python, copies only the hermes02 package.
# Proves the agent-doable core runs on a fresh machine (and arm64 via QEMU).
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/hermes02
# copy ONLY the package (no venv, no models) — simulates a fresh checkout
COPY hermes02/ /opt/hermes02/hermes02/
COPY deploy/container-test/smoke.py /opt/hermes02/smoke.py
ENV PYTHONPATH=/opt/hermes02 PYTHONDONTWRITEBYTECODE=1
CMD ["python3", "/opt/hermes02/smoke.py"]