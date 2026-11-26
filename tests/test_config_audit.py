"""Instance configuration & launcher export: private /tmp files, pg_role rights, and MCP gate."""

from __future__ import annotations

import fnmatch
import stat
import subprocess
from pathlib import Path
from typing import cast

import pytest

from odoo_activity import mcp_server, plugins, probes
from odoo_activity.plugins import config_audit as ca
from odoo_activity.probes import LOCAL, Host, Instance


def _inst(name: str = "odoo.service", manager: str = "systemd", **extra: object) -> Instance:
    return cast(Instance, {"name": name, "manager": manager, "status": "running", **extra})


class _FakeHost(Host):
    """In-memory remote Host for testing config-audit without touching remote systems."""

    _files: dict[str, str]
    _responses: dict[tuple[str, ...], tuple[int, str, str]]

    def __init__(self, files: dict[str, str], responses: dict[tuple[str, ...], tuple[int, str, str]]) -> None:
        super().__init__(alias="remote")
        object.__setattr__(self, "_files", files)
        object.__setattr__(self, "_responses", responses)

    def is_file(self, path: str | Path) -> bool:
        return str(path) in self._files

    def read_text(self, path: str | Path) -> str:
        key = str(path)
        if key not in self._files:
            raise FileNotFoundError(key)
        return self._files[key]

    def glob(self, pattern: str) -> list[str]:
        return sorted(p for p in self._files if fnmatch.fnmatch(p, pattern))

    def run(self, argv: list[str], input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        rc, out, err = self._responses.get(tuple(argv), (1, "", f"unexpected command: {argv}"))
        return subprocess.CompletedProcess(argv, rc, out, err)


def test_plugin_is_discovered_but_opt_in():
    installed, _ = plugins.load()
    assert any(p.name == "config-audit" for p in installed)
    assert "config-audit" not in [p.name for p in plugins.select(installed, [], [])]
    assert [p.name for p in plugins.select(installed, ["config-audit"], [])] == ["config-audit"]


def test_mcp_gate_and_output_dir_forwarding(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server, "_resolve_host", lambda *_: LOCAL)
    monkeypatch.setattr(mcp_server, "_enabled_plugins", set())
    with pytest.raises(ValueError, match="config-audit disabled"):
        mcp_server.config_audit("odoo.service")

    monkeypatch.setattr(mcp_server, "_enabled_plugins", {"config-audit"})
    with pytest.raises(ValueError, match="output_dir must be a non-empty"):
        mcp_server.config_audit("odoo.service", output_dir="   ")

    monkeypatch.setattr(mcp_server, "_find", lambda *_: None)
    with pytest.raises(ValueError, match="no such instance"):
        mcp_server.config_audit("odoo.service")

    inst = _inst()
    monkeypatch.setattr(mcp_server, "_find", lambda *_: inst)
    seen: list[Path | None] = []

    def fake_retrieve(actual_inst, host, *, output_dir=None):
        assert actual_inst is inst and host is LOCAL
        seen.append(output_dir)
        return {"run_dir": str(tmp_path), "export_dir": str(tmp_path), "workdir": "/opt/odoo"}

    monkeypatch.setattr(ca, "retrieve", fake_retrieve)
    res = mcp_server.config_audit("odoo.service", output_dir=str(tmp_path))
    assert res["instance"] == "odoo.service"
    assert seen == [tmp_path]


def test_systemd_exports_raw_files_privately_without_echoing_secrets(monkeypatch, tmp_path):
    unit_path = "/home/odoo/.config/systemd/user/prod.service"
    unit_content = (
        f"# {unit_path}\n"
        "[Service]\n"
        "WorkingDirectory=/opt/odoo/prod\n"
        'Environment="PGPASSWORD=topsecret" "ODOO_ENV=prod"\n'
        "ExecStart=/opt/odoo/prod/.venv/bin/odoo -c config/odoo.conf -w clipass\n"
    )
    odoo_conf = "[options]\nadmin_passwd = $pbkdf2-sha512$secret\ndb_user = odoo\ndb_password = False\nworkers = 4\n"
    server_env = "export API_TOKEN=tok-123\nLOG_LEVEL=info\n"
    host = _FakeHost(
        files={
            "/opt/odoo/prod/config/odoo.conf": odoo_conf,
            "/opt/odoo/prod/config/server.env": server_env,
        },
        responses={
            ("systemctl", "--user", "show", "prod.service", "-p", "FragmentPath"): (
                0,
                f"FragmentPath={unit_path}\n",
                "",
            ),
            ("systemctl", "--user", "cat", "--no-pager", "prod.service"): (0, unit_content, ""),
        },
    )
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/opt/odoo/prod"))
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("/opt/odoo/prod"), None))
    monkeypatch.setattr(probes, "pg_target_of", lambda *_args, **_kw: probes.PgTarget(user="odoo"))
    monkeypatch.setattr(
        probes,
        "_psql_csv",
        lambda _sql, _db, params, *_rest: ([[params["role"], "t", "t", "f", "t"]], ""),
    )

    result = ca.retrieve(_inst(name="prod.service"), host, output_dir=tmp_path)
    assert result["workdir"] == "/opt/odoo/prod"
    assert result["launcher"]["type"] == "systemd"
    assert result["launcher"]["source_path"] == unit_path
    assert result["has_cli_override"] is True
    assert result["cli_override_keys"] == ["db_password"]
    assert result["odoo_conf"]["source_path"] == "/opt/odoo/prod/config/odoo.conf"
    assert result["server_env"]["source_path"] == "/opt/odoo/prod/config/server.env"
    assert result["pg_role"] == {
        "role": "odoo",
        "found": True,
        "rights": ["SUPERUSER", "CREATEDB", "LOGIN"],
        "error": None,
    }

    # Raw contents are exported to private 0600 files inside a 0700 run_dir, never echoed in the manifest.
    for secret in ("topsecret", "clipass", "$pbkdf2-sha512$secret", "tok-123"):
        assert secret not in str(result)

    run_dir = Path(result["run_dir"])
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    for exported, expected in (
        (Path(result["launcher"]["export_path"]), unit_content),
        (Path(result["odoo_conf"]["export_path"]), odoo_conf),
        (Path(result["server_env"]["export_path"]), server_env),
    ):
        assert exported.read_text() == expected
        assert stat.S_IMODE(exported.stat().st_mode) == 0o600


