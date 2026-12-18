"""Check the offline harness without gating on elapsed time."""

import importlib.util
from pathlib import Path
import sys
import tracemalloc

import pytest

from graphrag.authorization import Operation


@pytest.fixture(scope="module")
def bench():
    path = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_resources.py"
    spec = importlib.util.spec_from_file_location("benchmark_resources", path)
    module = importlib.util.module_from_spec(spec)
    original = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module


def test_measurement_boundaries(bench, monkeypatch):
    preparations = []
    ticks = iter(t for i in range(35) for t in (0, i))

    def prepare():
        preparations.append(True)
        return lambda: None

    monkeypatch.setattr(bench, "perf_counter_ns", lambda: next(ticks))
    stats = bench.measure(prepare, 30)
    assert len(preparations) == 36
    assert (stats["median_ns"], stats["p95_ns"], stats["max_ns"]) == (19.5, 33, 34)
    assert not tracemalloc.is_tracing()


def test_read_inventory_and_work_counts(bench):
    operations = set()
    for name in bench.READS:
        counts = {"rows": 0, "statements": 0}
        result = bench.prepare_read(name, 50, counts)()
        operations.add(result.provenance.request.operation)
        assert counts["callbacks"] == counts["snapshots"] == 1
        assert counts["generation_checks"] > 0
        assert counts["rows"] > 0 and counts["statements"] > 0
    assert operations == set(Operation)


def test_separate_lifetimes(bench):
    assert bench.journal(3)() == 1
    assert bench.question("initial")()
    assert bench.question("followup")()
    assert bench.question("revoked")() is None
