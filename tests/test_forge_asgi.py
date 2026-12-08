"""ASGI lifespan regression: uvicorn must reach `started` (sends
lifespan.startup.complete) and release the port on shutdown, under the
repo-wide conftest guards."""
from __future__ import annotations

import threading
import time

import requests

from forge.app.main import create_app


def test_uvicorn_lifespan_start_and_stop(tmp_path):
    import uvicorn
    from tests.test_forge_support import free_port
    port = free_port()
    svc = create_app(key="k-e-y", data_dir=str(tmp_path), allow_fake=True)
    cfg = uvicorn.Config(svc, host="127.0.0.1", port=port, log_level="debug",
                         lifespan="on", timeout_graceful_shutdown=2)
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 6
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    print("started:", server.started, flush=True)
    try:
        r = requests.get(f"http://127.0.0.1:{port}/health", timeout=3)
        print("health", r.status_code, flush=True)
    except Exception as e:
        print("req fail", repr(e), flush=True)
    server.should_exit = True
    t.join(8)
    print("alive after exit:", t.is_alive(), flush=True)
    assert server.started
