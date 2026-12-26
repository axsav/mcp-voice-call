"""Static checks of the deploy files: compose.yaml and .env.example. No Docker needed."""
import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml  # PyYAML: python -m pip install pyyaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]


class _Loader(yaml.SafeLoader):
    """safe_load rejects the compose tag !reset: read it as a marker."""


def _reset(loader, node):
    value = loader.construct_mapping(node, deep=True) if isinstance(node, yaml.MappingNode) else None
    return {"__reset__": value}


_Loader.add_constructor("!reset", _reset)
CPU = yaml.load((ROOT / "compose.cpu.yaml").read_text(encoding="utf-8"), Loader=_Loader)
INTEL = yaml.load((ROOT / "compose.intel.yaml").read_text(encoding="utf-8"), Loader=_Loader)


def is_reset(value) -> bool:
    return isinstance(value, dict) and "__reset__" in value


def test_services_are_server_stt_tts():
    assert set(SERVICES) == {"server", "stt", "tts"}


def test_only_the_server_publishes_a_port_and_only_through_mvc_bind():
    assert {name for name, s in SERVICES.items() if "ports" in s} == {"server"}
    assert SERVICES["server"]["ports"] == ["${MVC_BIND:-127.0.0.1:8765}:8765"]


def test_every_service_is_hardened_and_restarts():
    for name, s in SERVICES.items():
        assert s["ulimits"]["core"] == 0, name  # a core dump of a crashed process can hold audio and transcripts
        assert s["restart"] == "unless-stopped", name
        assert s["image"].startswith("ghcr.io/axsav/mcp-voice-call-"), name


def test_stt_and_tts_reserve_all_gpus():
    for name in ("stt", "tts"):
        devices = SERVICES[name]["deploy"]["resources"]["reservations"]["devices"]
        assert any(d["driver"] == "nvidia" and d["count"] == "all" and "gpu" in d["capabilities"] for d in devices), name
        assert "gpus" not in SERVICES[name]
    assert "deploy" not in SERVICES["server"]


def test_server_waits_for_healthy_speech_services_and_keeps_its_data():
    depends = SERVICES["server"]["depends_on"]
    assert {k: v["condition"] for k, v in depends.items()} == {"stt": "service_healthy", "tts": "service_healthy"}
    assert "./data:/data" in SERVICES["server"]["volumes"]
    for name in ("stt", "tts"):
        assert "models:/models" in SERVICES[name]["volumes"]
        assert "models" in COMPOSE["volumes"]
        hc = SERVICES[name]["healthcheck"]
        assert "/health" in " ".join(hc["test"]) and hc["start_period"] == "3600s"  # the first start downloads models


COMPOSE_ONLY = {"MVC_UID", "MVC_GID", "MVC_RENDER_GID"}  # read by compose files, not by a service
# baked into each image, not a user setting
IMAGE_ONLY = {"MVC_DEVICE", "MVC_STT_ENGINE", "MVC_TTS_ENGINE", "MVC_CACHE_DIR"}


def _settings_variables() -> set:
    tree = ast.parse((ROOT / "server/src/mvc_server/config.py").read_text(encoding="utf-8"))
    settings = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    return {"MVC_" + n.target.id.upper() for n in settings.body if isinstance(n, ast.AnnAssign)}


def _speech_variables() -> set:
    found = set()
    for path in (ROOT / "speech").glob("*/app/*.py"):
        found |= set(re.findall(r"\bMVC_[A-Z0-9_]+\b", path.read_text(encoding="utf-8")))
    return found


