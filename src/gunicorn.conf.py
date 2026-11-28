"""Gunicorn config for VYBE.

threads (not gevent) because the zip endpoint streams a long body while doing
CPU/IO work between chunks; the default sync worker would block a whole process.
One worker with threads keeps the in-memory job registry coherent.
"""

bind = "0.0.0.0:5000"
workers = 1
threads = 8
timeout = 600          # a 500-track zip stream can legitimately run long
graceful_timeout = 30
keepalive = 5
accesslog = "-"
errorlog = "-"
loglevel = "warning"
