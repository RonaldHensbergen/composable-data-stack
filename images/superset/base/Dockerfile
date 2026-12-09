FROM apache/superset:6.1.0-py311@sha256:3f63de207e59f93632cc5300b0c04898679c5f84ed49d6bda80de048c50ba05f

USER root

# uv does the hash-verified install below, so install it from a hash lock too.
COPY images/superset/requirements-uv.txt /tmp/uv-requirements.txt
RUN /usr/local/bin/python -m pip install --no-cache-dir --upgrade \
      --require-hashes -r /tmp/uv-requirements.txt \
    && /usr/local/bin/uv --version \
    && /usr/local/bin/uvx --version

# Guard against a mixed rootfs before upgrading: when the build executor
# unpacks this bookworm base over a mismatched image, trixie-built libs land
# on disk and apt-get's triggers die with "GLIBC_2.38 not found" (#1425).
# Fail at this named step instead, with the glibc/libc versions in the log.
RUN ldd --version | head -n1 \
    && dpkg-query -W -f='${Package} ${Version}\n' libc6 libacl1 libstdc++6 libudev1 libsystemd0 libcap2 \
    && sed --version | head -n1

# Build-time OS upgrade against the base image's bookworm + bookworm-security
# sources: this is what pulls Debian security fixes that were published after
# the pinned apache/superset digest was built (e.g. libzstd1
# 1.5.4+dfsg2-5+deb12u1 for CVE-2026-124851, DLA-4946-1), so a republish of
# this image clears vuln-scan findings in the Debian base even when the pinned
# base digest itself has not changed (#1376).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# The lock deliberately raises some packages beyond ranges apache-superset
# declares (CVE fixes), so `uv pip check` would flag them by design.
COPY images/superset/requirements.txt /tmp/superset-requirements.txt
RUN uv pip install --python /app/.venv/bin/python --no-cache --upgrade \
      --no-build --require-hashes -r /tmp/superset-requirements.txt

# The application uses /app/.venv; remove unused system packaging tools and their
# vendored metadata so scanners do not report packages that cannot run.
RUN rm -rf \
      /usr/local/lib/python3.11/site-packages/pip \
      /usr/local/lib/python3.11/site-packages/pip-*.dist-info \
      /usr/local/lib/python3.11/site-packages/setuptools \
      /usr/local/lib/python3.11/site-packages/setuptools-*.dist-info \
      /usr/local/lib/python3.11/site-packages/wheel \
      /usr/local/lib/python3.11/site-packages/wheel-*.dist-info \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.11 /usr/local/bin/wheel

COPY --chown=superset:superset --chmod=0444 images/superset/superset_config.py /app/pythonpath/superset_config.py
COPY --chown=superset:superset --chmod=0444 images/superset/service-worker.js /app/superset/static/service-worker.js
COPY --chown=superset:superset --chmod=0555 images/superset/entrypoint-web.sh /app/docker/entrypoint-web.sh
COPY --chown=superset:superset --chmod=0555 images/superset/init.sh /app/docker/init.sh

USER superset

HEALTHCHECK --interval=10s --timeout=5s --start-period=180s --retries=20 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8088/health')"

ENTRYPOINT ["/app/docker/entrypoint-web.sh"]
