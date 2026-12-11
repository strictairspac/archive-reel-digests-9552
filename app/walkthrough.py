import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.access import Actor
from app.domain.contracts import WALKTHROUGH
from app.errors import BusinessError
from app.service import CatalogService


def read_example(name):
    examples = Path(__file__).resolve().parents[1] / "examples"
    return json.loads((examples / f"{name}.json").read_text(encoding="utf-8"))


def top(result):
    return next((item["id"] for item in result["items"]), None)


def observe_dirty(service, viewer):
    try:
        degraded = service.search(viewer, read_example("dirty-query"))
    except BusinessError as error:
        return {"status": error.status, **error.body()}
    return {"status": 200, "result": degraded}


def walkthrough():
    viewer = Actor("demo-viewer", "viewer")
    operator = Actor("demo-operator", "publisher")
    operation = read_example("operation")
    lookup = read_example("after-query")
    with TemporaryDirectory(prefix="catalog-demo-") as workdir:
        database = Path(workdir) / "catalog.sqlite3"
        service = CatalogService(database)
        first_seed = service.seed()
        duplicate_seed = service.seed()
        demo = service.demo()
        dirty = observe_dirty(service, viewer)
        before = service.search(viewer, lookup)
        changed = service.edit(operator, "operate", operation, "walkthrough-change")
        retry = service.edit(operator, "operate", operation, "walkthrough-change")
        reopened = CatalogService(database)
        after = reopened.search(viewer, lookup)
        status = reopened.status()
    checks = {
        "seed_idempotent": first_seed["created"] and not duplicate_seed["created"],
        "demo_queries": demo["passed"] == len(demo["examples"]),
        "dirty_input": dirty["status"] == WALKTHROUGH["dirty_status"] and (
            dirty["status"] != 200 or len(dirty["result"]["items"]) == WALKTHROUGH["dirty_items"]),
        "changed_top": top(after) == WALKTHROUGH["expected_top"] and top(before) != top(after),
        "idempotent_retry": changed == retry,
        "persisted_release": before["generation"] == 1 and after["generation"] == changed["generation"] == 2
        and status["journal_mode"] == "wal",
    }
    return {"project": demo["project"], "passed": all(checks.values()), "checks": checks,
            "demo_queries": demo["passed"], "dirty": dirty, "before": before,
            "operation": changed, "after": after, "database": status}
