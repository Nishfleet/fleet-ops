"""Each review comes from another AI family than the builder's, and never from MiniMax (owner 2026-11-04).

Runs the review steps' real shell with a fake `gh` and `pi` over the records GitHub keeps (the
branch's push log and the agent.yml run names), and checks the router rows, the absence of any
review fallback and the schema guards that keep a review away from a builder's row. A pi build
reaches Opus 5.5, any other build reaches DeepSeek, and Grok answers only when the router step
failed (owner 2026-11-04: "need the others as backup", never MiniMax; the Qwen review-any row
left on the owner's 2026-11-10 audit, decision 14, fleet-ops#11876). Since fleet-ops#11975 no
review-* group falls back at all, so no other model ever answers under a lead reviewer's name.
https://docs.litellm.ai/docs/proxy/reliability#fallbacks
https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepscontinue-on-error
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROUTER = yaml.safe_load((ROOT / "config/litellm-proxy.yaml").read_text())
SCHEMA = ROOT / "config/litellm-proxy.schema.json"
JOB = yaml.safe_load((ROOT / ".github/workflows/review.yml").read_text())["jobs"]["review"]
STEP, GROK = JOB["steps"]
SHA = "0cd15f0bcd48220494314db680061c143bd641b1"
LANE_APP = "nishfleet-worker[bot]"

FAKE_GH = r'''
import json, os, subprocess, sys
args = sys.argv[1:]
jq = args[args.index("--jq") + 1] if "--jq" in args else None
if args[:2] == ["run", "list"]:
    data = [{"displayTitle": t} for t in json.loads(os.environ["RUNS"])]
elif any("/activity" in a for a in args):
    data = json.loads(os.environ["PUSHES"])
elif any("/issues/" in a for a in args):
    # The ticket read succeeds only when the test sets ISSUE; a failed read leaves the
    # marker line in the prompt and the review goes on.
    if not os.environ.get("ISSUE") or os.environ.get("ISSUE_FAIL"):
        sys.exit(1)
    data = json.loads(os.environ["ISSUE"])
elif os.environ.get("GH_FAIL") and any("github.diff" in a for a in args):
    sys.exit(1)
elif args[:2] == ["pr", "view"]:
    data = {"title": "t", "body": "b", "author": {"login": "a"}, "reviews": [],
            "comments": json.loads(os.environ.get("COMMENTS", "[]"))}
else:
    print("diff or bar"); sys.exit(0)
out = json.dumps(data)
print(subprocess.run(["jq", "-r", jq], input=out, capture_output=True, text=True, check=True).stdout if jq else out)
'''

FAKE_PI = r'''
import os, sys
sys.stdin.read()
provider, model = (sys.argv[sys.argv.index(f) + 1] for f in ("--provider", "--model"))
open(os.path.join(os.environ["RUNNER_TEMP"], "model"), "a").write(f"{provider}/{model}\n")
if provider in os.environ.get("PI_FAIL", "") or model in os.environ.get("PI_FAIL", "").split():
    sys.exit(1)
print("Looks fine.\nVERDICT: APPROVE")
'''


def push(actor=LANE_APP, after=SHA):
    return {"actor": {"login": actor}, "after": after}


def run_job(tmp_path, branch, pushes=(), runs=(), **fail):
    for name, body in (("gh", FAKE_GH), ("pi", FAKE_PI)):
        (tmp_path / name).write_text(f"#!{sys.executable}\n{body}")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "out").write_text("")
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "out"),
           "REPO": "o/r", "PR": "9", "SHA": SHA, "BRANCH": branch, "PR_TEXT": STEP["env"]["PR_TEXT"],
           "PUSHES": json.dumps(list(pushes)), "RUNS": json.dumps([f"agent #{i} engine={e}" for i, e in runs]), **fail}
    outcome = "success" if subprocess.run(["bash", "-c", STEP["run"]], check=False, env=env, capture_output=True).returncode == 0 else "failure"
    assert STEP["continue-on-error"] is True and GROK["if"] == "steps.ai.outcome == 'failure'"
    if outcome == "failure":
        outcome = "success" if subprocess.run(["bash", "-c", GROK["run"]], check=False, env=env, capture_output=True).returncode == 0 else "failure"
    called = (tmp_path / "model").read_text().split() if (tmp_path / "model").exists() else []
    return outcome, called, (tmp_path / "out").read_text()


def reviewer(tmp_path, branch, pushes=(), runs=()):
    outcome, called, out = run_job(tmp_path, branch, pushes, runs)
    assert outcome == "success" and "VERDICT: APPROVE" in out
    return called[0].removeprefix("litellm/")


def test_the_review_job_names_the_model_that_answered(tmp_path):
    """The verdict job approves only a lead reviewer's verdict (fleet-ops#11975), so the review
    job reports the router group that answered, or grok-4.7 from the Grok step."""
    _, _, out = run_job(tmp_path, "agent/issue-7", [push()], [(7, "pi")])
    assert "model<<REVIEW_END\nreview-claude\nREVIEW_END" in out
    _, _, out = run_job(tmp_path, "lead/x")
    assert "model<<REVIEW_END\nreview-any\nREVIEW_END" in out
    _, _, out = run_job(tmp_path, "lead/x", PI_FAIL="litellm")
    assert "model<<REVIEW_END\ngrok-4.7\nREVIEW_END" in out
    assert JOB["outputs"]["model"] == "${{ steps.ai.outputs.model || steps.grok.outputs.model }}"


def test_the_ticket_reaches_the_prompt_on_an_issue_branch(tmp_path):
    run_job(tmp_path, "agent/issue-7", [push()], [(7, "pi")],
            ISSUE=json.dumps({"title": "Add the widget", "body": "the ticket asks for the widget"}))
    prompt = (tmp_path / "prompt.md").read_text()
    assert "# The ticket this pull request closes\nAdd the widget\n\nthe ticket asks for the widget" in prompt
    assert prompt.index("# The ticket this pull request closes") < prompt.index("# Diff")


@pytest.mark.parametrize("branch", ["agent/issue-7", "lead/x"], ids=["issue", "other"])
def test_a_failed_ticket_read_leaves_a_marker_and_the_review_goes_on(tmp_path, branch):
    outcome, called, out = run_job(tmp_path, branch, [push()], [(7, "pi")], ISSUE_FAIL="1")
    assert outcome == "success" and called == ["litellm/review-claude" if branch == "agent/issue-7" else "litellm/review-any"]
    assert "VERDICT: APPROVE" in out
    prompt = (tmp_path / "prompt.md").read_text()
    assert ("# The ticket this pull request closes\n(the ticket could not be read)" in prompt) == (branch == "agent/issue-7")


def test_no_ticket_section_when_the_branch_has_no_ticket(tmp_path):
    run_job(tmp_path, "lead/x")
    assert "# The ticket this pull request closes" not in (tmp_path / "prompt.md").read_text()


def test_the_senior_round_goes_to_fable(tmp_path):
    # fleet-ops#11964: the lane's "agent: senior builder" comment marks round 3, and the
    # owner (2026-11-13: "fable 5.2 will review it") sends it to review-fable, whatever
    # engine pushed the head. The run name still says engine=pi there, so the comment is
    # what the step reads.
    outcome, called, out = run_job(tmp_path, "agent/issue-7", [push()], [(7, "pi")],
                                   COMMENTS=json.dumps([{"body": "agent: senior builder takes round 3: x"}]))
    assert outcome == "success" and called == ["litellm/review-fable"]
    assert "Review (review-fable," in out and "VERDICT: APPROVE" in out


def test_a_lane_head_from_a_pi_run_goes_to_claude(tmp_path):
    assert reviewer(tmp_path, "agent/issue-7", [push()], [(7, "pi"), (77, "claude")]) == "review-claude"


@pytest.mark.parametrize("branch, pushes, runs", [
    ("lead/x", [push()], []),
    ("agent/issue-7", [push()], [(7, "claude")]),
    ("agent/issue-7", [], [(7, "pi")]),
    ("agent/issue-7", [push(actor="nish3451")], [(7, "pi")]),
    ("agent/issue-7", [push(after="f" * 40)], [(7, "pi")]),
    ("agent/issue-7", [push()], []),
    ("agent/issue-7", [push()], [(7, "pi"), (7, "claude")]),
], ids=["lead", "claude-run", "no-push", "human-push", "head-moved", "no-run", "mixed-engines"])
def test_anything_but_a_proven_pi_build_goes_to_review_any(tmp_path, branch, pushes, runs):
    assert reviewer(tmp_path, branch, pushes, runs) == "review-any"


def test_grok_does_not_run_when_the_router_answered(tmp_path):
    outcome, called, out = run_job(tmp_path, "lead/x")
    assert (outcome, called) == ("success", ["litellm/review-any"])
    assert "Review (review-any," in out


@pytest.mark.parametrize("branch, runs, chain", [
    ("agent/issue-7", [(7, "pi")], ["litellm/review-claude", "litellm/review-fable"]),
    ("lead/x", [], ["litellm/review-any", "litellm/review-qwen"]),
], ids=["pi-build", "other-build"])
def test_grok_reviews_every_build_when_the_router_step_failed(tmp_path, branch, runs, chain):
    outcome, called, out = run_job(tmp_path, branch, [push()], runs, PI_FAIL="litellm")
    assert (outcome, called) == ("success", [*chain, "xai-oauth/grok-4.7"])
    assert "Review (grok-4.7," in out and "VERDICT: APPROVE" in out
    assert JOB["outputs"]["review"] == "${{ steps.ai.outputs.review || steps.grok.outputs.review }}"


def test_grok_never_reviews_half_a_diff(tmp_path):
    outcome, called, out = run_job(tmp_path, "lead/x", GH_FAIL="1")
    assert (outcome, called, out) == ("failure", [], "")


def test_agent_run_names_carry_the_issue_and_engine_the_review_reads():
    agent = yaml.safe_load((ROOT / ".github/workflows/agent.yml").read_text())
    assert agent["run-name"].startswith("agent #${{ github.event.issue.number || inputs.issue }} engine=")


def test_the_lane_builders_are_neither_claude_nor_qwen():
    rows = [r for r in ROUTER["model_list"] if r["model_name"] in {"worker-capable", "worker-cheap"}]
    assert rows
    assert [r["model_info"]["id"] for r in rows if re.search("claude|qwen", r["litellm_params"]["model"], re.IGNORECASE)] == []


def test_the_review_groups_hold_their_families():
    groups = {g: [r["litellm_params"]["model"] for r in ROUTER["model_list"] if r["model_name"] == g]
              for g in ("review-claude", "review-fable", "review-qwen", "review-any")}
    assert groups == {"review-claude": ["anthropic/claude-opus-5-5"], "review-fable": ["anthropic/claude-fable-5-2"],
                      "review-qwen": ["openai/qwen3.8-max"], "review-any": ["openai/deepseek-v4.1-flash"]}


def reachable(group):
    edges = {k: vs for entry in ROUTER["router_settings"]["fallbacks"] for k, vs in entry.items()}
    seen, todo = set(), [group]
    while todo:
        g = todo.pop()
        if g not in seen:
            seen.add(g)
            todo += edges.get(g, [])
    return {r["litellm_params"]["model"] for r in ROUTER["model_list"] if r["model_name"] in seen}


def test_a_pi_build_never_reaches_glm_deepseek_or_minimax():
    assert reachable("review-claude") == {"anthropic/claude-opus-5-5"}


def test_any_other_build_never_reaches_claude_or_minimax():
    assert not [m for m in reachable("review-any") if re.search("claude|minimax", m, re.IGNORECASE)]


def test_the_review_any_row_answers_a_review_call():
    """The single DeepSeek row serves the call (owner decision 2026-11-10, decision 14: the group's
    Qwen row never served a call and left, so a failed call has no peer row to hand to; the router
    answers the failure and the Grok step picks review up, test_grok_reviews_every_build_when_the_router_step_failed)."""
    litellm = pytest.importorskip("litellm")
    import asyncio

    rows = json.loads(json.dumps([r for r in ROUTER["model_list"] if r["model_name"] == "review-any"]))
    assert len(rows) == 1
    rows[0]["litellm_params"].update(api_key="test", mock_response="deepseek answered")
    rs = ROUTER["router_settings"]
    router = litellm.Router(model_list=rows, num_retries=rs["num_retries"], retry_policy=rs["retry_policy"],
                            allowed_fails_policy=rs["allowed_fails_policy"], cooldown_time=rs["cooldown_time"])
    answer = asyncio.run(router.acompletion(model="review-any", messages=[{"role": "user", "content": "review this diff"}]))
    assert answer.choices[0].message.content == "deepseek answered"


def test_no_review_group_falls_to_another_model_and_nothing_else_touches_a_review_group():
    """fleet-ops#11975 (owner 2026-11-13: "AI decides but only opus 5.5"): no review-* group has a
    fallback, so no other model ever answers under a lead reviewer's name, and no group falls into
    a review group either."""
    edges = [(k, v) for entry in ROUTER["router_settings"]["fallbacks"] for k, vs in entry.items() for v in vs]
    assert [e for e in edges if any(n.startswith("review-") for n in e)] == []
    assert not any(k.startswith("review-") or v.startswith("review-") for k, v in ROUTER["router_settings"]["model_group_alias"].items())


def builder_row(group):
    row = json.loads(json.dumps(next(r for r in ROUTER["model_list"] if r["model_info"]["id"] == "minimax-m31-worker-cheap")))
    row["model_name"] = group
    row["model_info"]["id"] = f"bad-{group}"
    return row


def worker_row(row_id):
    return json.loads(json.dumps(next(r for r in ROUTER["model_list"] if r["model_info"]["id"] == row_id)))


def anthropic_row(group):
    row = json.loads(json.dumps(next(r for r in ROUTER["model_list"] if r["model_name"] == "review-qwen")))
    row["litellm_params"]["api_key"] = "os.environ/ANTHROPIC_API_KEY"
    row["model_info"]["id"] = "bad-anthropic"
    return row


@pytest.mark.parametrize("change", [
    lambda c: c["model_list"].append(builder_row("review-qwen")),
    lambda c: c["model_list"].append(builder_row("review-claude")),
    lambda c: c["model_list"].append(anthropic_row("review-qwen")),
    lambda c: c["model_list"].append(builder_row("review-any")),
    lambda c: c["model_list"].append(dict(worker_row("zai-glm53flash-worker-capable"), model_name="review-qwen")),
    lambda c: c["model_list"].append(dict(worker_row("opencodego-ds41flash-worker-capable"), model_name="review-claude")),
    lambda c: c["model_list"].append(dict(worker_row("anthropic-opus55-review"), model_name="review-any")),
    lambda c: c["router_settings"]["fallbacks"].append({"review-any": ["review-claude"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"review-claude": ["worker-capable"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"review-qwen": ["review-claude"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"review-qwen": ["tether"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"review-qwen": ["assistant"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"worker-cheap": ["worker-capable", "review-qwen"]}),
    lambda c: c["router_settings"]["fallbacks"].append({"worker-cheap": ["worker-capable"], "review-claude": ["review-qwen"]}),
], ids=["minimax-in-review-qwen", "minimax-in-review-claude", "anthropic-key-on-review-qwen", "minimax-in-review-any",
        "glm-in-review-qwen", "deepseek-in-review-claude", "claude-in-review-any", "review-any-falls-to-claude", "review-falls-to-worker",
        "qwen-falls-to-claude", "review-falls-to-tether", "review-falls-to-assistant", "worker-falls-to-review",
        "mixed-entry-hides-a-review-fallback"])
def test_the_schema_rejects_a_review_that_could_reach_a_builder_or_the_claude_credit(change):
    """The mixed-entry case (fleet-ops#11975 review round 1) pins the shape of reviewFallsBack:
    an entry with any review-* key matches the guard, so a plain key cannot hide a lead's
    fallback next to it."""
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    config = json.loads(json.dumps(ROUTER))
    assert [e.message for e in validator.iter_errors(config)] == []
    change(config)
    assert list(validator.iter_errors(config))


@pytest.mark.parametrize("fixture", ["review-fable-row-wrong-model.yaml", "review-claude-falls-to-qwen.yaml"])
def test_the_schema_rejects_each_review_fixture(fixture):
    """The reject cases for the lead reviewer's row and its no-fallback rule (fleet-ops#11975):
    the live config passes, and each fixture fails on the rule it names."""
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    assert [e.message for e in validator.iter_errors(json.loads(json.dumps(ROUTER)))] == []
    doc = yaml.safe_load((ROOT / "config/litellm-proxy.schema.rejects" / fixture).read_text(encoding="utf-8"))
    errors = list(validator.iter_errors(doc))
    assert errors, fixture
    assert any(e.absolute_path[0] in {"model_list", "router_settings"} for e in errors), (fixture, [list(e.absolute_path) for e in errors])


def test_claude_over_its_max_budget_ends_the_review_instead_of_another_model_answering():
    """fleet-ops#11975: review-claude has no fallback, so a call over its 20 USD/day wall fails and
    the Grok step answers the review; no other model answers under the lead's name."""
    litellm = pytest.importorskip("litellm")
    import asyncio

    row = json.loads(json.dumps(next(r for r in ROUTER["model_list"] if r["model_name"] == "review-claude")))
    row["litellm_params"].update(input_cost_per_token=1.0, output_cost_per_token=1.0, mock_response="claude answered", api_key="test")
    row["model_info"]["id"] = "review-claude-budget-drill"
    messages = [{"role": "user", "content": "review this diff please"}]

    async def drill():
        router = litellm.Router(model_list=[row], fallbacks=ROUTER["router_settings"]["fallbacks"], num_retries=0)
        first = await router.acompletion(model="review-claude", messages=messages)
        await asyncio.sleep(0.5)
        with pytest.raises(Exception) as over_budget:
            await router.acompletion(model="review-claude", messages=messages)
        return first.choices[0].message.content, str(over_budget.value)

    answer, failure = asyncio.run(drill())
    assert answer == "claude answered"
    assert "budget" in failure.lower()


@pytest.mark.parametrize("branch, runs, failed, answered", [
    ("agent/issue-7", [(7, "pi")], "review-claude", "review-fable"),
    ("lead/x", [], "review-any", "review-qwen"),
], ids=["lead-to-lead", "any-to-qwen"])
def test_a_failed_group_hands_the_review_to_the_next_in_its_chain(tmp_path, branch, runs, failed, answered):
    """Owner 2026-12-07 ("we got other AIs too"): one failed seat never stalls a review. A lead
    tries the other lead, review-any tries review-qwen, and the output names who answered."""
    outcome, called, out = run_job(tmp_path, branch, [push()], runs, PI_FAIL=failed)
    assert (outcome, called) == ("success", [f"litellm/{failed}", f"litellm/{answered}"])
    assert f"model<<REVIEW_END\n{answered}\nREVIEW_END" in out and f"Review ({answered}," in out


def test_a_large_diff_is_cut_and_marked(tmp_path):
    outcome, called, out = run_job(tmp_path, "lead/x", DIFF_CAP="3")
    assert outcome == "success" and "cut=1" in out
    assert "(diff cut at 3 of" in (tmp_path / "prompt.md").read_text()
    _, _, out = run_job(tmp_path, "lead/x")
    assert "cut=1" not in out


def test_the_verdict_holds_an_approval_of_a_cut_diff():
    verdict = yaml.safe_load((ROOT / ".github/workflows/review.yml").read_text())["jobs"]["verdict"]
    step = verdict["steps"][0]
    assert step["env"]["CUT"] == "${{ needs.review.outputs.cut }}"
    assert JOB["outputs"]["cut"] == "${{ steps.ai.outputs.cut }}"
    assert '[ "$CUT" != 1 ] || { event=COMMENT;' in step["run"]
