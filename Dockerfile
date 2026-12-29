FROM rocm/rocm-terminal:latest

# rocm-terminal already ships rocm-smi. Add python deps for the Flask UI + loop.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip smartmontools \
    && rm -rf /var/lib/apt/lists/*

# --break-system-packages only exists on pip >=23 (PEP 668 guard) --
# this base image's pip3 is older and doesn't recognize it, so try with
# the flag first and fall back to a plain install if that flag errors.
# esptool 4.8.1 does not build with the base image's old pip and setuptools.
RUN pip3 install --no-cache-dir --upgrade --break-system-packages pip==25.2 setuptools==75.3.2 wheel==0.45.1 \
    || pip3 install --no-cache-dir --upgrade pip==25.2 setuptools==75.3.2 wheel==0.45.1

RUN pip3 install --no-cache-dir --break-system-packages requests flask gunicorn upp==0.2.4 esptool==4.8.1 \
    || pip3 install --no-cache-dir requests flask gunicorn upp==0.2.4 esptool==4.8.1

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
