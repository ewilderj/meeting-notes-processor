"""Service runtimes are prepared before startup using the caller's uv config."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("offline", [False, True])
def test_runtime_preparation_uses_script_metadata_and_persistent_python(tmp_path, offline):
    tools = tmp_path / "tools"
    tools.mkdir()
    log = tmp_path / "commands"
    command = tools / "uv"
    command.write_text(
        '#!/bin/bash\n'
        'printf "%s|%s|%s\\n" "$*" "$UV_CONFIG_FILE" "$UV_OFFLINE" >> "$COMMAND_LOG"\n'
    )
    command.chmod(0o755)
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    python = runtime / "bin/python"
    python.write_text("#!/bin/bash\nexit 0\n")
    python.chmod(0o755)
    config = tmp_path / "uv.toml"
    script = tmp_path / "service.py"
    env = {
        **os.environ,
        "PATH": f"{tools}:/usr/bin:/bin",
        "COMMAND_LOG": str(log),
        "UV_OFFLINE": str(offline).lower(),
        "UV_CONFIG_FILE": str(config),
    }
    installer = Path(__file__).parents[1] / "transcriber/server/prepare-runtime.sh"
    subprocess.run(
        ["bash", str(installer), str(runtime), str(script)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    commands = log.read_text().splitlines()
    suffix = f"|{config}|{str(offline).lower()}"
    assert commands == [
        f"pip install --python {python} --requirements {script}{suffix}",
        f"pip check --python {python}{suffix}",
    ]


def test_runtime_preparation_honours_uv_wrapper(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    log = tmp_path / "commands"
    wrapper = tools / "wrap"
    wrapper.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n')
    wrapper.chmod(0o755)
    runtime = tmp_path / "runtime"
    installer = Path(__file__).parents[1] / "transcriber/server/prepare-runtime.sh"
    subprocess.run(
        ["bash", str(installer), str(runtime), "service.py"],
        env={
            **os.environ,
            "PATH": f"{tools}:/usr/bin:/bin",
            "COMMAND_LOG": str(log),
            "RUNTIME_UV": "wrap -- uv",
        },
        check=True,
        capture_output=True,
        text=True,
    )
    assert [line.split()[:3] for line in log.read_text().splitlines()] == [
        ["--", "uv", "venv"],
        ["--", "uv", "pip"],
        ["--", "uv", "pip"],
    ]


def test_runtime_preparation_propagates_install_failure(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    python = runtime / "bin/python"
    python.touch()
    python.chmod(0o755)
    uv = tools / "uv"
    uv.write_text("#!/bin/bash\nexit 17\n")
    uv.chmod(0o755)
    installer = Path(__file__).parents[1] / "transcriber/server/prepare-runtime.sh"
    result = subprocess.run(
        ["bash", str(installer), str(runtime), "service.py"],
        env={**os.environ, "PATH": f"{tools}:/usr/bin:/bin", "UV_OFFLINE": "false"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 17
    assert "Runtime ready" not in result.stdout
