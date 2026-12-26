"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai rows answer
429 (their plan limits, 2026-11-04), the Command Code rows answer 400
insufficient_credits (spent plan, fleet-ops#12272), the rest answer 200.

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
        elif self.path.startswith("/credit/"):
            status, body = 400, {"error": {"message": "Insufficient credits",
                                           "type": "invalid_request_error",
                                           "code": "insufficient_credits"}}
        elif self.path.startswith("/wall403/"):
            status, body = 403, {"error": {"message": "Free tier has ended for this model. Use the paid slug.",
                                           "type": "invalid_request_error"}}
        elif self.path.startswith("/wall400/"):
            status, body = 400, {"error": {"message": "Invalid request",
                                           "type": "invalid_request_error",
                                           "code": "invalid_request"}}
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


def _worker_rows(config, port, overrides=None):
    overrides = overrides or {}
    rows = []
    for row in config["model_list"]:
        if row["model_name"] not in ("worker-capable", "worker-cheap"):
            continue
        row_id = row["model_info"]["id"]
        api_base = row["litellm_params"]["api_base"]
        if row_id in overrides:
            lane = overrides[row_id]
        elif api_base.startswith("https://api.commandcode.ai/"):
            lane = "credit"
        elif api_base.startswith(OUT_OF_CREDIT):
            lane = "dead"
        else:
            lane = "ok"
        model_info = {"id": row_id, "supports_prompt_caching": True}
        policy = row["model_info"].get("allowed_fails_policy")
        if policy is not None:
            model_info["allowed_fails_policy"] = dict(policy)
        rows.append({
            "model_name": row["model_name"],
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": model_info,
        })
    return rows


def _router(config, port, overrides=None):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=_worker_rows(config, port, overrides), **settings)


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
    """One window per out-of-credit row: every row gets a session pinned to it.

    Each window starts cold (the router cache and the cooldown store are flushed),
    so a window whose pin is a z.ai row really opens on that row's 429 and then
    meets the Command Code 400s mid-walk, instead of riding a cooldown the
    previous window left behind (fleet-ops#12272).
    """
    results = []
    for window in range(len(dead_rows)):
        router.cache.flush_cache()
        router.cooldown_cache.cooldown_store.flush_cache()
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


def test_command_code_rows_park_a_spent_balance_400():
    config = _live()
    command_code = [
        r for r in config["model_list"]
        if r["litellm_params"]["api_base"].startswith("https://api.commandcode.ai/")
    ]
    assert len(command_code) == 2, [r["model_info"]["id"] for r in command_code]
    for row in command_code:
        assert row["model_info"].get("allowed_fails_policy") == {
            "BadRequestErrorAllowedFails": 0}, row["model_info"]["id"]


def test_every_worker_capable_name_retries_a_400_once_per_out_of_credit_row():
    config = _live()
    out_of_credit = [
        r for r in config["model_list"]
        if r["model_name"] == "worker-capable"
        and r["litellm_params"]["api_base"].startswith(OUT_OF_CREDIT)
    ]
    assert len(out_of_credit) == 4, [r["model_info"]["id"] for r in out_of_credit]
    policies = config["router_settings"].get("model_group_retry_policy", {})
    for name in _worker_capable_names(config):
        assert policies.get(name, {}).get("BadRequestErrorRetries", 0) == len(out_of_credit), name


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
    (("model_group_retry_policy", "worker-capable", "BadRequestErrorRetries"), 5),
    (("retry_policy", "RateLimitErrorRetries"), 3),
    (("retry_policy", "BadRequestErrorRetries"), 2),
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
        out_of_credit_rows = [d["model_info"]["id"] for d in router.model_list
                              if d["model_name"] == "worker-capable"
                              and ("/credit/" in d["litellm_params"]["api_base"]
                                   or "/dead/" in d["litellm_params"]["api_base"])]
        command_code_rows = [r for r in out_of_credit_rows if r.startswith("commandcode")]
        assert len(out_of_credit_rows) == 4, out_of_credit_rows
        assert len(command_code_rows) == 2, command_code_rows
        cheap_rows = {d["model_info"]["id"] for d in router.model_list if d["model_name"] == "worker-cheap"}
        # Every out-of-credit row is a pinned session: a z.ai pin opens with a 429 and
        # then meets Command Code 400s mid-walk, so the 429 budget has to carry that
        # walk to a live row too (fleet-ops#12272 review round 1).
        windows = asyncio.run(_windows(router, names, out_of_credit_rows))
        for window, (failures, hits) in enumerate(windows):
            assert failures == [], (window, failures, hits)
            assert not cheap_rows & set(hits), hits
            # The window opened on the row it was pinned to, so every out-of-credit
            # row is drilled on its own wall: a z.ai pin opens on a 429 and then meets
            # the Command Code 400s mid-walk (fleet-ops#12272 review round 1).
            assert hits[0] == out_of_credit_rows[window], (window, hits)
            repeats = {r: hits.count(r) for r in out_of_credit_rows if hits.count(r) > 1}
            assert repeats == {}, repeats
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("lane", ["wall403", "wall400"])
def test_a_non_command_code_400_or_403_is_bounded_to_the_out_of_credit_walk(lane):
    config = _live()
    target = next(r for r in config["model_list"]
                  if r["model_name"] == "worker-capable"
                  and not r["litellm_params"]["api_base"].startswith(OUT_OF_CREDIT))
    target_id = target["model_info"]["id"]
    retries = config["router_settings"]["model_group_retry_policy"]["worker-capable"]["BadRequestErrorRetries"]
    assert retries == 4, retries
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12272)
    try:
        router = _router(config, srv.server_address[1], overrides={target_id: lane})
        key = DeploymentAffinityCheck.get_session_affinity_cache_key(
            model_group="worker-capable", session_id=f"s-{lane}", user_key=None)

        async def call():
            await router.cache.async_set_cache(key=key, value={"model_id": target_id}, ttl=600)
            outcome = "ok"
            try:
                await router.acompletion(model="worker-capable",
                                         messages=[{"role": "user", "content": "hi"}],
                                         metadata={"session_id": f"s-{lane}"})
            except Exception as e:  # noqa: BLE001
                outcome = type(e).__name__
            return outcome

        HITS.clear()
        outcome = asyncio.run(call())
        hits = list(HITS)
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()
    assert outcome == "BadRequestError", outcome
    assert hits == [target_id] * (retries + 1), hits