def test_supervisor_launcher_and_server_conf_fallback(monkeypatch, tmp_path):
    sup_path = f"{probes.SUPERVISOR_CONFD}/legacy14.conf"
    sup_content = (
        "[program:legacy14]\ndirectory=/srv/legacy14\ncommand=venv/bin/python odoo-bin -c config/server.conf\n"
    )
    server_conf = "[options]\nlist_db = False\nworkers = 2\n"
    host = _FakeHost(
        files={
            sup_path: sup_content,
            "/srv/legacy14/config/server.conf": server_conf,
        },
        responses={},
    )
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/srv/legacy14"))
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("/srv/legacy14"), None))
    monkeypatch.setattr(probes, "pg_target_of", lambda *_args, **_kw: probes.PgTarget())

    result = ca.retrieve(_inst(name="legacy14", manager="supervisor"), host, output_dir=tmp_path)
    assert result["launcher"]["type"] == "supervisor"
    assert result["launcher"]["source_path"] == sup_path
    assert result["has_cli_override"] is False
    assert result["cli_override_keys"] == []
    assert Path(result["launcher"]["export_path"]).read_text() == sup_content
    assert result["odoo_conf"]["source_path"] == "/srv/legacy14/config/server.conf"
    assert Path(result["odoo_conf"]["export_path"]).name == "server.conf"
    assert Path(result["odoo_conf"]["export_path"]).read_text() == server_conf
    assert result["server_env"] == {"source_path": None, "export_path": None}
    assert result["pg_role"] is None


