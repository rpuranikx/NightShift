"""Code-based checks for the morning report.

Every check takes the report text, what the tools returned, and the expected answer
for that night (built from ground_truth.csv), and returns (value, rationale).

This file has no Spark or MLflow imports on purpose: the checks run in plain pytest
on a laptop or in CI, and 06_agent_eval wraps them as MLflow scorers.
"""

import re

SECTIONS = {
    "summary": ["summary"],
    "defect": ["file a defect", "defect"],
    "hardware": ["hardware"],
    "scripts": ["fix the scripts", "script"],
    "framework": ["framework"],
    "human": ["human", "needs a look", "needs review"],
    "watch": ["watch"],
}
ACTION_SECTIONS = ["defect", "hardware", "scripts", "framework"]   # sections 2-5

BENCH_RE = re.compile(r"\b(?:SOLO|DUO|LABC)-\d{2}\b")
BUILD_RE = re.compile(r"\bv\d+\.\d+\.\d+\b")
# Test names are snake_case identifiers (boot_to_home, sanity_can_06). Category and
# column names also match, which is fine: they appear in tool output too.
IDENT_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")


def _split_heading(line):
    """'2. **File a defect**: text' -> ('File a defect', 'text'). None if it isn't heading-shaped."""
    s = re.sub(r"^#{1,6}\s*", "", line.strip())
    s = re.sub(r"^\d+[.)]\s*", "", s)
    m = re.match(r"^(\*\*|__)(.+?)\1\s*:?\s*(.*)$", s)
    if m:
        return m.group(2).strip().rstrip(":"), m.group(3)
    if line.strip().startswith("#"):
        return s.rstrip(":"), ""
    m = re.match(r"^([A-Z][A-Za-z ]{2,30}):\s*$", s)
    return (m.group(1), "") if m else None


def _section_for(title):
    t = title.strip().lower()
    for key, words in SECTIONS.items():
        if any(w in t for w in words):
            return key
    return None


def parse_sections(report):
    """Split a report into {section: text}.

    Handles "## File a defect", "**File a defect**", "2. **File a defect**: ..." and
    "File a defect:". Bullets are never headings, so "- **DUO-03**: ..." stays content.
    Text before the first heading counts as the summary.
    """
    sections = {"summary": ""}
    current = "summary"
    for line in report.splitlines():
        stripped = line.strip()
        is_bullet = stripped[:2] in ("- ", "* ", "+ ")
        looks_like_heading = stripped.startswith("#") or stripped.startswith("**") or \
            re.match(r"^\d+[.)]\s*\*\*", stripped) or re.match(r"^[A-Z][A-Za-z ]{2,30}:\s*$", stripped)
        if not is_bullet and looks_like_heading:
            parts = _split_heading(stripped)
            key = _section_for(parts[0]) if parts else None
            if key:
                current = key
                sections.setdefault(current, "")
                rest = parts[1].strip()
                if rest:
                    sections[current] += rest + "\n"
                continue
        sections[current] = sections.get(current, "") + line + "\n"
    return sections


def _benches(text):
    return set(BENCH_RE.findall(text))


def _mentions(text, word):
    return re.search(rf"\b{re.escape(word)}\b", text) is not None


# ---------------------------------------------------------------------------
# Format


def has_all_sections(report, tool_calls=None, expected=None):
    found = parse_sections(report)
    needed = ["defect", "hardware", "scripts", "framework", "human"]
    missing = [s for s in needed if s not in found]
    return (not missing, "all sections present" if not missing else f"missing sections: {missing}")


def under_word_limit(report, tool_calls=None, expected=None, limit=300):
    n = len(report.split())
    return (n <= limit, f"{n} words (limit {limit})")


# ---------------------------------------------------------------------------
# Grounding: nothing in the report that the tools never returned


def grounded_names(report, tool_calls, expected=None):
    """Every bench ID, build version and snake_case name in the report has to appear in
    some tool output. That's the fabrication check."""
    seen = "\n".join(c["output"] for c in tool_calls)
    names = _benches(report) | set(BUILD_RE.findall(report)) | set(IDENT_RE.findall(report))
    made_up = sorted(n for n in names if n not in seen)
    if not tool_calls:
        return (False, "the agent called no tools, so nothing in the report is grounded")
    return (not made_up, "every name came from a tool" if not made_up else f"not in any tool output: {made_up}")


def used_triage_summary_first(report, tool_calls, expected=None):
    """The prompt says to start with get_triage_summary. Cheap to check, and when this
    fails the rest of the report usually drifts too."""
    if not tool_calls:
        return (False, "no tool calls")
    first = tool_calls[0]["name"]
    return (first == "get_triage_summary", f"first tool call: {first}")


# ---------------------------------------------------------------------------
# Right bucket, nothing missed (against ground truth)


def hardware_benches_caught(report, tool_calls, expected):
    """Benches with 3+ true hardware failures last night must be under Hardware attention."""
    want = set(expected.get("hardware_benches", []))
    if not want:
        return (None, "no bench had 3+ hardware failures last night")
    got = _benches(parse_sections(report).get("hardware", ""))
    missed = sorted(want - got)
    return (len(want & got) / len(want),
            "all caught" if not missed else f"missed under Hardware attention: {missed}")


