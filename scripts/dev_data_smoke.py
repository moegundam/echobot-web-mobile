"""透過 SSH tunnel 驗證 Server 開發資料；不啟動本機 app 或寫入本機 session。"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only", action="store_true", help="只讀取既有測試場次，缺少時停止")
    options = parser.parse_args(argv)
    project = Path(__file__).resolve().parents[1]
    base_url = os.environ.get("ECHOBOT_DEV_API_URL", "")
    if not base_url:
        for line in (project / ".env.local").read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "ECHOBOT_DEV_API_URL":
                base_url = value.strip()
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.username or parsed.password:
        raise SystemExit("開發資料 smoke 僅接受透過 SSH tunnel 的 loopback HTTP URL")
    base_url = base_url.rstrip("/")

    def call(path: str, body: dict | None = None):
        request = Request(base_url + path, data=None if body is None else json.dumps(body, ensure_ascii=False).encode(), headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=10) as response:
            assert response.status == 200
            return json.load(response)

    call("/api/health")
    name = "wp26-m4-integration"
    sessions = call("/api/sessions")
    if not any(item["name"] == name for item in sessions):
        if options.read_only:
            raise SystemExit("找不到既有測試場次，唯讀模式未建立新場次")
        call("/api/sessions", {"name": name})
    session = call("/api/sessions/" + name)
    assert session["name"] == name
    assert any(item["name"] == name for item in call("/api/sessions"))
    check = "read_list" if options.read_only else "create_read_list"
    print(json.dumps({
        "project": project.name, "session": name, "health": "pass", check: "pass",
        "read_only": options.read_only, "persistent_data_host": "DockerServer",
        "provider_inference_tested": False,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
