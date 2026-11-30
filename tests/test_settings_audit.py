"""Configuration inventory: real SQL filtering and MCP opt-in/routing."""

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from odoo_activity import mcp_server, plugins
from odoo_activity.plugins import settings_audit as ca
from odoo_activity.probes import LOCAL, PgTarget


def test_inventory_filters_modules_and_secrets_preserving_unset_and_blank(monkeypatch):
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE ir_module_module (name, latest_version, auto_install, state);
            INSERT INTO ir_module_module VALUES
                ('base', '16.0.1.0', 'f', 'installed'),
                ('auto', NULL, 't', 'installed'),
                ('pending_upgrade', '16.0.1.1', 'f', 'to upgrade'),
                ('pending_removal', '16.0.1.0', 'f', 'to remove'),
                ('pending_install', '16.0', 'f', 'to install'),
                ('unused', '16.0', 'f', 'uninstalled');
            CREATE TABLE ir_config_parameter (key, value);
            INSERT INTO ir_config_parameter VALUES
                ('auth_signup.invitation_scope', 'b2b'),
                ('auth_password_policy.minlength', '12'),
                ('base.login_cooldown_after', '0'),
                ('web.base.url', ''),
                ('database.is_shrunk', 'True'),
                ('database.source_dump_datetime', '20260519T143000'),
                ('database.secret', 'do-not-export');
        """)
        monkeypatch.setattr(ca, "_psql_csv", lambda sql, *_: (list(db.execute(sql)), ""))
        result = ca.retrieve("test", PgTarget())
    assert result["modules"] == [
        {"name": "auto", "version": "", "auto_install": True, "state": "installed"},
        {"name": "base", "version": "16.0.1.0", "auto_install": False, "state": "installed"},
        {"name": "pending_removal", "version": "16.0.1.0", "auto_install": False, "state": "to remove"},
        {"name": "pending_upgrade", "version": "16.0.1.1", "auto_install": False, "state": "to upgrade"},
    ]
    params = {p["key"]: p["value"] for p in result["config_parameters"]}
    assert params["auth_signup.invitation_scope"] == "b2b"
    assert params["auth_password_policy.minlength"] == "12"  # noqa: S105 — policy value, not a password
    assert params["base.login_cooldown_after"] == "0"
    assert params["base.login_cooldown_duration"] is None
    assert params["web.base.url"] == ""
    assert params["auth_totp.policy"] is None
    assert params["database.is_shrunk"] == "True"
    assert params["database.source_dump_datetime"] == "20260519T143000"
    assert params["database.is_anonymized"] is None
    assert "database.secret" not in params
    assert "do-not-export" not in str(result)


@pytest.mark.parametrize("failure_call", [1, 2])
def test_query_errors_do_not_return_partial_audit(monkeypatch, failure_call):
    calls = []

    def query(*args):
        calls.append(args)
        return (None, "permission denied") if len(calls) == failure_call else ([], "")

    monkeypatch.setattr(ca, "_psql_csv", query)
    with pytest.raises(ValueError, match="permission denied"):
        ca.retrieve("db", PgTarget())


def test_plugin_is_discovered_but_opt_in():
    installed, _ = plugins.load()
    assert any(p.name == "settings-audit" for p in installed)
    assert "settings-audit" not in [p.name for p in plugins.select(installed, [], [])]
    assert [p.name for p in plugins.select(installed, ["settings-audit"], [])] == ["settings-audit"]


def test_mcp_gate_and_instance_connection(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_server, "_resolve_host", lambda *_: LOCAL)
    monkeypatch.setattr(mcp_server, "_enabled_plugins", set())
    with pytest.raises(ValueError, match="settings-audit disabled"):
        mcp_server.settings_audit("instance", "db")
    monkeypatch.setattr(mcp_server, "_enabled_plugins", {"settings-audit"})
    with pytest.raises(ValueError, match="output_dir must be a non-empty"):
        mcp_server.settings_audit("instance", "db", output_dir="  ")
    monkeypatch.setattr(mcp_server, "_find", lambda *_: None)
    with pytest.raises(ValueError, match="no such instance"):
        mcp_server.settings_audit("instance", "db")
    inst = {"name": "instance"}
    pg = PgTarget()
    monkeypatch.setattr(mcp_server, "_find", lambda *_: inst)

    def connection(actual_inst, host):
        assert actual_inst is inst and host is LOCAL
        return pg

    def retrieve(database, actual_pg, host):
        assert database == "db" and actual_pg is pg and host is LOCAL
        return {
            "database": database,
            "modules": [{"name": "base", "version": "18.0", "auto_install": True, "state": "installed"}],
            "config_parameters": [],
            "password_security": None,
            "websites": None,
            "website_globals": None,
        }

    monkeypatch.setattr(mcp_server.probes, "pg_target_of", connection)
    monkeypatch.setattr(ca, "retrieve", retrieve)
    manifest = mcp_server.settings_audit("instance", "db", output_dir=str(tmp_path))
    assert manifest["instance"] == "instance"
    assert manifest["database"] == "db"
    assert manifest["modules_count"] == 1
    assert manifest["websites_count"] is None
    exported = Path(manifest["path"])
    assert stat.S_IMODE(Path(manifest["run_dir"]).stat().st_mode) == 0o700
    assert stat.S_IMODE(exported.stat().st_mode) == 0o600
    data = json.loads(exported.read_text())
    assert data["instance"] == "instance" and data["modules"][0]["name"] == "base"


_TABLES = """
    CREATE TABLE ir_module_module (name, latest_version, auto_install, state);
    CREATE TABLE ir_config_parameter (key, value);
