"""Opt-in, read-only configuration inventory over the existing psql transport.

Mirrors odoo-db's get_modules and allowlisted config parameter queries.
"Installed" includes modules pending an upgrade or uninstall ('to upgrade',
'to remove'): both are still loaded. 'to install' is not installed yet.
CSV keeps the queries compatible with PostgreSQL versions predating JSON.

OCA `password_security` keeps its policy in `ir_config_parameter` from 17.0
(`password_security.*`, in the allowlist) and on `res_company` before (one
policy per company, columns varying by version): when the module is
installed, those columns are read too, whichever of them exist.

When `website` is installed, every configured website is listed along with its
optional columns (`domain` on 9.0+, `auth_signup_uninvited` on 12.0+ overriding
`auth_signup.invitation_scope`) and enabled website features: livechat,
contact form (published `/contactus` and website form pages across Odoo
8.0-20.0), eCommerce & active payment providers, published public content
counts, security/isolation flags, and privacy/tracking/CDN flags. Database-wide
website settings (anti-bot key presence without secrets, form-exposed models,
and public mailing lists) are reported under `website_globals`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from odoo_activity.plugins import Plugin
from odoo_activity.plugins._private import create_run_dir, instance_dir, safe_write, slug
from odoo_activity.probes import LOCAL, Host, PgTarget, _psql_csv

WORK_DIR = Path("/tmp/oa-settings-audit")

# Explicit allowlist: never export arbitrary parameters (database.secret,
# API tokens, etc.). Missing keys remain None, with no assumed Odoo defaults.
PARAMETERS = {
    "auth_signup.invitation_scope": "Signup invitation scope",
    "auth_password_policy.minlength": "Minimum password length",
    "auth_totp.policy": "MFA policy (availability depends on installed addons)",
    "base.login_cooldown_after": "Failed login attempts before cooldown (0 disables brute-force cooldown)",
    "base.login_cooldown_duration": "Login cooldown duration in seconds",
    "web.base.url": "Canonical URL used for generated links",
    "web.base.url.freeze": "Whether automatic base URL updates are frozen",
    "report.url": "Base URL used for report rendering",
    "database.is_neutralized": "Database neutralization marker",
    # Copy-pipeline markers, same keys as odoo-db's `list` flags.
    "database.is_configured_for_safe_testing": "Copy configured for safe testing marker",
    "database.is_shrunk": "Database shrinking marker",
    "database.is_anonymized": "Database anonymization marker",
    "database.is_obfuscated": "Database obfuscation marker",
    "database.source_dump_datetime": "When the source dump of this copy was taken (raw stored value)",
    # OCA password_security, 17.0+ (earlier versions: per company, see PASSWORD_SECURITY_COLUMNS).
    "password_security.expiration_days": "password_security: days before a password expires (0: never)",
    "password_security.minimum_hours": "password_security: hours before a password can be changed again",
    "password_security.history": "password_security: previous passwords that cannot be reused (-1: all)",
    "password_security.lower": "password_security: minimum lowercase letters",
    "password_security.upper": "password_security: minimum uppercase letters",
    "password_security.numeric": "password_security: minimum digits",
    "password_security.special": "password_security: minimum special characters",
}

# OCA password_security before 17.0: res_company columns (password_policy_enabled
# from 15.0; password_length and password_estimate dropped in 16.0 for
# auth_password_policy.minlength). Only the ones present are read.
PASSWORD_SECURITY_COLUMNS = {
    "password_policy_enabled": "Policy enabled for the company (15.0; off: no rule enforced)",
    "password_length": "Minimum password length (up to 15.0)",
    "password_lower": "Minimum lowercase letters",
    "password_upper": "Minimum uppercase letters",
    "password_numeric": "Minimum digits",
    "password_special": "Minimum special characters",
    "password_estimate": "Minimum zxcvbn strength score, 0-4 (up to 15.0)",
    "password_expiration": "Days before a password expires (0: never)",
    "password_minimum": "Hours before a password can be changed again",
    "password_history": "Previous passwords that cannot be reused (-1: all)",
}

_MODULES_SQL = """
SELECT name, latest_version, auto_install, state
FROM ir_module_module
WHERE state IN ('installed', 'to upgrade', 'to remove')
ORDER BY name
"""
_PARAMETERS_SQL = (
    "SELECT key, value FROM ir_config_parameter WHERE key IN ("  # noqa: S608 — constant allowlist only
    + ", ".join(f"'{key}'" for key in PARAMETERS)
    + ") ORDER BY key"
)

_COMPANY_COLUMNS_SQL = (
    # Resolve the same relation as the unqualified SELECT below, even when
    # res_company lives later in search_path than current_schema().
    "SELECT attname FROM pg_catalog.pg_attribute"  # noqa: S608 — constant allowlist only
    " WHERE attrelid = 'res_company'::regclass AND attnum > 0 AND NOT attisdropped AND attname IN ("
    + ", ".join(f"'{column}'" for column in PASSWORD_SECURITY_COLUMNS)
    + ")"
)

WEBSITE_COLUMNS = ("domain", "auth_signup_uninvited")
_WEBSITE_BOOL_COLUMNS = ("specific_user_account", "cookies_bar", "block_third_party_domains", "cdn_activated")
_WEBSITE_PRESENCE_COLUMNS = (
    "custom_code_head",
    "custom_code_footer",
    "google_analytics_key",
    "plausible_site",
    "google_search_console",
    "robots_txt",
)
_WEBSITE_EXTRA_VALUE_COLUMNS = ("account_on_checkout", "cdn_url")
_WEBSITE_PROBE_COLUMNS = (
    *WEBSITE_COLUMNS,
    "channel_id",
    *_WEBSITE_BOOL_COLUMNS,
    *_WEBSITE_PRESENCE_COLUMNS,
    *_WEBSITE_EXTRA_VALUE_COLUMNS,
)
_VIEW_PROBE_COLUMNS = ("arch_db", "arch", "key", "website_id", "inherit_id", "active")
_PAGE_PROBE_COLUMNS = ("url", "view_id", "website_id", "is_published", "website_published", "date_publish")
_MODEL_PROBE_COLUMNS = ("model", "website_form_access")
_PAYMENT_PROBE_COLUMNS = ("code", "provider", "state", "website_id")
_CONTENT_PROBE_COLUMNS = ("website_id", "active", "is_published", "website_published")
_MAILING_LIST_PROBE_COLUMNS = ("active", "is_public")

_ANTIBOT_KEYS = (
    "recaptcha_public_key",
    "recaptcha_private_key",
    "cf.turnstile_site_key",
    "cf.turnstile_secret_key",
)
_ANTIBOT_SQL = (
    "SELECT key, CASE WHEN value IS NOT NULL AND trim(value) <> '' THEN 't' ELSE 'f' END"  # noqa: S608
    " FROM ir_config_parameter WHERE key IN (" + ", ".join(f"'{k}'" for k in _ANTIBOT_KEYS) + ") ORDER BY key"
)

# (output_key, module_name, table_name, require_published)
_PUBLIC_CONTENT_SPECS = (
    ("jobs", "website_hr_recruitment", "hr_job", True),
    ("events", "website_event", "event_event", True),
    ("forums", "website_forum", "forum_forum", False),
    ("blog_posts", "website_blog", "blog_post", True),
    ("courses", "website_slides", "slide_channel", True),
)


def _table_columns_sql(table: str, allowlist: tuple[str, ...]) -> str:
    """Catalog probe returning allowlisted columns of `table` if visible in search_path."""
    cols = ", ".join(f"'{column}'" for column in allowlist)
    return (
        "SELECT a.attname FROM pg_catalog.pg_attribute a"  # noqa: S608 — constant table/column allowlists only
        " JOIN pg_catalog.pg_class c ON c.oid = a.attrelid"
        f" WHERE c.relname = '{table}' AND pg_catalog.pg_table_is_visible(c.oid)"
        f" AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped AND a.attname IN ({cols})"
        " ORDER BY a.attname"
    )


_WEBSITE_COLUMNS_SQL = _table_columns_sql("website", _WEBSITE_PROBE_COLUMNS)
_VIEW_COLUMNS_SQL = _table_columns_sql("ir_ui_view", _VIEW_PROBE_COLUMNS)
_PAGE_COLUMNS_SQL = _table_columns_sql("website_page", _PAGE_PROBE_COLUMNS)
_MODEL_COLUMNS_SQL = _table_columns_sql("ir_model", _MODEL_PROBE_COLUMNS)
_PAYMENT_PROVIDER_COLUMNS_SQL = _table_columns_sql("payment_provider", _PAYMENT_PROBE_COLUMNS)
_PAYMENT_ACQUIRER_COLUMNS_SQL = _table_columns_sql("payment_acquirer", _PAYMENT_PROBE_COLUMNS)
_MAILING_LIST_COLUMNS_SQL = _table_columns_sql("mailing_list", _MAILING_LIST_PROBE_COLUMNS)


def _cell(value: str | None) -> bool | int | str | None:
    """psql CSV cell -> bool ('t'/'f'), int, or the raw string; NULL stays None."""
    if value in ("t", "f"):
        return value == "t"
    try:
        return int(value) if value is not None else None
    except ValueError:
        return value


def _as_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _as_bool(value: str | None) -> bool | None:
    if value in ("t", "f"):
        return value == "t"
    return None


def _query_columns(sql: str, label: str, database: str, pg: PgTarget, host: Host) -> set[str]:
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or f"{label} column query failed")
    return {row[0] for row in rows if row and row[0] is not None}


def _password_security_companies(database: str, pg: PgTarget, host: Host) -> list[dict]:
    """Per-company password_security policy (before 17.0); [] when it keeps none on res_company."""
    present = _query_columns(_COMPANY_COLUMNS_SQL, "res_company", database, pg, host)
    columns = [column for column in PASSWORD_SECURITY_COLUMNS if column in present]  # allowlist order
    if not columns:
        return []
    sql = f"SELECT id, name, {', '.join(columns)} FROM res_company ORDER BY id"  # noqa: S608 — allowlisted names
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "res_company policy query failed")
    companies = []
    for row in rows:
        if len(row) != len(columns) + 2:
            msg = "res_company policy query returned an unexpected column count"
            raise ValueError(msg)
        companies.append({
            "id": _cell(row[0]),
            "name": row[1],
            **{c: _cell(v) for c, v in zip(columns, row[2:], strict=True)},
        })
    return companies


def _form_match_sql(alias: str, arch_col: str) -> str:
    col = f"CAST({alias}.{arch_col} AS TEXT)"
    return f"({col} LIKE '%/website/form/%' OR {col} LIKE '%/website_form/%' OR {col} LIKE '%/crm/contactus%')"


def _parse_page_urls(raw_url: str | None) -> tuple[str, list[str]]:
    """Return (display_url, all_urls) for plain strings (<=19.0) or translated JSONB (20.0+)."""
    if not raw_url:
        return "", []
    if raw_url.startswith("{") and raw_url.endswith("}"):
        try:
            data = json.loads(raw_url)
        except ValueError:
            return raw_url, [raw_url]
        if isinstance(data, dict):
            vals = [v for v in data.values() if isinstance(v, str) and v]
            en = data.get("en_US")
            display = en if isinstance(en, str) and en else (vals[0] if vals else raw_url)
            return display, vals
    return raw_url, [raw_url]


@dataclass(frozen=True)
class _PageRow:
    display_url: str
    urls: tuple[str, ...]
    view_id: int
    website_id: int | None
    is_published: bool
    view_active: bool
    view_key: str | None
    has_form: bool


@dataclass(frozen=True)
class _ViewRow:
    id: int
    inherit_id: int | None
    key: str | None
    website_id: int | None
    active: bool
    has_form: bool


def _fetch_form_view_chain(
    view_cols: set[str], arch_col: str, database: str, pg: PgTarget, host: Host
) -> list[_ViewRow]:
    """Fetch inheriting views with forms, their ancestors to root, and all COW siblings by key."""
    if "inherit_id" not in view_cols:
        return []
    has_key = "key" in view_cols
    has_ws = "website_id" in view_cols
    has_act = "active" in view_cols
    v_match = _form_match_sql("v", arch_col)
    p_match = _form_match_sql("p", arch_col)
    s_match = _form_match_sql("s", arch_col)
    v_key, p_key = ("v.key", "p.key") if has_key else ("NULL", "NULL")
    v_ws, p_ws, s_ws = ("v.website_id", "p.website_id", "s.website_id") if has_ws else ("NULL", "NULL", "NULL")
    v_act, p_act, s_act = ("v.active", "p.active", "s.active") if has_act else ("'t'", "'t'", "'t'")

    cte = (
        "WITH RECURSIVE chain AS ("  # noqa: S608 — allowlisted column names only
        f" SELECT v.id, v.inherit_id, {v_key} AS key, {v_ws} AS website_id, {v_act} AS active,"
        f" CASE WHEN {v_match} THEN 't' ELSE 'f' END AS has_form"
        f" FROM ir_ui_view v WHERE v.inherit_id IS NOT NULL AND {v_match}"
        " UNION"
        f" SELECT p.id, p.inherit_id, {p_key} AS key, {p_ws} AS website_id, {p_act} AS active,"
        f" CASE WHEN {p_match} THEN 't' ELSE 'f' END AS has_form"
        " FROM ir_ui_view p JOIN chain c ON c.inherit_id = p.id"
        ")"
    )
    if has_key:
        sql = (
            f"{cte} SELECT id, inherit_id, key, website_id, active, has_form FROM chain"  # noqa: S608
            " UNION"
            f" SELECT s.id, s.inherit_id, s.key, {s_ws} AS website_id, {s_act} AS active,"
            f" CASE WHEN {s_match} THEN 't' ELSE 'f' END AS has_form"
            " FROM ir_ui_view s"
            " WHERE s.key IS NOT NULL AND s.key IN (SELECT key FROM chain WHERE key IS NOT NULL)"
            " ORDER BY id"
        )
    else:
        sql = f"{cte} SELECT id, inherit_id, key, website_id, active, has_form FROM chain ORDER BY id"  # noqa: S608
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "website form view query failed")
    result = []
    for row in rows:
        if len(row) != 6:
            msg = "website form view query returned an unexpected column count"
            raise ValueError(msg)
        vid = _as_int(row[0])
        if vid is None:
            continue
        result.append(
            _ViewRow(
                id=vid,
                inherit_id=_as_int(row[1]),
                key=row[2] or None,
                website_id=_as_int(row[3]),
                active=row[4] != "f",
                has_form=row[5] == "t",
            )
        )
    return result


def _fetch_legacy_contactus_pages(
    view_cols: set[str], arch_col: str, database: str, pg: PgTarget, host: Host
) -> list[_PageRow]:
    """Odoo 8.0-10.0: no website_page table; inspect website.contactus directly."""
    v_match = _form_match_sql("v", arch_col)
    v_act = "v.active" if "active" in view_cols else "'t'"
    if "key" in view_cols:
        sql = (
            f"SELECT v.id, {v_act}, v.key, CASE WHEN {v_match} THEN 't' ELSE 'f' END"  # noqa: S608
            " FROM ir_ui_view v WHERE v.key = 'website.contactus' ORDER BY v.id"
        )
    else:
        sql = (
            f"SELECT v.id, {v_act}, 'website.contactus', CASE WHEN {v_match} THEN 't' ELSE 'f' END"  # noqa: S608
            " FROM ir_ui_view v JOIN ir_model_data d ON d.res_id = v.id"
            " WHERE d.model = 'ir.ui.view' AND d.module = 'website' AND d.name = 'contactus' ORDER BY v.id"
        )
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "website contactus view query failed")
    pages = []
    for row in rows:
        if len(row) != 4:
            msg = "website contactus view query returned an unexpected column count"
            raise ValueError(msg)
        vid = _as_int(row[0])
        if vid is None:
            continue
        active = row[1] != "f"
        pages.append(
            _PageRow(
                display_url="/contactus",
                urls=("/contactus",),
                view_id=vid,
                website_id=None,
                is_published=active,
                view_active=active,
                view_key=row[2] or None,
                has_form=row[3] == "t",
            )
        )
    return pages


def _is_publish_date_reached(raw: str | None) -> bool:
    """Return True when `date_publish` is unset or <= now (UTC), matching Odoo's website.page visibility."""
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt <= datetime.now(timezone.utc)


