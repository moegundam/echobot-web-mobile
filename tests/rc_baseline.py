"""Exercise the reviewed main revision without a checkout or a network fetch."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
from time import monotonic, sleep
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "cefd95ab904b560c637e924a92ef41c31fa74272"


@pytest.fixture(scope="session")
def main_tree(tmp_path_factory):
    target = tmp_path_factory.mktemp("main-source")
    with subprocess.Popen(
        ["git", "--no-replace-objects", "archive", BASELINE],
        cwd=ROOT, stdout=subprocess.PIPE,
    ) as archive:
        with tarfile.open(fileobj=archive.stdout, mode="r|") as files:
            files.extractall(target, filter="data")
        assert archive.wait(timeout=15) == 0
    return target


SERVER = """
from pathlib import Path
import socket
import sys
import uvicorn
sys.path.insert(0, 'tests')
from test_app_api import build_test_context, build_test_tts_service
from echobot.app import create_app
from echobot.runtime.bootstrap import RuntimeOptions

workspace = Path(sys.argv[1])
app = create_app(
    runtime_options=RuntimeOptions(
        workspace=workspace, no_tools=True, no_skills=True, no_memory=True, no_heartbeat=True,
    ),
    channel_config_path=workspace / '.echobot' / 'channels.json',
    context_builder=build_test_context, tts_service_builder=build_test_tts_service,
)
sock = socket.socket(fileno=int(sys.argv[2]))
uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False)).run(sockets=[sock])
"""


@pytest.fixture(scope="module")
def main_origin(main_tree, tmp_path_factory):
    workspace = tmp_path_factory.mktemp("old-app")
    env = dict(os.environ, ECHOBOT_WEB_BUNDLE="0", ECHOBOT_REQUIRE_WEB_BUNDLE="0")
    env.pop("PYTHONPATH", None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        proc = subprocess.Popen(
            [sys.executable, "-c", SERVER, str(workspace), str(sock.fileno())],
            cwd=main_tree, env=env, pass_fds=(sock.fileno(),),
        )
        try:
            deadline = monotonic() + 20
            while proc.poll() is None and monotonic() < deadline:
                try:
                    with urlopen(origin + "/healthz", timeout=1) as response:
                        assert response.status == 200
                    break
                except OSError:
                    sleep(0.05)
            else:
                pytest.fail("The pinned version failed to start in the disposable workspace")
            yield origin
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                pytest.fail("Baseline server did not shut down cleanly")
