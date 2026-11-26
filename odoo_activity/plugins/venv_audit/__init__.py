"""Opt-in, read-only virtual environment audit over the existing Host transport.

Resolves the full virtual environment path for an Odoo instance (from its live
process or manager configuration/workdir when stopped), detects whether it is
a `uv`-managed or `legacy` virtualenv via `pyvenv.cfg`, reads its Python
version, and collects installed dependencies via `uv pip freeze` or `pip freeze`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from odoo_activity import probes
from odoo_activity.plugins import Plugin
from odoo_activity.plugins._private import create_run_dir, instance_dir, safe_write
from odoo_activity.probes import LOCAL, Host

if TYPE_CHECKING:
    from odoo_activity.probes import Instance

WORK_DIR = Path("/tmp/oa-venv-audit")

VenvType = Literal["uv", "legacy", "odoo.sh"]

_PYTHON_VERSION_RE = re.compile(r"Python\s+(\d+(?:\.\d+){1,2})", re.IGNORECASE)
_EXEC_PATH_RE = re.compile(r"(?:^|[\s=\"'])([^\s\"';&|=]+/bin/[^\s\"';&|]+)")


def _read_pyvenv_cfg(venv_path: str, host: Host) -> str | None:
    """Return contents of `<venv>/pyvenv.cfg`, or None when absent/unreadable."""
    cfg = f"{venv_path}/pyvenv.cfg"
    if not host.is_file(cfg):
        return None
    try:
        return host.read_text(cfg)
    except OSError:
        return None


def _is_venv_dir(path: str, host: Host) -> bool:
    """Return True when `path` looks like a Python virtual environment, not a system prefix."""
    if not path or path in ("/", "/usr", "/usr/local"):
        return False
    if host.is_file(f"{path}/pyvenv.cfg"):
        return True
    # Legacy Python 2 / old virtualenv has no pyvenv.cfg, but does have bin/activate + bin/python.
    return host.is_file(f"{path}/bin/activate") and (
        host.is_file(f"{path}/bin/python") or host.is_file(f"{path}/bin/python3")
    )


def _canonical_path(path: str, host: Host) -> str:
    """Return a clean, resolved absolute path for `path` on `host`."""
    if host.is_local:
        try:
            return str(Path(path).resolve())
        except OSError:
            return os.path.normpath(path)
    res = host.run(["realpath", path])
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return os.path.normpath(path)


def _venv_from_command(cmd: str, host: Host, workdir: str | None = None) -> str | None:
    """Extract the first `<venv>/bin/...` path (absolute or relative to `workdir`) that is a real venv."""
    for match in _EXEC_PATH_RE.finditer(cmd):
        prefix = match.group(1).rsplit("/bin/", 1)[0]
        if prefix.startswith("/"):
            candidate = prefix
        elif workdir and workdir != ".":
            candidate = os.path.normpath(f"{workdir.rstrip('/')}/{prefix}")
        else:
            continue
        if _is_venv_dir(candidate, host):
            return candidate
    return None


def _systemd_exec_start(inst: Instance, host: Host) -> str:
    res = host.run(["systemctl", "--user", "show", inst["name"], "-p", "ExecStart"])
    return res.stdout if res.returncode == 0 else ""


def _venv_from_procs(inst: Instance, target: Host, get_workdir) -> str | None:
    for proc in probes.procs_of(inst, target):
        env_venv = probes._environ_of(proc["pid"], target).get("VIRTUAL_ENV", "").strip()
        if env_venv and _is_venv_dir(env_venv, target):
            return env_venv
        cmd_venv = _venv_from_command(proc["cmd"], target) or _venv_from_command(
            proc["cmd"], target, workdir=get_workdir()
        )
        if cmd_venv:
            return cmd_venv
    return None


def resolve_venv_path(inst: Instance, host: Host = LOCAL) -> str | None:
    """Resolve the full virtual environment path for `inst` on `host`, or None."""
    target = probes.container_host(inst, host)
    workdir: str | None = None

    def get_workdir() -> str:
        nonlocal workdir
        if workdir is None:
            workdir = str(probes.instance_workdir(inst, target))
        return workdir

    # 1. Live processes (master + descendants, so shell/pew wrappers don't hide the real venv).
    proc_venv = _venv_from_procs(inst, target, get_workdir)
    if proc_venv:
        return _canonical_path(proc_venv, target)

    # 2. Stopped (or wrapper) fallback: manager command line / systemd ExecStart.
    cmd = inst.get("command") or (_systemd_exec_start(inst, target) if inst.get("manager") == "systemd" else "")
    if cmd:
        cmd_venv = _venv_from_command(cmd, target) or _venv_from_command(cmd, target, workdir=get_workdir())
        if cmd_venv:
            return _canonical_path(cmd_venv, target)

    # 3. Standard deploy.py / odoo-venv layout: `<workdir>/.venv`.
    wd = get_workdir()
    if wd and wd != ".":
        dot_venv = f"{wd.rstrip('/')}/.venv"
        if _is_venv_dir(dot_venv, target):
            return _canonical_path(dot_venv, target)

    return None


def detect_venv_type(pyvenv_cfg: str | None) -> VenvType:
    """Return `'uv'` if `pyvenv.cfg` has a `uv = ...` entry, else `'legacy'`."""
    if pyvenv_cfg:
        for line in pyvenv_cfg.splitlines():
            if line.strip().startswith("uv ="):
                return "uv"
    return "legacy"


def _parse_version_info(raw: str) -> str | None:
    """Extract a clean X.Y.Z version from a pyvenv.cfg version / version_info value."""
    parts = raw.strip().split(".")
    numeric = [p for p in parts if p.isdigit()][:3]
    return ".".join(numeric) if numeric else None


def _python_binary(venv_path: str, host: Host) -> str | None:
    for name in ("python3", "python"):
        candidate = f"{venv_path}/bin/{name}"
        if host.is_file(candidate):
            return candidate
    return None


def _read_python_binary_version(python: str, host: Host) -> str | None:
    res = host.run([python, "-V"])
    if res.returncode != 0:
        return None
    # Python 2 prints `Python 2.7.x` to stderr; Python 3 prints to stdout.
    combined = f"{res.stdout}\n{res.stderr}"
    match = _PYTHON_VERSION_RE.search(combined)
    return match.group(1) if match else None


def read_python_version(venv_path: str, pyvenv_cfg: str | None, host: Host = LOCAL) -> str | None:
    """Read Python version from `pyvenv.cfg` (`version_info`/`version`), falling back to `python -V`."""
    if pyvenv_cfg:
        for key in ("version_info", "version"):
            for line in pyvenv_cfg.splitlines():
                stripped = line.strip()
                if stripped.startswith(key) and "=" in stripped:
                    lhs, rhs = stripped.split("=", 1)
                    if lhs.strip() == key:
                        parsed = _parse_version_info(rhs)
                        if parsed:
                            return parsed
    python = _python_binary(venv_path, host)
    return _read_python_binary_version(python, host) if python else None


def _run_pip_freeze(pip_bin: str, host: Host) -> tuple[list[str] | None, str]:
    """Run `<pip> freeze --all`, retrying without `--all` for older legacy pip versions."""
    res = host.run(["sh", "-c", f"{shlex.quote(pip_bin)} freeze --all"])
    if res.returncode == 0:
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()], ""
    err = (res.stderr or res.stdout).strip()
    if "--all" in err:
        retry = host.run(["sh", "-c", f"{shlex.quote(pip_bin)} freeze"])
        if retry.returncode == 0:
            return [ln.strip() for ln in retry.stdout.splitlines() if ln.strip()], ""
        err = (retry.stderr or retry.stdout).strip()
    return None, err or f"{pip_bin} freeze exited with {res.returncode}"


def _run_uv_freeze(target_python: str, host: Host) -> tuple[list[str] | None, str]:
    res = host.run(["uv", "pip", "freeze", "--python", target_python])
    if res.returncode == 0:
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()], ""
    err = (res.stderr or res.stdout).strip()
    return None, err or f"uv pip freeze exited with {res.returncode}"


def _freeze_legacy(venv_path: str, pip_bins: list[str], python: str | None, host: Host) -> list[str]:
    last_err = ""
    if pip_bins:
        deps, last_err = _run_pip_freeze(pip_bins[0], host)
        if deps is not None:
            return deps
    if python:
        res = host.run([python, "-m", "pip", "freeze", "--all"])
        if res.returncode != 0 and "--all" in (res.stderr or res.stdout):
            res = host.run([python, "-m", "pip", "freeze"])
        if res.returncode == 0:
            return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        last_err = (res.stderr or res.stdout).strip() or last_err
        deps, uv_err = _run_uv_freeze(python, host)
        if deps is not None:
            return deps
        last_err = last_err or uv_err

    msg = f"failed to freeze legacy venv {venv_path}: {last_err or 'no pip or python binary found'}"
    raise ValueError(msg)


def freeze_deps(venv_path: str, venv_type: VenvType, host: Host = LOCAL) -> list[str]:
    """Return frozen dependency lines for `venv_path` using uv or the venv's pip."""
    pip_bins = [f"{venv_path}/bin/{name}" for name in ("pip", "pip3") if host.is_file(f"{venv_path}/bin/{name}")]
    if venv_type == "uv":
        deps, err = _run_uv_freeze(venv_path, host)
        if deps is not None:
            return deps
        if pip_bins:
            deps, pip_err = _run_pip_freeze(pip_bins[0], host)
            if deps is not None:
                return deps
            err = f"{err}; fallback pip freeze failed: {pip_err}"
        msg = f"failed to freeze uv venv {venv_path}: {err}"
        raise ValueError(msg)

    # Legacy venv: prefer the venv's own pip (uv pip freeze can return empty on legacy/py2 venvs).
    return _freeze_legacy(venv_path, pip_bins, _python_binary(venv_path, host), host)