def _fetch_pages(
    view_cols: set[str], page_cols: set[str], arch_col: str, database: str, pg: PgTarget, host: Host
) -> list[_PageRow]:
    """Fetch website pages (11.0+) or legacy website.contactus view (8.0-10.0)."""
    if "url" not in page_cols or "view_id" not in page_cols:
        return _fetch_legacy_contactus_pages(view_cols, arch_col, database, pg, host)

    v_match = _form_match_sql("v", arch_col)
    v_act = "v.active" if "active" in view_cols else "'t'"
    v_key = "v.key" if "key" in view_cols else "NULL"
    pub_col = (
        "is_published"
        if "is_published" in page_cols
        else ("website_published" if "website_published" in page_cols else None)
    )
    p_ws = "p.website_id" if "website_id" in page_cols else "NULL"
    p_pub = f"p.{pub_col}" if pub_col else "'t'"
    p_date = "p.date_publish" if "date_publish" in page_cols else "NULL"
    sql = (
        f"SELECT CAST(p.url AS TEXT), p.view_id, {p_ws}, {p_pub}, {v_act}, {v_key},"  # noqa: S608
        f" CASE WHEN {v_match} THEN 't' ELSE 'f' END, {p_date}"
        " FROM website_page p JOIN ir_ui_view v ON v.id = p.view_id ORDER BY p.id"
    )
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "website page query failed")
    pages = []
    for row in rows:
        if len(row) != 8:
            msg = "website page query returned an unexpected column count"
            raise ValueError(msg)
        vid = _as_int(row[1])
        if vid is None:
            continue
        display, urls = _parse_page_urls(row[0])
        pages.append(
            _PageRow(
                display_url=display,
                urls=tuple(urls),
                view_id=vid,
                website_id=_as_int(row[2]),
                is_published=row[3] == "t" and _is_publish_date_reached(row[7]),
                view_active=row[4] != "f",
                view_key=row[5] or None,
                has_form=row[6] == "t",
            )
        )
    return pages


