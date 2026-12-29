"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai and
Command Code rows answer 429 (their plan limits, 2026-11-04), the rest answer 200.
A second drill answers the Command Code rows with a 400 "insufficient credits"
(a dry prepaid balance, fleet-ops#12187), the rest answer 200.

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
DRY_CREDIT = ("https://api.commandcode.ai/",)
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
        if self.path.startswith("/credit/"):
            status, body = 400, {"error": {
                "message": "You have insufficient credits to make this request. "
                           "Please purchase more credits to continue using the service.",
                "type": "invalid_request_error", "code": "400"}}
        elif self.path.startswith("/dead/"):
            status, body = 429, {"error": {"message": "Weekly usage limit reached",
                                           "type": "rate_limit_error", "code": "rate_limit_exceeded"}}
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


def _rows(config, port, dry_bases, dry_lane):
    rows = []
    for row in config["model_list"]:
        if row["model_name"] not in ("worker-capable", "worker-cheap"):
            continue
        row_id = row["model_info"]["id"]
        lane = dry_lane if row["litellm_params"]["api_base"].startswith(dry_bases) else "ok"
        model_info = {"id": row_id, "supports_prompt_caching": True}
        policy = row["model_info"].get("allowed_fails_policy")
        if policy:
            model_info["allowed_fails_policy"] = policy
        rows.append({
            "model_name": row["model_name"],
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": model_info,
        })
    return rows


def _worker_rows(config, port):
    return _rows(config, port, OUT_OF_CREDIT, "dead")


def _credit_rows(config, port):
    return _rows(config, port, DRY_CREDIT, "credit")


def _router(config, port, rows_fn=_worker_rows):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=rows_fn(config, port), **settings)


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
    (("model_group_retry_policy", "worker-capable", "BadRequestErrorRetries"), 3),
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


def test_command_code_400_park_and_two_retries_are_in_the_live_config():
    config = _live()
    dry = [r for r in config["model_list"]
           if r["model_name"] == "worker-capable"
           and r["litellm_params"]["api_base"].startswith(DRY_CREDIT)]
    assert len(dry) == 2, [r["model_info"]["id"] for r in dry]
    for row in dry:
        assert row["model_info"].get("allowed_fails_policy") == {
            "BadRequestErrorAllowedFails": 0}, row["model_info"]["id"]
    policies = config["router_settings"].get("model_group_retry_policy", {})
    for name in _worker_capable_names(config):
        assert policies.get(name, {}).get("BadRequestErrorRetries") == 2, name


async def _credit_calls(router, names):
    calls = []
    for i in range(CALLS_PER_WINDOW):
        HITS.clear()
        router.cache.flush_cache()
        name = names[i % len(names)]
        try:
            await router.acompletion(model=name, messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"credit-{i}"})
            outcome = "ok"
        except Exception as e:  # noqa: BLE001
            outcome = f"{type(e).__name__}: {e}"
        calls.append((outcome, list(HITS)))
    return calls


def test_worker_capable_walks_past_a_dry_command_code_key():
    """fleet-ops#12187: a dry CommandCode prepaid balance answers 400 "insufficient
    credits". litellm never cools a 400 unless the row's model_info names that
    exception, so before the row park the retry re-picked the pinned row and the Pi
    session died. With the park and the two 400 retries every call that draws a
    CommandCode row reaches a live peer, and no dry row is picked twice in one call."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12187)
    try:
        router = _router(config, srv.server_address[1], rows_fn=_credit_rows)
        names = _worker_capable_names(config)
        cheap_rows = {d["model_info"]["id"] for d in router.model_list
                      if d["model_name"] == "worker-cheap"}
        credit_rows = {d["model_info"]["id"] for d in router.model_list
                       if "/credit/" in d["litellm_params"]["api_base"]}
        calls = asyncio.run(_credit_calls(router, names))
        failures = [(outcome, hits) for outcome, hits in calls if outcome != "ok"]
        assert failures == [], failures
        assert not any(cheap_rows & set(hits) for _, hits in calls), cheap_rows
        walked = [(outcome, hits) for outcome, hits in calls
                  if credit_rows & set(hits)]
        assert walked, "no call drew a dry CommandCode row"
        for _, hits in walked:
            credit_hits = [hit for hit in hits if hit in credit_rows]
            assert 1 <= len(credit_hits) <= 2, hits
            assert len(set(credit_hits)) == len(credit_hits), hits
            assert any(hit not in credit_rows for hit in hits), hits
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


def test_a_session_pinned_to_a_dry_command_code_row_moves_to_a_peer():
    """fleet-ops#12187: the Pi session that died on #12180 had been pinned to a row
    for an hour. When that row's prepaid balance ran dry, the pin had to move: the
    400 parks the row, the retry lands on a live peer and the pin follows it, so the
    next call in the same session does not go back to the dry row."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    try:
        router = _router(config, srv.server_address[1], rows_fn=_credit_rows)
        credit_rows = {d["model_info"]["id"] for d in router.model_list
                       if "/credit/" in d["litellm_params"]["api_base"]}
        pinned = "commandcode-glm53flash-worker-capable"

        async def run():
            session_id = "credit-pinned"
            key = DeploymentAffinityCheck.get_session_affinity_cache_key(
                model_group="worker-capable", session_id=session_id, user_key=None)
            await router.cache.async_set_cache(key=key, value={"model_id": pinned}, ttl=600)
            calls = []
            for _ in range(2):
                HITS.clear()
                await router.acompletion(model="worker-capable",
                                         messages=[{"role": "user", "content": "hi"}],
                                         metadata={"session_id": session_id})
                calls.append(list(HITS))
            return calls

        first, second = asyncio.run(run())
        assert first[0] == pinned, first
        assert any(hit not in credit_rows for hit in first), first
        assert second and second[0] not in credit_rows, second
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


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
