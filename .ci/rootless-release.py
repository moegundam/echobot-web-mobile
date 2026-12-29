"""Offline application smoke and artifact checks on an isolated rootless engine.

Run only from a clean git archive in a private temporary directory. No host
sockets are mounted, no registry push is performed and no existing project,
network, bind-mounted application data or published port is accepted as input.
"""
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import Request, urlopen
import uuid


ROOT = Path(__file__).resolve().parents[1]


def command(*args, stdin=None, timeout=180):
    result = subprocess.run(
        args, input=stdin, stdout=subprocess.PIPE, check=True, timeout=timeout, text=True, cwd=ROOT,
    )
    return result.stdout.strip()


def docker(*args, **options):
    return command("docker", "--host", os.environ["DOCKER_HOST"], *args, **options)


def require_rootless():
    uid = os.getuid()
    path = Path(f"/run/user/{uid}/docker.sock")
    if not uid or os.environ.get("DOCKER_HOST") != "unix://" + str(path):
        raise ValueError("Only the current user's rootless engine is supported")
    if path.is_symlink() or not path.is_socket() or path.stat().st_uid != uid:
        raise ValueError("Expected a private rootless socket")
    for key in ("DOCKER_CONTEXT", "BUILDX_BUILDER", "COMPOSE_FILE", "COMPOSE_PROJECT_NAME"):
        if os.environ.get(key):
            raise ValueError(f"Unexpected override: {key}")
    if "name=rootless" not in json.loads(docker("info", "--format", "{{json .SecurityOptions}}")):
        raise ValueError("Rootless operation required")


def scan_summary(path, digest):
    report = json.loads(path.read_text())
    if report.get("Metadata", {}).get("ImageID") != digest or not report.get("Results"):
        raise ValueError("Scan is empty or is for another image")
    if not any(result.get("Type") == "wolfi" for result in report["Results"]):
        raise ValueError("Missing OS package scan")
    counts = Counter(
        item["Severity"] for result in report["Results"] for item in result.get("Vulnerabilities", [])
    )
    if counts["HIGH"] or counts["CRITICAL"]:
        raise ValueError(f"Image release gate failed: {dict(counts)}")
    return dict(counts)


def inventory(image, name, out):
    digest = docker("image", "inspect", "--format", "{{.Id}}", image)
    sbom = out / f"{name}.cdx.json"
    scan = out / f"{name}.trivy.json"
    command("syft", "scan", "docker:" + digest, "-q", "-o", "cyclonedx-json=" + str(sbom), timeout=300)
    if not json.loads(sbom.read_text()).get("components"):
        raise ValueError("No components in image SBOM")
    command("trivy", "image", "--image-src", "docker", "--scanners", "vuln", "--quiet",
            "--format", "json", "--output", str(scan), digest, timeout=300)
    return {"image": digest, "findings": scan_summary(scan, digest)}


def request(url, body=None):
    headers = {"Content-Type": "application/json"}
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    with urlopen(Request(url, data=data, headers=headers), timeout=10) as response:
        if response.status != 200:
            raise ValueError("Unexpected response from test ingress")
        return response.read()


def verify_network(networks, project):
    # Compose v5 emits an empty IPAM block even when none was configured.
    default = {"name": project + "_default"}
    if networks not in ({"default": default}, {"default": {**default, "ipam": {}}}):
        raise ValueError("Unexpected network mapping")


CHECK_ASSETS = """
from pathlib import Path
import sys
from io import BytesIO
import hashlib
import json
from PIL import Image, ImageMath, _imagingmath
variant = sys.argv[1]
binary = Path(_imagingmath.__file__)
installed = json.loads(binary.with_name("_echobot_pillow_backport.json").read_text())
digest = installed.pop("extension_sha256")
assert installed == json.loads(sys.argv[2])
assert hashlib.sha256(binary.read_bytes()).hexdigest() == digest
a = Image.new("I", (1, 1), -(2**31))
b = Image.new("I", (1, 1), -1)
assert ImageMath.lambda_eval(lambda x: x["a"] / x["b"], a=a, b=b).getpixel((0, 0)) == -(2**31)
assert ImageMath.lambda_eval(lambda x: x["a"] % x["b"], a=a, b=b).getpixel((0, 0)) == 0
for codec in ("PNG", "JPEG", "WEBP"):
    buffer = BytesIO()
    Image.new("RGB", (4, 3), "blue").save(buffer, format=codec)
    with Image.open(buffer) as decoded:
        decoded.load()
        assert decoded.size == (4, 3) and decoded.format == codec
print(digest)
for tree in ("builtin_live2d", "builtin_stage_backgrounds"):
    directory = Path("/app/echobot/app") / tree
    assert directory.is_dir()
    assert any(p.is_file() for p in directory.rglob("*")) == (variant != "light")
assert any(p.is_file() for p in Path("/app/assets").rglob("*")) == (variant == "full")
assert Path("/app/echobot/app/web/vendor/mathjax/tex-svg.js").is_file()
"""


