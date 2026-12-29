"""把 M4 source 串流至獨立 Server snapshot，更新本專案開發 API。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import tarfile


def source_files(root: Path) -> list[str]:
    raw = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=root)
    files = sorted(set(p.decode() for p in raw.split(b"\0") if p))
    for filename in files:
        for part in Path(filename).parts:
            if (part in {"auth.json", "90-private", ".echobot", ".git"}
                    or (part.startswith(".env") and not part.endswith(".example"))
                    or part.endswith((".key", ".pem"))):
                raise SystemExit("source 候選包含執行資料或憑證路徑，停止上傳")
    return files


def remote_command(project: str, action: str, size: int, count: int) -> list[str]:
    receiver = Path(__file__).with_name("dev_snapshot.py").read_text(encoding="utf-8")
    command = shlex.join(["python3", "-B", "-c", receiver, project, action, str(size), str(count)])
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "echobot-dev", command]


def check_remote(project: str, size: int, count: int) -> dict:
    completed = subprocess.run(
        remote_command(project, "check", size, count),
        stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )
    if completed.returncode:
        raise SystemExit("開發 source 唯讀預檢失敗，未傳送封裝")
    report = json.loads(completed.stdout)
    if report.get("project") != project or type(report.get("ready")) is not bool:
        raise SystemExit("預檢結果無效，停止同步")
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只檢查目錄容量和掛載，不傳送封裝或修改服務")
    options = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    if root.name not in {"echobot", "echobot-web-mobile"}:
        raise SystemExit("請在正式命名的 M4 專案副本執行")
    files = source_files(root)
    size = sum((root / name).lstat().st_size for name in files)
    directories = {p for name in files for p in Path(name).parents}
    count = len(files) + len(directories)
    report = check_remote(root.name, size, count)
    if options.check or not report["ready"]:
        print(json.dumps(report, ensure_ascii=False))
        if not report["ready"]:
            raise SystemExit(2)
        return

    command = remote_command(root.name, "sync", size, count)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            with tarfile.open(fileobj=process.stdin, mode="w|gz", dereference=False) as archive:
                for filename in files:
                    archive.add(root / filename, arcname=filename, recursive=False)
            process.stdin.close()
        except BrokenPipeError:
            raise SystemExit("接收端已中止，請檢查開發目錄的可用空間及設定") from None
        process.stdin = None
        stdout, _ = process.communicate()
    if process.returncode:
        raise SystemExit("開發 source 同步失敗，SSH exit=" + str(process.returncode))
    result = json.loads(stdout)
    if result.get("project") != root.name or result.get("result") != "pass":
        raise SystemExit("開發 source 同步未確認成功")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
