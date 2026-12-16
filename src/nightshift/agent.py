"""The morning triage agent as plain functions, so the nightly notebook (04) and the
eval notebook (06) run exactly the same code.

Nothing in here knows about notebooks or widgets: pass in spark, the schema, the
night to report on and an OpenAI-compatible client.
"""

import json

import mlflow

LOW_CONFIDENCE = 0.7
DEFAULT_MODEL = "system.ai.meta-llama-3-3-70b-instruct"   # or system.ai.gpt-oss-120b


def _query(spark, sql):
    """Run SQL and return rows as JSON text for the model."""
    return spark.sql(sql).toPandas().to_json(orient="records", date_format="iso", default_handler=str)


def make_tools(spark, db, night, low_confidence=LOW_CONFIDENCE):
    """The agent's read-only SQL tools, bound to one night. Each one is a plain query over gold."""

    @mlflow.trace(span_type="TOOL")
    def get_fleet_summary():
        return _query(spark, f"""
            SELECT bench_id, display_count, pcm_link, tests, failures, pass_rate, reboots
            FROM {db}.gold_bench_nightly_health
            WHERE night = '{night}'
            ORDER BY pass_rate""")

    @mlflow.trace(span_type="TOOL")
    def get_failures(bench_id=None, category=None):
        where = [f"night = '{night}'"]
        if bench_id:
            where.append(f"bench_id = '{bench_id}'")
        if category:
            where.append(f"predicted_category = '{category}'")
        return _query(spark, f"""
            SELECT bench_id, build_version, suite, test_name, display, error_message,
                   predicted_category, confidence
            FROM {db}.gold_failure_triage
            WHERE {' AND '.join(where)}
            ORDER BY confidence""")

    @mlflow.trace(span_type="TOOL")
    def get_triage_summary():
        """Do the analysis in SQL so the LLM only has to write: trends, known flaky tests,
        and how many benches share each failure are computed here, not left to the model."""
        return _query(spark, f"""
            WITH f AS (
              SELECT * FROM {db}.gold_failure_triage WHERE night = '{night}'
            ),
            flaky AS (
              SELECT test_name FROM {db}.gold_test_flakiness WHERE is_flaky
            ),
            spread AS (
              SELECT test_name, count(DISTINCT bench_id) AS benches_failing_test
              FROM f GROUP BY test_name
            ),
            trend AS (
              SELECT bench_id,
                     max(CASE WHEN night = '{night}' THEN pass_rate END) AS pass_rate_last_night,
                     round(avg(CASE WHEN night < '{night}'
                                     AND night >= date_sub('{night}', 7) THEN pass_rate END), 4) AS pass_rate_prev_7_nights,
                     max(CASE WHEN night = '{night}' THEN reboots END) AS reboots_last_night,
                     sum(CASE WHEN night > date_sub('{night}', 7) AND night <= '{night}' THEN reboots END) AS reboots_last_7_nights
              FROM {db}.gold_bench_nightly_health GROUP BY bench_id
            )
            SELECT f.bench_id, f.predicted_category,
                   count(*) AS failures,
                   count_if(f.confidence < {low_confidence}) AS low_confidence,
                   count_if(fl.test_name IS NOT NULL) AS known_flaky_failures,
                   max(s.benches_failing_test) AS max_benches_sharing_a_test,
                   collect_set(f.test_name) AS tests,
                   first(f.error_message) AS example_error,
                   max(t.pass_rate_last_night) AS pass_rate_last_night,
                   max(t.pass_rate_prev_7_nights) AS pass_rate_prev_7_nights,
                   max(t.reboots_last_night) AS reboots_last_night,
                   max(t.reboots_last_7_nights) AS reboots_last_7_nights
            FROM f
            LEFT JOIN flaky fl ON f.test_name = fl.test_name
            LEFT JOIN spread s ON f.test_name = s.test_name
            LEFT JOIN trend t  ON f.bench_id = t.bench_id
            GROUP BY f.bench_id, f.predicted_category
            ORDER BY f.predicted_category, failures DESC""")

    @mlflow.trace(span_type="TOOL")
    def get_bench_history(bench_id):
        return _query(spark, f"""
            SELECT night, pass_rate, reboots
            FROM {db}.gold_bench_nightly_health
            WHERE bench_id = '{bench_id}' AND night <= '{night}'
            ORDER BY night DESC LIMIT 14""")

    @mlflow.trace(span_type="TOOL")
    def get_known_issues():
        return json.dumps({
            "flaky_tests": json.loads(_query(spark,
                f"SELECT test_name, avg_fail_rate, builds_intermittent FROM {db}.gold_test_flakiness WHERE is_flaky")),
            "build_regressions": json.loads(_query(spark, f"SELECT * FROM {db}.gold_build_regressions")),
        })

    return {
        "get_fleet_summary": get_fleet_summary,
        "get_triage_summary": get_triage_summary,
        "get_failures": get_failures,
        "get_bench_history": get_bench_history,
        "get_known_issues": get_known_issues,
    }


TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_fleet_summary",
        "description": "Last night's pass rate, failure count and watchdog reboots for every bench, worst first.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_triage_summary",
        "description": "Start here. Last night's failures grouped by predicted cause and bench, with counts, low-confidence counts, test names and an example error.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_failures",
        "description": "Last night's failed tests with the ML model's predicted cause and confidence. Filter by bench and/or category.",
        "parameters": {"type": "object", "properties": {
            "bench_id": {"type": "string", "description": "e.g. DUO-03"},
            "category": {"type": "string", "enum": ["script", "framework", "hardware_adb", "real_defect"]}}}}},
    {"type": "function", "function": {
        "name": "get_bench_history",
        "description": "Pass rate and reboots for one bench over the last 14 nights, to tell a trend from a one-off.",
        "parameters": {"type": "object", "properties": {
            "bench_id": {"type": "string"}}, "required": ["bench_id"]}}},
    {"type": "function", "function": {
        "name": "get_known_issues",
        "description": "Known flaky tests and known build regressions across all nights.",
        "parameters": {"type": "object", "properties": {}}}},
]


def system_prompt(night, low_confidence=LOW_CONFIDENCE):
    return f"""You are Nightshift, the morning triage assistant for a hardware test lab.
Benches run overnight test suites on embedded vehicle displays (SOLO = single display, DUO = dual).
An ML model has already labeled each failure as script, framework, hardware_adb or real_defect.

Use the tools to investigate last night ({night}), then write a short morning report in Markdown:

1. **Summary**: one or two sentences on overall health.
2. **File a defect**: real product bugs, including known build regressions. These go to the dev team.
3. **Hardware attention**: benches whose failures and reboots point at cables or adapters. Check bench history to say whether it's getting worse.
4. **Fix the scripts**: flaky tests and script failures for the test team.
5. **Framework issues**: harness and config errors.
6. **Needs a human look**: failures where model confidence is below {low_confidence}.

Rules:
- Start with get_triage_summary, then drill in only where something stands out.
- Only failures with confidence >= {low_confidence} go in sections 2-5. Everything below that goes in section 6.
- Group, don't list: "DUO-03: 9 ADB failures on display 2, 4 reboots" beats nine separate bullets.
- Use the trend columns: if a bench's pass rate is below its previous 7 nights and reboots are climbing, say it is getting worse and how fast. Lead the report with that.
- known_flaky_failures are known flaky tests: say "known flaky" and don't count them as new script bugs.
- A real_defect that appears once, on one bench (max_benches_sharing_a_test = 1), is probably noise: list it as "single occurrence, watch" rather than a confident defect.
- Known build regressions only belong in "File a defect" if that build ran last night.
- Be specific (bench IDs, test names, counts). Don't invent anything the tools didn't return.
- At most 5 bullets per section, under 300 words total. Engineers read this before coffee."""


def message_text(msg):
    """Reasoning models (like gpt-oss) can return content as a list of parts; keep only the text."""
    content = msg.content
    if isinstance(content, list):
        content = "".join(p.get("text", "") if isinstance(p, dict) else getattr(p, "text", "") or ""
                          for p in content
                          if (p.get("type") if isinstance(p, dict) else getattr(p, "type", None)) == "text")
    return content or ""


@mlflow.trace(span_type="AGENT")
def run_agent(spark, client, db, night, model=DEFAULT_MODEL, max_steps=10):
    """Write the report for one night.

    Returns the report plus every tool call and what it returned, so the evals can check
    that each bench, test and build named in the report came from a tool.
    """
    tools = make_tools(spark, db, night)
    messages = [{"role": "system", "content": system_prompt(night)},
                {"role": "user", "content": "Write this morning's triage report."}]
    tool_calls = []
    for _ in range(max_steps):
        resp = client.chat.completions.create(model=model, messages=messages, tools=TOOL_SPECS)
        msg = resp.choices[0].message
        if not msg.tool_calls:
            text = message_text(msg)
            if text.strip():
                return {"report": text, "tool_calls": tool_calls}
            # Some models end a turn with no text; ask once more for the report itself.
            messages.append({"role": "user", "content": "Now write the final report."})
            continue
        messages.append(msg.model_dump(exclude_none=True))
        for call in msg.tool_calls:
            args = json.loads(call.function.arguments or "{}")
            result = tools[call.function.name](**args)
            tool_calls.append({"name": call.function.name, "args": args, "output": result})
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    return {"report": "Stopped: too many tool calls without a final report.", "tool_calls": tool_calls}
