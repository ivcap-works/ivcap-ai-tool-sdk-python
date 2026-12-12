#
# Copyright (c) 2023 Commonwealth Scientific and Industrial Research Organisation (CSIRO). All rights reserved.
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file. See the AUTHORS file for names of contributors.
#
import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import FastAPI, Request, Response, status
from ivcap_service import (
    ErrorCategory,
    ExecutionError,
    IvcapResult,
    ToolDefinition,
    create_tool_definition,
    get_function_return_type,
    get_input_type,
    getLogger,
)
from pydantic import BaseModel, Field
from uuid6 import uuid6

from .executor import ExecutionContext, Executor, ExecutorOpts
from .health_handler import NotReadyYet, not_ready_http_error
from .utils import get_public_url_prefix, get_title_from_path


def http_status_for(error: ExecutionError) -> int:
    """HTTP status for an error result, derived from its `category`."""
    if error.category == ErrorCategory.INVALID_REQUEST:
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def error_response_body(error: ExecutionError) -> dict[str, Any]:
    """JSON body for an error result: the shared `ExecutionError` shape.

    Caller errors (`invalid_request`) never include a traceback. `message` is a
    deprecated duplicate of `error`, kept for clients of earlier releases.
    """
    body = error.model_dump(by_alias=True, exclude_none=True, mode="json")
    if error.category == ErrorCategory.INVALID_REQUEST:
        body.pop("traceback", None)
    body["message"] = error.error
    return body


JOB_URN_PREFIX = "urn:ivcap:job:"

logger = getLogger("wrapper")


class ToolOptions(BaseModel):
    name: str | None = Field(None, description="Name to be used for this tool")
    tags: list[str] | None = Field(
        None, description="OpenAPI tag for this set of functions"
    )
    max_wait_time: float | None = Field(
        5.0,
        description="max. time in seconds to wait for result and before returning RetryLater",
    )
    refresh_interval: int | None = Field(
        3,
        description="Time in seconds to wait before chacking again for a job result (used in RetryLater)",
    )
    executor_opts: ExecutorOpts | None = Field(
        None, description="Options for the executor"
    )
    post_route_opts: dict[str, Any] | None = Field(
        {}, description="Addtitional options given the POST route constructor"
    )
    service_id: str | None = Field(
        None, description="overriding the default service id"
    )
    service_timeout: int | None = Field(
        None,
        description="service timeout in seconds, included in the REST service description",
    )
    is_ready: Callable[[], bool] | None = Field(
        None,
        description=(
            "Per-tool readiness check. Return True when this tool can run. Return False, "
            "or raise NotReadyYet(retry_after), while it cannot: the tool's POST "
            "endpoint then returns 503. It does not affect /_healtz; use "
            "@ivcap_health_info for reporting and start_lambda_server(on_startup=...) "
            "to gate the whole service"
        ),
    )


# Define a generic type for Pydantic models
T = TypeVar("T", bound=BaseModel)

WorkerFn = Callable[[BaseModel, ExecutionContext | None, Response | None], BaseModel]


@dataclass
class ToolDescription:
    name: str
    path_prefix: str
    worker_fn: WorkerFn
    input: tuple[type[BaseModel] | None, dict[str, Any]]
    executor: Executor
    service_timeout: int | None = None


tools: list[ToolDescription] = []


def add_tool_api_route(
    app: FastAPI,
    path_prefix: str,
    worker_fn: WorkerFn,
    *,
    opts: ToolOptions | None = ToolOptions(),
    context: ExecutionContext | None = None,
):
    """Add a few routes to `app` for use with an AI tool.

    The tool itself is implemented in `worker_fn` where the first
    argument is a pydantic model describing all the tool's "public" parameters.
    The function is also expected to return it's result as a single pydantic model.
    The tool function can have two optioanl paramters, one with the same type as
    `context` and the second one with `fastapi.Request`. The context paramter will
    be identical to the above `context`, while the `request` will be the incoming
    request.

    This function then sets up three endpoints:
    - POST {path_prefix}: To request the execution of the tool (the 'job')
    - GET {path_prefix}/{job_id}: To collect the result of a tool execution
    - GET {path_prefix}: To obtain a description of the tool suitable for most agent frameworks

    The POST request will only wait `opts.max_wait_time` for the tool to finish. If it
    hasn't finished by then, a `204 No Content` code will be returned with additional
    header fields `Location` and `Retry-later` to inform the caller where and approx.
    when the result can be collected later.

    The `opts` parameter allows for customization of the endpoints. See `ToolOptions`
    for a more detailed description.

    Args:
        app (FastAPI): The FastAPI context
        path_prefix (str): The path prefix to use for this set of endpoints
        worker_fn (Callable[[BaseModel, Optional[ExecutionContext], Optional[Response]], BaseModel]): _description_
        opts (Optional[ToolOptions], optional): Additional behaviour settings. Defaults to ToolOptions().
        context (Optional[ExecutionContext], optional): An optional context to be provided to every invocation of `worker_fn`. Defaults to None.
    """
    def_name, def_tag = get_title_from_path(path_prefix)
    if opts is None:
        opts = ToolOptions()
    if opts.tags is None:
        if def_tag == "":
            def_tag = "Tool"
        opts.tags = [def_tag]
    if opts.name is None:
        if def_name == "":
            def_name = "Execute the tool"
        opts.name = def_name

    output_model = get_function_return_type(worker_fn)
    executor = Executor[output_model](  # type: ignore[valid-type]
        worker_fn, opts=opts.executor_opts, context=context, is_ready=opts.is_ready
    )

    tools.append(
        ToolDescription(
            name=worker_fn.__name__,
            path_prefix=path_prefix,
            worker_fn=worker_fn,
            input=get_input_type(worker_fn),
            executor=executor,
            service_timeout=opts.service_timeout,
        )
    )

    _add_do_job_route(app, path_prefix, worker_fn, executor, opts)
    _add_get_job_route(app, path_prefix, worker_fn, executor, opts)
    _add_get_tool_def_route(app, path_prefix, worker_fn, opts)


