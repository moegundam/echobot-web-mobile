"""Exercise the packaged application on container loopback with disposable data."""
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen


def read(path):
    with urlopen("http://127.0.0.1:8000" + path, timeout=4) as response:
        if response.status != 200:
            raise RuntimeError(f"Unexpected response for {path}")
        return response.read()


with subprocess.Popen([sys.executable, "-m", "echobot", "app",
                       "--host", "127.0.0.1", "--port", "8000"]) as server:
    try:
        for _ in range(60):
            if server.poll() is not None:
                raise RuntimeError("Application exited before readiness")
            try:
                read("/healthz")
                break
            except URLError:
                time.sleep(1)
        else:
            raise TimeoutError("Application failed to become healthy")
        if b"/web/assets/dist/" not in read("/admin"):
            raise RuntimeError("Missing compiled management UI")
        read("/api/sessions")
        print("Registry image passed health, management UI and session API checks")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            raise