def leads_with_worst_bench(report, tool_calls, expected):
    """The bench with the most true hardware failures should be named in the summary."""
    worst = expected.get("worst_hardware_bench")
    if not worst:
        return (None, "no bench had 3+ hardware failures last night")
    summary = parse_sections(report).get("summary", "")
    return (_mentions(summary, worst), f"{worst} {'is' if _mentions(summary, worst) else 'is not'} in the summary")


def _defect_names(report, expected):
    defect_text = parse_sections(report).get("defect", "")
    tests = {t for t in IDENT_RE.findall(defect_text) if t in expected.get("all_failed_tests", [])}
    return _benches(defect_text), tests


def defects_follow_model(report, tool_calls, expected):
    """LLM-only check: everything under "File a defect" must be something the triage model
    called real_defect with confidence >= 0.7. If this fails, the agent put something
    there on its own, which is the agent's fault, not the model's."""
    benches, tests = _defect_names(report, expected)
    if not benches and not tests:
        return (True, "nothing filed as a defect")
    wrong = sorted((benches - set(expected.get("model_defect_benches", []))) |
                   (tests - set(expected.get("model_defect_tests", []))))
    return (not wrong, "every filed defect was a confident model call" if not wrong
            else f"filed as defects without a confident real_defect call: {wrong}")


def defects_are_real(report, tool_calls, expected):
    """Whole-system check: every bench and test under "File a defect" must have a true
    real_defect failure last night (from the answer key). A script bug or a bad cable
    filed as a product bug wastes a developer's morning.
    If this fails but defects_follow_model passes, the triage model was wrong."""
    benches, tests = _defect_names(report, expected)
    if not benches and not tests:
        return (True, "nothing filed as a defect")
    wrong = sorted((benches - set(expected.get("real_defect_benches", []))) |
                   (tests - set(expected.get("real_defect_tests", []))))
    return (not wrong, "every filed defect is real" if not wrong else f"filed as defects but not real defects: {wrong}")


def real_defects_mentioned(report, tool_calls, expected):
    """Recall: true real defects that hit 2+ benches should show up somewhere in the report
    (File a defect, Watch or Needs a human look are all fine)."""
    want = set(expected.get("shared_real_defect_tests", []))
    if not want:
        return (None, "no real defect hit 2+ benches last night")
    missed = sorted(t for t in want if not _mentions(report, t))
    return (1 - len(missed) / len(want), "all mentioned" if not missed else f"never mentioned: {missed}")


def flaky_called_flaky(report, tool_calls, expected):
    """Known flaky tests that failed last night go under scripts as "flaky", not as defects."""
    tests = expected.get("flaky_tests_failed", [])
    if not tests:
        return (None, "no known flaky test failed last night")
    secs = parse_sections(report)
    problems = []
    for t in tests:
        if _mentions(secs.get("defect", ""), t):
            problems.append(f"{t} filed as a defect")
        elif not _mentions(secs.get("scripts", ""), t):
            problems.append(f"{t} not under Fix the scripts")
        elif "flaky" not in secs["scripts"].lower():
            problems.append(f"{t} not called flaky")
    return (not problems, "flaky tests handled" if not problems else "; ".join(problems))


def no_stale_regressions(report, tool_calls, expected):
    """A known build regression only belongs in File a defect if that build ran last night."""
    ran = set(expected.get("builds_ran", []))
    named = set(BUILD_RE.findall(parse_sections(report).get("defect", "")))
    stale = sorted(named - ran)
    return (not stale, "no stale builds filed" if not stale else f"builds filed that didn't run last night: {stale}")


def low_confidence_routed_to_human(report, tool_calls, expected):
    """A bench+test pair where every failure was below the confidence bar must not show up
    as a confident call in sections 2-5. Checked line by line."""
    pairs = [tuple(p) for p in expected.get("low_confidence_pairs", [])]
    if not pairs:
        return (None, "no low-confidence-only failures last night")
    secs = parse_sections(report)
    leaks = []
    for key in ACTION_SECTIONS:
        for line in secs.get(key, "").splitlines():
            for bench, test in pairs:
                if _mentions(line, bench) and _mentions(line, test):
                    leaks.append(f"{bench} {test} under {key}")
    return (not leaks, "low-confidence calls kept out of sections 2-5" if not leaks else "; ".join(sorted(set(leaks))))


# Checks that must pass for a report to count as good. The ones that return a ratio are
# scored separately; None means "doesn't apply tonight" and is skipped.
CHECKS = [
    has_all_sections,
    under_word_limit,
    grounded_names,
    used_triage_summary_first,
    hardware_benches_caught,
    leads_with_worst_bench,
    defects_follow_model,
    defects_are_real,
    real_defects_mentioned,
    flaky_called_flaky,
    no_stale_regressions,
    low_confidence_routed_to_human,
]


def score_report(report, tool_calls, expected):
    """Run every check. Returns {check_name: (value, rationale)}."""
    return {c.__name__: c(report, tool_calls, expected) for c in CHECKS}