def _active_form_roots(views: list[_ViewRow], website_id: int) -> tuple[set[int], set[str]]:
    """Return (root_view_ids, root_view_keys) that receive an active form on `website_id`."""
    by_id = {v.id: v for v in views}
    visible = [v for v in views if v.website_id is None or v.website_id == website_id]
    cow_keys = {v.key for v in visible if v.website_id == website_id and v.key}
    effective = [v for v in visible if v.website_id == website_id or v.key not in cow_keys]
    effective_by_key = {v.key: v for v in effective if v.key}

    root_ids: set[int] = set()
    root_keys: set[str] = set()
    for view in effective:
        if view.inherit_id is None or not view.has_form or not view.active:
            continue
        cur: _ViewRow | None = view
        seen = {view.id}
        while cur is not None and cur.inherit_id is not None:
            parent = by_id.get(cur.inherit_id)
            if parent is None or parent.id in seen:
                cur = None
                break
            seen.add(parent.id)
            resolved = effective_by_key.get(parent.key, parent) if parent.key else parent
            if not resolved.active:
                cur = None
                break
            cur = parent
        if cur is not None and cur.inherit_id is None:
            root_ids.add(cur.id)
            if cur.key:
                root_keys.add(cur.key)
    return root_ids, root_keys


def _contact_form_for_website(pages: list[_PageRow], views: list[_ViewRow], website_id: int) -> dict:
    """Resolve COW pages and inherited form views for one website."""
    visible = [p for p in pages if p.website_id is None or p.website_id == website_id]
    cow_urls = {url for p in visible if p.website_id == website_id for url in p.urls}
    cow_keys = {p.view_key for p in visible if p.website_id == website_id and p.view_key}
    effective = [
        p
        for p in visible
        if p.website_id == website_id or (p.view_key not in cow_keys and not any(url in cow_urls for url in p.urls))
    ]

    root_ids, root_keys = _active_form_roots(views, website_id)
    contactus_published = False
    form_pages: set[str] = set()
    for page in effective:
        published = page.is_published and page.view_active
        if not published:
            continue
        if "/contactus" in page.urls:
            contactus_published = True
        has_inherited_form = page.view_id in root_ids or (page.view_key is not None and page.view_key in root_keys)
        if (page.has_form or has_inherited_form) and page.display_url:
            form_pages.add(page.display_url)
    sorted_pages = sorted(form_pages)
    return {
        "enabled": bool(sorted_pages),
        "contactus_published": contactus_published,
        "form_pages": sorted_pages,
    }


