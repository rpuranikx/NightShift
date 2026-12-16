"""Load the bench log contract and turn it into Spark expressions.

The rule-building part is plain Python that returns SQL strings, so it can be read and
tested on its own. apply_contract and split_batch need a Spark DataFrame.
"""

import yaml

META = ["_source", "_source_file", "_ingested_at", "_rescued_data"]


def load_contract(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _rules_for(columns):
    """{column: spec} -> [(rule_name, sql that is TRUE when the row is fine)]."""
    rules = []
    for col, spec in columns.items():
        c = f"`{col}`"
        spec = spec or {}
        if spec.get("required"):
            rules.append((f"{col}_missing", f"{c} IS NOT NULL AND trim({c}) <> ''"))
        if "allowed" in spec:
            values = ", ".join("'" + v + "'" for v in spec["allowed"])
            rules.append((f"{col}_not_allowed", f"{c} IS NULL OR {c} IN ({values})"))
        kind = spec.get("type")
        if kind == "int":
            rules.append((f"{col}_not_int", f"{c} IS NULL OR try_cast({c} AS INT) IS NOT NULL"))
        elif kind == "double":
            rules.append((f"{col}_not_number", f"{c} IS NULL OR try_cast({c} AS DOUBLE) IS NOT NULL"))
        elif kind == "timestamp":
            rules.append((f"{col}_bad_timestamp",
                          f"{c} IS NULL OR {c} RLIKE '^[0-9]+$' OR try_to_timestamp({c}) IS NOT NULL"))
    return rules


def violation_rules(contract):
    """Every rule as (name, sql that is TRUE when the row passes).

    Test-result rules only apply to test results and watchdog rules only to watchdog
    events, so each one is wrapped in a guard on the event column.
    """
    test_rules = [(n, f"event <> 'test_result' OR ({sql})")
                  for n, sql in _rules_for(contract["columns"]) if not n.startswith("event_")]
    event_rules = [(n, sql) for n, sql in _rules_for({"event": contract["columns"]["event"]})]
    wd_rules = [(f"watchdog_{n}", f"event <> 'watchdog_reboot' OR ({sql})")
                for n, sql in _rules_for(contract.get("watchdog_columns", {}))]
    return event_rules + test_rules + wd_rules


def violations_sql(contract):
    """One SQL expression: an array of the names of the rules this row broke."""
    parts = [f"CASE WHEN coalesce(({sql}), false) THEN NULL ELSE '{name}' END"
             for name, sql in violation_rules(contract)]
    return "filter(array(" + ", ".join(parts) + "), x -> x IS NOT NULL)"


def mapping_exprs(source):
    """selectExpr list that renames a source's columns to ours. Empty if it already matches."""
    return [f"{expr} AS `{col}`" for col, expr in (source.get("mapping") or {}).items()]


def apply_contract(df, contract, source):
    """Map a source to our columns and add _violations (empty array = row is fine).

    Columns the contract mentions but the source doesn't have (like `at` for a lab that
    sends no watchdog events) are added as NULL so every rule can be evaluated.
    """
    from pyspark.sql import functions as F

    mapping = mapping_exprs(source)
    if mapping:
        keep = [c for c in META if c in df.columns]
        df = df.selectExpr(*mapping, *keep)
    for col in list(contract["columns"]) + list(contract.get("watchdog_columns", {})):
        if col not in df.columns:
            df = df.withColumn(col, F.lit(None).cast("string"))
    return df.withColumn("_violations", F.expr(violations_sql(contract)))


def split_batch(batch, benches, contract):
    """Add the bench-registry rule (needs a join, so it can't be a row expression) and split
    a micro-batch into rows that pass and rows for quarantine."""
    from pyspark.sql import functions as F

    registered = benches.select(F.col("bench_id").alias("_known_bench")).distinct()
    checked = (batch.join(registered, batch.bench_id == registered._known_bench, "left")
               .withColumn("_violations", F.when(
                   F.col("bench_id").isNotNull() & F.col("_known_bench").isNull(),
                   F.array_union(F.col("_violations"), F.array(F.lit("bench_id_unregistered"))))
                   .otherwise(F.col("_violations")))
               .drop("_known_bench"))

    good = checked.filter(F.size("_violations") == 0).drop("_violations")
    data_cols = [c for c in checked.columns if c not in META and c != "_violations"]
    bad = (checked.filter(F.size("_violations") > 0)
           .select(F.to_json(F.struct(*data_cols)).alias("row"),
                   "_violations", *[c for c in META if c in checked.columns]))
    return good, bad
