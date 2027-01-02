FROM python:3.14-slim@sha256:cad9a2c871761c413caa6fdd6441c783451e740a48aaeba60ae62a8b53525ef6

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl openssh-client postgresql-client \
 && rm -rf /var/lib/apt/lists/*

RUN curl --fail --silent --show-error --location \
      https://dl.k8s.io/release/v1.36.3/bin/linux/amd64/kubectl \
      -o /usr/local/bin/kubectl \
 && echo 'ebbd080e7c2e275093b55915722043257eb24004363e20acb3c4d71919f88336  /usr/local/bin/kubectl' | sha256sum -c - \
 && chmod 0755 /usr/local/bin/kubectl \
 && curl --fail --silent --show-error --location \
      https://github.com/siderolabs/talos/releases/download/v1.13.9/talosctl-linux-amd64 \
      -o /usr/local/bin/talosctl \
 && echo '7e1d4b7d5846964bdcf63a794e3c8161bb6ef2983d5ace58ea5322f3bf32a27e  /usr/local/bin/talosctl' | sha256sum -c - \
 && chmod 0755 /usr/local/bin/talosctl

COPY apps/containers/homelab-coordinator/requirements.txt /tmp/requirements.txt
# Package installation is a build step, including the interpreter's bundled pip wheel.
RUN python -m pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt \
 && python -m pip check \
 && python -m pip uninstall --yes pip \
 && python -c 'import ensurepip, shutil; from pathlib import Path; shutil.rmtree(Path(ensurepip.__file__).parent)' \
 && rm -f /tmp/requirements.txt

COPY controllers/homelab-capacity/src/homelab_capacity /opt/coordinator/homelab_capacity
COPY apps/containers/homelab-coordinator/entrypoint.py /usr/local/bin/entrypoint.py

RUN printf '#!/usr/bin/env python3\nfrom homelab_capacity.coordinator import main\nmain()\n' > /usr/local/bin/homelab-coordinator \
 && printf '#!/usr/bin/env python3\nfrom homelab_capacity.control import main\nmain()\n' > /usr/local/bin/powerctl \
 && printf '#!/usr/bin/env python3\nfrom homelab_capacity.cli import main\nmain()\n' > /usr/local/bin/homelab-power \
 && chmod 0755 /usr/local/bin/entrypoint.py /usr/local/bin/homelab-coordinator /usr/local/bin/powerctl /usr/local/bin/homelab-power

ENV HOME="/tmp" PYTHONPATH="/opt/coordinator" PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
ENTRYPOINT ["python", "-B", "/usr/local/bin/entrypoint.py"]