def _fetch_payment_providers(
    database: str, pg: PgTarget, host: Host, installed: set[str]
) -> list[tuple[int | None, str, str]]:
    """Return active (enabled/test) payment providers as (website_id, code, state)."""
    if not ({"payment", "website_payment", "website_sale"} & installed):
        return []
    cols = _query_columns(_PAYMENT_PROVIDER_COLUMNS_SQL, "payment_provider", database, pg, host)
    table = "payment_provider"
    if not cols:
        cols = _query_columns(_PAYMENT_ACQUIRER_COLUMNS_SQL, "payment_acquirer", database, pg, host)
        table = "payment_acquirer"
    code_col = "code" if "code" in cols else ("provider" if "provider" in cols else None)
    if code_col is None or "state" not in cols:
        return []
    ws_expr = "website_id" if "website_id" in cols else "NULL"
    sql = (
        f"SELECT {ws_expr}, {code_col}, state FROM {table}"  # noqa: S608 — constant table/column names
        f" WHERE state IN ('enabled', 'test') ORDER BY {code_col}, state"
    )
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or f"{table} query failed")
    providers: list[tuple[int | None, str, str]] = []
    for row in rows:
        if len(row) != 3:
            msg = f"{table} query returned an unexpected column count"
            raise ValueError(msg)
        if row[1] and row[2]:
            providers.append((_as_int(row[0]), row[1], row[2]))
    return providers


