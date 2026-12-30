"""gunicorn settings for the API container (docker-compose.yml). Linux only; on Windows use waitress:
waitress-serve --threads=16 --listen=127.0.0.1:8001 kenyastrivia.wsgi:application
"""

import multiprocessing
import os

bind = "0.0.0.0:8000"
# Two per CPU core plus one. Measured (v5 analysis): 9 workers on 4 cores served 628 requests a
# second at 1,000 phones, with the CPU, not the database, running out first. Tune with the load
# test (loadtest/run_load.py) on the machine you deploy to.
workers = int(os.getenv("GUNICORN_WORKERS", multiprocessing.cpu_count() * 2 + 1))
worker_class = "sync"
timeout = 30
# Recycle each worker after a while, at staggered moments, so a slow leak can never build up.
# Measured (v5 analysis, issue 12): at 1,000 phones, 1,000 requests per worker meant 78 to 89
# restarts in 150 s, and turning recycling off cut the median poll from 1.3 s to 0.88 s.
# 10,000 is about one restart every 15 to 20 s at that load, and almost none at a classroom's.
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", "10000"))
max_requests_jitter = int(os.getenv("GUNICORN_MAX_REQUESTS_JITTER", "1000"))
accesslog = "-"