"""


def _fake_db(script: str, columns: list[str] | dict[str, list[str]]):
    """sqlite stands in for PostgreSQL; pg_attribute answers with `columns`."""
    db = sqlite3.connect(":memory:")
    db.executescript(_TABLES)
    db.executescript(script)
    calls = []

    def query(sql, *_):
        calls.append(sql)
        if "pg_catalog.pg_attribute" in sql:
            if isinstance(columns, dict):
                for table, cols in columns.items():
                    if f"'{table}'" in sql:
                        return [[c] for c in cols], ""
                return [], ""
            return [[c] for c in columns], ""
        # psql CSV: booleans as t/f, every cell a string or NULL
        return [[None if v is None else str(v) for v in row] for row in db.execute(sql)], ""

    return db, query, calls


def test_password_security_per_company_before_17(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('password_security', '15.0.1.0', 'f', 'installed');
        CREATE TABLE res_company (id, name, password_policy_enabled, password_length, password_lower,
                                  password_upper, password_numeric, password_special, password_estimate,
                                  password_expiration, password_minimum, password_history, secret);
        INSERT INTO res_company VALUES (1, 'Main', 't', 12, 1, 1, 1, 0, 3, 60, 24, 30, 'nope'),
                                       (2, 'Other', 'f', 8, 0, 0, 0, 0, 0, 0, 0, NULL, 'nope');
        """,
        [
            "password_history",
            "password_length",
            "password_policy_enabled",
            "password_lower",
            "password_upper",
            "password_numeric",
            "password_special",
            "password_estimate",
            "password_expiration",
            "password_minimum",
        ],
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    main, other = result["password_security"]["companies"]
    assert main == {
        "id": 1,
        "name": "Main",
        "password_policy_enabled": True,
        "password_length": 12,
        "password_lower": 1,
        "password_upper": 1,
        "password_numeric": 1,
        "password_special": 0,
        "password_estimate": 3,
        "password_expiration": 60,
        "password_minimum": 24,
        "password_history": 30,
    }
    assert other["password_policy_enabled"] is False and other["password_history"] is None
    assert "password_length" in result["password_security"]["explanations"]
    assert "nope" not in str(result)


