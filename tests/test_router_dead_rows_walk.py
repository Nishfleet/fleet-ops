"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai and
Command Code rows answer 429 (their plan limits, 2026-11-04), the rest answer 200.
A second drill parks the Command Code rows on their real insufficient-credit 400
(the plan's balance drained, fleet-ops#12180) and shows the group answering and
the rows serving again once the wallet tops up.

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
COMMANDCODE = "https://api.commandcode.ai/"
REDIS_KEYS = {"redis_host", "redis_port", "redis_password"}
CALLS_PER_WINDOW = 30
HITS: list[str] = []
# The wall verbatim, probed through the router on 2026-12-04 (fleet-ops#12180).
INSUFFICIENT_CREDIT = ("You have insufficient credits to make this request. "
                       "Please purchase more credits to continue using the service.")
# Phase flag for the insufficient-credit drill: the wallet top-up only Nish can make.
RECHARGED = [False]
_OK_BODY = {
    "id": "x", "object": "chat.completion", "created": 0,
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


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
        elif self.path.startswith("/wall/") and not RECHARGED[0]:
            status, body = 400, {"error": {"message": INSUFFICIENT_CREDIT,
                                           "type": "invalid_request_error", "code": "insufficient_credits"}}
        else:
            status, body = 200, _OK_BODY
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


def _wall_rows(config, port):
    rows = []
    for row in config["model_list"]:
        if row["model_name"] != "worker-capable":
            continue
        row_id = row["model_info"]["id"]
        lane = "wall" if row["litellm_params"]["api_base"].startswith(COMMANDCODE) else "ok"
        info = {"id": row_id, "supports_prompt_caching": True}
        if "allowed_fails_policy" in row["model_info"]:
            info["allowed_fails_policy"] = row["model_info"]["allowed_fails_policy"]
        params = {"model": f"openai/{row_id}", "api_key": "k",
                  "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"}
        if "cooldown_time" in row["litellm_params"]:
            params["cooldown_time"] = row["litellm_params"]["cooldown_time"]
        rows.append({"model_name": row["model_name"], "litellm_params": params, "model_info": info})
    return rows


def _router(config, port, rows=None):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=rows if rows is not None else _worker_rows(config, port), **settings)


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


async def _fresh_calls(router, count, tag):
    failures = []
    for i in range(count):
        try:
            await router.acompletion(model="worker-capable",
                                     messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"{tag}-{i}"})
        except Exception as e:  # noqa: BLE001
            failures.append(type(e).__name__)
    return failures


async def _draw_until_all_answer(router, cc_ids, limit=60):
    # Fresh sessions, plain shuffle: call until every Command Code row has answered once.
    # In the wall phase that answer is the 400 that parks it; in the recharge phase it is
    # the 200 that clears the page.
    failures = []
    for i in range(limit):
        try:
            await router.acompletion(model="worker-capable",
                                     messages=[{"role": "user", "content": "hi"}],
                                     metadata={"session_id": f"w-{i}"})
        except Exception as e:  # noqa: BLE001
            failures.append(type(e).__name__)
        if all(h in HITS for h in cc_ids):
            return failures, True
    return failures, False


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


def test_only_the_drained_commandcode_rows_park_on_a_400():
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    config = _live()
    assert [e.message for e in validator.iter_errors(config)] == []
    # A row cooldown or an allowed_fails_policy is a park, and a park on a paid row
    # needs the evidence in the open: exactly the tether row (#9980) and the two
    # drained Command Code rows (#12180) carry one, with the tether park on the
    # 403/400 kind and the Command Code park on the insufficient-credit 400 kind.
    parked = {}
    for row in config["model_list"]:
        policy = row["model_info"].get("allowed_fails_policy")
        cooldown = row["litellm_params"].get("cooldown_time")
        if policy is not None or cooldown is not None:
            parked[row["model_info"]["id"]] = (policy, cooldown)
    assert parked == {
        "anthropic-sonnet55-tether": ({"BadRequestErrorAllowedFails": 1}, 300),
        "commandcode-glm53flash-worker-capable": ({"BadRequestErrorAllowedFails": 0}, 21600),
        "commandcode-glm53flashb-worker-capable": ({"BadRequestErrorAllowedFails": 0}, 21600),
    }


def test_commandcode_rows_park_on_an_insufficient_credit_400_and_serve_again():
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12180)
    RECHARGED[0] = False
    try:
        router = _router(config, srv.server_address[1], rows=_wall_rows(config, srv.server_address[1]))
        cc_ids = [d["model_info"]["id"] for d in router.model_list
                  if "/wall/" in d["litellm_params"]["api_base"]]
        assert len(cc_ids) == 2, cc_ids
        # The wall: each Command Code row answers its first insufficient-credit 400 and
        # parks; a row never answers the wall twice (LiteLLM parks nothing on a 400
        # unless the row's own allowed_fails_policy names it). The walk still answers —
        # any caller-facing failure is the wall's 400 class, never a break elsewhere.
        HITS.clear()
        failures, parked = asyncio.run(_draw_until_all_answer(router, cc_ids))
        assert parked, (cc_ids, failures, list(HITS))
        repeats = {r: HITS.count(r) for r in cc_ids if HITS.count(r) > 1}
        assert repeats == {}, repeats
        assert set(failures) <= {"BadRequestError"}, failures
        # The steady state: parked rows leave the draw pool, so the group answers a
        # clean window with the wall never touched.
        HITS.clear()
        failures = asyncio.run(_fresh_calls(router, CALLS_PER_WINDOW, "steady"))
        assert failures == [], failures
        assert not set(HITS) & set(cc_ids), list(HITS)
        # The recharge (Nish tops the wallet up, fleet-ops#8855's shape): the park
        # expires and the rows serve again — the page resolves itself, no restart.
        # Cooldowns live in the router's separate cooldown store, so that is what
        # flushing stands for here: 21600 s passing.
        RECHARGED[0] = True
        router.cooldown_cache.cooldown_store.flush_cache()
        HITS.clear()
        failures, rejoined = asyncio.run(_draw_until_all_answer(router, cc_ids))
        assert rejoined, (cc_ids, failures, list(HITS))
        assert failures == [], failures
    finally:
        RECHARGED[0] = False
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()