def _count_content_table(
    table: str, require_published: bool, database: str, pg: PgTarget, host: Host
) -> dict[int | None, int] | None:
    """Count active (and optionally published) rows in `table` grouped by website_id."""
    cols = _query_columns(_table_columns_sql(table, _CONTENT_PROBE_COLUMNS), table, database, pg, host)
    if not cols:
        return None
    clauses = ["active = 't'"] if "active" in cols else []
    if require_published:
        pub_col = next((c for c in ("is_published", "website_published") if c in cols), None)
        if pub_col is not None:
            clauses.append(f"{pub_col} = 't'")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    ws_expr = "website_id" if "website_id" in cols else "NULL"
    group_by = " GROUP BY website_id" if "website_id" in cols else ""
    sql = f"SELECT {ws_expr}, COUNT(*) FROM {table}{where}{group_by}"  # noqa: S608 — constant allowlist
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or f"{table} count query failed")
    per_ws: dict[int | None, int] = {}
    for row in rows:
        if len(row) != 2:
            msg = f"{table} count query returned an unexpected column count"
            raise ValueError(msg)
        count = _as_int(row[1])
        if count is not None:
            per_ws[_as_int(row[0])] = count
    return per_ws


def _fetch_public_content_counts(
    database: str, pg: PgTarget, host: Host, installed: set[str]
) -> dict[str, dict[int | None, int] | None]:
    """Per-module published/active record counts grouped by website_id (None when module absent)."""
    return {
        key: (_count_content_table(table, require_published, database, pg, host) if module_name in installed else None)
        for key, module_name, table, require_published in _PUBLIC_CONTENT_SPECS
    }


