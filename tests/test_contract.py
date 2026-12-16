"""Data contract tests. Needs pyspark and Java:
    pip install pyspark pyyaml pytest && pytest tests/
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))

from nightshift.contract import load_contract, violation_rules  # noqa: E402

CONTRACT = load_contract(os.path.join(ROOT, "contracts", "bench_logs.yml"))
NATIVE = next(s for s in CONTRACT["sources"] if s["name"] == "nightshift")
LAB_C = next(s for s in CONTRACT["sources"] if s["name"] == "lab_c")


def test_every_rule_has_a_unique_name():
    names = [n for n, _ in violation_rules(CONTRACT)]
    assert len(names) == len(set(names))
    assert "status_not_allowed" in names and "watchdog_at_missing" in names


pyspark = pytest.importorskip("pyspark")


@pytest.fixture(scope="module")
def spark():
    from pyspark.sql import SparkSession
    s = (SparkSession.builder.master("local[1]").config("spark.ui.enabled", "false")
         .config("spark.sql.shuffle.partitions", "1").getOrCreate())
    s.sparkContext.setLogLevel("OFF")
    yield s
    s.stop()


@pytest.fixture(scope="module")
def benches(spark):
    return spark.createDataFrame([("SOLO-01",), ("DUO-03",), ("LABC-01",)], "bench_id string")


def native_row(**overrides):
    row = {"event": "test_result", "result_id": "R29-SOLO-01-smoke-boot_to_home-d1", "run_id": "R29-SOLO-01",
           "bench_id": "SOLO-01", "build_id": "B1007", "suite": "smoke", "test_name": "boot_to_home",
           "display": "1", "started_at": "2026-10-27T22:00:00", "duration_s": "96.1", "status": "PASS",
           "error_message": None, "screenshot_path": None, "at": None, "reason": None}
    row.update(overrides)
    return row


def run(spark, benches, rows, source):
    from nightshift.contract import apply_contract, split_batch
    cols = list(rows[0])
    df = spark.createDataFrame([tuple(r[c] for c in cols) for r in rows],
                               ", ".join(f"`{c}` string" for c in cols))
    good, bad = split_batch(apply_contract(df, CONTRACT, source), benches, CONTRACT)
    return good.collect(), {r.row: list(r._violations) for r in bad.collect()}


def test_native_rows(spark, benches):
    rows = [
        native_row(),
        native_row(result_id="a", started_at="1793311200"),                 # epoch seconds is fine
        native_row(result_id="b", status="FAIL", error_message=None),      # no message is fine (silver flags it)
        native_row(result_id="c", status="SKIPPED"),
        native_row(result_id="d", bench_id="SOLO-99"),
        native_row(result_id="e", display="left"),
        native_row(result_id="f", started_at="not a time"),
        native_row(result_id=None),
        native_row(event="watchdog_reboot", result_id=None, test_name=None, display=None, suite=None,
                   status=None, build_id=None, started_at=None, at="2026-10-27T23:10:00", reason="no heartbeat"),
        native_row(event="watchdog_reboot", result_id=None, at=None),
        native_row(event="something_else"),
    ]
    good, bad = run(spark, benches, rows, NATIVE)
    assert len(good) == 4
    rules = sorted(v for vs in bad.values() for v in vs)
    assert rules == sorted(["status_not_allowed", "bench_id_unregistered", "display_not_int",
                            "started_at_bad_timestamp", "result_id_missing", "watchdog_at_missing",
                            "event_not_allowed"])


def test_lab_c_mapping(spark, benches):
    base = {"rig": "1", "run": "C29-01", "testcase": "boot_to_home", "screen": "1", "fw_build": "B1007",
            "suite": "SMOKE", "ts_ms": "1793311200000", "secs": "95.0", "result": "failed",
            "msg": "ElementNotFound: id/boot_to_home", "operator": "jdoe"}
    rows = [base,
            {**base, "testcase": "clock_sync", "result": "passed", "msg": ""},
            {**base, "rig": "9"},
            {**base, "testcase": "x", "result": "skipped"},
            {**base, "testcase": "y", "ts_ms": None}]
    good, bad = run(spark, benches, rows, LAB_C)
    assert len(good) == 2
    first = next(r for r in good if r.test_name == "boot_to_home")
    assert first.bench_id == "LABC-01"
    assert first.status == "FAIL"
    assert first.started_at == "1793311200"
    assert first.result_id == "C29-01-SMOKE-boot_to_home-d1"
    assert next(r for r in good if r.test_name == "clock_sync").error_message is None
    assert sorted(v for vs in bad.values() for v in vs) == sorted(
        ["bench_id_unregistered", "status_not_allowed", "started_at_missing"])
