"""Unit tests for the per-environment app-name resolution in scripts/post_deploy.py.

These pin the isolation guarantee behind the DABs hardening: a deploy to one
target must resolve ONLY that target's app name, never another environment's
(above all never the bare prod name for a dev/stg deploy), and an explicit
APP_NAME env must never redirect the run. They also pin the exact
`bundle summary` JSON key path resolve_app_name() depends on, so a CLI/shape
drift that would make the "read the name back from the bundle" guarantee inert
fails a test instead of silently always using the fallback.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import post_deploy  # noqa: E402


def _bundle_summary(name):
    return {"resources": {"apps": {"ontology_readiness": {"name": name}}}}


def test_valid_targets_matches_yaml():
    assert post_deploy.VALID_TARGETS == ("dev", "stg", "prod", "demo")


def test_fallback_prod_is_bare(monkeypatch):
    monkeypatch.setattr(post_deploy, "TARGET", "prod")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness"


def test_fallback_dev_stg_are_suffixed(monkeypatch):
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness-dev"
    monkeypatch.setattr(post_deploy, "TARGET", "stg")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness-stg"


def test_resolve_reads_bundle_summary(monkeypatch):
    """The bundle summary is the source of truth (pins the JSON key path)."""
    monkeypatch.setattr(post_deploy, "TARGET", "stg")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json",
                        lambda *a: _bundle_summary("genie-ontology-readiness-stg"))
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-stg"


def test_resolve_falls_back_to_target_never_prod(monkeypatch):
    """If bundle summary can't be read, a dev deploy must NOT resolve to prod."""
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json", lambda *a: None)
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-dev"


def test_resolve_ignores_explicit_app_name_env(monkeypatch):
    """A stale APP_NAME (e.g. the prod name) must never redirect a dev deploy."""
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json",
                        lambda *a: _bundle_summary("genie-ontology-readiness-dev"))
    monkeypatch.setenv("APP_NAME", "genie-ontology-readiness")  # stale prod name
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-dev"


def test_deployment_status_prefers_pending(monkeypatch):
    """After a failed redeploy, active_deployment is still the old good one; the
    failed pending one must win or the run reports the stale success."""
    app = {
        "app_status": {"state": "RUNNING"},
        "active_deployment": {"status": {"state": "SUCCEEDED"}, "source_code_path": "/old"},
        "pending_deployment": {"status": {"state": "FAILED", "message": "Error installing packages"},
                               "source_code_path": "/new"},
        "url": "https://x",
    }
    monkeypatch.setattr(post_deploy, "cli_json", lambda *a: app)
    assert post_deploy.deployment_status("a") == (
        "RUNNING", "FAILED", "Error installing packages", "https://x", "/new")


def test_update_app_preserves_every_resource_type(monkeypatch):
    """`apps update` replaces the whole resource list, so none may be dropped."""
    import json
    existing = [
        {"name": "sql-warehouse", "sql_warehouse": {"id": "w1", "permission": "CAN_USE"}},
        {"name": "genie", "genie_space": {"space_id": "g1", "permission": "CAN_RUN"}},
        {"name": "pg", "postgres": {"branch": "b", "database": "d"}},
    ]
    sent = {}

    def fake_cli_json(*args):
        if args[:2] == ("apps", "get"):
            return {"name": "x", "resources": existing}
        assert args[:2] == ("apps", "create-update")
        sent["payload"] = json.loads(args[-1])
        return {"name": "x"}

    monkeypatch.setattr(post_deploy, "APP_NAME", "x")
    monkeypatch.setattr(post_deploy, "cli_json", fake_cli_json)
    assert post_deploy.update_app([{"name": "lakebase-db", "database": {"instance_name": "i"}}])
    assert sent["payload"]["update_mask"] == "resources,user_api_scopes"
    app = sent["payload"]["app"]
    assert app["resources"] == existing + [{"name": "lakebase-db", "database": {"instance_name": "i"}}]
    assert app["user_api_scopes"] == ["sql", "dashboards.genie"]


