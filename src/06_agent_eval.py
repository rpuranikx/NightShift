# Databricks notebook source
# Nightshift 06: evals for the morning agent.
#
# Replays the agent on nights it has never been tuned on and grades every report
# against the answer key (ground_truth.csv), not against the ML model's guesses:
#
#   - right bucket:  are filed defects real defects (and confident model calls)? are flaky tests called flaky?
#                    are stale build regressions kept out?
#   - missed:        are benches with real hardware trouble under Hardware attention?
#                    are real defects that hit 2+ benches mentioned at all?
#   - fabrication:   is every bench, build and test name in the report something a
#                    tool actually returned?
#   - rules:         low-confidence calls kept out of sections 2-5, all sections
#                    present, under 300 words, starts with get_triage_summary.
#
# All checks are plain Python (nightshift/report_eval.py), so they're deterministic,
# free, and unit-tested in tests/. No LLM judges an LLM here.
#
# Run it after any change to the prompt, the tools, the model or the gold tables:
#   databricks bundle run nightshift_agent_eval
# The notebook fails (and so does the job) if a hard check drops below its bar.

# COMMAND ----------

# MAGIC %pip install -q openai "mlflow[databricks]>=3.1"

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

import os, sys
_nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, "/Workspace" + os.path.dirname(_nb))

dbutils.widgets.text("catalog", "workspace")
dbutils.widgets.text("schema", "nightshift")
dbutils.widgets.text("model", "system.ai.meta-llama-3-3-70b-instruct")
dbutils.widgets.text("max_nights", "8")
DB = f"{dbutils.widgets.get('catalog')}.{dbutils.widgets.get('schema')}"
MODEL = dbutils.widgets.get("model")
MAX_NIGHTS = int(dbutils.widgets.get("max_nights"))

# COMMAND ----------

import hashlib
import json
from datetime import datetime, timezone

import mlflow
import pandas as pd
from mlflow.entities import Feedback
from mlflow.genai.scorers import scorer
from openai import OpenAI

from nightshift.agent import run_agent, system_prompt
from nightshift.expectations import build_expectations
from nightshift.report_eval import CHECKS, score_report

mlflow.openai.autolog()

ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
client = OpenAI(
    api_key=ctx.apiToken().get(),
    base_url=f"https://{spark.conf.get('spark.databricks.workspaceUrl')}/ai-gateway/mlflow/v1",
)

# COMMAND ----------
# Which nights to replay: the triage model's held-out test nights. The model never
# trained on them, so its mistakes there are real mistakes the report has to cope with.

nights = [str(r.night) for r in spark.sql(f"""
    SELECT DISTINCT night FROM {DB}.gold_failure_triage
    WHERE split = 'test' ORDER BY night DESC LIMIT {MAX_NIGHTS}""").collect()]
nights.sort()

eval_data = [{"inputs": {"night": n}, "expectations": build_expectations(spark, DB, n)} for n in nights]
print(f"{len(eval_data)} nights:", nights)
pd.DataFrame([e["expectations"] for e in eval_data])[
    ["night", "hardware_benches", "worst_hardware_bench", "shared_real_defect_tests", "flaky_tests_failed", "builds_ran"]]

# COMMAND ----------
# The agent under test, plus the checks wrapped as MLflow scorers so every report
# shows up in the MLflow evaluation UI next to its trace.

outputs = {}


def predict_fn(night):
    out = run_agent(spark, client, DB, night, model=MODEL)
    outputs[night] = out
    return out


def as_scorer(check):
    @scorer(name=check.__name__)
    def _score(inputs, outputs, expectations):
        value, why = check(outputs["report"], outputs["tool_calls"], expectations)
        if value is None:   # doesn't apply tonight, e.g. no flaky test failed
            return Feedback(value="n/a", rationale=why)
        return Feedback(value=value, rationale=why)
    return _score


prompt_hash = hashlib.sha256(system_prompt("<night>").encode()).hexdigest()[:8]
mlflow.set_experiment(f"/Users/{spark.sql('SELECT current_user()').first()[0]}/nightshift_agent_eval")

with mlflow.start_run(run_name=f"agent_eval_{MODEL.split('.')[-1]}_{prompt_hash}") as run:
    mlflow.log_params({"model": MODEL, "prompt_hash": prompt_hash, "nights": ",".join(nights)})
    results = mlflow.genai.evaluate(
        data=eval_data,
        predict_fn=predict_fn,
        scorers=[as_scorer(c) for c in CHECKS],
    )

# COMMAND ----------
# Score the same outputs directly too. This is what the gate and the history table use,
# so they don't depend on the shape of MLflow's results object.

rows = []
for e in eval_data:
    night = e["inputs"]["night"]
    out = outputs[night]
    for name, (value, why) in score_report(out["report"], out["tool_calls"], e["expectations"]).items():
        rows.append({"night": night, "check": name,
                     "value": None if value is None else float(value), "rationale": why})
scores = pd.DataFrame(rows)

summary = (scores.dropna(subset=["value"])
           .groupby("check")["value"].agg(["mean", "count"])
           .reindex([c.__name__ for c in CHECKS]))
summary

# COMMAND ----------
# Save every run, so "did the prompt change make it better or worse?" is one query.

run_at = datetime.now(timezone.utc)
(spark.createDataFrame(scores.assign(model=MODEL, prompt_hash=prompt_hash,
                                     mlflow_run_id=run.info.run_id, run_at=run_at))
    .write.mode("append").option("mergeSchema", "true").saveAsTable(f"{DB}.agent_eval_results"))

for night in nights:
    print(f"===== {night} =====")
    print(outputs[night]["report"])
    print(scores[(scores.night == night) & (scores.value < 1)][["check", "rationale"]].to_string(index=False))

# COMMAND ----------
# The gate. Hard checks have to be perfect on every night: a fake defect, a made-up
# bench name or a low-confidence guess stated as fact is exactly what makes engineers
# stop trusting the report. Softer checks need to hold on most nights.

HARD = {"grounded_names": 1.0, "defects_follow_model": 1.0, "no_stale_regressions": 1.0,
        "low_confidence_routed_to_human": 1.0, "has_all_sections": 1.0}
# defects_are_real grades the triage model too, so it gets a softer bar here; the model
# has its own metrics in 03.
SOFT = {"defects_are_real": 0.75, "hardware_benches_caught": 0.9, "leads_with_worst_bench": 0.75, "flaky_called_flaky": 0.75,
        "real_defects_mentioned": 0.75, "under_word_limit": 0.75, "used_triage_summary_first": 0.75}

failures = [f"{check}: {summary.loc[check, 'mean']:.2f} < {bar}"
            for check, bar in {**HARD, **SOFT}.items()
            if check in summary.index and pd.notna(summary.loc[check, "mean"]) and summary.loc[check, "mean"] < bar]

mlflow.log_metrics({f"eval_{c}": float(summary.loc[c, "mean"])
                    for c in summary.index if pd.notna(summary.loc[c, "mean"])}, run_id=run.info.run_id)

if failures:
    raise AssertionError("agent eval failed:\n" + "\n".join(failures))
print("agent eval passed")