def _add_do_job_route(
    app: FastAPI,
    path_prefix: str,
    worker_fn: Callable,
    executor: Executor,
    opts: ToolOptions,
):
    input_model, _ = get_input_type(worker_fn)
    output_model = get_function_return_type(worker_fn)
    summary, description = ((worker_fn.__doc__ or "").lstrip() + "\n").split("\n", 1)

    async def route(data: input_model, req: Request) -> output_model:  # type: ignore
        job_id = req.headers.get("job-id")
        if job_id is None:
            job_id = str(uuid6())
        elif job_id.startswith(JOB_URN_PREFIX):
            job_id = job_id[len(JOB_URN_PREFIX) :]

        if req.headers.get("prefer") == "respond-async":
            timeout = 0
        else:
            toh = req.headers.get("timeout")
            if toh is not None:
                timeout = int(toh)
            else:
                timeout = opts.max_wait_time  # type: ignore[assignment]
        logger.info(
            f"starting job {path_prefix}/jobs/{job_id} - timeout: {timeout} seconds"
        )

        try:
            queue = await executor.execute(data, job_id, req)
        except NotReadyYet as ex:
            raise not_ready_http_error(ex.retry_after) from ex
        try:
            el = await asyncio.wait_for(queue.get(), timeout=timeout)
            queue.task_done()
            el = _return_job_result(el, job_id)
            return el
        except TimeoutError:
            logger.info(f"... defer job result to later - {job_id}")
            return _return_try_later(job_id, path_prefix, opts)

    responses = {
        204: {
            "headers": {
                "Location": {
                    "description": "The URL where to pick up the result of this request",
                    "type": "string",
                },
                "Retry-Later": {
                    "description": "The time to wait before checking for a result",
                    "type": "integer",
                },
            },
        },
        400: {"model": ExecutionError},
        500: {"model": ExecutionError},
    }
    app.add_api_route(
        path_prefix,
        route,
        # name=opts.name,
        summary=summary,
        description=description.strip(),
        methods=["POST"],
        responses=responses,  # type: ignore[arg-type]
        tags=opts.tags,  # type: ignore[arg-type]
        response_model_exclude_none=True,
        response_model_by_alias=True,
        **(opts.post_route_opts or {}),
    )


def _add_get_job_route(
    app: FastAPI,
    path_prefix: str,
    worker_fn: Callable,
    executor: Executor,
    opts: ToolOptions,
):
    output_model = get_function_return_type(worker_fn)

    def route(job_id: str) -> output_model:  # type: ignore
        if job_id.startswith(JOB_URN_PREFIX):
            job_id = job_id[len(JOB_URN_PREFIX) :]
        try:
            result = executor.lookup_job(job_id)
            if result is None:
                return _return_try_later(job_id, path_prefix, opts)
            return _return_job_result(result, job_id)
        except KeyError:
            return Response(
                status_code=status.HTTP_404_NOT_FOUND,
                content=f"job {job_id} can't be found. It either never existed or its result is no longer cached.",
            )

    responses = {
        400: {"model": ExecutionError},
        500: {"model": ExecutionError},
    }
    path = "/jobs/" + "{job_id}"
    if path_prefix != "/":
        path = path_prefix + path
    app.add_api_route(
        path,
        route,
        summary="Returns the result of a particular job.",
        methods=["GET"],
        responses=responses,  # type: ignore[arg-type]
        tags=opts.tags,  # type: ignore[arg-type]
        response_model_exclude_none=True,
        response_model_by_alias=True,
    )


def _return_job_result(el, job_id):
    h = {"job-id": JOB_URN_PREFIX + job_id}
    if isinstance(el, IvcapResult):
        return Response(
            status_code=status.HTTP_200_OK,
            content=el.content,
            media_type=el.content_type,
            headers=h,
        )
    elif isinstance(el, ExecutionError):
        return Response(
            status_code=http_status_for(el),
            content=json.dumps(error_response_body(el), indent=2),
            media_type="application/json",
            headers=h,
        )

    msg = json.dumps(
        {
            "error": f"please report unexpected internal error - unexpected result type {type(el)}"
        }
    )
    return Response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=msg,
        media_type="application/json",
        headers=h,
    )


def _add_get_tool_def_route(
    app: FastAPI, path_prefix: str, worker_fn: Callable, opts: ToolOptions
):
    async def route(req: Request) -> ToolDefinition:  # type: ignore
        service_id = opts.service_id
        if service_id is not None and service_id.startswith("/"):
            # check if there is a forwarded header and prepand that
            prefix = get_public_url_prefix(req)
            service_id = f"{prefix}{service_id}"

        return create_tool_definition(worker_fn, service_id=service_id)

    app.add_api_route(
        path_prefix,
        route,
        summary="Returns the description of this tool. Primarily used by agents.",
        methods=["GET"],
        tags=opts.tags,  # type: ignore[arg-type]
        response_model_exclude_none=True,
        response_model_by_alias=True,
    )


def _return_try_later(job_id: str, path_prefix: str, opts: ToolOptions):
    location = f"/jobs/{job_id}"
    if path_prefix != "/":
        location = path_prefix + location
    headers = {
        "Location": location,
        "Retry-Later": f"{opts.refresh_interval}",
        "Ivcap-Self-Report-Result": "true",
    }
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