def exercise_variant(project, variant, image, out):
    # Normalize Compose into a one-off file, with no persistent environment overrides.
    base = ["compose", "--project-name", project]
    spec = json.loads(docker(*base, "-f", "compose.yaml", "config", "--format", "json"))
    app = spec["services"]["echobot"]
    app.pop("build")
    app["image"] = image
    app["environment"].update({
        "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
        "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
        "ECHOBOT_TTS_KOKORO_AUTO_DOWNLOAD": "false",
        "ECHOBOT_REQUIRE_WEB_BUNDLE": "1",
    })
    ingress = spec["services"]["ingress"]
    ingress["ports"] = ["127.0.0.1::8080"]
    for service in (app, ingress):
        service["restart"] = "no"
        service["healthcheck"]["interval"] = "3s"
    if spec["volumes"] != {"echobot_data": {"name": project + "_echobot_data"}}:
        raise ValueError("Unexpected volume mapping")
    verify_network(spec["networks"], project)
    if len(app["volumes"]) != 1 or app["volumes"][0]["type"] != "volume":
        raise ValueError("Unexpected persistent storage")
    spec["networks"]["default"]["internal"] = True
    # An internal-only bridge cannot publish a host port. Only the ingress
    # receives a second project-local bridge for its loopback health probe.
    spec["networks"]["probe"] = {"name": project + "_probe"}
    ingress["networks"]["probe"] = None
    config = out / f"{variant}.json"
    config.write_text(json.dumps(spec, ensure_ascii=False))
    os.environ["COMPOSE_FILE"] = str(config)
    try:
        docker(*base, "up", "--detach", "--no-build", "--wait", "--wait-timeout", "90")
        record = (ROOT / "security/pillow-backport.json").read_text()
        digest = docker(*base, "exec", "-T", "echobot", "python", "-c", CHECK_ASSETS, variant, record)
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Missing Pillow extension digest")
        address = docker(*base, "port", "ingress", "8080")
        if not re.fullmatch(r"127\.0\.0\.1:\d+", address):
            raise ValueError(f"Expected a dynamic loopback port, got {address!r}")
        url = "http://" + address
        if b"/web/assets/dist/" not in request(url + "/admin"):
            raise ValueError("Compiled admin UI missing")
        name = "synthetic-" + variant
        request(url + "/api/sessions", {"name": name})
        before = json.loads(request(url + "/api/sessions/" + name))
        command(sys.executable, "scripts/compose_replacement_smoke.py",
                "--project-name", project, "--app-image", image, "--base-url", url)
        after = json.loads(request(url + "/api/sessions/" + name))
        if before != after or after["name"] != name:
            raise ValueError("Session changed across app replacement")
        print(variant, "healthy, compiled UI, app replacement, DNS recovery and session continuity", flush=True)
        return digest
    finally:
        # The generated project owns only its disposable fixture.
        docker(*base, "down", "--volumes", "--timeout", "10")
        os.environ.pop("COMPOSE_FILE", None)


def ingress_smoke(image, nginx):
    config = ROOT / "deploy/nginx/echobot.conf"
    # Share one private loopback between the real ingress and the upstream fixture.
    container = docker("run", "--detach", "--network", "none", "--read-only",
                       "--cap-drop", "ALL", "--user", "65532:65532", "--tmpfs", "/tmp",
                       "--security-opt", "no-new-privileges:true",
                       "--volume", f"{config}:/etc/nginx/nginx.conf:ro", nginx)
    try:
        result = docker("run", "--rm", "--interactive", "--network", "container:" + container,
                        "--read-only", "--cap-drop", "ALL", "--tmpfs", "/tmp",
                        "--security-opt", "no-new-privileges:true", image, "python", "-",
                        "--manage-mock-upstream", stdin=(ROOT / "scripts/ingress_smoke.py").read_text())
        print("Nginx stream and upload checks", json.loads(result)["health_status"], flush=True)
    finally:
        docker("rm", "--force", container)


def run(revision, output):
    if not re.fullmatch("[a-f0-9]{40}", revision) or not output.is_absolute() or ROOT in output.parents:
        raise ValueError("Provide a commit SHA and a fresh absolute output path outside the archive")
    for name in (".git", ".env", ".echobot", "docker.env.local", "compose.override.yaml"):
        if (ROOT / name).exists():
            raise ValueError("Expected a clean git archive")
    require_rootless()
    output.mkdir(mode=0o700)
    inputs = output / "runtime-inputs.json"
    command(sys.executable, ".ci/runtime-checks.py", str(inputs))
    manifest = json.loads(inputs.read_text())
    nginx = manifest["ingress"]
    os.environ["ECHOBOT_IMAGE_SHA256"] = "0" * 64
    for file in ("compose.yaml", "compose.production.yaml"):
        docker("compose", "-p", "echobot-validate", "-f", file, "config", "--quiet")
    docker("pull", "--quiet", nginx)
    evidence = {"ingress": inventory(nginx, "ingress", output)}
    for variant in ("standard", "full", "light"):
        project = "echobot-rc-" + uuid.uuid4().hex
        image = f"echobot-release-test:{variant}-{revision[:12]}-{project[-8:]}"
        docker("build", "--quiet", "--build-arg", "ECHOBOT_RUNTIME_VARIANT=" + variant,
               "--label", "org.opencontainers.image.revision=" + revision, "--tag", image, ".", timeout=1200)
        info = json.loads(docker("image", "inspect", image))[0]
        if info["Config"]["Labels"]["org.opencontainers.image.revision"] != revision:
            raise ValueError("Incorrect image revision")
        if info["Config"]["User"] != "65532:65532":
            raise ValueError("Unexpected runtime identity")
        evidence[variant] = inventory(image, variant, output)
        print(variant, evidence[variant], flush=True)
        if variant == "standard":
            ingress_smoke(image, nginx)
        evidence[variant]["pillow_extension_sha256"] = exercise_variant(project, variant, image, output)
    result = {"revision": revision, "images": evidence, "input_sha256": manifest["input_sha256"]}
    (output / "verified.json").write_text(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
