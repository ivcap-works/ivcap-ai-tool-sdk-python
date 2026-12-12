#
# Copyright (c) 2026 Commonwealth Scientific and Industrial Research Organisation (CSIRO). All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file. See the AUTHORS file for names of contributors.
#
"""Tests for the request/response building logic in ivcap_lambda.builder.

These tests exercise `add_tool_api_route` end-to-end via FastAPI's
TestClient, covering:
 - tool-definition (GET {path}) endpoint
 - successful job execution (POST {path})
 - try-later / async semantics (204 + Location/Retry-Later headers)
 - job polling (GET {path}/jobs/{job_id}) including success, in-progress,
   error, and unknown-job paths
 - ValueError vs. generic Exception error-model mapping
"""

import json
import time

import pytest
from ivcap_service import ExecutionError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ivcap_service import JobContext, with_schema
from pydantic import BaseModel, Field

from ivcap_lambda import builder as builder_module
from ivcap_lambda.builder import ToolOptions, add_tool_api_route


@with_schema("urn:sd:schema:builder-test.request.1")
class _Req(BaseModel):
    text: str = Field(..., description="text to process")


@with_schema("urn:sd:schema:builder-test.1")
class _Res(BaseModel):
    output: str = Field(..., description="the result")


@pytest.fixture(autouse=True)
def _clean_tool_registry():
    """`ivcap_lambda.builder.tools` is a module-level list; isolate tests."""
    saved = list(builder_module.tools)
    builder_module.tools.clear()
    yield
    builder_module.tools.clear()
    builder_module.tools.extend(saved)


def _new_app():
    return FastAPI()


def test_get_tool_definition_route():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text

        Uppercases the input text.
        """
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions(service_id="svc-1"))

    client = TestClient(app)
    resp = client.get("/process")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "process"
    # ToolDefinition serialises this field under the "service-id" alias
    assert data["service-id"] == "svc-1"
    assert "fn_schema" in data


def test_post_job_returns_result_synchronously():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post("/process", json={"text": "hi"})
    assert resp.status_code == 200
    assert resp.json()["output"] == "HI"
    assert "job-id" in resp.headers


def test_post_job_with_job_context_param():
    app = _new_app()

    def process(req: _Req, jobCtxt: JobContext) -> _Res:
        """Process text with context"""
        assert jobCtxt.job_id is not None
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post("/process", json={"text": "hi"})
    assert resp.status_code == 200
    assert resp.json()["output"] == "HI"


def test_post_job_honours_incoming_job_id_header():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post(
        "/process", json={"text": "hi"}, headers={"job-id": "urn:ivcap:job:abc123"}
    )
    assert resp.status_code == 200
    assert resp.headers["job-id"] == "urn:ivcap:job:abc123"


def test_post_job_value_error_returns_400():
    """`_return_job_result` maps a `ValueError` raised in a tool function to
    a 400 Bad Request (no traceback leaked). This is deprecated in favour of
    `InputError`: it still works but logs a warning.
    """
    app = _new_app()

    def fail(req: _Req) -> _Res:
        """Always fails"""
        raise ValueError(f"bad input: {req.text}")

    add_tool_api_route(app, "/fail", fail, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post("/fail", json={"text": "hi"})
    assert resp.status_code == 400
    body = resp.json()
    assert "bad input: hi" in body["message"]
    assert body["category"] == "invalid_request"
    assert "traceback" not in body


@pytest.mark.parametrize("parameter", [None, "text"])
def test_post_job_input_error_returns_400_without_traceback(parameter, caplog):
    """`InputError` is the explicit "the caller's request is wrong" signal:
    400, the message (and parameter, if named), no traceback, INFO log."""
    from ivcap_service import InputError

    app = _new_app()

    def fail(req: _Req) -> _Res:
        """Always rejects"""
        raise InputError(f"unknown text: {req.text}", parameter=parameter)

    add_tool_api_route(app, "/fail", fail, opts=ToolOptions())

    client = TestClient(app)
    with caplog.at_level("INFO"):
        resp = client.post("/fail", json={"text": "hi"})

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == body["message"] == "unknown text: hi"
    assert body["$schema"] == "urn:ivcap:schema.service.error.1"
    assert body["type"] == "InputError"
    assert body["category"] == "invalid_request"
    assert "code" not in body
    assert "traceback" not in body
    if parameter is None:
        assert "parameter" not in body
    else:
        assert body["parameter"] == parameter
    recs = [r for r in caplog.records if "input error" in r.getMessage()]
    assert recs and all(r.levelname == "INFO" for r in recs)
    assert not [r for r in caplog.records if "while executing" in r.getMessage()]


def test_post_job_generic_exception_returns_500():
    app = _new_app()

    def fail(req: _Req) -> _Res:
        """Always fails"""
        raise RuntimeError("boom")

    add_tool_api_route(app, "/fail", fail, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post("/fail", json={"text": "hi"})
    assert resp.status_code == 500
    body = resp.json()
    assert "boom" in body["message"]
    assert body["error"] == "boom"
    assert body["$schema"] == "urn:ivcap:schema.service.error.1"  # not "jschema"
    assert body["category"] == "execution_failed"
    assert "traceback" in body


def test_post_job_respond_async_defers_and_get_job_polls_result():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post(
        "/process", json={"text": "hi"}, headers={"Prefer": "respond-async"}
    )
    assert resp.status_code == 204
    location = resp.headers["location"]
    assert location.startswith("/process/jobs/")
    assert "retry-later" in resp.headers

    job_id = location.rsplit("/", 1)[-1]

    # Poll until the background thread has produced a result.
    for _ in range(50):
        poll = client.get(f"/process/jobs/{job_id}")
        if poll.status_code != 204:
            break
        time.sleep(0.05)
    assert poll.status_code == 200
    assert poll.json()["output"] == "HI"


@pytest.mark.parametrize(
    ("exc_factory", "status_code", "has_traceback"),
    [
        (lambda: __import__("ivcap_service").InputError("nope", parameter="text"), 400, False),
        (lambda: RuntimeError("boom"), 500, True),
    ],
)
def test_async_failure_is_reported_when_polling_job(
    exc_factory, status_code, has_traceback
):
    """With `Prefer: respond-async` (or a `max_wait_time` that expires) the POST
    answers `204` and the failure only shows up on `GET .../jobs/{id}`; that
    path must map errors the same way as a synchronous failure."""
    app = _new_app()

    def fail(req: _Req) -> _Res:
        """Always fails"""
        raise exc_factory()

    add_tool_api_route(app, "/fail", fail, opts=ToolOptions())

    client = TestClient(app)
    resp = client.post("/fail", json={"text": "hi"}, headers={"Prefer": "respond-async"})
    assert resp.status_code == 204
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    for _ in range(50):
        poll = client.get(f"/fail/jobs/{job_id}")
        if poll.status_code != 204:
            break
        time.sleep(0.05)

    assert poll.status_code == status_code
    body = poll.json()
    assert ("traceback" in body) is has_traceback
    if status_code == 400:
        assert body["parameter"] == "text"
        assert body["message"] == "nope"


def test_value_error_is_deprecated_as_bad_request(caplog):
    app = _new_app()

    def fail(req: _Req) -> _Res:
        """Always fails"""
        raise ValueError("bad")

    add_tool_api_route(app, "/fail", fail, opts=ToolOptions())
    with caplog.at_level("WARNING"):
        resp = TestClient(app).post("/fail", json={"text": "hi"})
    assert resp.status_code == 400
    assert any("deprecated" in r.getMessage() for r in caplog.records)


def test_error_result_without_traceback_does_not_break_the_response():
    from ivcap_lambda.builder import _return_job_result

    resp = _return_job_result(ExecutionError(error="e", type="Custom"), "j1")
    assert resp.status_code == 500
    body = json.loads(resp.body)
    assert body["error"] == "e" and "traceback" not in body


def test_get_job_unknown_job_returns_404():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.get("/process/jobs/does-not-exist")
    assert resp.status_code == 404


def test_get_job_strips_job_urn_prefix():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions())

    client = TestClient(app)
    resp = client.get("/process/jobs/urn:ivcap:job:does-not-exist")
    assert resp.status_code == 404


def test_post_job_timeout_triggers_try_later():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Slow process"""
        time.sleep(0.3)
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions(max_wait_time=0.01))

    client = TestClient(app)
    resp = client.post("/process", json={"text": "hi"})
    assert resp.status_code == 204
    assert "location" in resp.headers
    assert "retry-later" in resp.headers


