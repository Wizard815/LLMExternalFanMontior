FROM rocm/rocm-terminal:latest

# rocm-terminal already ships rocm-smi. Add python deps for the Flask UI + loop.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*

# --break-system-packages only exists on pip >=23 (PEP 668 guard) --
# this base image's pip3 is older and doesn't recognize it, so try with
# the flag first and fall back to a plain install if that flag errors.
RUN pip3 install --no-cache-dir --break-system-packages requests flask gunicorn upp==0.2.4 \
    || pip3 install --no-cache-dir requests flask gunicorn upp==0.2.4

WORKDIR /app
COPY config.py sensors.py atx_fan.py loop.py app.py perf.py mclk.py guard.py power.py metrics.py models.py heat.py evidence.py /app/
COPY static /app/static

# Settings persist here -- mount this as a volume so edits survive restarts.
RUN mkdir -p /data
VOLUME /data

EXPOSE 5000

# gunicorn for a real WSGI server; --preload so the module-level
# `if __name__ == "__main__"` block (which starts the poll thread) doesn't
# run per-worker -- we start the thread explicitly below instead via a
# tiny wrapper, since gunicorn imports app.py without executing __main__.
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# 2026-12-04: Docker gate inside (A.U.T.O's `auto dockergate`: list, inspect,
# stats, logs, restart), replacing fan-monitor-docker-proxy. The thermal guard
# only restarts (guard_action: restart).
# gate/auto is not in git: copy the A.U.T.O `auto` binary there before building
COPY gate/auto /usr/local/bin/auto
COPY gate-run.sh /usr/local/bin/gate-run
ENV GATE_CMD="/usr/local/bin/auto dockergate" AUTO_GATE_ADDR=127.0.0.1:2375
ENTRYPOINT ["gate-run", "/app/entrypoint.sh"]