def test_lakebase_attached_before_single_bundle_run(monkeypatch, tmp_path):
    """bundle deploy strips lakebase-db; it must be re-attached BEFORE `bundle run`
    so the app deploys once, with no follow-up `apps deploy` restart."""
    import subprocess
    calls = []
    (tmp_path / "frontend" / "dist").mkdir(parents=True)
    (tmp_path / "frontend" / "dist" / "index.html").write_text("")
    monkeypatch.setattr(post_deploy, "APP_DIR", tmp_path)
    monkeypatch.setattr(post_deploy, "PROFILE", "p")
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "USE_LAKEBASE", True)
    monkeypatch.setattr(post_deploy, "_LAKEBASE", {"host": "h", "sp_client_id": "sp"})
    monkeypatch.setattr(post_deploy, "setup_lakebase", lambda: None)
    monkeypatch.setattr(post_deploy, "render_app_yml", lambda: None)
    monkeypatch.setattr(post_deploy, "resolve_app_name", lambda: "app-dev")
    monkeypatch.setattr(post_deploy, "deployment_status", lambda n: ("RUNNING", "SUCCEEDED", "", "u", "/p"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(post_deploy, "attach_lakebase", lambda: calls.append("attach") or True)
    monkeypatch.setattr(post_deploy, "cli", lambda *a, check=True: calls.append(" ".join(a[:2])) or 0)
    post_deploy.main()
    assert calls == ["bundle deploy", "attach", "bundle run"]


def _main_env(monkeypatch, tmp_path):
    import subprocess
    (tmp_path / "frontend" / "dist").mkdir(parents=True)
    (tmp_path / "frontend" / "dist" / "index.html").write_text("")
    monkeypatch.setattr(post_deploy, "APP_DIR", tmp_path)
    monkeypatch.setattr(post_deploy, "PROFILE", "p")
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "PROBLEMS", [])
    monkeypatch.setattr(post_deploy, "render_app_yml", lambda: None)
    monkeypatch.setattr(post_deploy, "resolve_app_name", lambda: "app-dev")
    monkeypatch.setattr(post_deploy, "deployment_status", lambda n: ("RUNNING", "SUCCEEDED", "", "u", "/p"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(post_deploy, "cli", lambda *a, check=True: 0)
    monkeypatch.setattr(post_deploy, "update_app", lambda *a: True)


def test_lakebase_setup_failure_is_not_result_ok(monkeypatch, tmp_path):
    """A requested-but-failed Lakebase setup must end PUBLISHED WITH ERRORS (exit 3)."""
    import pytest
    _main_env(monkeypatch, tmp_path)
    monkeypatch.setattr(post_deploy, "USE_LAKEBASE", True)
    monkeypatch.setattr(post_deploy, "_LAKEBASE", {"host": ""})
    monkeypatch.setattr(post_deploy, "setup_lakebase", lambda: post_deploy._problem("no project"))
    with pytest.raises(SystemExit) as e:
        post_deploy.main()
    assert e.value.code == 3


def test_setup_lakebase_autoscaling(monkeypatch):
    """Resolves the RW endpoint host and the SQL-created database's resource path."""
    branch = "projects/proj/branches/production"
    responses = {
        ("postgres", "list-endpoints"): [
            {"name": f"{branch}/endpoints/ro", "status": {"endpoint_type": "ENDPOINT_TYPE_READ_ONLY",
                                                          "hosts": {"host": "ro-host"}}},
            {"name": f"{branch}/endpoints/primary", "status": {"endpoint_type": "ENDPOINT_TYPE_READ_WRITE",
                                                               "hosts": {"host": "rw-host"}}},
        ],
        ("current-user", "me"): {"userName": "me@example.com"},
        ("apps", "get"): {"service_principal_client_id": "sp-1"},
        ("postgres", "list-databases"): [
            {"name": f"{branch}/databases/other", "status": {"postgres_database": "other"}},
            {"name": f"{branch}/databases/db-1", "status": {"postgres_database": "ontology_readiness"}},
        ],
    }
    pg = []
    monkeypatch.setattr(post_deploy, "cli_json", lambda *a: responses[a[:2]])
    monkeypatch.setattr(post_deploy, "_pg_exec", lambda *a, **k: pg.append(a) or None)
    monkeypatch.setattr(post_deploy, "LAKEBASE_PROJECT", "proj")
    monkeypatch.setattr(post_deploy, "LAKEBASE_BRANCH", "production")
    monkeypatch.setattr(post_deploy, "LAKEBASE_DATABASE", "ontology_readiness")
    monkeypatch.setattr(post_deploy, "PROBLEMS", [])
    monkeypatch.setattr(post_deploy, "_LAKEBASE", {"host": ""})
    post_deploy.setup_lakebase()
    assert post_deploy.PROBLEMS == []
    assert post_deploy._LAKEBASE["host"] == "rw-host"
    assert post_deploy._LAKEBASE["endpoint"] == f"{branch}/endpoints/primary"
    assert post_deploy._LAKEBASE["database_path"] == f"{branch}/databases/db-1"
    assert pg[0][:4] == ("rw-host", f"{branch}/endpoints/primary", "me@example.com", "databricks_postgres")


def test_retired_instance_name_is_reported(monkeypatch):
    monkeypatch.setattr(post_deploy, "LAKEBASE_PROJECT", "")
    monkeypatch.setenv("LAKEBASE_INSTANCE_NAME", "old")
    monkeypatch.setattr(post_deploy, "PROBLEMS", [])
    post_deploy.setup_lakebase()
    assert "retired" in post_deploy.PROBLEMS[0]


def test_cli_json_prints_stderr_on_failure(monkeypatch, capsys):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 1, stdout="", stderr="Error: cannot configure default credentials"))
    assert post_deploy.cli_json("apps", "get", "x") is None
    assert "cannot configure default credentials" in capsys.readouterr().out


def test_render_pins_warehouse_when_not_attached(monkeypatch, tmp_path):
    (tmp_path / "app.yml.template").write_text(
        (Path(post_deploy.__file__).parent.parent / "app" / "app.yml.template").read_text())
    monkeypatch.setattr(post_deploy, "APP_DIR", tmp_path)
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "wh123")
    monkeypatch.setattr(post_deploy, "_resolve_workspace_id", lambda: "")
    monkeypatch.setenv("ATTACH_WAREHOUSE", "false")
    post_deploy.render_app_yml()
    out = (tmp_path / "app.yml").read_text()
    assert 'value: "wh123"' in out and "valueFrom: sql-warehouse" not in out
