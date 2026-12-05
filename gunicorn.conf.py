"""Gunicorn configuration tuned for Free Render (single process, threaded, 120s timeout)."""

import os

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
# Single worker process preserves the in-memory background job store & TTL cache
# while staying safely within Render Free tier (512 MB RAM).
workers = 1
worker_class = "gthread"
threads = 4
timeout = 120
graceful_timeout = 30
keepalive = 5
