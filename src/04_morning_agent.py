# Databricks notebook source
# Nightshift 04: the morning triage agent.
#
# An LLM with tools over the gold tables. Each morning it looks at last night's
# runs and writes the report an engineer would otherwise piece together by hand:
# what to file as a defect, which bench needs hardware attention, which scripts
# to fix, and which failures it isn't sure about.
#
# The agent itself lives in nightshift/agent.py so 06_agent_eval runs the exact
# same code. Every model call and tool call is traced in MLflow.

# COMMAND ----------

# MAGIC %pip install -q openai

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------
# Make src/ importable. On serverless the working directory isn't guaranteed,
# so use this notebook's own workspace path.

import os, sys
_nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, "/Workspace" + os.path.dirname(_nb))

# COMMAND ----------
# Models are served through Unity Gateway as Unity Catalog model services.
# Browse Catalog > system > ai and pick a chat model that supports tool calling.

dbutils.widgets.text("catalog", "workspace")
dbutils.widgets.text("schema", "nightshift")
dbutils.widgets.text("model", "system.ai.meta-llama-3-3-70b-instruct")   # or system.ai.gpt-oss-120b
dbutils.widgets.text("night", "")   # empty = the latest night
DB = f"{dbutils.widgets.get('catalog')}.{dbutils.widgets.get('schema')}"
MODEL = dbutils.widgets.get("model")

# COMMAND ----------

import mlflow
from openai import OpenAI
from nightshift.agent import run_agent

mlflow.openai.autolog()   # traces every LLM call

# Unity Gateway speaks the OpenAI API at <workspace>/ai-gateway/mlflow/v1
ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
client = OpenAI(
    api_key=ctx.apiToken().get(),
    base_url=f"https://{spark.conf.get('spark.databricks.workspaceUrl')}/ai-gateway/mlflow/v1",
)

NIGHT = dbutils.widgets.get("night") or str(
    spark.sql(f"SELECT max(night) AS n FROM {DB}.gold_failure_triage").first()["n"])
print("Reporting on night of", NIGHT)

result = run_agent(spark, client, DB, NIGHT, model=MODEL)
report = result["report"]
print(report)

# COMMAND ----------
# Save the report so the dashboard (or a Slack/email job later) can pick it up.

from datetime import datetime, timezone

(spark.createDataFrame([(NIGHT, report, datetime.now(timezone.utc))],
                       "night STRING, report STRING, created_at TIMESTAMP")
    .write.mode("append").saveAsTable(f"{DB}.gold_morning_reports"))