def test_env_example_lists_every_variable_the_services_read():
    listed = set(re.findall(r"^#?\s*(MVC_[A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.MULTILINE))
    # a service may name a compose-only variable in a message (stt's warning names MVC_RENDER_GID) without reading it;
    # test_env_example_lists_the_compose_only_variables checks those
    expected = (_settings_variables() | _speech_variables()) - IMAGE_ONLY - COMPOSE_ONLY
    listed -= COMPOSE_ONLY
    assert len(expected) > 20  # the scans found the sources
    assert expected - listed == set(), "missing from .env.example"
    assert listed - expected == set(), "listed but read by no service"


def test_env_example_sets_nothing_by_default():
    # Every line is a comment or blank: the defaults of the services stay in force until the user opts in.
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        assert not line.strip() or line.lstrip().startswith("#"), line


def test_env_example_lists_the_compose_only_variables():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in COMPOSE_ONLY:
        assert re.search(rf"^# {name}=", text, re.MULTILINE), name


def test_server_runs_as_the_users_own_uid():
    assert SERVICES["server"]["user"] == "${MVC_UID:-1000}:${MVC_GID:-1000}"


def test_build_contexts_have_a_dockerfile_and_the_server_listens_on_all_interfaces():
    for name, s in SERVICES.items():
        assert (ROOT / s["build"]["context"] / "Dockerfile").is_file(), name
    cmd = (ROOT / "server/Dockerfile").read_text(encoding="utf-8")
    assert re.search(r'^CMD \[.*"--listen", "0\.0\.0\.0:8765"\]$', cmd, re.MULTILINE)


def test_readme_lists_every_setting():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    listed = set(re.findall(r"^#?\s*(MVC_[A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.MULTILINE))
    assert len(listed) > 20
    assert {name for name in listed if name not in readme} == set(), "missing from README.md"


DOCKERFILES = {
    "server": "server/Dockerfile",
    "stt": "speech/stt/Dockerfile",
    "tts": "speech/tts/Dockerfile",
    "stt-cpu": "speech/stt/Dockerfile.cpu",
    "tts-cpu": "speech/tts/Dockerfile.cpu",
    "stt-intel": "speech/stt/Dockerfile.intel",
    "tts-intel": "speech/tts/Dockerfile.intel",
}
NOTICES_COPY = "COPY --from=notices THIRD_PARTY_NOTICES.md /usr/share/doc/mcp-voice-call/THIRD_PARTY_NOTICES.md"


def test_notices_copied_into_images():
    # The file lives at the repo root, outside every build context, so each build names the root as the context
    # called "notices" (compose: additional_contexts; the release workflow: build-contexts).
    assert (ROOT / "THIRD_PARTY_NOTICES.md").is_file()
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert release.count("notices=.") == 1  # one matrix build step serves every image
    for name, dockerfile in DOCKERFILES.items():
        assert NOTICES_COPY in (ROOT / dockerfile).read_text(encoding="utf-8").splitlines(), name
        assert SERVICES[name.split("-")[0]]["build"]["additional_contexts"] == {"notices": "."}, name


def test_release_checks_the_tag_against_every_version_before_building():
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    assert release["jobs"]["images"]["needs"] == ["ci", "version"]
    script = release["jobs"]["version"]["steps"][-1]["run"]
    for source in ("client/pyproject.toml", "__init__.py", "compose.yaml", "compose.cpu.yaml", "compose.intel.yaml"):
        assert source in script


VERSION_FILES = ("compose.yaml", "compose.cpu.yaml", "compose.intel.yaml", "client/pyproject.toml",
                 "client/src/mcp_voice_call/__init__.py")


def test_the_release_version_check_finds_the_versions_in_the_files(tmp_path):
    # run the workflow's own script against this checkout, with a tag that matches: it must pass; a wrong one must fail
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    script = release["jobs"]["version"]["steps"][-1]["run"]
    bash = shutil.which("bash")
    python = shutil.which("python3") or shutil.which("python")
    if bash is None or python is None:
        return
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "python3").write_text(f'#!/bin/sh\nexec "{python}" "$@"\n')
    (shim / "python3").chmod(0o755)
    env = dict(os.environ, PATH=f"{shim}{os.pathsep}{os.environ['PATH']}")
    pyproject = (ROOT / "client/pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "(.*)"$', pyproject, re.MULTILINE).group(1)
    good = subprocess.run([bash, "-c", script], cwd=ROOT, env=dict(env, GITHUB_REF_NAME="v" + version),
                          capture_output=True, text=True, check=False)
    assert good.returncode == 0, good.stderr + good.stdout
    bad = subprocess.run([bash, "-c", script], cwd=ROOT, env=dict(env, GITHUB_REF_NAME="v9.9.9"),
                         capture_output=True, text=True, check=False)
    assert bad.returncode == 1 and "differs" in bad.stderr

    def tree_of(name: str) -> Path:
        tree = tmp_path / name
        for file in VERSION_FILES:
            (tree / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / file, tree / file)
        return tree

    def run_in(tree: Path) -> subprocess.CompletedProcess:
        return subprocess.run([bash, "-c", script], cwd=tree, env=dict(env, GITHUB_REF_NAME="v" + version),
                              capture_output=True, text=True, check=False)

    # every image's default tag counts: a stale line in any compose file fails the check too
    for file, suffix in (("compose.yaml", ""), ("compose.cpu.yaml", "-cpu"), ("compose.intel.yaml", "-intel")):
        for image in ("stt", "tts"):
            tree = tree_of(f"{image}{suffix or '-gpu'}")
            compose = (tree / file).read_text(encoding="utf-8")
            stale = f"mcp-voice-call-{image}:${{MVC_VERSION:-{version}}}{suffix}"
            assert stale in compose, (file, image)
            (tree / file).write_text(
                compose.replace(stale, f"mcp-voice-call-{image}:${{MVC_VERSION:-0.0.1}}{suffix}"), encoding="utf-8")
            stale_run = run_in(tree)
            assert stale_run.returncode == 1 and "differs" in stale_run.stderr, (file, image)

    # a compose file without the Intel images is reported, not skipped
    tree = tree_of("no-intel")
    (tree / "compose.intel.yaml").unlink()
    missing = run_in(tree)
    assert missing.returncode == 1 and "differs" in missing.stderr
    assert "missing-stt-intel" in missing.stdout and "missing-tts-intel" in missing.stdout


def test_the_release_builds_the_gpu_cpu_and_intel_images_for_their_architectures():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    release = yaml.safe_load(text)
    include = release["jobs"]["images"]["strategy"]["matrix"]["include"]
    entries = {(entry["name"], entry["suffix"]): entry for entry in include}
    both = "linux/amd64,linux/arm64"
    assert entries[("server", "")]["platforms"] == both
    for name in ("stt", "tts"):
        gpu, cpu, intel = entries[(name, "")], entries[(name, "-cpu")], entries[(name, "-intel")]
        assert gpu["platforms"] == "linux/amd64" and gpu["file"] == "Dockerfile"
        assert cpu["platforms"] == both and cpu["file"] == "Dockerfile.cpu"
        assert intel["platforms"] == "linux/amd64" and intel["file"] == "Dockerfile.intel"
        assert cpu["context"] == gpu["context"] == intel["context"]
    assert len(include) == 7
    step = release["jobs"]["images"]["steps"][-1]
    assert step["with"]["file"] == "${{ matrix.context }}/${{ matrix.file }}"
    assert step["with"]["platforms"] == "${{ matrix.platforms }}"
    tags = step["with"]["tags"]
    assert "${{ steps.version.outputs.value }}${{ matrix.suffix }}" in tags
    assert ":latest${{ matrix.suffix }}" in tags
    uses = [s.get("uses", "").split("@")[0] for s in release["jobs"]["images"]["steps"]]
    assert uses.index("docker/setup-qemu-action") < uses.index("docker/setup-buildx-action")
    assert text.count("notices=.") == 1


def test_images_label_their_licences():
    # the tts image loads GPL-3.0 code in-process (phonemizer-fork, espeak-ng): it says so; the others are Apache-2.0
    expected = {
        "server/Dockerfile": "Apache-2.0",
        "speech/stt/Dockerfile": "Apache-2.0 AND GPL-2.0-or-later",
        "speech/tts/Dockerfile": "Apache-2.0 AND GPL-3.0-or-later",
        "speech/stt/Dockerfile.cpu": "Apache-2.0 AND GPL-2.0-or-later",
        "speech/tts/Dockerfile.cpu": "Apache-2.0 AND GPL-3.0-or-later",
        "speech/stt/Dockerfile.intel": "Apache-2.0",
        "speech/tts/Dockerfile.intel": "Apache-2.0 AND GPL-3.0-or-later",
    }
    for path, licences in expected.items():
        dockerfile = (ROOT / path).read_text(encoding="utf-8")
        found = re.findall(r'^LABEL org\.opencontainers\.image\.licenses="(.*)"$', dockerfile, re.MULTILINE)
        assert found == [licences], path
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Apache-2.0 AND GPL-3.0-or-later" in readme


def test_the_cpu_override_swaps_only_the_speech_services():
    assert set(CPU["services"]) == {"server", "stt", "tts"}
    # the server entry only gives the slower CPU listening a longer timeout
    assert CPU["services"]["server"] == {"environment": {"MVC_STT_TIMEOUT_S": "${MVC_STT_TIMEOUT_S:-60}"}}
    for name in ("stt", "tts"):
        s = CPU["services"][name]
        assert s["image"] == f"ghcr.io/axsav/mcp-voice-call-{name}:${{MVC_VERSION:-0.1.1}}-cpu"
        assert s["build"]["dockerfile"] == "Dockerfile.cpu"
        assert is_reset(s["deploy"])  # the GPU reservation is removed
    env = CPU["services"]["stt"]["environment"]
    assert env["MVC_STT_MODEL"] == "${MVC_STT_MODEL:-small}" and env["MVC_STT_COMPUTE"] == "${MVC_STT_COMPUTE:-int8}"


def test_cpu_dockerfiles_run_on_the_cpu_as_the_shared_user():
    for name in ("stt", "tts"):
        text = (ROOT / f"speech/{name}/Dockerfile.cpu").read_text(encoding="utf-8")
        assert re.search(r"^ENV .*MVC_DEVICE=cpu", text, re.MULTILINE), name
        assert "useradd --uid 10001" in text and "chown 10001:10001 /models" in text and "USER 10001" in text, name
        assert "nvidia" not in text.lower() and "cu128" not in text, name
    assert "python3 -m venv /opt/venv" in (ROOT / "speech/stt/Dockerfile.cpu").read_text(encoding="utf-8")
    assert "torch.version.cuda is None" in (ROOT / "speech/tts/Dockerfile.cpu").read_text(encoding="utf-8")


def test_the_intel_override_swaps_only_the_speech_services():
    assert set(INTEL["services"]) == {"server", "stt", "tts"}
    # the server entry only gives listening the longer timeout, which the CPU fallback needs
    assert INTEL["services"]["server"] == {"environment": {"MVC_STT_TIMEOUT_S": "${MVC_STT_TIMEOUT_S:-60}"}}
    for name in ("stt", "tts"):
        s = INTEL["services"][name]
        assert s["image"] == f"ghcr.io/axsav/mcp-voice-call-{name}:${{MVC_VERSION:-0.1.1}}-intel", name
        assert s["build"] == {"dockerfile": "Dockerfile.intel"}, name  # the context comes from compose.yaml
        assert is_reset(s["deploy"]), name  # the NVIDIA reservation is removed
        assert "cache:/cache" in s["volumes"], name  # OpenVINO's compiled models
        assert not s.get("privileged"), name
    stt, tts = INTEL["services"]["stt"], INTEL["services"]["tts"]
    assert stt["devices"] == ["/dev/dri:/dev/dri"]
    assert len(stt["group_add"]) == 1 and stt["group_add"][0].startswith("${MVC_RENDER_GID:?")
    assert stt["environment"]["MVC_STT_MODEL"] == "${MVC_STT_MODEL:-large-v3-turbo}"
    assert stt["environment"]["MVC_STT_DEVICE"] == "${MVC_STT_DEVICE:-gpu}"
    assert tts["environment"]["MVC_TTS_THREADS"] == "${MVC_TTS_THREADS:-4}"
    assert "devices" not in tts and "group_add" not in tts  # speaking runs on the CPU
    assert "cache" in INTEL["volumes"]


def test_intel_dockerfiles_run_openvino_as_the_shared_user():
    for name in ("stt", "tts"):
        text = (ROOT / f"speech/{name}/Dockerfile.intel").read_text(encoding="utf-8")
        cpu = (ROOT / f"speech/{name}/Dockerfile.cpu").read_text(encoding="utf-8")
        upper = name.upper()
        assert re.search(rf"^ENV .*MVC_{upper}_ENGINE=openvino", text, re.MULTILINE), name
        assert re.search(rf"^\s*MVC_CACHE_DIR=/cache/{name}\b", text, re.MULTILINE), name
        assert "useradd --uid 10001" in text and "USER 10001" in text, name
        assert text.splitlines()[0] == cpu.splitlines()[0] and text.startswith("FROM python:3.12-slim@sha256:"), name
        for absent in ("nvidia", "cu128", "faster-whisper", "faster_whisper"):
            assert absent not in text.lower(), (name, absent)
    stt = (ROOT / "speech/stt/Dockerfile.intel").read_text(encoding="utf-8")
    tts = (ROOT / "speech/tts/Dockerfile.intel").read_text(encoding="utf-8")
    assert "torch" not in stt
    # in the tts image torch is named only by the build check that fails when PyTorch is installed
    torch_lines = [line for line in tts.splitlines() if "torch" in line]
    assert len(torch_lines) == 1 and "find_spec('torch') is None" in torch_lines[0], torch_lines
    assert torch_lines[0].startswith("RUN ")
    assert "python3 -m venv /opt/venv" in stt
    # Intel's GPU driver: every file in the checksum list comes from Intel's GitHub releases and is checked
    listed = (ROOT / "speech/stt/intel-gpu.sha256").read_text(encoding="utf-8").splitlines()
    assert len(listed) == 4
    files = [re.fullmatch(r"[0-9a-f]{64}  (\S+\.deb)", line).group(1) for line in listed]
    assert "COPY intel-gpu.sha256 " in stt and "sha256sum -c intel-gpu.sha256" in stt
    assert "awk '{print $2}' intel-gpu.sha256" in stt  # the list drives the downloads
    urls = set(re.findall(r"https://[^\s;\"']+", stt)) - {"https://github.com/axsav/mcp-voice-call"}
    assert urls and all(u.startswith("https://github.com/intel/") for u in urls), urls
    igc = next(u for u in urls if "/intel-graphics-compiler/releases/download/v" in u)
    neo = next(u for u in urls if "/compute-runtime/releases/download/" in u)
    for file in files:
        if file.startswith("intel-igc"):  # the compiler's files name the release they come from
            assert "_" + igc.rsplit("/v", 1)[1] + "+" in file, (file, igc)
    assert any(file.startswith("intel-opencl-icd_" + neo.rsplit("/", 1)[1]) for file in files), neo
    # one RUN fetches, checks and installs the driver: it stops at the first failure, and nothing is installed
    # before every file has passed its checksum
    instructions = re.split(r"\n(?=[A-Z]+ |#)", stt)
    driver = next(i for i in instructions if i.startswith("RUN ") and "sha256sum -c" in i)
    assert driver.startswith("RUN set -e;"), driver
    steps = ['curl -fsSLO "$url/$f"', "sha256sum -c intel-gpu.sha256",
             "apt-get install -y --no-install-recommends ./*.deb", "apt-get purge -y curl"]
    positions = [driver.find(step) for step in steps]
    assert -1 not in positions and positions == sorted(positions), dict(zip(steps, positions))


def test_intel_tts_dockerfile_and_the_intel_requirements():
    tts = (ROOT / "speech/tts/Dockerfile.intel").read_text(encoding="utf-8")
    assert "python -m spacy download en_core_web_sm" in tts
    assert not re.search(r"apt-get install[^\n]*espeak-ng", tts)  # espeak-ng comes from espeakng-loader
    pins = {}
    for name in ("stt", "tts"):
        lines = (ROOT / f"speech/{name}/requirements.intel.txt").read_text(encoding="utf-8").splitlines()
        requirements = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
        for line in requirements:
            assert re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+", line), (name, line)
        pins[name] = dict(line.split("==") for line in requirements)
        for absent in ("torch", "kokoro", "faster-whisper", "faster_whisper"):
            assert absent not in "\n".join(requirements).lower(), (name, absent)
    tts_text = (ROOT / "speech/tts/requirements.intel.txt").read_text(encoding="utf-8")
    assert "[en]" not in "\n".join(line for line in tts_text.splitlines() if not line.startswith("#"))
    assert "misaki[" not in tts_text
    for package, version in {"misaki": "0.9.4", "spacy": "3.8.21", "num2words": "0.5.14",
                             "openvino": "2026.5.1"}.items():
        assert pins["tts"].get(package) == version, package
    for package, version in {"openvino": "2026.5.1", "openvino-genai": "2026.5.1.0",
                             "openvino-tokenizers": "2026.5.1.0"}.items():
        assert pins["stt"].get(package) == version, package


def test_gpu_dockerfiles_name_their_device():
    for name in ("stt", "tts"):
        assert re.search(r"^ENV .*MVC_DEVICE=cuda", (ROOT / f"speech/{name}/Dockerfile").read_text(encoding="utf-8"),
                         re.MULTILINE), name


def test_readme_explains_how_to_choose_and_leave_the_cpu_setup():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docker compose -f compose.yaml -f compose.cpu.yaml up -d" in readme
    assert "COMPOSE_FILE" in readme
    assert "COMPOSE_PATH_SEPARATOR=:\nCOMPOSE_FILE=compose.yaml:compose.cpu.yaml" in readme
    assert "-f compose.yaml -f compose.cpu.yaml`." in readme
    assert "To go back to the GPU setup, remove the `COMPOSE_FILE` line and run `docker compose up -d`." in readme


def test_readme_explains_how_to_choose_and_leave_the_intel_setup():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docker compose -f compose.yaml -f compose.intel.yaml up -d" in readme
    assert "docker compose -f compose.yaml -f compose.intel.yaml -f compose.network.yaml up -d" in readme
    assert "COMPOSE_PATH_SEPARATOR=:\nCOMPOSE_FILE=compose.yaml:compose.intel.yaml\nMVC_RENDER_GID=" in readme
    assert "`stat -c %g /dev/dri/renderD128`" in readme
    assert "**Intel setup** (Linux" in readme
    assert "listening runs on the CPU and will be slow:" in readme  # the stt warning, as the troubleshooting quotes it


def test_ci_checks_and_builds_the_intel_setup():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["compose-config"]["steps"]
    for command, public in (("docker compose -f compose.yaml -f compose.intel.yaml config -q", False),
                            ("docker compose -f compose.yaml -f compose.intel.yaml -f compose.network.yaml config -q",
                             True)):
        step = next(s for s in steps if s.get("run") == command)
        assert "MVC_RENDER_GID" in step["env"], command
        assert ("MVC_PUBLIC_URL" in step["env"]) == public, command
    job = ci["jobs"]["build-intel"]
    uses = [s.get("uses", "").split("@")[0] for s in job["steps"]]
    assert "docker/setup-buildx-action" in uses and "docker/setup-qemu-action" not in uses  # amd64 only
    builds = {s["with"]["file"]: s["with"] for s in job["steps"] if s.get("uses", "").startswith("docker/build-push-action@")}
    assert set(builds) == {"speech/stt/Dockerfile.intel", "speech/tts/Dockerfile.intel"}
    for file, build in builds.items():
        assert build["context"] == file.rsplit("/", 1)[0], file
        assert build["platforms"] == "linux/amd64" and build["push"] is False, file
        assert build["build-contexts"] == "notices=.", file


# --- the network overlay -----------------------------------------------------------------------------------------

NETWORK = yaml.safe_load((ROOT / "compose.network.yaml").read_text(encoding="utf-8")) \
    if (ROOT / "compose.network.yaml").is_file() else {}


def _config_ok(*files: str) -> subprocess.CompletedProcess:
    command = ["docker", "compose"]
    for name in files:
        command += ["-f", name]
    env = {**os.environ, "MVC_PUBLIC_URL": "https://192.168.1.50:8443", "MVC_RENDER_GID": "990"}
    env.pop("COMPOSE_FILE", None)
    return subprocess.run(command + ["config", "-q"], cwd=ROOT, env=env, capture_output=True, text=True, check=False)


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker compose")
@pytest.mark.parametrize("files", [("compose.yaml", "compose.network.yaml"),
                                   ("compose.yaml", "compose.cpu.yaml", "compose.network.yaml"),
                                   ("compose.yaml", "compose.intel.yaml", "compose.network.yaml")])
def test_network_overlay_layers_on_every_setup(files):
    result = _config_ok(*files)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker compose")
def test_the_intel_setup_refuses_to_start_without_the_render_group(tmp_path):
    empty = tmp_path / "empty.env"  # not the checkout's .env, which may set it
    empty.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("COMPOSE_FILE", "MVC_RENDER_GID")}
    result = subprocess.run(["docker", "compose", "--env-file", str(empty), "-f", "compose.yaml",
                             "-f", "compose.intel.yaml", "config", "-q"],
                            cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "MVC_RENDER_GID" in result.stderr


def test_caddy_pinned_by_digest():
    assert re.fullmatch(r"caddy:2[^@]*@sha256:[0-9a-f]{64}", NETWORK["services"]["caddy"]["image"])


def test_caddy_ports_and_volume():
    caddy = NETWORK["services"]["caddy"]
    assert caddy["ports"] == ["${MVC_NETWORK_PORT:-8443}:${MVC_NETWORK_PORT:-8443}", "${MVC_CERT_PORT:-8080}:80"]
    assert "caddy-data:/data" in caddy["volumes"] and "caddy-data" in NETWORK["volumes"]
    assert not any(v.startswith("./data") for v in caddy["volumes"])
    assert caddy["restart"] == "unless-stopped"


def test_server_never_mounts_caddy_data():
    server = NETWORK["services"]["server"]
    assert "volumes" not in server and "caddy-data" not in str(server)
    assert set(NETWORK["services"]) == {"server", "caddy"}


def test_overlay_requires_public_url():
    text = (ROOT / "compose.network.yaml").read_text(encoding="utf-8")
    assert "${MVC_PUBLIC_URL:?" in text
    for name in ("caddy", "server"):
        assert NETWORK["services"][name]["environment"]["MVC_PUBLIC_URL"].startswith("${MVC_PUBLIC_URL:?"), name
    env = NETWORK["services"]["server"]["environment"]
    assert env["MVC_NETWORK_PORT"] == "${MVC_NETWORK_PORT:-8443}" and env["MVC_CERT_PORT"] == "${MVC_CERT_PORT:-8080}"


def test_caddyfile_serves_only_the_root_on_plain_http():
    text = (ROOT / "network/Caddyfile").read_text(encoding="utf-8")
    for line in ("local_certs", "skip_install_trust", "auto_https disable_redirects", "admin off",
                 "default_sni {$MVC_PUBLIC_HOST}", "{$MVC_PUBLIC_URL}", "tls internal", "reverse_proxy server:8765",
                 "http://:80", "/data/caddy/pki/authorities/local", "/root.crt", "application/x-x509-ca-cert"):
        assert line in text, line
    assert "header_up" not in text  # the Host header goes through as it came


def test_the_proxy_logs_requests_from_the_network_without_the_headers_that_carry_secrets():
    text = (ROOT / "network/Caddyfile").read_text(encoding="utf-8")
    site, plain_http = text.split("{$MVC_PUBLIC_URL} {")[1].split("http://:80")
    assert "log {" in site and "wrap json" in site
    for line in ("request>headers>Authorization delete", "request>headers>Cookie delete"):
        assert line in site, line
    # the container's output, which compose keeps within a size limit: no file to rotate, and no way to fill the disk
    assert not any(line.strip().startswith("output") for line in site.splitlines())
    assert NETWORK["services"]["caddy"]["logging"] == {"driver": "local", "options": {"max-size": "10m", "max-file": "5"}}
    assert "log" not in plain_http.split("#")[0]


def test_a_release_publishes_only_after_the_ci_checks_pass():
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert "workflow_call" in ci[True]                                   # yaml reads the key "on" as True
    jobs = release["jobs"]
    assert jobs["ci"]["uses"] == "./.github/workflows/ci.yml"
    assert "ci" in jobs["images"]["needs"] and "ci" in jobs["client-build"]["needs"]
    assert jobs["client"]["needs"] == ["images", "client-build"]


def test_the_job_that_can_publish_to_pypi_builds_nothing():
    # the build runs code from the build tools; the PyPI identity is in a job that only uploads what was built
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    publish, build = jobs["client"], jobs["client-build"]
    assert publish["permissions"] == {"id-token": "write"} and publish["environment"] == "pypi"
    assert all("run" not in step for step in publish["steps"])
    assert [step["uses"].split("@")[0] for step in publish["steps"]] == [
        "actions/download-artifact", "pypa/gh-action-pypi-publish"]
    assert build["permissions"] == {"contents": "read"} and "environment" not in build
    assert any(step.get("run") == "uv build" for step in build["steps"])
    for name, job in jobs.items():
        if name != "client":
            assert "id-token" not in job.get("permissions", {}), name


def test_the_build_tools_of_the_release_are_pinned():
    import re

    import tomllib

    for package in ("client", "server"):
        requires = tomllib.loads((ROOT / package / "pyproject.toml").read_text(encoding="utf-8"))["build-system"]["requires"]
        assert all(re.fullmatch(r"[a-z0-9-]+==[0-9.]+", r) for r in requires), (package, requires)
    build = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]["client-build"]
    uv = next(step for step in build["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", uv["with"]["version"])


def test_every_action_in_the_workflows_is_pinned_to_a_commit():
    import re
    for name in ("ci.yml", "release.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        for used in re.findall(r"uses: (\S+)", text):
            assert used.startswith("./") or re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", used), used