def _website_globals(database: str, pg: PgTarget, host: Host, installed: set[str]) -> dict:
    """Database-wide website settings: anti-bot key presence, form-exposed models, public mailing lists."""
    rows, error = _psql_csv(_ANTIBOT_SQL, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "anti-bot config parameter query failed")
    present_keys = {row[0]: row[1] == "t" for row in rows if len(row) == 2 and row[0]}

    model_cols = _query_columns(_MODEL_COLUMNS_SQL, "ir_model", database, pg, host)
    form_models: list[str] = []
    if "model" in model_cols and "website_form_access" in model_cols:
        rows, error = _psql_csv(
            "SELECT model FROM ir_model WHERE website_form_access = 't' ORDER BY model", database, {}, pg, host
        )
        if rows is None:
            raise ValueError(error or "ir_model form access query failed")
        form_models = [row[0] for row in rows if row and row[0]]

    public_mailing_lists: int | None = None
    if "website_mass_mailing" in installed:
        ml_cols = _query_columns(_MAILING_LIST_COLUMNS_SQL, "mailing_list", database, pg, host)
        if "is_public" in ml_cols:
            where = "WHERE is_public = 't'" + (" AND active = 't'" if "active" in ml_cols else "")
            sql = f"SELECT COUNT(*) FROM mailing_list {where}"  # noqa: S608 — constant allowlist
            rows, error = _psql_csv(sql, database, {}, pg, host)
            if rows is None:
                raise ValueError(error or "mailing_list count query failed")
            public_mailing_lists = _as_int(rows[0][0]) if rows and rows[0] else 0

    return {
        "anti_bot": {
            "recaptcha_configured": (
                "google_recaptcha" in installed
                and present_keys.get("recaptcha_public_key", False)
                and present_keys.get("recaptcha_private_key", False)
            ),
            "turnstile_configured": (
                "website_cf_turnstile" in installed
                and present_keys.get("cf.turnstile_site_key", False)
                and present_keys.get("cf.turnstile_secret_key", False)
            ),
        },
        "form_models": form_models,
        "public_mailing_lists": public_mailing_lists,
    }