def test_password_security_16_reads_only_present_columns(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('password_security', '16.0.1.0', 'f', 'installed');
        CREATE TABLE res_company (id, name, password_expiration, password_history);
        INSERT INTO res_company VALUES (1, 'Main', 0, 5);
        """,
        ["password_expiration", "password_history"],
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert result["password_security"]["companies"] == [
        {"id": 1, "name": "Main", "password_expiration": 0, "password_history": 5}
    ]
    assert set(result["password_security"]["explanations"]) == {"password_expiration", "password_history"}


def test_password_security_17_in_config_parameters(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('password_security', '17.0.1.0', 'f', 'installed');
        INSERT INTO ir_config_parameter VALUES ('password_security.expiration_days', '90'),
                                               ('password_security.special', '0');
        """,
        [],
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert result["password_security"] == {"companies": [], "explanations": {}}
    params = {p["key"]: p["value"] for p in result["config_parameters"]}
    assert params["password_security.expiration_days"] == "90"  # noqa: S105 — policy value, not a password
    assert params["password_security.special"] == "0"  # noqa: S105 — policy value, not a password
    assert params["password_security.history"] is None


def test_password_security_absent_runs_no_company_query(monkeypatch):
    db, query, calls = _fake_db("INSERT INTO ir_module_module VALUES ('base', '16.0', 'f', 'installed');", [])
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert result["password_security"] is None
    assert len(calls) == 2


def test_password_security_query_error_fails_the_audit(monkeypatch):
    def query(sql, *_):
        if "ir_module_module" in sql:
            return [["password_security", "16.0.1.0", "f", "installed"]], ""
        if "pg_catalog.pg_attribute" in sql:
            return None, "permission denied for res_company"
        return [], ""

    monkeypatch.setattr(ca, "_psql_csv", query)
    with pytest.raises(ValueError, match="permission denied for res_company"):
        ca.retrieve("db", PgTarget())


def test_websites_reports_signup_scope_and_features_per_website(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '17.0.1.0', 'f', 'installed'),
            ('website_livechat', '17.0.1.0', 'f', 'installed');
        CREATE TABLE im_livechat_channel (id, name);
        INSERT INTO im_livechat_channel VALUES (10, 'Support Chat');
        CREATE TABLE website (id, name, domain, auth_signup_uninvited, channel_id, secret);
        INSERT INTO website VALUES
            (1, 'Main', 'https://example.com', 'b2b', 10, 'nope'),
            (2, 'Shop', NULL, 'b2c', NULL, 'nope'),
            (3, 'Legacy', '', NULL, NULL, 'nope');
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 'website.contactus', NULL, 't', '<form id="contactus_form" action="/website/form/"/>'),
            (2, NULL, 'website.contactus', 2, 't', '<form id="contactus_form" action="/website/form/"/>'),
            (3, NULL, 'website.contactus', 3, 't', '<div class="address-only"/>'),
            (4, NULL, 'website.support', 3, 't', '<form action="/website/form/" data-model_name="mail.mail"/>');
        CREATE TABLE website_page (id, url, view_id, website_id, is_published);
        INSERT INTO website_page VALUES
            (1, '/contactus', 1, NULL, 't'),
            (2, '/contactus', 2, 2, 'f'),
            (3, '/contactus', 3, 3, 't'),
            (4, '/support', 4, 3, 't');
        """,
        {
            "website": ["domain", "auth_signup_uninvited", "channel_id"],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    by_id = {w["id"]: w for w in result["websites"]}
    assert by_id[1]["domain"] == "https://example.com"
    assert by_id[1]["auth_signup_uninvited"] == "b2b"
    assert by_id[1]["features"]["livechat"] == {"enabled": True, "channel_id": 10, "channel_name": "Support Chat"}
    assert by_id[1]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }
    assert by_id[2]["domain"] is None
    assert by_id[2]["auth_signup_uninvited"] == "b2c"
    assert by_id[2]["features"]["livechat"] == {"enabled": False, "channel_id": None, "channel_name": None}
    assert by_id[2]["features"]["contact_form"] == {
        "enabled": False,
        "contactus_published": False,
        "form_pages": [],
    }
    assert by_id[3]["domain"] == ""
    assert by_id[3]["auth_signup_uninvited"] is None
    assert by_id[3]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/support"],
    }
    assert "nope" not in str(result)


def test_websites_without_signup_column_still_reports_configured_websites(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('website', '11.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name, domain);
        INSERT INTO website VALUES (1, 'My Website', 'https://legacy.example.com');
        CREATE TABLE ir_ui_view (id, inherit_id, key, active, arch_db);
        INSERT INTO ir_ui_view VALUES (1, NULL, 'website.contactus', 't', '<div/>');
        CREATE TABLE website_page (id, url, view_id, website_published);
        INSERT INTO website_page VALUES (1, '/contactus', 1, 't');
        """,
        {
            "website": ["domain"],
            "ir_ui_view": ["arch_db", "key", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_published"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert len(result["websites"]) == 1
    w = result["websites"][0]
    assert w["id"] == 1 and w["name"] == "My Website" and w["domain"] == "https://legacy.example.com"
    assert "auth_signup_uninvited" not in w
    assert w["features"]["livechat"] == {"enabled": False, "channel_id": None, "channel_name": None}
    assert w["features"]["contact_form"] == {"enabled": False, "contactus_published": True, "form_pages": []}


def test_websites_inherited_contact_form_and_cow_disable(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '14.0.1.0', 'f', 'installed'),
            ('website_crm', '14.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name, domain, auth_signup_uninvited);
        INSERT INTO website VALUES
            (1, 'Main', 'https://main.example.com', 'b2b'),
            (2, 'NoForm', 'https://noform.example.com', 'b2b');
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 'website.contactus', NULL, 't', '<div class="company-info"/>'),
            (2, 1, 'website_form.contactus_form', NULL, 't', '<div id="contactus_section"/>'),
            (3, 2, 'website_crm.contactus_form', NULL, 't', '<form action="/website_form/"/>'),
            (4, 2, 'website_crm.contactus_form', 2, 'f', '<form action="/website_form/"/>');
        CREATE TABLE website_page (id, url, view_id, website_id, is_published);
        INSERT INTO website_page VALUES (1, '/contactus', 1, NULL, 't');
        """,
        {
            "website": ["domain", "auth_signup_uninvited"],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    by_id = {w["id"]: w for w in result["websites"]}
    assert by_id[1]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }
    assert by_id[2]["features"]["contact_form"] == {
        "enabled": False,
        "contactus_published": True,
        "form_pages": [],
    }


def test_websites_legacy_without_website_page_table(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '8.0.1.0', 'f', 'installed'),
            ('website_crm', '8.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name);
        INSERT INTO website VALUES (1, 'example.com');
        CREATE TABLE ir_model_data (model, module, name, res_id);
        INSERT INTO ir_model_data VALUES ('ir.ui.view', 'website', 'contactus', 1);
        CREATE TABLE ir_ui_view (id, inherit_id, active, arch);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 't', '<div/>'),
            (2, 1, 't', '<form action="/crm/contactus" method="post"/>');
        """,
        {
            "website": [],
            "ir_ui_view": ["arch", "inherit_id", "active"],
            "website_page": [],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert len(result["websites"]) == 1
    assert result["websites"][0]["id"] == 1
    assert result["websites"][0]["name"] == "example.com"
    assert result["websites"][0]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }


def test_websites_translated_jsonb_url_and_uninstalled_livechat(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('website', '20.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name, domain, auth_signup_uninvited, channel_id);
        INSERT INTO website VALUES (1, 'Global', 'https://global.example.com', 'b2c', 99);
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 'website.contactus', NULL, 't', '{"en_US": "<form action=\\"/website/form/\\"/>"}');
        CREATE TABLE website_page (id, url, view_id, website_id, is_published);
        INSERT INTO website_page VALUES
            (1, '{"en_US": "/contactus", "fr_FR": "/contactez-nous"}', 1, NULL, 't');
        """,
        {
            "website": ["domain", "auth_signup_uninvited", "channel_id"],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    w = result["websites"][0]
    assert w["features"]["livechat"] == {"enabled": False, "channel_id": None, "channel_name": None}
    assert w["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }


def test_websites_full_features_and_globals_without_leaking_secrets(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '18.0.1.0', 'f', 'installed'),
            ('website_sale', '18.0.1.0', 'f', 'installed'),
            ('payment', '18.0.1.0', 'f', 'installed'),
            ('website_hr_recruitment', '18.0.1.0', 'f', 'installed'),
            ('website_event', '18.0.1.0', 'f', 'installed'),
            ('website_forum', '18.0.1.0', 'f', 'installed'),
            ('website_blog', '18.0.1.0', 'f', 'installed'),
            ('website_slides', '18.0.1.0', 'f', 'installed'),
            ('website_mass_mailing', '18.0.1.0', 'f', 'installed'),
            ('google_recaptcha', '18.0.1.0', 'f', 'installed'),
            ('website_cf_turnstile', '18.0.1.0', 'f', 'installed');
        INSERT INTO ir_config_parameter VALUES
            ('recaptcha_public_key', 'pub-123'),
            ('recaptcha_private_key', 'super-secret-recaptcha'),
            ('cf.turnstile_site_key', 'site-456'),
            ('cf.turnstile_secret_key', '   ');
        CREATE TABLE ir_model (model, website_form_access);
        INSERT INTO ir_model VALUES
            ('mail.mail', 't'),
            ('crm.lead', 't'),
            ('res.users', 'f');
        CREATE TABLE website (
            id, name, domain, auth_signup_uninvited, account_on_checkout,
            specific_user_account, custom_code_head, custom_code_footer,
            cookies_bar, block_third_party_domains, google_analytics_key,
            plausible_site, google_search_console, cdn_activated, cdn_url, robots_txt
        );
        INSERT INTO website VALUES
            (1, 'Prod', 'https://prod.example.com', 'b2c', 'optional',
             't', '<script>secret-head</script>', '',
             't', 'f', 'G-SECRET-GA',
             'prod.example.com', NULL, 't', 'https://cdn.example.com', 'User-agent: *'),
            (2, 'Staging', 'https://stg.example.com', 'b2b', 'mandatory',
             'f', NULL, '   ',
             'f', 't', '',
             NULL, 'verify-token', 'f', 'https://unused-cdn.example.com', NULL);
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        CREATE TABLE website_page (id, url, view_id, website_id, is_published);
        CREATE TABLE payment_provider (code, state, website_id);
        INSERT INTO payment_provider VALUES
            ('stripe', 'enabled', 1),
            ('wire_transfer', 'test', NULL),
            ('paypal', 'disabled', NULL);
        CREATE TABLE hr_job (website_id, active, is_published);
        INSERT INTO hr_job VALUES (1, 't', 't'), (NULL, 't', 't'), (1, 't', 'f'), (1, 'f', 't');
        CREATE TABLE event_event (website_id, active, is_published);
        INSERT INTO event_event VALUES (2, 't', 't');
        CREATE TABLE forum_forum (website_id, active);
        INSERT INTO forum_forum VALUES (1, 't'), (1, 'f');
        CREATE TABLE blog_post (website_id, active, is_published);
        INSERT INTO blog_post VALUES (NULL, 't', 't');
        CREATE TABLE slide_channel (website_id, active, is_published);
        CREATE TABLE mailing_list (active, is_public);
        INSERT INTO mailing_list VALUES ('t', 't'), ('t', 'f'), ('f', 't');
        """,
        {
            "website": [
                "domain",
                "auth_signup_uninvited",
                "account_on_checkout",
                "specific_user_account",
                "custom_code_head",
                "custom_code_footer",
                "cookies_bar",
                "block_third_party_domains",
                "google_analytics_key",
                "plausible_site",
                "google_search_console",
                "cdn_activated",
                "cdn_url",
                "robots_txt",
            ],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published"],
            "ir_model": ["model", "website_form_access"],
            "payment_provider": ["code", "state", "website_id"],
            "hr_job": ["website_id", "active", "is_published"],
            "event_event": ["website_id", "active", "is_published"],
            "forum_forum": ["website_id", "active"],
            "blog_post": ["website_id", "active", "is_published"],
            "slide_channel": ["website_id", "active", "is_published"],
            "mailing_list": ["active", "is_public"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())

    by_id = {w["id"]: w for w in result["websites"]}
    assert by_id[1]["features"]["ecommerce"] == {
        "enabled": True,
        "account_on_checkout": "optional",
        "payment_providers": [
            {"code": "stripe", "state": "enabled"},
            {"code": "wire_transfer", "state": "test"},
        ],
    }
    assert by_id[2]["features"]["ecommerce"] == {
        "enabled": True,
        "account_on_checkout": "mandatory",
        "payment_providers": [{"code": "wire_transfer", "state": "test"}],
    }
    assert by_id[1]["features"]["public_content"] == {
        "jobs": 2,
        "events": 0,
        "forums": 1,
        "blog_posts": 1,
        "courses": 0,
    }
    assert by_id[2]["features"]["public_content"] == {
        "jobs": 1,
        "events": 1,
        "forums": 0,
        "blog_posts": 1,
        "courses": 0,
    }
    assert by_id[1]["features"]["security"] == {
        "specific_user_account": True,
        "has_custom_code_head": True,
        "has_custom_code_footer": False,
    }
    assert by_id[2]["features"]["security"] == {
        "specific_user_account": False,
        "has_custom_code_head": False,
        "has_custom_code_footer": False,
    }
    assert by_id[1]["features"]["privacy_and_tracking"] == {
        "cookies_bar": True,
        "block_third_party_domains": False,
        "has_google_analytics": True,
        "has_plausible": True,
        "has_google_search_console": False,
        "cdn_activated": True,
        "cdn_url": "https://cdn.example.com",
        "has_custom_robots_txt": True,
    }
    assert by_id[2]["features"]["privacy_and_tracking"] == {
        "cookies_bar": False,
        "block_third_party_domains": True,
        "has_google_analytics": False,
        "has_plausible": False,
        "has_google_search_console": True,
        "cdn_activated": False,
        "cdn_url": None,
        "has_custom_robots_txt": False,
    }
    assert result["website_globals"] == {
        "anti_bot": {"recaptcha_configured": True, "turnstile_configured": False},
        "form_models": ["crm.lead", "mail.mail"],
        "public_mailing_lists": 1,
    }
    serialized = str(result)
    for secret in ("super-secret-recaptcha", "secret-head", "G-SECRET-GA", "verify-token"):
        assert secret not in serialized


def test_websites_legacy_payment_acquirer(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '14.0.1.0', 'f', 'installed'),
            ('payment', '14.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name);
        INSERT INTO website VALUES (1, 'Shop');
        CREATE TABLE ir_ui_view (id, inherit_id, key, active, arch_db);
        CREATE TABLE website_page (id, url, view_id, is_published);
        CREATE TABLE payment_acquirer (provider, state, website_id);
        INSERT INTO payment_acquirer VALUES ('adyen', 'enabled', NULL), ('manual', 'disabled', NULL);
        """,
        {
            "website": [],
            "ir_ui_view": ["arch_db", "key", "inherit_id", "active"],
            "website_page": ["url", "view_id", "is_published"],
            "payment_acquirer": ["provider", "state", "website_id"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert result["websites"][0]["features"]["ecommerce"] == {
        "enabled": False,
        "account_on_checkout": None,
        "payment_providers": [{"code": "adyen", "state": "enabled"}],
    }


def test_websites_disabled_ancestor_override_disables_inherited_form(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES
            ('website', '14.0.1.0', 'f', 'installed'),
            ('website_crm', '14.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name, domain, auth_signup_uninvited);
        INSERT INTO website VALUES
            (1, 'Main', 'https://main.example.com', 'b2b'),
            (2, 'DisabledParent', 'https://disabled.example.com', 'b2b');
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 'website.contactus', NULL, 't', '<div class="company-info"/>'),
            (2, 1, 'website_form.contactus_form', NULL, 't', '<div id="contactus_section"/>'),
            (3, 2, 'website_crm.contactus_form', NULL, 't', '<form action="/website_form/"/>'),
            (4, 1, 'website_form.contactus_form', 2, 'f', '<div id="contactus_section"/>');
        CREATE TABLE website_page (id, url, view_id, website_id, is_published);
        INSERT INTO website_page VALUES (1, '/contactus', 1, NULL, 't');
        """,
        {
            "website": ["domain", "auth_signup_uninvited"],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    by_id = {w["id"]: w for w in result["websites"]}
    assert by_id[1]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }
    assert by_id[2]["features"]["contact_form"] == {
        "enabled": False,
        "contactus_published": True,
        "form_pages": [],
    }


def test_websites_scheduled_future_page_is_not_reported_available(monkeypatch):
    db, query, _ = _fake_db(
        """
        INSERT INTO ir_module_module VALUES ('website', '18.0.1.0', 'f', 'installed');
        CREATE TABLE website (id, name, domain, auth_signup_uninvited);
        INSERT INTO website VALUES
            (1, 'Scheduled', 'https://future.example.com', 'b2b'),
            (2, 'Past', 'https://past.example.com', 'b2b');
        CREATE TABLE ir_ui_view (id, inherit_id, key, website_id, active, arch_db);
        INSERT INTO ir_ui_view VALUES
            (1, NULL, 'website.contactus', 1, 't', '<form action="/website/form/"/>'),
            (2, NULL, 'website.contactus', 2, 't', '<form action="/website/form/"/>');
        CREATE TABLE website_page (id, url, view_id, website_id, is_published, date_publish);
        INSERT INTO website_page VALUES
            (1, '/contactus', 1, 1, 't', '2999-01-01 00:00:00'),
            (2, '/contactus', 2, 2, 't', '2020-01-01 00:00:00');
        """,
        {
            "website": ["domain", "auth_signup_uninvited"],
            "ir_ui_view": ["arch_db", "key", "website_id", "inherit_id", "active"],
            "website_page": ["url", "view_id", "website_id", "is_published", "date_publish"],
        },
    )
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    by_id = {w["id"]: w for w in result["websites"]}
    assert by_id[1]["features"]["contact_form"] == {
        "enabled": False,
        "contactus_published": False,
        "form_pages": [],
    }
    assert by_id[2]["features"]["contact_form"] == {
        "enabled": True,
        "contactus_published": True,
        "form_pages": ["/contactus"],
    }


def test_websites_absent_runs_no_website_query(monkeypatch):
    db, query, calls = _fake_db("INSERT INTO ir_module_module VALUES ('base', '17.0', 'f', 'installed');", [])
    monkeypatch.setattr(ca, "_psql_csv", query)
    with db:
        result = ca.retrieve("test", PgTarget())
    assert result["websites"] is None
    assert len(calls) == 2


def test_websites_query_error_fails_the_audit(monkeypatch):
    def query(sql, *_):
        if "ir_module_module" in sql:
            return [["website", "17.0.1.0", "f", "installed"]], ""
        if "pg_catalog.pg_attribute" in sql:
            return None, "permission denied for website"
        return [], ""

    monkeypatch.setattr(ca, "_psql_csv", query)
    with pytest.raises(ValueError, match="permission denied for website"):
        ca.retrieve("db", PgTarget())
