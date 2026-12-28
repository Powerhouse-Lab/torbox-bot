FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev rclone ca-certificates curl unzip ffmpeg && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://deno.land/install.sh | sh -s -- -y \
    && install -m 0755 /root/.deno/bin/deno /usr/local/bin/deno \
    && rm -rf /root/.deno
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
CMD ["python", "bot.py"]