def test_falls_back_to_configfile_of_when_workdir_has_no_config(monkeypatch, tmp_path):
    custom_conf = "[options]\nworkers = 6\n"
    host = _FakeHost(files={"/etc/odoo/custom.conf": custom_conf}, responses={})
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("."))
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("."), None))
    monkeypatch.setattr(probes, "configfile_of", lambda *_: Path("/etc/odoo/custom.conf"))
    monkeypatch.setattr(probes, "pg_target_of", lambda *_args, **_kw: probes.PgTarget())

    result = ca.retrieve(_inst(name="custom", manager="local"), host, output_dir=tmp_path)
    assert result["launcher"] == {"type": "local", "source_path": None, "export_path": None}
    assert result["odoo_conf"]["source_path"] == "/etc/odoo/custom.conf"
    assert Path(result["odoo_conf"]["export_path"]).read_text() == custom_conf
    assert result["server_env"] == {"source_path": None, "export_path": None}
    assert result["pg_role"] is None


def test_pg_role_retries_configured_db_name_and_reports_errors(monkeypatch, tmp_path):
    odoo_conf = "[options]\ndb_user = app_role\ndb_name = app_db\n"
    host = _FakeHost(files={"/opt/app/config/odoo.conf": odoo_conf}, responses={})
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/opt/app"))
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("/opt/app"), None))
    monkeypatch.setattr(probes, "pg_target_of", lambda *_args, **_kw: probes.PgTarget(user="app_role"))

    tried_dbs: list[str] = []

    def fake_psql(_sql, db, params, *_rest):
        tried_dbs.append(db)
        if db == "postgres":
            return None, "FATAL: no pg_hba.conf entry for database postgres"
        return [[params["role"], "f", "f", "f", "t"]], ""

    monkeypatch.setattr(probes, "_psql_csv", fake_psql)
    result = ca.retrieve(_inst(name="app", manager="local"), host, output_dir=tmp_path)
    assert tried_dbs == ["postgres", "app_db"]
    assert result["pg_role"] == {
        "role": "app_role",
        "found": True,
        "rights": ["LOGIN"],
        "error": None,
    }

    monkeypatch.setattr(probes, "_psql_csv", lambda *_args: (None, "connection refused"))
    err_result = ca.retrieve(_inst(name="app", manager="local"), host, output_dir=tmp_path)
    assert err_result["pg_role"] == {
        "role": "app_role",
        "found": False,
        "rights": [],
        "error": "connection refused",
    }


def test_pg_role_uses_effective_cli_overrides_and_avoids_export_name_collision(monkeypatch, tmp_path):
    file_conf = "[options]\ndb_user = file_role\ndb_host = localhost\n"
    env_content = "LOG_LEVEL=debug\n"
    host = _FakeHost(
        files={
            "/opt/app/config/server.env": env_content,
            "/etc/odoo/server.env": file_conf,
        },
        responses={},
    )
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/opt/app"))
    monkeypatch.setattr(probes, "configfile_of", lambda *_: Path("/etc/odoo/server.env"))

    import configparser

    eff = configparser.RawConfigParser()
    eff.read_string("[options]\ndb_user = actual_role\ndb_host = actual-host\n")
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("/opt/app"), eff))

    seen: list[tuple[str, str | None]] = []

    def fake_pg_target(_inst, _host, parser=None):
        assert parser is eff
        return probes.PgTarget(host="actual-host", user="actual_role")

    def fake_psql(_sql, _db, params, pg, _host):
        seen.append((params["role"], pg.host))
        return [[params["role"], "f", "t", "f", "t"]], ""

    monkeypatch.setattr(probes, "pg_target_of", fake_pg_target)
    monkeypatch.setattr(probes, "_psql_csv", fake_psql)

    result = ca.retrieve(_inst(name="app", manager="local"), host, output_dir=tmp_path)
    assert seen == [("actual_role", "actual-host")]
    assert result["pg_role"] == {
        "role": "actual_role",
        "found": True,
        "rights": ["CREATEDB", "LOGIN"],
        "error": None,
    }
    assert result["odoo_conf"]["export_path"] != result["server_env"]["export_path"]
    assert Path(result["odoo_conf"]["export_path"]).read_text() == file_conf
    assert Path(result["server_env"]["export_path"]).read_text() == env_content


