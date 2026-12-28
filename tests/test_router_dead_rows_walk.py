"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai and
Command Code rows answer 429 (their plan limits, 2026-11-04), the rest answer 200.

fleet-ops#12303 adds the other out-of-credit shape: CommandCode answered 400
"insufficient credits" on 2026-12-28. LiteLLM 1.105.0 skips cooldown evaluation
for most 4xx answers, so that row stayed healthy, the session pin put the same
dead row back on the retry and the worker run died (AgentRunFailureShare). The
fix is a row-level model_info.allowed_fails_policy on the two Command Code rows
(config/litellm-proxy.yaml): it is the only 1.105.0 opt-in that cools a 400
(litellm/router_utils/cooldown_handlers.py, _has_explicit_allowed_fails_policy_for_exception),
and the drill below proves the parked row is walked past onto a healthy peer.

  uvx --with "litellm==$(python tests/router_litellm_pin.py)" --with pytest==8.3.5 \
      --with jsonschema --with httpx python -m pytest -q tests/test_router_dead_rows_walk.py
"""
from __future__ import annotations

import asyncio
import http.server
import json
import random
import socketserver
import threading
from pathlib import Path

import pytest
from router_litellm_pin import require_pinned_litellm

require_pinned_litellm(__file__)

pytest.importorskip("litellm")

import litellm
import yaml
from litellm import Router
from litellm.router_utils.pre_call_checks.deployment_affinity_check import (
    DeploymentAffinityCheck,
)

CONFIG = Path(__file__).resolve().parents[1] / "config/litellm-proxy.yaml"
SCHEMA = CONFIG.with_name("litellm-proxy.schema.json")
OUT_OF_CREDIT = ("https://api.z.ai/", "https://api.commandcode.ai/")
REDIS_KEYS = {"redis_host", "redis_port", "redis_password"}
CALLS_PER_WINDOW = 30
HITS: list[str] = []
# fleet-ops#12303: the Command Code credit wall (2026-12-28) answers 400 with this
# body, not 429. litellm maps it to BadRequestError, and its default cooldown logic
# skips 4xx answers, so only a row-level allowed_fails_policy parks the row.
CREDIT_BODY = {
    "error": {
        "message": "You have insufficient credits to make this request. "
                   "Please purchase more credits to continue using the service.",
        "type": "invalid_request_error",
        "code": "insufficient_credits",
    }
}
COMMANDCODE_ROWS = ("commandcode-glm53flash-worker-capable",
                    "commandcode-glm53flashb-worker-capable")


class _Provider(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        row = self.path.split("/")[2]
        HITS.append(row)
        if self.path.startswith("/dead/"):
            status, body = 429, {"error": {"message": "Weekly usage limit reached",
                                           "type": "rate_limit_error", "code": "rate_limit_exceeded"}}
        elif self.path.startswith("/nocredit/"):
            status, body = 400, CREDIT_BODY
        else:
            status, body = 200, {
                "id": "x", "object": "chat.completion", "created": 0,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _live():
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


def _worker_rows(config, port):
    rows = []
    for row in config["model_list"]:
        if row["model_name"] not in ("worker-capable", "worker-cheap"):
            continue
        row_id = row["model_info"]["id"]
        lane = "dead" if row["litellm_params"]["api_base"].startswith(OUT_OF_CREDIT) else "ok"
        rows.append({
            "model_name": row["model_name"],
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": {"id": row_id, "supports_prompt_caching": True},
        })
    return rows


def _credit_rows(config, port, no_credit_ids):
    """The live worker rows with the Command Code rows pointing at a provider that
    answers the 400 credit wall, carrying their own model_info as the config has it
    (the row-level allowed_fails_policy included)."""
    rows = []
    for row in config["model_list"]:
        if row["model_name"] != "worker-capable":
            continue
        row_id = row["model_info"]["id"]
        lane = "nocredit" if row_id in no_credit_ids else "ok"
        info = dict(row["model_info"])
        rows.append({
            "model_name": row["model_name"],
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": info,
        })
    return rows


def _router(config, port):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=_worker_rows(config, port), **settings)


def _worker_capable_names(config):
    aliases = config["router_settings"].get("model_group_alias", {})
    return ["worker-capable", *sorted(a for a, g in aliases.items() if g == "worker-capable")]


async def _window(router, names, pinned_row):
    for name in names:
        key = DeploymentAffinityCheck.get_session_affinity_cache_key(
            model_group=name, session_id=f"s-{name}", user_key=None)
        await router.cache.async_set_cache(key=key, value={"model_id": pinned_row}, ttl=600)
    failures = []
    for i in range(CALLS_PER_WINDOW):
        name = names[i % len(names)]
        try:
            await router.acompletion(model=name, messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"s-{name}"})
        except Exception as e:  # noqa: BLE001
            failures.append((name, type(e).__name__))
    return failures


async def _windows(router, names, dead_rows):
    results = []
    for window in range(2):
        router.cache.flush_cache()
        HITS.clear()
        failures = await _window(router, names, dead_rows[window])
        results.append((failures, list(HITS)))
    return results


def test_every_worker_capable_name_retries_a_429_once_per_other_row():
    config = _live()
    rows = sum(1 for r in config["model_list"] if r["model_name"] == "worker-capable")
    policies = config["router_settings"].get("model_group_retry_policy", {})
    assert config["router_settings"].get("allowed_fails_policy") == {
        "AuthenticationErrorAllowedFails": 0, "RateLimitErrorAllowedFails": 0}
    for name in _worker_capable_names(config):
        assert policies.get(name, {}).get("RateLimitErrorRetries", 0) == rows - 1, name


def test_worker_capable_never_falls_back():
    config = _live()
    settings = config["router_settings"]
    assert "default_fallbacks" not in settings
    sources = {name for edge in settings.get("fallbacks", []) for name in edge}
    assert not sources & set(_worker_capable_names(config)), settings["fallbacks"]


@pytest.mark.parametrize("path, value", [
    (("allowed_fails_policy", "AuthenticationErrorAllowedFails"), None),
    (("allowed_fails_policy", "RateLimitErrorAllowedFails"), 1),
    (("model_group_retry_policy", "worker-capable", "RateLimitErrorRetries"), 14),
    (("retry_policy", "RateLimitErrorRetries"), 3),
])
def test_schema_rejects_a_lost_park_or_a_longer_walk(path, value):
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    config = _live()
    assert [e.message for e in validator.iter_errors(config)] == []
    *parents, key = path
    node = config["router_settings"]
    for part in parents:
        node[part] = dict(node[part])
        node = node[part]
    if value is None:
        del node[key]
    else:
        node[key] = value
    assert list(validator.iter_errors(config)), path


def test_worker_capable_walks_past_out_of_credit_rows_across_cooldown_expiry():
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(11723)
    try:
        router = _router(config, srv.server_address[1])
        names = _worker_capable_names(config)
        dead_rows = [d["model_info"]["id"] for d in router.model_list
                     if "/dead/" in d["litellm_params"]["api_base"] and d["model_name"] == "worker-capable"]
        cheap_rows = {d["model_info"]["id"] for d in router.model_list if d["model_name"] == "worker-cheap"}
        windows = asyncio.run(_windows(router, names, dead_rows))
        for window, (failures, hits) in enumerate(windows):
            assert failures == [], (window, failures, hits)
            assert not cheap_rows & set(hits), hits
            repeats = {r: hits.count(r) for r in dead_rows if hits.count(r) > 1}
            assert repeats == {}, repeats
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


# fleet-ops#12303: the Command Code credit wall answers 400, not 429.


def _credit_router(config, port, no_credit_ids, row_policy=None):
    """The live router settings on rows whose Command Code rows answer the 400 credit
    wall. row_policy replaces the row-level allowed_fails_policy on those rows, so a
    drill can compare the shipped policy against none."""
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    rows = _credit_rows(config, port, no_credit_ids)
    if row_policy is not None:
        for row in rows:
            if row["model_info"]["id"] in no_credit_ids:
                if row_policy:
                    row["model_info"]["allowed_fails_policy"] = dict(row_policy)
                else:
                    row["model_info"].pop("allowed_fails_policy", None)
    return Router(model_list=rows, **settings)


def _pinned_call(router, session_id):
    """One worker-capable call on a session pinned to the out-of-credit row."""
    key = DeploymentAffinityCheck.get_session_affinity_cache_key(
        model_group="worker-capable", session_id=session_id, user_key=None)
    return key


async def _credit_call(router, session_id, dead_row):
    """Pin the session to the dead row, then make one worker-capable call and report
    the rows the provider saw."""
    key = _pinned_call(router, session_id)
    await router.cache.async_set_cache(key=key, value={"model_id": dead_row}, ttl=600)
    error = None
    try:
        await router.acompletion(model="worker-capable", messages=[{"role": "user", "content": "hi"}],
                                 metadata={"session_id": session_id})
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {str(e)[:200]}"
    return error


def test_the_two_command_code_rows_park_on_an_insufficient_credit_400():
    """fleet-ops#12303: the live config gives the two Command Code rows a row-level
    allowed_fails_policy that names the 400 class. LiteLLM 1.105.0 reads it from
    model_info only (litellm/router_utils/cooldown_handlers.py,
    _get_deployment_cooldown_policy), and it is the only way to cool a 400: the
    router-level allowed_fails_policy is ignored for 4xx by default
    (_is_cooldown_required), while a row-level one that names the class overrides that
    default (_has_explicit_allowed_fails_policy_for_exception)."""
    config = _live()
    policies = {row["model_info"]["id"]: row["model_info"].get("allowed_fails_policy")
                for row in config["model_list"]
                if row["model_info"]["id"] in COMMANDCODE_ROWS}
    assert policies == {row_id: {"BadRequestErrorAllowedFails": 0} for row_id in COMMANDCODE_ROWS}, policies


def test_the_schema_holds_the_row_level_credit_park():
    """The row-level park is a config value a reviewer can lose, so the schema holds
    it: the two Command Code rows must carry BadRequestErrorAllowedFails 0, and no
    other key may creep into a row's allowed_fails_policy."""
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    config = _live()
    assert [e.message for e in validator.iter_errors(config)] == []
    broken = json.loads(json.dumps(config))
    for row in broken["model_list"]:
        if row["model_info"]["id"] in COMMANDCODE_ROWS:
            row["model_info"]["allowed_fails_policy"] = {"BadRequestErrorAllowedFails": 1}
    assert list(validator.iter_errors(broken)), "a row that tolerates a credit 400 must fail the schema"


