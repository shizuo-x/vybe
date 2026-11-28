FROM python:3.12-alpine

# ffmpeg transcodes to mp3; deno solves YouTube JS challenges.
RUN apk add --no-cache ffmpeg deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WORK_DIR=/tmp/vybe \
    CONFIG_DIR=/app/config \
    PORT=5000

# Unprivileged user. Everything writable lives under /tmp so the container can
# run with a read-only root filesystem. Home is /tmp: gunicorn places its control
# socket and worker temp files next to %(tempdir)s/home, and /app is read-only.
RUN adduser -D -u 10001 -h /tmp vybe \
 && mkdir -p /app/config /tmp/vybe \
 && chown -R vybe:vybe /app/config /tmp/vybe /app/src
USER vybe

EXPOSE 5000

# --chdir keeps the app module importable while gunicorn runs from /app/src.
CMD ["gunicorn", "app:app", "-c", "/app/src/gunicorn.conf.py", "--chdir", "/app/src"]