def _freeze_odoosh(host: Host) -> list[str]:
    """Run `pip freeze` directly on an odoo.sh host (no virtualenv)."""
    last_err = ""
    for pip_bin in ("pip", "pip3"):
        deps, last_err = _run_pip_freeze(pip_bin, host)
        if deps is not None:
            return deps
    res = host.run(["python3", "-m", "pip", "freeze", "--all"])
    if res.returncode != 0 and "--all" in (res.stderr or res.stdout):
        res = host.run(["python3", "-m", "pip", "freeze"])
    if res.returncode == 0:
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    err = (res.stderr or res.stdout).strip() or last_err or "pip freeze failed"
    msg = f"failed to freeze odoo.sh environment: {err}"
    raise ValueError(msg)


def retrieve(inst: Instance, host: Host = LOCAL) -> dict:
    """Return venv path, Python version, type (`uv`|`legacy`|`odoo.sh`), and frozen `deps` for `inst`."""
    target = probes.container_host(inst, host)
    if inst.get("manager") == "odoosh":
        python_version = _read_python_binary_version("python3", target) or _read_python_binary_version("python", target)
        return {
            "venv_path": None,
            "python_version": python_version,
            "type": "odoo.sh",
            "deps": _freeze_odoosh(target),
        }
    venv_path = resolve_venv_path(inst, host)
    if not venv_path:
        msg = f"no virtual environment found for instance {inst['name']}"
        raise ValueError(msg)
    pyvenv_cfg = _read_pyvenv_cfg(venv_path, target)
    venv_type = detect_venv_type(pyvenv_cfg)
    python_version = read_python_version(venv_path, pyvenv_cfg, target)
    deps = freeze_deps(venv_path, venv_type, target)
    return {
        "venv_path": venv_path,
        "python_version": python_version,
        "type": venv_type,
        "deps": deps,
    }


def export(inst: Instance, host: Host = LOCAL, *, output_dir: Path | None = None) -> dict:
    """Retrieve venv audit and write full JSON (including `deps`) to a private 0700 run directory."""
    payload = retrieve(inst, host)
    run = create_run_dir(WORK_DIR, output_dir)
    dest_dir = instance_dir(run, host, inst["name"])
    dest = dest_dir / "venv.json"
    safe_write(dest, json.dumps({"instance": inst["name"], **payload}, indent=2) + "\n")
    return {
        "instance": inst["name"],
        "run_dir": str(run),
        "path": str(dest),
        "venv_path": payload["venv_path"],
        "python_version": payload["python_version"],
        "type": payload["type"],
        "deps_count": len(payload["deps"]),
    }


class VenvAuditPlugin(Plugin):
    """MCP-only virtual environment audit, enabled explicitly at launch."""

    name = "venv-audit"
    default = False
    requires = ()
