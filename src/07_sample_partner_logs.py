# Databricks notebook source
# Nightshift 07: a sample export from another lab ("Lab C"), to show the data contract.
#
# Lab C logs from a different harness: CSV, their own column names, epoch milliseconds,
# lowercase results. contracts/bench_logs.yml maps their columns to ours.
#
# The file has a few rows that break the contract on purpose, plus a column we've never
# seen. Run this, then rerun the job (or just 02_bronze_ingest) and check:
#   - Lab C's good rows are in bronze_runs with _source = 'lab_c'
#   - the bad rows are in bronze_quarantine with the rule each one broke
#   - the unknown column is in _rescued_data and the stream didn't fail
#
# Not part of the nightly job. Run it by hand.

import csv
import os
import random
from datetime import datetime, timezone

random.seed(7)

dbutils.widgets.text("catalog", "workspace")
dbutils.widgets.text("schema", "nightshift")
RAW = f"/Volumes/{dbutils.widgets.get('catalog')}/{dbutils.widgets.get('schema')}/raw_logs"
NIGHT = datetime(2026, 10, 27, 22, 0, tzinfo=timezone.utc)   # the last generated night
BUILD = "B1007"                                               # v2.5.1, same firmware as our lab

# COMMAND ----------

benches = [{"bench_id": f"LABC-{i:02d}", "display_count": 1, "pcm_link": "molex",
            "pc_hostname": f"LABC-PC-{i:02d}", "lab": "Lab C", "commissioned_on": "2025-06-01"}
           for i in (1, 2, 3)]
with open(f"{RAW}/benches_lab_c.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(benches[0]))
    w.writeheader()
    w.writerows(benches)

# COMMAND ----------

TESTS = ["boot_to_home", "launcher_loads", "settings_opens", "volume_control", "can_heartbeat",
         "serial_echo", "clock_sync", "touch_calibration", "nav_back_button", "gauge_render"]
FIELDS = ["rig", "run", "testcase", "screen", "fw_build", "suite", "ts_ms", "secs", "result", "msg", "operator"]

rows = []
for rig in (1, 2, 3):
    ts = NIGHT.timestamp() * 1000
    run = f"C29-{rig:02d}"
    for test in TESTS:
        failed = random.random() < 0.1
        rows.append({"rig": rig, "run": run, "testcase": test, "screen": 1, "fw_build": BUILD,
                     "suite": "SMOKE", "ts_ms": int(ts), "secs": round(random.uniform(60, 120), 1),
                     "result": "failed" if failed else "passed",
                     "msg": "ElementNotFound: id/" + test if failed else "",
                     "operator": "jdoe"})   # a column the contract doesn't know about
        ts += 90_000

# Rows that break the contract:
rows.append({**rows[0], "rig": 9, "run": "C29-09"})                          # bench not registered
rows.append({**rows[1], "testcase": "settings_opens_2", "result": "skipped"})  # status not allowed
rows.append({**rows[2], "testcase": "clock_sync_2", "ts_ms": ""})              # no timestamp
rows.append({**rows[3], "testcase": "volume_control_2", "screen": "left"})     # display not a number

os.makedirs(f"{RAW}/incoming/lab_c", exist_ok=True)
with open(f"{RAW}/incoming/lab_c/2026-10-27_lab_c.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)

print(f"wrote {len(rows)} Lab C rows (4 should be quarantined) and {len(benches)} benches")
