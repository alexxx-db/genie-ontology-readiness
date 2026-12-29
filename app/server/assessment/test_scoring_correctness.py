"""Regression tests for the scoring-correctness review fixes (one per fix)."""

import os
import unittest
from unittest.mock import AsyncMock, patch

from server import identity, sql_client
from server.assessment import probes
from server.workspace_filter import set_catalog_scope, set_workspace_filter


class AdoptionExcludesAppSpTest(unittest.IsolatedAsyncioTestCase):
    async def test_app_sp_activity_excluded_parameterized(self):
        sql = AsyncMock(side_effect=[[{"c": "5"}], [{"c": "50"}]])
        set_workspace_filter({"mode": "include", "workspace_ids": ["1"]})
        try:
            with patch.dict(os.environ, {"DATABRICKS_CLIENT_ID": "sp-app-id"}), \
                 patch.object(probes, "execute_sql", sql):
                await probes.probe_adoption()
        finally:
            set_workspace_filter(None)
        users, queries = (c for c in sql.await_args_list)
        self.assertIn("COALESCE(user_identity.email, '') <> :app_sp", users.args[0])
        self.assertIn("COALESCE(executed_by, '') <> :app_sp", queries.args[0])
        self.assertNotIn("sp-app-id", users.args[0])
        self.assertEqual(users.kwargs["parameters"]["app_sp"], "sp-app-id")


class SystemModeInternalFilterTest(unittest.IsolatedAsyncioTestCase):
    async def test_headline_counts_exclude_internal_catalogs(self):
        sql = AsyncMock(return_value=[{"total": "10", "managed": "5"}])
        token = probes._request_sources.set({"system_ok": True, "catalogs": ["main"], "schemas": None})
        try:
            with patch.object(probes, "execute_sql", sql):
                await probes.probe_uc_foundation()
        finally:
            probes._request_sources.reset(token)
        schemas_q, tables_q = sql.await_args_list[0].args[0], sql.await_args_list[1].args[0]
        self.assertIn("catalog_name NOT IN (", schemas_q)
        self.assertIn("table_catalog NOT IN (", tables_q)


class NotEnabledClassificationTest(unittest.TestCase):
    def test_system_not_found_is_not_enabled(self):
        err = Exception("[TABLE_OR_VIEW_NOT_FOUND] The table or view `system`.`query`.`history` cannot be found.")
        self.assertEqual(probes._reason_for(err), "not_enabled")
        # An explicit denial still reads as a permission gap.
        self.assertEqual(probes._reason_for(Exception("PERMISSION_DENIED on system.access.audit")),
                         "insufficient_permission")


class UserScopeNoSpFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_execute_sql_does_not_fall_back_when_disallowed(self):
        once = AsyncMock(side_effect=RuntimeError("PERMISSION_DENIED"))
        with patch.object(sql_client, "get_user_token", return_value="viewer"), \
             patch.object(identity, "get_user_token", return_value="viewer"), \
             patch.object(sql_client, "_effective_force_sp", lambda: False), \
             patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(sql_client, "_execute_once", once):
            with self.assertRaises(RuntimeError):
                await sql_client.execute_sql("SELECT 1", allow_sp_fallback=False)
        self.assertEqual(once.await_count, 1)  # never retried as the SP

    async def test_denied_user_chosen_catalog_is_dropped(self):
        calls = []

        async def fake_sql(q, *a, **kw):
            calls.append(kw)
            raise RuntimeError("PERMISSION_DENIED")

        set_catalog_scope(["secret"])
        try:
            with patch.object(probes, "execute_sql", fake_sql):
                s = await probes._do_resolve_sources()
        finally:
            set_catalog_scope(None)
        self.assertEqual(s["catalogs"], [])
        self.assertIn({"allow_sp_fallback": False}, calls)


if __name__ == "__main__":
    unittest.main()
