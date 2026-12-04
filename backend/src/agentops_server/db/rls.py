"""Row-level security statements shared by migrations."""

import re

# NULLIF turns an unset or reset setting into NULL, so policies match zero rows instead of failing.
TENANT_EXPR = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def tenant_rls_statements(table: str, column: str = "tenant_id") -> list[str]:
    """ENABLE + FORCE RLS and a policy restricting agentops_app to the current tenant's rows."""
    for name in (table, column):
        if not _IDENTIFIER.match(name):
            raise ValueError(f"invalid SQL identifier: {name!r}")
    predicate = f"{column} = {TENANT_EXPR}"
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY {table}_tenant_isolation ON {table} TO agentops_app "
        f"USING ({predicate}) WITH CHECK ({predicate})",
    ]
