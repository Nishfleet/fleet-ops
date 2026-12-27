"""worker-capable answers while most of its rows are out of credit (fleet-ops#11723).

Runs the live config/litellm-proxy.yaml rows and router_settings on a real litellm
Router, with a plain http.server standing in for the providers. The z.ai rows
answer 429 (their plan limits, 2026-11-04), the Command Code rows answer 429 in
the original #11723 drill and 400 out of credit (fleet-ops#12297) in the current
shape, and the rest answer 200.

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
COMMAND_CODE = "https://api.commandcode.ai/"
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
        if self.path.startswith("/dead400/"):
            status, body = 400, {"error": {
                "message": "You have insufficient credits to make this request. Please purchase more credits to continue using the service.",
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


def _worker_rows(config, port, commandcode_400=False):
    rows = []
    for row in config["model_list"]:
        if row["model_name"] not in ("worker-capable", "worker-cheap"):
            continue
        row_id = row["model_info"]["id"]
        api_base = row["litellm_params"]["api_base"]
        if commandcode_400 and api_base.startswith(COMMAND_CODE):
            lane = "dead400"
        elif api_base.startswith(OUT_OF_CREDIT):
            lane = "dead"
        else:
            lane = "ok"
        info = {"id": row_id, "supports_prompt_caching": True}
        if "allowed_fails_policy" in row["model_info"]:
            info["allowed_fails_policy"] = row["model_info"]["allowed_fails_policy"]
        rows.append({
            "model_name": row["model_name"],
            "litellm_params": {"model": f"openai/{row_id}", "api_key": "k",
                               "api_base": f"http://127.0.0.1:{port}/{lane}/{row_id}"},
            "model_info": info,
        })
    return rows


def _router(config, port, commandcode_400=False):
    settings = {k: v for k, v in config["router_settings"].items() if k not in REDIS_KEYS}
    return Router(model_list=_worker_rows(config, port, commandcode_400), **settings)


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


def test_command_code_rows_park_400_and_worker_capable_retries_it_per_other_row():
    config = _live()
    rows = sum(1 for r in config["model_list"] if r["model_name"] == "worker-capable")
    policies = config["router_settings"].get("model_group_retry_policy", {})
    commandcode = [r for r in config["model_list"]
                   if r["litellm_params"]["api_base"].startswith(COMMAND_CODE)]
    assert commandcode
    for row in commandcode:
        assert row["model_info"].get("allowed_fails_policy") == {"BadRequestErrorAllowedFails": 0}, row["model_info"]["id"]
    for name in _worker_capable_names(config):
        assert policies.get(name, {}).get("BadRequestErrorRetries", 0) == rows - 1, name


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
    (("model_group_retry_policy", "worker-capable", "BadRequestErrorRetries"), 7),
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


def test_schema_rejects_a_command_code_row_without_a_400_park():
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    fixture = CONFIG.with_name("litellm-proxy.schema.rejects") / "commandcode-row-without-bad-request-park.yaml"
    doc = yaml.safe_load(fixture.read_text(encoding="utf-8"))
    assert list(validator.iter_errors(doc)), fixture
    doc["model_list"][0]["model_info"]["allowed_fails_policy"] = {"BadRequestErrorAllowedFails": 0}
    assert [e.message for e in validator.iter_errors(doc)] == []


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


def test_worker_capable_walks_past_a_400_command_code_row_and_429_rows():
    """fleet-ops#12297: the Command Code rows answer 400 insufficient credits and park on
    their row-level BadRequestErrorAllowedFails 0; whichever dead row the session pin starts
    on, the worker-capable and alias walks reach a healthy row under the retry policy."""
    config = _live()
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Provider)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved_callbacks = litellm.callbacks
    litellm.callbacks = []
    random.seed(12297)
    try:
        router = _router(config, srv.server_address[1], commandcode_400=True)
        names = _worker_capable_names(config)
        rows = [d for d in router.model_list if d["model_name"] == "worker-capable"]
        dead_rows = [d["model_info"]["id"] for d in rows
                     if "/dead400/" in d["litellm_params"]["api_base"]
                     or "/dead/" in d["litellm_params"]["api_base"]]
        commandcode_rows = [d["model_info"]["id"] for d in rows
                            if "/dead400/" in d["litellm_params"]["api_base"]]
        zai_rows = [d["model_info"]["id"] for d in rows
                    if "/dead/" in d["litellm_params"]["api_base"]]
        assert commandcode_rows and zai_rows

        async def drill():
            aliases = config["router_settings"].get("model_group_alias", {})
            for name in names:
                target = aliases.get(name, name)
                for start in dead_rows:
                    router.cache.flush_cache()
                    router.cooldown_cache.in_memory_cache.flush_cache()
                    HITS.clear()
                    session = f"p-{name}-{start}"
                    key = DeploymentAffinityCheck.get_session_affinity_cache_key(
                        model_group=target, session_id=session, user_key=None)
                    await router.cache.async_set_cache(key=key, value={"model_id": start}, ttl=600)
                    resp = await router.acompletion(
                        model=name, messages=[{"role": "user", "content": "hi"}],
                        metadata={"session_id": session})
                    assert resp.choices[0].message.content == "ok", (name, start)
                    hits = list(HITS)
                    assert hits[0] == start, (name, start, hits)
                    assert hits[-1] not in dead_rows, (name, start, hits)
                    dead_hits = [h for h in hits if h in dead_rows]
                    assert len(dead_hits) == len(set(dead_hits)), (name, start, hits)
                    assert len(hits) <= len(rows), (name, start, hits)

        asyncio.run(drill())
    finally:
        litellm.callbacks = saved_callbacks
        srv.shutdown()
        srv.server_close()
