"""Run background workers on their own: `python -m app.worker [threads]`.

Use this when web servers are set to WORKER_THREADS=0 and scaled separately.
"""

import logging
import sys
import threading

from app.db import init_db
from app.workqueue import worker_loop

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    init_db()
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    threads = [threading.Thread(target=worker_loop, name=f"worker-{i}") for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
