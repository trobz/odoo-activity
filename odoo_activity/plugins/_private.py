"""Private-file helpers shared by the credential-export plugins.

Both `password-audit` and `users-audit` write credential material to disk.
The rules are the same and security-critical, so they live here once:

- the directory must be `0700` and owned by us -- a pre-created directory or a
  symlinked one could redirect the material;
- files are created `0600` with `O_CREAT|O_EXCL`, so a predictable name in
  `/tmp` cannot be symlinked over or silently truncated.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from odoo_activity.host import Host


def ensure_dir(d: Path) -> Path:
    """A credential-bearing dir, 0700 and owned by us — other local users
    must not be able to read (or pre-create) it: a pre-created dir or a
    symlinked file could redirect the material."""
    d.mkdir(mode=0o700, exist_ok=True)
    if d.is_symlink():
        msg = f"{d}: symlinked audit directory is not allowed"
        raise PermissionError(msg)
    st = d.stat()
    if st.st_uid != os.getuid() or (st.st_mode & 0o777) != 0o700:
        msg = f"{d} exists with uid {st.st_uid} mode {oct(st.st_mode & 0o777)} — expected 0700 owned by us"
        raise PermissionError(msg)
    return d


def safe_write(path: Path, content: str | bytes) -> None:
    """0600 without following symlinks: O_CREAT|O_EXCL fails if a hostile
    file/symlink already sits at the path (predictable names in /tmp)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(content.encode("utf-8") if isinstance(content, str) else content)


def slug(value: str, fallback: str) -> str:
    """A filesystem-safe path component; never empty, never traversing."""
    clean = re.sub(r"[^a-zA-Z0-9_.-]", "_", value)[:100].strip(".") or fallback
    if clean != value:
        clean += "~" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return clean


def host_identity(host: Host) -> str:
    """Stable host identifier used as the top-level directory inside an audit run."""
    identity = host.alias or "local"
    if host.port is not None:
        identity += f":{host.port}"
    if host.container is not None:
        identity += f"/{host.container}"
    return identity


def create_run_dir(default_root: Path, root: Path | None = None) -> Path:
    """Create a fresh 0700 `run-*` directory under `root` (or `default_root`)."""
    if root is not None:
        Path(root).mkdir(parents=True, mode=0o700, exist_ok=True)
    base = ensure_dir(Path(root) if root is not None else default_root).absolute()
    return ensure_dir(Path(tempfile.mkdtemp(prefix="run-", dir=base)))


def instance_dir(run: Path, host: Host, instance: str) -> Path:
    """Create and return the 0700 `<run>/<host>/<instance>` directory."""
    return ensure_dir(ensure_dir(run / slug(host_identity(host), "local")) / slug(instance, "instance"))
