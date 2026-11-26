"""Virtual environment audit: venv resolution, uv vs legacy detection, freeze, and MCP gate."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path
from typing import cast

import pytest

from odoo_activity import mcp_server, plugins, probes
from odoo_activity.plugins import venv_audit as va
from odoo_activity.probes import LOCAL, Host, Instance


def _inst(name: str = "odoo.service", **extra: object) -> Instance:
    return cast(Instance, {"name": name, "manager": "systemd", "status": "running", **extra})


class _FakeHost(Host):
    """In-memory remote Host for testing venv-audit without touching the real filesystem."""

    _files: dict[str, str]
    _responses: dict[tuple[str, ...], tuple[int, str, str]]
    commands: list[list[str]]

    def __init__(self, files: dict[str, str], responses: dict[tuple[str, ...], tuple[int, str, str]]) -> None:
        super().__init__(alias="remote")
        object.__setattr__(self, "_files", files)
        object.__setattr__(self, "_responses", responses)
        object.__setattr__(self, "commands", [])

    def is_file(self, path: str | Path) -> bool:
        return str(path) in self._files

    def read_text(self, path: str | Path) -> str:
        key = str(path)
        if key not in self._files:
            raise FileNotFoundError(key)
        return self._files[key]

    def run(self, argv: list[str], input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        rc, out, err = self._responses.get(tuple(argv), (1, "", f"unexpected command: {argv}"))
        return subprocess.CompletedProcess(argv, rc, out, err)


def test_plugin_is_discovered_but_opt_in():
    installed, _ = plugins.load()
    assert any(p.name == "venv-audit" for p in installed)
    assert "venv-audit" not in [p.name for p in plugins.select(installed, [], [])]
    assert [p.name for p in plugins.select(installed, ["venv-audit"], [])] == ["venv-audit"]


def test_mcp_gate_and_instance_lookup(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server, "_resolve_host", lambda *_: LOCAL)
    monkeypatch.setattr(mcp_server, "_enabled_plugins", set())
    with pytest.raises(ValueError, match="venv-audit disabled"):
        mcp_server.venv_audit("odoo.service")

    monkeypatch.setattr(mcp_server, "_enabled_plugins", {"venv-audit"})
    with pytest.raises(ValueError, match="output_dir must be a non-empty"):
        mcp_server.venv_audit("odoo.service", output_dir="   ")
    monkeypatch.setattr(mcp_server, "_find", lambda *_: None)
    with pytest.raises(ValueError, match="no such instance"):
        mcp_server.venv_audit("odoo.service")

    inst = _inst()
    monkeypatch.setattr(mcp_server, "_find", lambda *_: inst)

    def fake_retrieve(actual_inst, host):
        assert actual_inst is inst and host is LOCAL
        return {"venv_path": "/opt/odoo/.venv", "python_version": "3.11.13", "type": "uv", "deps": ["lxml==5.3.0"]}

    monkeypatch.setattr(va, "retrieve", fake_retrieve)
    manifest = mcp_server.venv_audit("odoo.service", output_dir=str(tmp_path))
    assert manifest["instance"] == "odoo.service"
    assert manifest["venv_path"] == "/opt/odoo/.venv"
    assert manifest["python_version"] == "3.11.13"
    assert manifest["type"] == "uv"
    assert manifest["deps_count"] == 1
    assert "lxml==5.3.0" not in str(manifest)
    exported = Path(manifest["path"])
    assert stat.S_IMODE(Path(manifest["run_dir"]).stat().st_mode) == 0o700
    assert stat.S_IMODE(exported.stat().st_mode) == 0o600
    data = json.loads(exported.read_text())
    assert data["deps"] == ["lxml==5.3.0"]


def test_uv_venv_from_live_process_argv(monkeypatch):
    venv = "/opt/odoo/prod/.venv"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "home = /usr/bin\nuv = 0.7.12\nversion_info = 3.12.8\n",
            f"{venv}/bin/python": "",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("uv", "pip", "freeze", "--python", venv): (
                0,
                "lxml==5.3.0\nodoo @ file:///opt/odoo/prod/odoo\n",
                "",
            ),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [{"pid": "42", "cmd": f"{venv}/bin/python {venv}/bin/odoo"}])
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {})

    result = va.retrieve(_inst(), host)
    assert result == {
        "venv_path": venv,
        "python_version": "3.12.8",
        "type": "uv",
        "deps": ["lxml==5.3.0", "odoo @ file:///opt/odoo/prod/odoo"],
    }


def test_legacy_venv_from_virtual_env_uses_pip_freeze(monkeypatch):
    venv = "/home/odoo/.local/share/virtualenvs/legacy16"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "home = /usr/bin\ninclude-system-site-packages = false\nversion = 3.10.12\n",
            f"{venv}/bin/python3": "",
            f"{venv}/bin/pip": "",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("sh", "-c", f"{venv}/bin/pip freeze --all"): (0, "Pillow==9.5.0\npip==23.0.1\n", ""),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [{"pid": "77", "cmd": "python3 odoo-bin -c odoo.conf"}])
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {"VIRTUAL_ENV": venv})

    result = va.retrieve(_inst(), host)
    assert result == {
        "venv_path": venv,
        "python_version": "3.10.12",
        "type": "legacy",
        "deps": ["Pillow==9.5.0", "pip==23.0.1"],
    }


def test_legacy_py2_venv_without_pyvenv_cfg_and_without_pip_all(monkeypatch):
    venv = "/home/odoo/.local/share/virtualenvs/odoo8"
    host = _FakeHost(
        files={
            f"{venv}/bin/activate": "",
            f"{venv}/bin/python": "",
            f"{venv}/bin/pip": "",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            (f"{venv}/bin/python", "-V"): (0, "", "Python 2.7.18\n"),
            ("sh", "-c", f"{venv}/bin/pip freeze --all"): (2, "", "no such option: --all\n"),
            ("sh", "-c", f"{venv}/bin/pip freeze"): (0, "lxml==3.5.0\npsycopg2==2.7.5\n", ""),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [{"pid": "88", "cmd": f"{venv}/bin/python openerp-server"}])
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {})

    result = va.retrieve(_inst(), host)
    assert result == {
        "venv_path": venv,
        "python_version": "2.7.18",
        "type": "legacy",
        "deps": ["lxml==3.5.0", "psycopg2==2.7.5"],
    }


def test_stopped_instance_resolves_from_systemd_execstart_or_workdir(monkeypatch):
    venv = "/opt/odoo/stopped/.venv"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "uv = 0.7.12\nversion_info = 3.11.13.final.0\n",
            f"{venv}/bin/python3": "",
        },
        responses={
            ("systemctl", "--user", "show", "stopped.service", "-p", "ExecStart"): (
                0,
                f"ExecStart={{ path=/bin/bash ; argv[]=/bin/bash -c {venv}/bin/python {venv}/bin/odoo ; }}\n",
                "",
            ),
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("uv", "pip", "freeze", "--python", venv): (0, "Werkzeug==3.0.1\n", ""),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [])

    result = va.retrieve(_inst(name="stopped.service", status="stopped"), host)
    assert result == {
        "venv_path": venv,
        "python_version": "3.11.13",
        "type": "uv",
        "deps": ["Werkzeug==3.0.1"],
    }


def test_system_python_is_not_treated_as_venv(monkeypatch):
    host = _FakeHost(
        files={"/usr/bin/python3": "", "/usr/bin/activate": ""},
        responses={
            ("systemctl", "--user", "show", "sys.service", "-p", "ExecStart"): (0, "ExecStart=/usr/bin/python3\n", ""),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [{"pid": "10", "cmd": "/usr/bin/python3 /usr/bin/odoo"}])
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {})
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("."))

    with pytest.raises(ValueError, match="no virtual environment found"):
        va.retrieve(_inst(name="sys.service"), host)


def test_wrapper_process_resolves_venv_from_descendant(monkeypatch):
    venv = "/opt/odoo/wrapped/.venv"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "uv = 0.7.12\nversion_info = 3.12.4\n",
            f"{venv}/bin/python": "",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("uv", "pip", "freeze", "--python", venv): (0, "lxml==5.3.0\n", ""),
        },
    )
    monkeypatch.setattr(
        probes,
        "procs_of",
        lambda *_: [
            {"pid": "100", "cmd": "/bin/sh /opt/odoo/wrapped/run.sh"},
            {"pid": "101", "cmd": f"{venv}/bin/python {venv}/bin/odoo -c odoo.conf"},
        ],
    )
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {})
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("."))

    result = va.retrieve(_inst(), host)
    assert result == {
        "venv_path": venv,
        "python_version": "3.12.4",
        "type": "uv",
        "deps": ["lxml==5.3.0"],
    }


def test_relative_supervisor_venv_command_resolved_against_workdir(monkeypatch):
    venv = "/srv/app/venv"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "version = 3.10.12\n",
            f"{venv}/bin/python": "",
            f"{venv}/bin/pip": "",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("sh", "-c", f"{venv}/bin/pip freeze --all"): (0, "psycopg2==2.9.9\n", ""),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [])
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/srv/app"))

    inst = _inst(name="odoo-app", manager="supervisor", status="stopped", command="venv/bin/python odoo-bin")
    result = va.retrieve(inst, host)
    assert result == {
        "venv_path": venv,
        "python_version": "3.10.12",
        "type": "legacy",
        "deps": ["psycopg2==2.9.9"],
    }


def test_odoosh_runs_python3_and_pip_freeze_directly():
    host = _FakeHost(
        files={},
        responses={
            ("python3", "-V"): (0, "Python 3.14.4\n", ""),
            ("sh", "-c", "pip freeze --all"): (0, "acme==4.0.0\nlxml==5.3.0\n", ""),
        },
    )
    inst = _inst(name="my-build-main-1234", manager="odoosh")
    result = va.retrieve(inst, host)
    assert result == {
        "venv_path": None,
        "python_version": "3.14.4",
        "type": "odoo.sh",
        "deps": ["acme==4.0.0", "lxml==5.3.0"],
    }


def test_freeze_failure_raises(monkeypatch):
    venv = "/opt/odoo/broken/.venv"
    host = _FakeHost(
        files={
            f"{venv}/pyvenv.cfg": "uv = 0.7.12\nversion_info = 3.11.13\n",
        },
        responses={
            ("realpath", venv): (0, f"{venv}\n", ""),
            ("uv", "pip", "freeze", "--python", venv): (127, "", "uv: command not found"),
        },
    )
    monkeypatch.setattr(probes, "procs_of", lambda *_: [{"pid": "5", "cmd": f"{venv}/bin/python odoo-bin"}])
    monkeypatch.setattr(probes, "_environ_of", lambda *_: {})

    with pytest.raises(ValueError, match="failed to freeze uv venv"):
        va.retrieve(_inst(), host)