def test_a_credit_exhausted_command_code_row_is_walked_past_onto_a_healthy_peer():
    """fleet-ops#12303: the incident. CommandCode answered 400 "insufficient credits",
    the row was never cooled, so the session pin put the same dead row back on the
    retry and the worker run died with the 400 reaching the caller. With the shipped
    row-level policy the first 400 parks that row, the granted retry lands on a
    healthy peer row and the caller gets an answer - the exact live failure shape
    (litellm.BadRequestError: OpenAIException - You have insufficient credits)."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12303)
    try:
        router = _credit_router(config, srv.server_address[1], COMMANDCODE_ROWS)
        HITS.clear()
        error = asyncio.run(_credit_call(router, "s-credit-12303", COMMANDCODE_ROWS[0]))
        assert error is None, error
        assert HITS[0] == COMMANDCODE_ROWS[0], HITS
        assert COMMANDCODE_ROWS[0] not in HITS[1:], HITS
        assert any(hit != COMMANDCODE_ROWS[0] for hit in HITS[1:]), HITS
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


def test_without_the_row_policy_the_credit_400_reaches_the_caller():
    """The contrast that names the cause: drop the row-level policy from the same
    live rows and the 400 is no longer cooled, the session pin hands the retry back
    to the same dead row and the caller sees the credit error - the 2026-12-28
    failure. The row-level policy is what closes it."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12303)
    try:
        router = _credit_router(config, srv.server_address[1], COMMANDCODE_ROWS, row_policy={})
        HITS.clear()
        error = asyncio.run(_credit_call(router, "s-credit-12303-nopolicy", COMMANDCODE_ROWS[0]))
        assert error is not None and "BadRequestError" in error, error
        assert HITS.count(COMMANDCODE_ROWS[0]) >= 2, HITS
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


def test_the_credit_park_is_a_park_and_not_a_bench():
    """The row stays in the roster and in rotation: nothing in the config removes it,
    and the paid plan keeps its row (config/paid-plans.json, CODEOWNERS: Nish)."""
    config = _live()
    rows = [row for row in config["model_list"] if row["model_info"]["id"] in COMMANDCODE_ROWS]
    assert len(rows) == 2, rows
    assert all(row["model_name"] == "worker-capable" for row in rows), rows
    assert "benched" not in config
    for row in rows:
        assert row["litellm_params"]["api_base"] == "https://api.commandcode.ai/provider/v1", row
        assert row["litellm_params"]["api_key"] == "os.environ/COMMANDCODE_API_KEY", row
        assert row["litellm_params"]["max_budget"] == 10.0, row
