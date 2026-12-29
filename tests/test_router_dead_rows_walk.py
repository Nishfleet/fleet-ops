"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai and
Command Code rows answer 429 (their plan limits, 2026-11-04), the rest answer 200.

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
import time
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
        elif self.path.startswith("/refused/"):
            # the CommandCode refusal shape, fleet-ops#12172: HTTP 400 with the provider's
            # "insufficient credits" text on every call, the invalid_request_error type
            # litellm maps to BadRequestError (note 9)
            status, body = 400, {"error": {"message": "You have insufficient credits to make this request. "
                                           "Please purchase more credits to continue using the service.",
                                           "type": "invalid_request_error", "code": "insufficient_credits"}}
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


def _router(config, port):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=_worker_rows(config, port), **settings)


def _capable_rows_with_live_model_info(config, port):
    """worker-capable rows carrying the live row's own model_info, the CommandCode rows
    on the /refused lane and the rest on /ok: unlike _worker_rows this keeps
    model_info.allowed_fails_policy, which is what the fleet-ops#12172 park reads."""
    rows = []
    for row in config["model_list"]:
        if row["model_name"] != "worker-capable":
            continue
        row_id = row["model_info"]["id"]
        lane = "refused" if row["litellm_params"]["api_base"].startswith("https://api.commandcode.ai/") else "ok"
        rows.append({
            "model_name": "worker-capable",
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": dict(row["model_info"]),
        })
    return rows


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


def test_both_commandcode_rows_park_on_their_first_400():
    config = _live()
    parked = [row["model_info"].get("allowed_fails_policy") for row in config["model_list"]
              if row["litellm_params"]["api_base"].startswith("https://api.commandcode.ai/")]
    assert parked == [{"BadRequestErrorAllowedFails": 0}] * 2, parked


async def _fresh_session_calls(router, calls, tag):
    failures = []
    for i in range(calls):
        try:
            await router.acompletion(model="worker-capable",
                                     messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"{tag}-{i}"})
        except Exception as e:  # noqa: BLE001
            failures.append(type(e).__name__)
    return failures


async def _prime_until_both_refused_rows_drew(router, refused, tag):
    """Draw until both refused rows have failed once and so parked (their counters live in
    HITS); returns the caller-visible failures the priming cost - one per re-entry draw at
    most, when the granted retry lands the sibling refused row."""
    failures = []
    for i in range(60):
        try:
            await router.acompletion(model="worker-capable",
                                     messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"{tag}-{i}"})
        except Exception as e:  # noqa: BLE001
            failures.append(type(e).__name__)
        drew = {r: HITS.count(r) for r in refused}
        if all(n >= 1 for n in drew.values()):
            return failures, drew
    raise AssertionError(("priming left a refused row undrawn", drew, failures))


def test_worker_capable_walks_past_the_commandcode_400_refusal():
    """fleet-ops#12172: the CommandCode endpoint answers 400 to every call, and v1.105.0
    never cools a 400 unless the row's own allowed_fails_policy names the class. With the
    live policy the first refusal parks the row for the cooldown, the granted
    BadRequestErrorRetries: 1 retry lands on a healthy peer, and the callers of a window
    see only peers. One caller-visible 400 per re-entry draw stays possible (the retry can
    draw the sibling refused row, one time in six), so each window is primed until both
    refused rows have drawn once before it is measured; a second window after the parks
    lapse proves the row re-enters and re-arms instead of benching. The live 60 s
    cooldown_time is unit-test slow, so the drill overrides it to 3 s - the policy value
    (0) is what is under test, not the window."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12172)
    try:
        settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
        settings["cooldown_time"] = 3
        router = Router(model_list=_capable_rows_with_live_model_info(config, srv.server_address[1]),
                        **settings)
        refused = [d["model_info"]["id"] for d in router.model_list
                   if "/refused/" in d["litellm_params"]["api_base"]]
        assert len(refused) == 2, refused
        for window in range(2):
            HITS.clear()
            prime_failures, drawn = asyncio.run(
                _prime_until_both_refused_rows_drew(router, refused, f"prime-{window}"))
            assert len(prime_failures) <= 2, (window, prime_failures)
            failures = asyncio.run(_fresh_session_calls(router, CALLS_PER_WINDOW, f"window-{window}"))
            after = {r: HITS.count(r) for r in refused}
            assert failures == [], (window, failures, after)
            assert after == drawn, (window, drawn, after)
            time.sleep(4)  # the parks lapse; the next window draws the rows again
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()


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
