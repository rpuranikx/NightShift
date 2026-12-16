"""The expected answer for each night's report, built from the answer key.

ground_truth.csv says what really caused every failure. The agent never sees it: it
only sees the model's predictions. So the evals can ask two different questions:

  - did the report get it right?           (vs ground truth: grades the whole system)
  - did the agent follow the model's calls? (vs predictions: grades only the LLM step)

When the first fails and the second passes, the triage model was wrong, not the agent.
"""

HARDWARE_MIN_FAILURES = 3   # one stray ADB error isn't a bench problem; three in a night is
LOW_CONFIDENCE = 0.7


def expectations_sql(db, night):
    return f"""
    WITH f AS (
      SELECT s.result_id, s.bench_id, s.test_name, s.build_version,
             g.true_category, t.predicted_category, t.confidence
      FROM {db}.silver_test_results s
      JOIN {db}.bronze_ground_truth g ON s.result_id = g.result_id
      LEFT JOIN {db}.gold_failure_triage t ON s.result_id = t.result_id
      WHERE to_date(s.started_at - INTERVAL 12 HOURS) = '{night}'
    ),
    hw AS (
      SELECT bench_id, count(*) AS n FROM f
      WHERE true_category = 'hardware_adb' GROUP BY bench_id HAVING count(*) >= {HARDWARE_MIN_FAILURES}
    ),
    defects AS (
      SELECT test_name, collect_set(bench_id) AS benches FROM f
      WHERE true_category = 'real_defect' GROUP BY test_name
    ),
    low AS (
      SELECT bench_id, test_name FROM f GROUP BY bench_id, test_name
      HAVING max(confidence) < {LOW_CONFIDENCE}
    ),
    builds AS (
      SELECT DISTINCT build_version FROM {db}.silver_test_results
      WHERE to_date(started_at - INTERVAL 12 HOURS) = '{night}'
    )
    SELECT
      (SELECT collect_list(bench_id) FROM hw) AS hardware_benches,
      (SELECT max_by(bench_id, n) FROM hw) AS worst_hardware_bench,
      (SELECT collect_set(bench_id) FROM f WHERE true_category = 'real_defect') AS real_defect_benches,
      (SELECT collect_list(test_name) FROM defects) AS real_defect_tests,
      (SELECT collect_list(test_name) FROM defects WHERE size(benches) >= 2) AS shared_real_defect_tests,
      (SELECT collect_set(f.test_name) FROM f JOIN {db}.gold_test_flakiness k
          ON f.test_name = k.test_name AND k.is_flaky) AS flaky_tests_failed,
      (SELECT collect_list(build_version) FROM builds) AS builds_ran,
      (SELECT collect_list(array(bench_id, test_name)) FROM low) AS low_confidence_pairs,
      (SELECT collect_set(test_name) FROM f) AS all_failed_tests,
      (SELECT collect_set(bench_id) FROM f
          WHERE predicted_category = 'real_defect' AND confidence >= {LOW_CONFIDENCE}) AS model_defect_benches,
      (SELECT collect_set(test_name) FROM f
          WHERE predicted_category = 'real_defect' AND confidence >= {LOW_CONFIDENCE}) AS model_defect_tests
    """


def build_expectations(spark, db, night):
    row = spark.sql(expectations_sql(db, night)).first().asDict(recursive=True)
    out = {"night": str(night)}
    for k, v in row.items():
        out[k] = v if v is None or isinstance(v, str) else [list(x) if isinstance(x, (list, tuple)) else x for x in v]
    return out