def test_emoi_supervisor_resolves_workdir_env_conf_and_skips_wrapper_flags(monkeypatch, tmp_path):
    sup_path = f"{probes.SUPERVISOR_CONFD}/openerp-kw-prod.conf"
    sup_content = (
        "[program:openerp-kw-prod]\ncommand=emoi --work-dir /opt/openerp/openerp-kw-prod --env odoo01 odoo start\n"
    )
    odoo01_conf = "[options]\ndb_user = openerp-kw-prod\nlist_db = False\n"
    odoo01_env = "ODOO_ENV=odoo01\n"
    host = _FakeHost(
        files={
            sup_path: sup_content,
            "/opt/openerp/openerp-kw-prod/config/odoo01.conf": odoo01_conf,
            "/opt/openerp/openerp-kw-prod/config/odoo01.env": odoo01_env,
        },
        responses={},
    )
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("."))
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("."), None))
    monkeypatch.setattr(
        probes,
        "pg_target_of",
        lambda *_args, parser=None: probes.PgTarget(user=parser.get("options", "db_user") if parser else None),
    )
    monkeypatch.setattr(
        probes, "_psql_csv", lambda _sql, _db, params, *_rest: ([[params["role"], "f", "f", "f", "t"]], "")
    )

    result = ca.retrieve(_inst(name="openerp-kw-prod", manager="supervisor"), host, output_dir=tmp_path)
    assert result["workdir"] == "/opt/openerp/openerp-kw-prod"
    assert result["has_cli_override"] is False
    assert result["cli_override_keys"] == []
    assert result["odoo_conf"]["source_path"] == "/opt/openerp/openerp-kw-prod/config/odoo01.conf"
    assert Path(result["odoo_conf"]["export_path"]).name == "odoo01.conf"
    assert Path(result["odoo_conf"]["export_path"]).read_text() == odoo01_conf
    assert result["server_env"]["source_path"] == "/opt/openerp/openerp-kw-prod/config/odoo01.env"
    assert Path(result["server_env"]["export_path"]).read_text() == odoo01_env
    assert result["pg_role"] == {"role": "openerp-kw-prod", "found": True, "rights": ["LOGIN"], "error": None}

    # Real Odoo CLI overrides after `--` are still detected.
    assert ca._cli_override_keys_from_cmd("emoi --work-dir /opt/a --env odoo01 odoo start -- --dev=xml") == {"dev"}


def test_emoi_workdir_and_env_take_precedence_over_manager_defaults(monkeypatch, tmp_path):
    sup_path = f"{probes.SUPERVISOR_CONFD}/emoi-app.conf"
    sup_content = (
        "[program:emoi-app]\ndirectory=/srv/launcher\ncommand=emoi --work-dir /srv/project --env odoo01 odoo start\n"
    )
    odoo01_conf = "[options]\ndb_user = actual\n"
    host = _FakeHost(
        files={
            sup_path: sup_content,
            "/srv/launcher/config/odoo.conf": "[options]\ndb_user = other\n",
            "/srv/project/config/odoo01.conf": odoo01_conf,
        },
        responses={},
    )
    # Manager reports /srv/launcher and instance_config points to the wrong odoo.conf (`other`).
    monkeypatch.setattr(probes, "instance_workdir", lambda *_: Path("/srv/launcher"))
    import configparser

    wrong = configparser.RawConfigParser()
    wrong.read_string("[options]\ndb_user = other\n")
    monkeypatch.setattr(probes, "instance_config", lambda *_: (Path("/srv/launcher"), wrong))
    monkeypatch.setattr(
        probes,
        "pg_target_of",
        lambda *_args, parser=None: probes.PgTarget(user=parser.get("options", "db_user") if parser else None),
    )
    monkeypatch.setattr(
        probes, "_psql_csv", lambda _sql, _db, params, *_rest: ([[params["role"], "f", "t", "f", "t"]], "")
    )

    result = ca.retrieve(_inst(name="emoi-app", manager="supervisor"), host, output_dir=tmp_path)
    assert result["workdir"] == "/srv/project"
    assert result["odoo_conf"]["source_path"] == "/srv/project/config/odoo01.conf"
    assert result["pg_role"] == {"role": "actual", "found": True, "rights": ["CREATEDB", "LOGIN"], "error": None}
