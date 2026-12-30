"""Evaluation-readonly registries: revisions run, the library never changes.

The adaptation eval drops ``.eval-readonly`` into each task's cloned registry.
Acceptance: one structural revision and one plain script
revision must both execute, while the asset table, the published listing and
the library fingerprint stay identical before and after.
"""
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from agentgenome.cli import LocalHost
from agentgenome.local_host import LocalExecutionHost
from agentgenome.service import GenomeService

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "data-cleaning"


@pytest.fixture
def readonly_catalog(tmp_path):
    service = GenomeService(tmp_path / "catalog")
    service.import_asset(TEMPLATE)
    data = tmp_path / "first.csv"
    data.write_text("name,age\nAda,36\nAda,36\nBob,\nCy,12\n")
    state = service.submit("validation", "req", "data-cleaning", "1.0.0",
                           {"data_file": str(data)}, allow_draft=True)
    result = service.execute("validation", state["id"],
                             LocalExecutionHost(service.root, tmp_path), lambda _: None)
    assert result["status"] == "succeeded"
    service.publish("data-cleaning", "1.0.0")
    # the eval freezes the library after construction
    (service.root / service.EVAL_READONLY_MARKER).write_text("")
    return service, state["id"], data


def _asset_snapshot(service):
    db = sqlite3.connect(service.root / "state.sqlite3")
    rows = db.execute("SELECT id, version, pin, published FROM assets ORDER BY id, rowid").fetchall()
    db.close()
    return rows


def _listing(service):
    return [(a["id"], a["version"]) for a in service.list()]


def test_publish_and_import_blocked(readonly_catalog):
    service, run_id, _ = readonly_catalog
    with pytest.raises(ValueError, match="evaluation-readonly"):
        service.publish("data-cleaning", "1.0.0")
    with pytest.raises(ValueError, match="evaluation-readonly"):
        service.import_asset(TEMPLATE)


def test_script_revision_runs_unpublished(readonly_catalog, tmp_path):
    service, run_id, data = readonly_catalog
    before_assets, before_listing = _asset_snapshot(service), _listing(service)
    host = LocalExecutionHost(service.root, tmp_path)
    draft = service.revisions.prepare(
        "validation", run_id, "rev-script", host, reason="tighten cleaning",
        editable_scripts=["scripts/clean.py"], verification_resources=[])
    draft_dir = Path(draft["editable_dir"])
    script = draft_dir / "scripts" / "clean.py"
    script.write_text(script.read_text() + "\n# eval tweak\n", encoding="utf-8")
    child = service.revisions.submit(
        "validation", "rev-script", draft["revision_id"], {"data_file": str(data)},
        "tweak script", host, capabilities={"revision"})
    result = service.execute("validation", child["id"],
                             LocalExecutionHost(service.root, tmp_path), lambda _: None)
    assert result["status"] == "succeeded"
    # the executed package carries the tweak; the library does not change
    assert "# eval tweak" in (Path(service.revisions.for_run(child["id"])["package"])
                              / "scripts" / "clean.py").read_text()
    assert _asset_snapshot(service) == before_assets
    assert _listing(service) == before_listing


def test_graph_revision_runs_unpublished(readonly_catalog, tmp_path):
    import yaml
    service, run_id, data = readonly_catalog
    before_assets, before_listing = _asset_snapshot(service), _listing(service)
    host = LocalExecutionHost(service.root, tmp_path)
    draft = service.revisions.prepare(
        "validation", run_id, "rev-graph", host, reason="add node",
        editable_scripts=["scripts/clean.py"], verification_resources=[],
        allow_graph_edit=True)
    draft_dir = Path(draft["editable_dir"])
    graph = yaml.safe_load((draft_dir / "graph.yaml").read_text())
    graph["node"]["children"].append({
        "id": "audit",
        "input": {"cleaned": {"type": "path", "from": "clean.output.cleaned"}},
        "do": {"run": "python3 scripts/clean.py {input.cleaned} > {artifact}"},
        "output": {"audit": {"type": "path"}},
        "verify": [{"run": "test -s {artifact}"}],
    })
    (draft_dir / "graph.yaml").write_text(
        yaml.safe_dump(graph, allow_unicode=True, sort_keys=False), encoding="utf-8")
    child = service.revisions.submit(
        "validation", "rev-graph", draft["revision_id"], {"data_file": str(data)},
        "insert audit", host, capabilities={"revision"})
    result = service.execute("validation", child["id"],
                             LocalExecutionHost(service.root, tmp_path), lambda _: None)
    assert result["status"] == "succeeded"
    assert _asset_snapshot(service) == before_assets
    assert _listing(service) == before_listing


def test_fingerprint_stable_across_revisions(readonly_catalog, tmp_path):
    from builder import package_pin
    service, run_id, data = readonly_catalog
    before_pin = package_pin(service.root / "assets" / "data-cleaning" / "1.0.0")
    host = LocalExecutionHost(service.root, tmp_path)
    draft = service.revisions.prepare(
        "validation", run_id, "rev-fp", host, reason="tweak",
        editable_scripts=["scripts/summarize.py"], verification_resources=[])
    draft_dir = Path(draft["editable_dir"])
    script = draft_dir / "scripts" / "summarize.py"
    script.write_text(script.read_text() + "\n# changed\n", encoding="utf-8")
    child = service.revisions.submit(
        "validation", "rev-fp", draft["revision_id"], {"data_file": str(data)},
        "tweak", host, capabilities={"revision"})
    service.execute("validation", child["id"],
                    LocalExecutionHost(service.root, tmp_path), lambda _: None)
    after_pin = package_pin(service.root / "assets" / "data-cleaning" / "1.0.0")
    assert before_pin == after_pin
