"""Model-driven tool-or-final plan loop for drug_interaction."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from drug_interaction.domain.model import ModelOutputError, validate_model_output
from drug_interaction.domain.tools import (
    TOOL_STEP_LIMIT,
    TOOL_VERSION,
    ToolError,
    ToolRegistry,
)

ActionCallback = Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]


class PlanError(ValueError):
    """The plan violates the tool-or-final protocol."""


class PlanStepLimitError(PlanError):
    """The plan exceeded the allowed number of model decisions."""


def _step_record(
    index: int,
    action: str,
    payload: dict[str, Any],
    *,
    ok: bool,
    observation: dict[str, Any] | None = None,
    error: str = "",
    observation_sha256: str = "",
) -> dict[str, Any]:
    return {
        "step": index,
        "action": action,
        "tool": payload.get("tool"),
        "args": payload.get("args", {}),
        "reason": payload.get("reason", ""),
        "ok": ok,
        "observation": observation,
        "observation_sha256": observation_sha256,
        "error": error,
        "output": payload.get("output") if action == "final" else None,
    }


def _decision(step: Any, index: int) -> dict[str, Any]:
    if not isinstance(step, dict):
        raise PlanError(f"step {index} must be an object")
    action = step.get("action")
    if action not in {"tool", "final"}:
        raise PlanError(f"step {index} action must be tool or final")
    if action == "tool":
        expected = {"action", "tool", "args", "reason"}
        extra = [key for key in step if key not in expected]
        missing = [key for key in expected if key not in step]
        if missing or extra:
            raise PlanError(f"step {index} tool keys must be exactly {sorted(expected)}")
        if not isinstance(step["reason"], str) or not step["reason"].strip():
            raise PlanError(f"step {index} reason must be a non-empty string")
    else:
        expected = {"action", "output", "reason"}
        extra = [key for key in step if key not in expected]
        missing = [key for key in expected if key not in step]
        if missing or extra:
            raise PlanError(f"step {index} final keys must be exactly {sorted(expected)}")
    return step


def run_plan(
    draft: dict[str, Any],
    case: dict[str, Any],
    decide: ActionCallback,
    *,
    max_steps: int = TOOL_STEP_LIMIT,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    registry = ToolRegistry(draft, case)
    trace: list[dict[str, Any]] = []
    tool_calls = 0
    for index in range(1, max_steps + 1):
        try:
            step = decide({"step": index, "tools": registry.describe(), "trace": trace}, trace)
        except PlanStepLimitError:
            raise
        except Exception as exc:
            raise PlanError(f"model decision failed at step {index}: {exc}") from exc
        step = _decision(step, index)
        if step["action"] == "tool":
            try:
                result = registry.call(step["tool"], step["args"])
            except ToolError as exc:
                error = f"{type(exc).__name__}: {exc}"
                trace.append(_step_record(index, "tool", step, ok=False, error=error))
                continue
            tool_calls += 1
            trace.append(
                _step_record(
                    index,
                    "tool",
                    step,
                    ok=True,
                    observation=result["observation"],
                    observation_sha256=result["observation_sha256"],
                )
            )
            continue
        if tool_calls == 0:
            message = "final requires tool observation"
            trace.append(_step_record(index, "final", step, ok=False, error=message))
            raise PlanError("final before any successful tool call")
        try:
            checked = validate_model_output(step["output"], draft)
        except ModelOutputError as exc:
            trace.append(_step_record(index, "final", step, ok=False, error=str(exc)))
            raise PlanError(f"final output rejected: {exc}") from exc
        trace.append(_step_record(index, "final", step, ok=True))
        return checked, trace
    raise PlanStepLimitError(f"plan exceeded {max_steps} steps without final")


def _trace_keys(item: Any, index: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise PlanError(f"trace[{index}] must be an object")
    expected = {
        "step",
        "action",
        "tool",
        "args",
        "reason",
        "ok",
        "observation",
        "observation_sha256",
        "error",
        "output",
    }
    if set(item) != expected:
        raise PlanError(f"trace[{index}] keys must be exactly {sorted(expected)}")
    return item


def _observation_digest(observation: dict[str, Any]) -> str:
    payload = json.dumps(observation, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_plan(
    trace: Any,
    output: Any,
    draft: dict[str, Any],
    case: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Validate the entire plan and replay every tool when case is provided."""
    if not isinstance(trace, list) or not trace:
        raise PlanError("plan trace must be a non-empty array")
    if not isinstance(output, dict):
        raise PlanError("plan output must be an object")
    checked_output = validate_model_output(output, draft)
    registry = ToolRegistry(draft, case) if case is not None else None
    successful_tools: list[str] = []
    final_index = None
    saw_final = False
    for index, raw in enumerate(trace, start=1):
        item = _trace_keys(raw, index - 1)
        if item["step"] != index:
            raise PlanError("plan steps must be consecutive starting at 1")
        action = item["action"]
        if action not in {"tool", "final"}:
            raise PlanError(f"trace[{index - 1}] action must be tool or final")
        if saw_final:
            raise PlanError("final must be the last step")
        if action == "tool":
            if final_index is not None:
                raise PlanError("tool step after final is not allowed")
            if not isinstance(item["tool"], str) or not item["tool"].strip():
                raise PlanError(f"trace[{index - 1}].tool must be a non-empty string")
            if not isinstance(item["args"], dict):
                raise PlanError(f"trace[{index - 1}].args must be an object")
            if not isinstance(item["reason"], str) or not item["reason"].strip():
                raise PlanError(f"trace[{index - 1}].reason must be a non-empty string")
            if item["output"] is not None:
                raise PlanError("tool step must not carry final output")
            if item["ok"] is True:
                observation = item["observation"]
                if not isinstance(observation, dict):
                    raise PlanError("tool step must carry an observation object")
                expected_sha = item["observation_sha256"]
                if not isinstance(expected_sha, str) or not expected_sha:
                    raise PlanError("tool step must carry observation_sha256")
                if _observation_digest(observation) != expected_sha:
                    raise PlanError("tool observation sha256 does not match observation")
                successful_tools.append(item["tool"])
                if registry is not None:
                    try:
                        replayed = registry.call(item["tool"], dict(item["args"]))
                    except ToolError as exc:
                        raise PlanError(
                            f"successful tool {item['tool']} does not replay: "
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    if replayed["observation"] != observation:
                        raise PlanError("tool observation does not match replayed tool result")
                    if replayed["observation_sha256"] != expected_sha:
                        raise PlanError(
                            "tool observation sha256 does not match replayed result"
                        )
            elif item["ok"] is False:
                if not isinstance(item["error"], str) or not item["error"]:
                    raise PlanError("failed tool step must carry an error")
                if item["observation"] is not None or item["observation_sha256"]:
                    raise PlanError("failed tool step must not carry an observation")
                if registry is not None:
                    try:
                        registry.call(item["tool"], dict(item["args"]))
                    except ToolError as exc:
                        expected_error = f"{type(exc).__name__}: {exc}"
                        if item["error"] != expected_error:
                            raise PlanError("failed tool error does not match replay") from exc
                    else:
                        raise PlanError("failed tool step unexpectedly replays successfully")
            else:
                raise PlanError("trace.ok must be a boolean")
        else:
            if final_index is not None:
                raise PlanError("plan must contain exactly one final step")
            if item["ok"] is not True:
                raise PlanError("final step must succeed")
            if item["tool"] is not None or item["args"] != {}:
                raise PlanError("final step must not carry tool or args")
            if item["observation"] is not None or item["observation_sha256"]:
                raise PlanError("final step must not carry a tool observation")
            if not isinstance(item["reason"], str) or not item["reason"].strip():
                raise PlanError("final step reason must be a non-empty string")
            if not successful_tools:
                raise PlanError("plan must contain at least one successful tool call")
            if not isinstance(item["output"], dict):
                raise PlanError("final step must carry output")
            if validate_model_output(item["output"], draft) != output:
                raise PlanError("final output does not match confirmed review")
            final_index = index
            saw_final = True
    if final_index is None:
        raise PlanError("plan must end with a successful final step")
    if len(trace) > TOOL_STEP_LIMIT:
        raise PlanError(f"plan trace exceeds {TOOL_STEP_LIMIT} steps")
    return checked_output


def planner_request_sha256(draft: dict[str, Any], case: dict[str, Any]) -> str:
    """Reproduce the initial planner request hash from draft and registry."""
    from drug_interaction.domain.analysis import sha256_value
    from drug_interaction.domain.model import planner_messages

    probe_state = {"step": 1, "tools": ToolRegistry(draft, case).describe(), "trace": []}
    return sha256_value(planner_messages(draft, probe_state))


def plan_summary(trace: list[dict[str, Any]]) -> dict[str, Any]:
    tools = [item["tool"] for item in trace if item.get("action") == "tool" and item.get("ok")]
    return {
        "tool_version": TOOL_VERSION,
        "step_limit": TOOL_STEP_LIMIT,
        "step_count": len(trace),
        "tool_calls": len(tools),
        "tools": tools,
        "output_sha256": None,
    }


def explain_trace(trace: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in trace:
        if item.get("action") == "tool":
            status = "成功" if item.get("ok") else "失败"
            tool = item["tool"]
            reason = item.get("reason", "")
            lines.append(f"第 {item['step']} 步：查 {tool}（{status}）；原因：{reason}")
        else:
            lines.append(f"第 {item['step']} 步：给出复核单")
    return "\n".join(lines)


def dump_trace(trace: list[dict[str, Any]]) -> str:
    return json.dumps(trace, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
