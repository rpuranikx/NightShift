"""Unit tests for the report checks. Plain pytest, no Spark or Databricks needed:
    pip install pytest && pytest tests/
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nightshift.report_eval import parse_sections, score_report  # noqa: E402

TOOLS = [
    {"name": "get_triage_summary", "args": {}, "output": json.dumps([
        {"bench_id": "DUO-03", "predicted_category": "hardware_adb", "failures": 9, "low_confidence": 0,
         "tests": ["sanity_media_02", "camera_feed"], "reboots_last_night": 4},
        {"bench_id": "SOLO-02", "predicted_category": "script", "failures": 2, "known_flaky_failures": 2,
         "tests": ["brightness_slider"]},
        {"bench_id": "SOLO-06", "predicted_category": "real_defect", "failures": 1, "low_confidence": 0,
         "tests": ["sanity_can_06"]},
        {"bench_id": "DUO-05", "predicted_category": "real_defect", "failures": 1, "low_confidence": 1,
         "tests": ["sanity_nav_03"]},
        {"bench_id": "SOLO-04", "predicted_category": "framework", "failures": 1, "tests": ["sanity_display_02"]},
    ])},
    {"name": "get_known_issues", "args": {}, "output": json.dumps({
        "flaky_tests": [{"test_name": "brightness_slider"}],
        "build_regressions": [{"build_version": "v2.4.1", "test_name": "cold_boot_time"}]})},
]

EXPECTED = {
    "night": "2026-10-27",
    "hardware_benches": ["DUO-03"],
    "worst_hardware_bench": "DUO-03",
    "real_defect_benches": ["SOLO-06"],
    "real_defect_tests": ["sanity_can_06"],
    "shared_real_defect_tests": [],
    "flaky_tests_failed": ["brightness_slider"],
    "builds_ran": ["v2.5.1"],
    "low_confidence_pairs": [["DUO-05", "sanity_nav_03"]],
    "all_failed_tests": ["sanity_media_02", "camera_feed", "brightness_slider", "sanity_can_06",
                         "sanity_nav_03", "sanity_display_02"],
    "model_defect_benches": ["SOLO-06"],
    "model_defect_tests": ["sanity_can_06"],
}

GOOD = """1. **Summary**: DUO-03 is getting worse: 9 ADB failures and 4 reboots last night. Everything else looks normal.

2. **File a defect**
- SOLO-06: sanity_can_06, single occurrence, watch.

3. **Hardware attention**
- DUO-03: 9 ADB failures on display 2, 4 reboots. Check the cable.

4. **Fix the scripts**
- brightness_slider failed on SOLO-02 (known flaky).

5. **Framework issues**
- SOLO-04: sanity_display_02 harness error.

6. **Needs a human look**
- DUO-05: sanity_nav_03, low confidence.
"""


def failed(scores):
    return {k: why for k, (v, why) in scores.items() if v is not None and v < 1}


def test_good_report_passes_everything():
    assert failed(score_report(GOOD, TOOLS, EXPECTED)) == {}


def test_parses_markdown_headings_and_inline_summary():
    secs = parse_sections(GOOD)
    assert "DUO-03 is getting worse" in secs["summary"]
    assert "brightness_slider" in secs["scripts"]
    assert "DUO-05" in secs["human"]

    secs = parse_sections("## Summary\nok\n## Hardware attention\n- **DUO-03**: cable\n")
    assert "DUO-03" in secs["hardware"]   # a bold bench name in a bullet is not a heading


def test_flaky_test_filed_as_defect_is_caught():
    bad = GOOD.replace("- SOLO-06: sanity_can_06, single occurrence, watch.",
                       "- SOLO-02: brightness_slider fails, file it.")
    f = failed(score_report(bad, TOOLS, EXPECTED))
    assert "flaky_called_flaky" in f
    assert "defects_are_real" in f and "defects_follow_model" in f


def test_made_up_bench_is_caught():
    bad = GOOD.replace("SOLO-04: sanity_display_02", "SOLO-09: sanity_display_02")
    assert "SOLO-09" in failed(score_report(bad, TOOLS, EXPECTED))["grounded_names"]


def test_stale_regression_is_caught():
    bad = GOOD.replace("- SOLO-06: sanity_can_06, single occurrence, watch.",
                       "- v2.4.1: cold_boot_time regression on dual displays.")
    assert "v2.4.1" in failed(score_report(bad, TOOLS, EXPECTED))["no_stale_regressions"]


def test_low_confidence_call_stated_as_fact_is_caught():
    bad = GOOD.replace("- SOLO-06: sanity_can_06, single occurrence, watch.",
                       "- DUO-05: sanity_nav_03 is a real defect.")
    f = failed(score_report(bad, TOOLS, EXPECTED))
    assert "low_confidence_routed_to_human" in f
    assert "defects_follow_model" in f


def test_missed_hardware_bench_and_lead():
    bad = GOOD.replace("DUO-03 is getting worse: 9 ADB failures and 4 reboots last night. ", "") \
              .replace("- DUO-03: 9 ADB failures on display 2, 4 reboots. Check the cable.", "- nothing")
    f = failed(score_report(bad, TOOLS, EXPECTED))
    assert "hardware_benches_caught" in f and "leads_with_worst_bench" in f


def test_model_wrong_not_agent():
    # The model confidently called a cable failure a real defect and the agent filed it.
    # The agent followed the rules, so only the whole-system check fails.
    expected = dict(EXPECTED, model_defect_benches=["SOLO-06", "DUO-03"],
                    model_defect_tests=["sanity_can_06", "camera_feed"])
    report = GOOD.replace("- SOLO-06: sanity_can_06, single occurrence, watch.",
                          "- DUO-03: camera_feed.")
    f = failed(score_report(report, TOOLS, expected))
    assert "defects_are_real" in f
    assert "defects_follow_model" not in f


def test_no_tool_calls_is_ungrounded():
    f = failed(score_report(GOOD, [], EXPECTED))
    assert "grounded_names" in f and "used_triage_summary_first" in f


def test_checks_that_dont_apply_return_none():
    scores = score_report(GOOD, TOOLS, dict(EXPECTED, shared_real_defect_tests=[]))
    assert scores["real_defects_mentioned"][0] is None