def _build_website_select(present: set[str], livechat_join: bool) -> tuple[list[str], list[str], str]:
    """Return (select_expressions, field_names, from_clause) for the website query."""
    select_parts = ["w.id", "w.name"]
    field_names = ["id", "name"]
    for col in (*WEBSITE_COLUMNS, *_WEBSITE_BOOL_COLUMNS, *_WEBSITE_EXTRA_VALUE_COLUMNS):
        if col in present:
            select_parts.append(f"w.{col}")
            field_names.append(col)
    for col in _WEBSITE_PRESENCE_COLUMNS:
        if col in present:
            select_parts.append(
                f"CASE WHEN w.{col} IS NOT NULL AND trim(CAST(w.{col} AS TEXT)) <> '' THEN 't' ELSE 'f' END"
            )
            field_names.append(f"has_{col}")
    from_clause = "FROM website w"
    if livechat_join:
        select_parts.extend(["w.channel_id", "lc.name"])
        field_names.extend(["channel_id", "channel_name"])
        from_clause += " LEFT JOIN im_livechat_channel lc ON lc.id = w.channel_id"
    return select_parts, field_names, from_clause


def _website_entry(
    raw: dict[str, str | None],
    base_columns: list[str],
    livechat_join: bool,
    installed: set[str],
    pages: list[_PageRow],
    views: list[_ViewRow],
    providers: list[tuple[int | None, str, str]],
    content_counts: dict[str, dict[int | None, int] | None],
) -> dict:
    """Assemble one website audit dict from its raw row and pre-fetched feature data."""
    website_id = _cell(raw["id"])
    channel_id = _as_int(raw.get("channel_id")) if livechat_join else None
    channel_name = raw.get("channel_name") if (livechat_join and channel_id is not None) else None
    wid = website_id if isinstance(website_id, int) else None

    contact_form = (
        _contact_form_for_website(pages, views, wid)
        if wid is not None
        else {"enabled": False, "contactus_published": False, "form_pages": []}
    )
    ws_providers = [{"code": code, "state": state} for p_ws, code, state in providers if p_ws is None or p_ws == wid]
    public_content = {
        key: (None if counts is None else counts.get(None, 0) + (counts.get(wid, 0) if wid is not None else 0))
        for key, counts in content_counts.items()
    }
    cdn_activated = _as_bool(raw.get("cdn_activated"))
    return {
        "id": website_id,
        "name": raw["name"],
        **{c: raw[c] for c in base_columns},
        "features": {
            "livechat": {
                "enabled": channel_id is not None,
                "channel_id": channel_id,
                "channel_name": channel_name,
            },
            "contact_form": contact_form,
            "ecommerce": {
                "enabled": "website_sale" in installed,
                "account_on_checkout": raw.get("account_on_checkout"),
                "payment_providers": ws_providers,
            },
            "public_content": public_content,
            "security": {
                "specific_user_account": _as_bool(raw.get("specific_user_account")),
                "has_custom_code_head": _as_bool(raw.get("has_custom_code_head")),
                "has_custom_code_footer": _as_bool(raw.get("has_custom_code_footer")),
            },
            "privacy_and_tracking": {
                "cookies_bar": _as_bool(raw.get("cookies_bar")),
                "block_third_party_domains": _as_bool(raw.get("block_third_party_domains")),
                "has_google_analytics": _as_bool(raw.get("has_google_analytics_key")),
                "has_plausible": _as_bool(raw.get("has_plausible_site")),
                "has_google_search_console": _as_bool(raw.get("has_google_search_console")),
                "cdn_activated": cdn_activated,
                "cdn_url": raw.get("cdn_url") if cdn_activated else None,
                "has_custom_robots_txt": _as_bool(raw.get("has_robots_txt")),
            },
        },
    }


