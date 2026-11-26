"""Opt-in, read-only instance configuration & launcher export over Host transport.

Exports an Odoo instance's raw launcher configuration (systemd unit or
supervisor program `.conf`), its Odoo config file (`config/odoo.conf` with
fallback to `config/server.conf` or the instance's `-c` path), and
`config/server.env` when present into a fresh private (`0700`) run directory
under `/tmp/oa-config-audit` for parsing by external tools — returning only a
manifest of paths and `pg_role` privileges, never file contents or secrets.
"""

from __future__ import annotations

import configparser
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from odoo_activity import probes
from odoo_activity.plugins import Plugin
from odoo_activity.plugins._private import create_run_dir, instance_dir, safe_write, slug
from odoo_activity.probes import LOCAL, Host

if TYPE_CHECKING:
    from odoo_activity.probes import Instance

# Raw config files may contain admin_passwd / db_password / SMTP & API secrets:
# same private scratch-dir discipline as users-audit and password-audit.
WORK_DIR = Path("/tmp/oa-config-audit")

_SUPERVISOR_CONFD_DIRS = (probes.SUPERVISOR_CONFD, Path("/etc/supervisor/conf.d"))
_BENIGN_VALUES = {"", "false", "none", "null"}
_PG_ROLE_SQL = (
    "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolcanlogin"
    " FROM pg_catalog.pg_roles WHERE rolname = :'role'"
)
_PG_ROLE_RIGHTS = ("SUPERUSER", "CREATEDB", "CREATEROLE", "LOGIN")


def _read_raw_optional(path: str, host: Host) -> tuple[str, str] | None:
    if not host.is_file(path):
        return None
    try:
        return path, host.read_text(path)
    except OSError:
        return None


def _systemd_launcher(name: str, host: Host) -> tuple[str | None, str | None]:
    path: str | None = None
    show = host.run(["systemctl", "--user", "show", name, "-p", "FragmentPath"])
    if show.returncode == 0:
        for line in show.stdout.splitlines():
            if line.startswith("FragmentPath="):
                candidate = line.split("=", 1)[1].strip()
                if candidate:
                    path = candidate
                    break

    cat = host.run(["systemctl", "--user", "cat", "--no-pager", name])
    raw: str | None = None
    if cat.returncode == 0 and cat.stdout.strip():
        raw = cat.stdout
        if path is None:
            for line in raw.splitlines():
                if line.startswith("# /"):
                    path = line[2:].strip()
                    break
    elif path and host.is_file(path):
        try:
            raw = host.read_text(path)
        except OSError:
            raw = None

    return path, raw


def _supervisor_launcher(name: str, host: Host) -> tuple[str | None, str | None]:
    for conf_dir in _SUPERVISOR_CONFD_DIRS:
        for path in host.glob(str(conf_dir / "*.conf")):
            try:
                raw = host.read_text(path)
            except OSError:
                continue
            parser = configparser.RawConfigParser(strict=False)
            try:
                parser.read_string(raw)
            except configparser.Error:
                continue
            programs = {s.split(":", 1)[1].strip() for s in parser.sections() if s.startswith("program:")}
            if name in programs:
                return path, raw
    return None, None


def _parse_odoo_conf(raw: str | None) -> configparser.RawConfigParser | None:
    if not raw:
        return None
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(raw)
    except configparser.Error:
        return None
    return parser


def _conf_opt(parser: configparser.RawConfigParser | None, key: str) -> str | None:
    if parser is None or not parser.has_section("options"):
        return None
    val = parser.get("options", key, fallback="").strip()
    return None if val.strip("\"'").lower() in _BENIGN_VALUES else val


