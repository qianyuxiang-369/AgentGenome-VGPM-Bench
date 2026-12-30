"""Graph-edit revisions: opt-in structural edits that run without publishing."""
import json
import shutil
from pathlib import Path

import pytest
import yaml

from agentgenome.cli import LocalHost
from agentgenome.local_host import LocalExecutionHost
from agentgenome.service import GenomeService

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "data-cleaning"


@pytest.fixture
def catalog(tmp_path):
    service = GenomeService(tmp_path / "catalog")
    service.import_asset(TEMPLATE)
    return service


def _run(catalog, data, scope="validation"):
    state = catalog.submit(scope, "req", "data-cleaning", "1.0.0",
                           {"data_file": str(data)}, allow_draft=True)
    result = catalog.execute(scope, state["id"], LocalHost(catalog.root), lambda _: None)
    assert result["status"] == "succeeded"
    return state["id"]


def test_graph_edit_runs_without_publishing(catalog, tmp_path):
    data = tmp_path / "first.csv"
    data.write_text("name,age\nAda,36\nAda,36\nBob,\nCy,12\n")
    run_id = _run(catalog, data)

    draft = catalog.revisions.prepare(
        "validation", run_id, "rev-1", LocalExecutionHost(catalog.root, tmp_path),
        reason="needs an audit node", editable_scripts=["scripts/clean.py"],
        verification_resources=[], allow_graph_edit=True)
    assert draft["allow_graph_edit"] is True
    draft_dir = Path(draft["editable_dir"])
    assert (draft_dir / "graph.yaml").is_file()

    # Structural edit: insert an audit node between summarize and the root output,
    # backed by a brand-new script (existing allowlists can't carry new files).
    graph = yaml.safe_load((draft_dir / "graph.yaml").read_text())
    children = graph["node"]["children"]
    children.append({
        "id": "audit",
        "input": {"report": {"type": "json", "from": "summarize.output.report"}},
        "do": {"run": "python3 scripts/audit.py {input.report} > {artifact}"},
        "output": {"audit_line": {"type": "text"}},
        "artifact": {"ext": "txt"},
        "verify": [{"run": "test -s {output.audit_line}"}],
    })
    (draft_dir / "graph.yaml").write_text(
        yaml.safe_dump(graph, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (draft_dir / "scripts" / "audit.py").write_text(
        "import json, sys\n"
        "report = json.load(open(sys.argv[1]))\n"
        "print('rows=%d' % report['rows'])\n", encoding="utf-8")

    child = catalog.revisions.submit(
        "validation", "rev-1", draft["revision_id"], {"data_file": str(data)},
        "insert audit node", LocalExecutionHost(catalog.root, tmp_path), capabilities={"revision"})
    assert child["status"] == "queued"
    result = catalog.execute("validation", child["id"],
                             LocalExecutionHost(catalog.root, tmp_path), lambda _: None)
    assert result["status"] == "succeeded"

    # The executed package carries the edited graph; no candidate version published.
    import sqlite3
    db = sqlite3.connect(catalog.root / "state.sqlite3")
    listed = [r[0] for r in db.execute("SELECT version FROM assets")]
    db.close()
    assert listed == ["1.0.0"]
    pin = result["pin"]
    from builder import package_pin
    pkg_dir = Path(catalog.revisions.for_run(child["id"])["package"])
    assert package_pin(pkg_dir) == pin
    graph = yaml.safe_load((pkg_dir / "graph.yaml").read_text())
    assert "audit" in [c["id"] for c in graph["node"]["children"]]
    assert (pkg_dir / "scripts" / "audit.py").is_file()


def test_graph_edit_requires_opt_in(catalog, tmp_path):
    data = tmp_path / "first.csv"
    data.write_text("name,age\nAda,36\n")
    run_id = _run(catalog, data)
    host = LocalExecutionHost(catalog.root, tmp_path)
    with pytest.raises(ValueError, match="graph.yaml is not editable"):
        catalog.revisions.prepare(
            "validation", run_id, "rev-2", host, reason="try graph",
            editable_scripts=["graph.yaml"], verification_resources=[])
    draft = catalog.revisions.prepare(
        "validation", run_id, "rev-3", host, reason="scripts only",
        editable_scripts=["scripts/clean.py"], verification_resources=[])
    assert draft["allow_graph_edit"] is False


def _nonlegacy_catalog(tmp_path, *, allow_graph_edit):
    """A package that carries a revision policy like the sealed PrepBench assets."""
    import json
    pkg = tmp_path / "nonlegacy-asset"
    shutil.copytree(TEMPLATE, pkg)
    manifest = json.loads((pkg / "manifest.json").read_text())
    manifest["revision"] = {"safe_to_rerun": True,
                            "editable_scripts": ["scripts/clean.py", "scripts/summarize.py"],
                            "verification_resources": []}
    if allow_graph_edit:
        manifest["revision"]["allow_graph_edit"] = True
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    service = GenomeService(tmp_path / "catalog")
    service.import_asset(pkg)
    return service


def test_real_style_policy_rejects_graph_edit(tmp_path):
    """Sealed PrepBench assets carry a revision policy without allow_graph_edit;
    structural edits must be rejected unless the eval shim enables them."""
    data = tmp_path / "first.csv"
    data.write_text("name,age\nAda,36\n")
    service = _nonlegacy_catalog(tmp_path, allow_graph_edit=False)
    state = service.submit("validation", "req", "data-cleaning", "1.0.0",
                           {"data_file": str(data)}, allow_draft=True)
    service.execute("validation", state["id"], LocalExecutionHost(service.root, tmp_path),
                    lambda _: None)
    with pytest.raises(ValueError, match="asset policy does not allow graph edits"):
        service.revisions.prepare(
            "validation", state["id"], "rev-g", LocalExecutionHost(service.root, tmp_path),
            reason="structural", editable_scripts=None, verification_resources=[],
            allow_graph_edit=True)


def test_real_style_policy_with_shim_runs_graph_edit(tmp_path):
    """The eval library shim (allow_graph_edit: true) unlocks the full flow."""
    data = tmp_path / "first.csv"
    data.write_text("name,age\nAda,36\nAda,36\nBob,\nCy,12\n")
    service = _nonlegacy_catalog(tmp_path, allow_graph_edit=True)
    state = service.submit("validation", "req", "data-cleaning", "1.0.0",
                           {"data_file": str(data)}, allow_draft=True)
    service.execute("validation", state["id"], LocalExecutionHost(service.root, tmp_path),
                    lambda _: None)
    draft = service.revisions.prepare(
        "validation", state["id"], "rev-shim", LocalExecutionHost(service.root, tmp_path),
        reason="structural", editable_scripts=None, verification_resources=[],
        allow_graph_edit=True)
    assert draft["allow_graph_edit"] is True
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
        "validation", "rev-shim", draft["revision_id"], {"data_file": str(data)},
        "insert audit", LocalExecutionHost(service.root, tmp_path),
        capabilities={"revision"})
    result = service.execute("validation", child["id"],
                             LocalExecutionHost(service.root, tmp_path), lambda _: None)
    assert result["status"] == "succeeded"
    import sqlite3
    db = sqlite3.connect(service.root / "state.sqlite3")
    versions = [r[0] for r in db.execute("SELECT version FROM assets")]
    db.close()
    assert versions == ["1.0.0"]  # nothing published
