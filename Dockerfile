# 6.4 is what :latest has pointed at since 2025-04 (Ubuntu 22.04, Python 3.10).
FROM rocm/rocm-terminal:6.4

# rocm-terminal already ships rocm-smi. Add python deps for the Flask UI + loop.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip smartmontools \
    && rm -rf /var/lib/apt/lists/*

# The base image's pip is 22.0 (no --break-system-packages, and too old to
# build esptool), so pip itself goes up first.
RUN pip3 install --no-cache-dir --upgrade pip==26.3.1 setuptools==84.2.1 wheel==0.48.0

COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

WORKDIR /app
COPY config.py ilo_fan.py loop.py app.py perf.py mclk.py jbod.py power.py metrics.py models.py guard.py heat.py evidence.py assist.py gpufans.py nvcool.py /app/
COPY tools/ilo_probe.py tools/gpufans_test.py tools/setup_duo.py /app/tools/
# Flashed to the ESP32 by tools/install_duo.sh.
COPY esp32/mi50_duo/firmware/mi50_duo.bin /app/firmware/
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

ENTRYPOINT ["/app/entrypoint.sh"]