def _check_pg_role(
    inst: Instance,
    host: Host,
    file_parser: configparser.RawConfigParser | None,
) -> dict[str, object] | None:
    """Query `pg_roles` for the instance's effective `db_user` (CLI overrides + config) to check role rights."""
    _, effective_parser = probes.instance_config(inst, host)
    parser = effective_parser or file_parser
    pg = probes.pg_target_of(inst, host, parser=parser)
    role = pg.user or _conf_opt(effective_parser, "db_user") or _conf_opt(file_parser, "db_user")
    if not role:
        return None

    dbs = ["postgres"]
    db_name = _conf_opt(effective_parser, "db_name") or _conf_opt(file_parser, "db_name")
    if db_name and "," not in db_name and db_name != "postgres":
        dbs.append(db_name)

    rows = None
    last_error = ""
    for db in dbs:
        rows, last_error = probes._psql_csv(_PG_ROLE_SQL, db, {"role": role}, pg, host)
        if rows is not None:
            break

    if rows is None:
        return {"role": role, "found": False, "rights": [], "error": last_error or "pg_roles query failed"}
    if not rows:
        return {"role": role, "found": False, "rights": [], "error": None}
    row = rows[0]
    if len(row) != 5:
        return {
            "role": role,
            "found": False,
            "rights": [],
            "error": "pg_roles query returned an unexpected column count",
        }
    rights = [right for right, flag in zip(_PG_ROLE_RIGHTS, row[1:], strict=True) if flag == "t"]
    return {"role": row[0] or role, "found": True, "rights": rights, "error": None}


def _export_file(dest_dir: Path, filename: str, raw: str | None) -> str | None:
    if raw is None:
        return None
    dest = dest_dir / filename
    safe_write(dest, raw)
    return str(dest)


def _systemd_exec_commands(raw: str | None) -> list[str]:
    """Extract joined `ExecStart=` values from systemd unit content."""
    if not raw:
        return []
    commands: list[str] = []
    buf = ""
    collecting = False
    for line in raw.splitlines():
        stripped = line.strip()
        if collecting:
            if stripped.endswith("\\"):
                buf += " " + stripped[:-1].strip()
            else:
                buf += " " + stripped
                commands.append(buf.strip())
                buf, collecting = "", False
            continue
        if stripped.startswith("ExecStart="):
            val = stripped.split("=", 1)[1].strip().lstrip("@-+!:")
            if not val:
                continue
            if val.endswith("\\"):
                buf, collecting = val[:-1].strip(), True
            else:
                commands.append(val)
    if collecting and buf.strip():
        commands.append(buf.strip())
    return commands


def _supervisor_command(name: str, raw: str | None) -> str:
    if not raw:
        return ""
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(raw)
    except configparser.Error:
        return ""
    section = f"program:{name}"
    return parser.get(section, "command", fallback="").strip() if parser.has_section(section) else ""


def _unwrap_shell(tokens: list[str]) -> list[str]:
    if len(tokens) >= 3 and Path(tokens[0]).name in ("sh", "bash", "dash", "zsh"):
        for idx, tok in enumerate(tokens[1:], 1):
            if tok in ("-c", "-lc") and idx + 1 < len(tokens):
                try:
                    return shlex.split(tokens[idx + 1])
                except ValueError:
                    return tokens[idx + 1].split()
    return tokens


def _odoo_args_from_tokens(tokens: list[str]) -> list[str]:
    """Return tokens after the python/odoo executable (skipping interpreter flags like `-u`, `-m odoo`)."""
    tokens = _unwrap_shell(tokens)
    if not tokens:
        return []
    idx = 0
    if Path(tokens[0]).name.startswith("python"):
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            flag = tokens[idx]
            idx += 1
            if flag == "-m" and idx < len(tokens):
                idx += 1
                break
        else:
            if idx < len(tokens):
                idx += 1  # skip script path (odoo-bin / odoo)
    else:
        idx = 1  # skip odoo / openerp-server binary
    return tokens[idx:]


def _cli_override_keys_from_cmd(cmd: str) -> set[str]:
    if not cmd.strip():
        return set()
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    args = _odoo_args_from_tokens(tokens)
    keys = set(probes._cli_options(" ".join(args)).keys())
    # Also catch valueless Odoo flags (e.g. `--dev`, `--stop-after-init`, `--without-demo`).
    for tok in args:
        if tok.startswith("--") and "=" not in tok:
            keys.add(tok.lstrip("-").replace("-", "_"))
    keys.discard("config")
    return keys