def test_default_tags_and_name_derived_from_path_prefix():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    opts = ToolOptions()
    add_tool_api_route(app, "/process", process, opts=opts)

    assert opts.tags == ["Process"]
    assert opts.name == "process"


def test_default_tags_fallback_when_path_prefix_is_root():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    opts = ToolOptions()
    add_tool_api_route(app, "/", process, opts=opts)

    assert opts.tags == ["Tool"]
    assert opts.name == "Execute the tool"


def test_add_tool_api_route_with_none_opts_uses_defaults():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=None)

    client = TestClient(app)
    resp = client.post("/process", json={"text": "hi"})
    assert resp.status_code == 200
    assert resp.json()["output"] == "HI"


def test_tool_not_ready_returns_503_with_retry_after():
    from ivcap_lambda.health_handler import NotReadyYet

    app = _new_app()

    def not_ready() -> bool:
        raise NotReadyYet(retry_after=12)

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(app, "/process", process, opts=ToolOptions(is_ready=not_ready))

    resp = TestClient(app).post("/process", json={"text": "hi"})
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "12"


def test_tool_false_ready_check_returns_503_without_retry_header():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(
        app, "/process", process, opts=ToolOptions(is_ready=lambda: False)
    )

    resp = TestClient(app).post("/process", json={"text": "hi"})
    assert resp.status_code == 503
    assert "Retry-After" not in resp.headers


def test_tool_definition_served_while_tool_not_ready():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(
        app, "/process", process, opts=ToolOptions(is_ready=lambda: False)
    )
    assert TestClient(app).get("/process").status_code == 200


def test_tool_ready_check_passes_when_ready():
    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(
        app, "/process", process, opts=ToolOptions(is_ready=lambda: True)
    )
    resp = TestClient(app).post("/process", json={"text": "hi"})
    assert resp.status_code == 200
    assert resp.json()["output"] == "HI"


def test_tool_readiness_does_not_affect_healtz():
    from ivcap_lambda.health_handler import add_health_route

    app = _new_app()

    def process(req: _Req) -> _Res:
        """Process text"""
        return _Res(output=req.text.upper())

    add_tool_api_route(
        app, "/process", process, opts=ToolOptions(is_ready=lambda: False)
    )
    add_health_route(app)
    assert TestClient(app).get("/_healtz").status_code == 200