def _websites(database: str, pg: PgTarget, host: Host, installed: set[str]) -> list[dict]:
    """Configured websites with signup scope and enabled features."""
    present = _query_columns(_WEBSITE_COLUMNS_SQL, "website", database, pg, host)
    base_columns = [column for column in WEBSITE_COLUMNS if column in present]
    livechat_join = "website_livechat" in installed and "channel_id" in present
    select_parts, field_names, from_clause = _build_website_select(present, livechat_join)
    sql = f"SELECT {', '.join(select_parts)} {from_clause} ORDER BY w.id"
    rows, error = _psql_csv(sql, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "website query failed")
    if not rows:
        return []

    view_cols = _query_columns(_VIEW_COLUMNS_SQL, "ir_ui_view", database, pg, host)
    arch_col = "arch_db" if "arch_db" in view_cols else ("arch" if "arch" in view_cols else None)
    if arch_col is not None:
        page_cols = _query_columns(_PAGE_COLUMNS_SQL, "website_page", database, pg, host)
        pages = _fetch_pages(view_cols, page_cols, arch_col, database, pg, host)
        views = _fetch_form_view_chain(view_cols, arch_col, database, pg, host)
    else:
        pages, views = [], []

    providers = _fetch_payment_providers(database, pg, host, installed)
    content_counts = _fetch_public_content_counts(database, pg, host, installed)

    websites = []
    for row in rows:
        if len(row) != len(field_names):
            msg = "website query returned an unexpected column count"
            raise ValueError(msg)
        raw = dict(zip(field_names, row, strict=True))
        websites.append(
            _website_entry(raw, base_columns, livechat_join, installed, pages, views, providers, content_counts)
        )
    return websites


def retrieve(database: str, pg: PgTarget, host: Host = LOCAL) -> dict:
    """Return installed modules, stored settings and, when installed, OCA
    password_security's per-company policy and configured websites with
    enabled features; fail on any query error."""
    rows, error = _psql_csv(_MODULES_SQL, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "installed module query failed")
    modules = []
    for row in rows:
        if len(row) != 4:
            msg = "installed module query returned an unexpected column count"
            raise ValueError(msg)
        name, version, auto_install, state = row
        modules.append({"name": name, "version": version or "", "auto_install": auto_install == "t", "state": state})

    rows, error = _psql_csv(_PARAMETERS_SQL, database, {}, pg, host)
    if rows is None:
        raise ValueError(error or "config parameter query failed")
    values = {}
    for row in rows:
        if len(row) != 2:
            msg = "config parameter query returned an unexpected column count"
            raise ValueError(msg)
        key, value = row
        if key in PARAMETERS:
            values[key] = value
    installed = {name for module in modules if isinstance((name := module["name"]), str)}
    password_security = None
    if "password_security" in installed:
        companies = _password_security_companies(database, pg, host)
        password_security = {
            "companies": companies,
            "explanations": {c: e for c, e in PASSWORD_SECURITY_COLUMNS.items() if any(c in co for co in companies)},
        }
    has_website = "website" in installed
    websites = _websites(database, pg, host, installed) if has_website else None
    website_globals = _website_globals(database, pg, host, installed) if has_website else None
    return {
        "database": database,
        "modules": modules,
        "config_parameters": [
            {"key": key, "value": values.get(key), "explanation": explanation}
            for key, explanation in PARAMETERS.items()
        ],
        # None: module not installed; companies == [] on 17.0+ (policy in config_parameters)
        "password_security": password_security,
        # None: website module not installed; otherwise configured websites and enabled features
        "websites": websites,
        # None: website module not installed; otherwise anti-bot, form_models, public_mailing_lists
        "website_globals": website_globals,
    }


def export(
    instance: str,
    database: str,
    pg: PgTarget,
    host: Host = LOCAL,
    *,
    output_dir: Path | None = None,
) -> dict:
    """Retrieve settings audit and write the full JSON to a private 0700 run directory."""
    payload = retrieve(database, pg, host)
    run = create_run_dir(WORK_DIR, output_dir)
    dest_dir = instance_dir(run, host, instance)
    dest = dest_dir / f"{slug(database, 'database')}_settings.json"
    safe_write(dest, json.dumps({"instance": instance, **payload}, indent=2) + "\n")
    return {
        "instance": instance,
        "database": database,
        "run_dir": str(run),
        "path": str(dest),
        "modules_count": len(payload["modules"]),
        "websites_count": len(payload["websites"]) if payload["websites"] is not None else None,
    }


class SettingsAuditPlugin(Plugin):
    """MCP-only settings & configuration inventory, enabled explicitly at launch."""

    name = "settings-audit"
    default = False
    requires = ()