def _detect_cli_overrides(inst: Instance, launcher_raw: str | None) -> list[str]:
    """Return sorted Odoo option keys passed on the CLI (excluding `-c`/`--config`)."""
    manager = inst.get("manager") or ""
    commands: list[str] = []
    if manager == "systemd":
        commands = _systemd_exec_commands(launcher_raw)
    elif manager == "supervisor":
        cmd = _supervisor_command(inst["name"], launcher_raw) or (inst.get("command") or "")
        if cmd:
            commands = [cmd]
    elif cmd := (inst.get("command") or ""):
        commands = [cmd]

    keys: set[str] = set()
    for cmd in commands:
        keys |= _cli_override_keys_from_cmd(cmd)
    return sorted(keys)


def _export_launcher(inst: Instance, host: Host, dest_dir: Path) -> tuple[dict[str, str | None], str | None]:
    manager = inst.get("manager") or "unknown"
    raw: str | None = None
    if manager == "systemd":
        source_path, raw = _systemd_launcher(inst["name"], host)
        export_path = _export_file(dest_dir, "systemd.service", raw)
    elif manager == "supervisor":
        source_path, raw = _supervisor_launcher(inst["name"], host)
        export_path = _export_file(dest_dir, "supervisor.conf", raw)
    else:
        source_path, export_path = None, None
    return {"type": manager, "source_path": source_path, "export_path": export_path}, raw


def retrieve(inst: Instance, host: Host = LOCAL, *, output_dir: Path | None = None) -> dict:
    """Export raw launcher, `odoo.conf`/`server.conf`, and `server.env` to a private 0700 dir."""
    target = probes.container_host(inst, host)
    workdir_path = probes.instance_workdir(inst, target)
    workdir = str(workdir_path) if str(workdir_path) not in ("", ".") else None

    run = create_run_dir(WORK_DIR, output_dir)
    dest_dir = instance_dir(run, host, inst["name"])

    launcher, launcher_raw = _export_launcher(inst, host, dest_dir)
    cli_override_keys = _detect_cli_overrides(inst, launcher_raw)

    raw_odoo_conf: tuple[str, str] | None = None
    raw_server_env: tuple[str, str] | None = None
    if workdir:
        base = workdir.rstrip("/")
        for rel in ("config/odoo.conf", "config/server.conf"):
            raw_odoo_conf = _read_raw_optional(f"{base}/{rel}", target)
            if raw_odoo_conf is not None:
                break
        raw_server_env = _read_raw_optional(f"{base}/config/server.env", target)

    if raw_odoo_conf is None:
        cfg_path = probes.configfile_of(inst, host)
        if cfg_path is not None:
            raw_odoo_conf = _read_raw_optional(str(cfg_path), target)

    if raw_odoo_conf is not None:
        conf_path, conf_raw = raw_odoo_conf
        conf_name = slug(Path(conf_path).name, "odoo.conf")
        if conf_name in {"systemd.service", "supervisor.conf", "server.env"}:
            conf_name = f"odoo_{conf_name}"
        odoo_conf: dict[str, str | None] = {
            "source_path": conf_path,
            "export_path": _export_file(dest_dir, conf_name, conf_raw),
        }
        parser = _parse_odoo_conf(conf_raw)
    else:
        odoo_conf = {"source_path": None, "export_path": None}
        parser = None

    if raw_server_env is not None:
        env_path, env_raw = raw_server_env
        server_env: dict[str, str | None] = {
            "source_path": env_path,
            "export_path": _export_file(dest_dir, "server.env", env_raw),
        }
    else:
        server_env = {"source_path": None, "export_path": None}

    return {
        "run_dir": str(run),
        "export_dir": str(dest_dir),
        "workdir": workdir,
        "launcher": launcher,
        "has_cli_override": bool(cli_override_keys),
        "cli_override_keys": cli_override_keys,
        "odoo_conf": odoo_conf,
        "server_env": server_env,
        "pg_role": _check_pg_role(inst, host, parser),
    }


class ConfigAuditPlugin(Plugin):
    """MCP-only instance launcher & Odoo config export, enabled explicitly at launch."""

    name = "config-audit"
    default = False
    requires = ()
