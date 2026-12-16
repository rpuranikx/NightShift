# Databricks notebook source
# Nightshift 02: load raw logs into bronze, checked against the data contract.
#
# Each source in contracts/bench_logs.yml gets its own Auto Loader stream. Rows that
# pass the contract go to bronze_runs; rows that don't go to bronze_quarantine with
# the rules they broke. A bad file from another lab never stops the job and never
# reaches silver.

# COMMAND ----------

# MAGIC %pip install -q pyyaml

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

import os, sys
_nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
SRC = "/Workspace" + os.path.dirname(_nb)
sys.path.insert(0, SRC)

from pyspark.sql import functions as F
from nightshift.contract import apply_contract, load_contract, split_batch

dbutils.widgets.text("catalog", "workspace")
dbutils.widgets.text("schema", "nightshift")
CATALOG, SCHEMA = dbutils.widgets.get("catalog"), dbutils.widgets.get("schema")
DB = f"{CATALOG}.{SCHEMA}"
RAW = f"/Volumes/{CATALOG}/{SCHEMA}/raw_logs"
CHK = f"{RAW}/_checkpoints/v2"   # v2: the contract-checked streams (see README, "Data contract")

CONTRACT = load_contract(os.path.join(os.path.dirname(SRC), "contracts", "bench_logs.yml"))

# COMMAND ----------
# Reference files first, so the bench registry is there when the runs are checked.
# benches*.csv picks up every lab's bench list (benches.csv, benches_lab_c.csv, ...).

spark.read.option("header", True).csv(f"{RAW}/benches*.csv").write.mode("overwrite").saveAsTable(f"{DB}.bronze_benches")
spark.read.option("multiLine", True).json(f"{RAW}/builds.json").write.mode("overwrite").saveAsTable(f"{DB}.bronze_builds")
spark.read.option("header", True).csv(f"{RAW}/ground_truth.csv").write.mode("overwrite").saveAsTable(f"{DB}.bronze_ground_truth")

# COMMAND ----------
# One Auto Loader stream per source. Auto Loader remembers which files it has loaded,
# so each run only reads new ones.
#
# schemaEvolutionMode = rescue: if a lab adds a column we don't know, the stream keeps
# going and the extra data lands in _rescued_data instead of failing the job.
# txnAppId/txnVersion make each micro-batch write idempotent, so a retried batch
# doesn't append the same rows twice.


def ingest(source):
    path = f"{RAW}/{source['path']}"
    if not os.path.exists(path):
        print(f"{source['name']}: no files at {path}, skipping")
        return
    benches = spark.table(f"{DB}.bronze_benches")
    app_id = f"nightshift_bronze_{source['name']}"

    def write_batch(batch, batch_id):
        good, bad = split_batch(batch, benches, CONTRACT)
        (good.write.mode("append").option("mergeSchema", "true")
             .option("txnAppId", app_id).option("txnVersion", batch_id)
             .saveAsTable(f"{DB}.bronze_runs"))
        (bad.write.mode("append").option("mergeSchema", "true")
            .option("txnAppId", app_id + "_quarantine").option("txnVersion", batch_id)
            .saveAsTable(f"{DB}.bronze_quarantine"))

    reader = (spark.readStream.format("cloudFiles")
              .option("cloudFiles.format", source["format"])
              .option("cloudFiles.schemaLocation", f"{CHK}/{source['name']}_schema")
              .option("cloudFiles.schemaEvolutionMode", "rescue"))
    if source["format"] == "csv":
        reader = reader.option("header", "true")

    raw = (reader.load(path)
           .withColumn("_source", F.lit(source["name"]))
           .withColumn("_source_file", F.col("_metadata.file_path"))
           .withColumn("_ingested_at", F.current_timestamp()))

    (apply_contract(raw, CONTRACT, source)
        .writeStream
        .foreachBatch(write_batch)
        .option("checkpointLocation", f"{CHK}/{source['name']}")
        .trigger(availableNow=True)
        .start()
        .awaitTermination())


for source in CONTRACT["sources"]:
    ingest(source)

# COMMAND ----------
# What got quarantined, by source and rule. Zero rows is the normal case.

if spark.catalog.tableExists(f"{DB}.bronze_quarantine"):
    display(spark.sql(f"""
        SELECT _source, rule, count(*) AS rows, max(_ingested_at) AS last_seen
        FROM {DB}.bronze_quarantine LATERAL VIEW explode(_violations) v AS rule
        GROUP BY ALL ORDER BY rows DESC"""))
