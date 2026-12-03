"""Provision two limited JSON-2 credentials from the Odoo shell in a disposable DB."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from odoo import Command


def provision(env: Any, path: Path) -> None:
    if env.cr.dbname != "belay_crm_benchmark":
        raise ValueError("The Odoo benchmark requires the belay_crm_benchmark database")
    if path.exists():
        raise FileExistsError(path)
    groups = [env.ref("base.group_user").id, env.ref("base.group_partner_manager").id]
    keys = {}
    for actor in ("integration", "operator"):
        user = (
            env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": f"Belay CRM {actor}",
                    "login": f"belay_benchmark_{actor}",
                    "group_ids": [Command.set(groups)],
                }
            )
        )
        keys[actor] = (
            env["res.users.apikeys"]
            .with_user(user)
            ._generate("rpc", "Disposable Belay lab", datetime.now() + timedelta(hours=8))
        )
    env.cr.commit()
    env.cr.execute("SHOW server_version")
    postgres_version = env.cr.fetchone()[0]
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(
            {
                "base_url": os.environ.get("BELAY_BENCH_ODOO_URL", "http://127.0.0.1:18069"),
                "database": env.cr.dbname,
                "odoo_commit": os.environ.get("BELAY_BENCH_ODOO_COMMIT"),
                "postgres_version": postgres_version,
                **keys,
            },
            file,
        )


# `odoo-bin shell` injects the Environment as `env` when this file is supplied on stdin.
provision(env, Path(os.environ["BELAY_BENCH_ODOO_CONFIG"]))  # noqa: F821
