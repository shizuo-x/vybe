FROM python:3.12-alpine

# ffmpeg transcodes to mp3; deno solves YouTube JS challenges.
RUN apk add --no-cache ffmpeg deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

ENV PYTHONUNBUFFERED=1 \
    WORK_DIR=/tmp/vybe \
    CONFIG_DIR=/app/config \
    PORT=5000

# Run as an unprivileged user; the app writes only under /tmp/vybe.
RUN adduser -D -u 10001 vybe \
 && mkdir -p /tmp/vybe /app/config \
 && chown -R vybe:vybe /tmp/vybe /app/config /app/src
USER vybe

EXPOSE 5000

CMD ["sh", "-c", "cd /app/src && exec gunicorn app:app -c /app/src/gunicorn.conf.py"]
