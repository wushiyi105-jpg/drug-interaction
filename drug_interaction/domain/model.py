"""Runtime OpenAI-compatible model call and strict output guard for drug_interaction."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from drug_interaction.domain.analysis import sha256_value

ALLOWED_STANCE = {"action_required", "monitor", "insufficient_data"}
ALLOWED_OWNERS = ("药师", "医师", "护士", "患者")
POINT_KEYS = {
    "candidate_id",
    "severity",
    "priority",
    "finding",
    "why_manual",
    "evidence_ids",
    "rule_ids",
    "pharmacist_checks",
}
CHECK_KEYS = {"action", "owner", "due"}
NUMBER_PATTERN = re.compile(r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?(?:%|mg|天|次|项|岁)?")
MIN_ITEMS = 4
MAX_ITEMS = 6
MAX_CHECKS = 4
SEVERITY_FLOOR = {"critical": 5, "high": 4, "medium": 3, "low": 2, "info": 1}
FORBIDDEN_VERBS = ("停药", "停用", "减量", "加量", "换药", "改用", "开具", "处方", "医嘱")


class ModelConfigError(RuntimeError):
    """The runtime model is not configured."""


class ModelCallError(RuntimeError):
    """The runtime model endpoint failed."""


class ModelOutputError(ValueError):
    """The model output violates schema, candidate, evidence or numeric rules."""


def _text(value: Any, field: str, *, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelOutputError(f"{field} 必须是非空字符串")
    result = value.strip()
    if len(result) > max_len:
        raise ModelOutputError(f"{field} 超过 {max_len} 字符")
    return result


def _string_list(value: Any, field: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ModelOutputError(f"{field} 必须是{'可为空' if allow_empty else '非空'}数组")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ModelOutputError(f"{field}[{index}] 必须是非空字符串")
        result.append(item.strip())
    if len(set(result)) != len(result):
        raise ModelOutputError(f"{field} 不得包含重复项")
    return result


def _allowed_numbers(draft: dict[str, Any]) -> str:
    facts = draft["hard_facts"]
    pieces: list[str] = [str(facts["as_of"])]
    for value in facts["patient"].values():
        pieces.append(str(value))
    for value in facts["counts"].values():
        pieces.append(str(value))
    for item in draft["candidates"]:
        for value in item.get("facts", {}).values():
            pieces.append(str(value) if not isinstance(value, list) else " ".join(
                str(part) for part in value
            ))
        pieces.append(item["severity_base"])
    for item in draft["evidence"]:
        pieces.append(item["text"])
    for source in draft["source_refs"]:
        pieces.append(source["version"])
    return " ".join(pieces)


def _check_numbers(text: str, allowed: str, field: str) -> None:
    for match in NUMBER_PATTERN.finditer(text):
        token = match.group(0)
        if token not in allowed:
            raise ModelOutputError(f"{field} 出现硬事实中不存在的数字：{token}")


def _check_no_advice(text: str, field: str) -> None:
    for verb in FORBIDDEN_VERBS:
        if verb in text:
            raise ModelOutputError(f"{field} 出现治疗处置用语（{verb}），本单只做核查事项")


def validate_model_output(output: Any, draft: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(output, dict):
        raise ModelOutputError("模型输出必须是 JSON 对象")
    if set(output) != {"summary", "stance", "review_points"}:
        raise ModelOutputError("模型输出键必须只有 summary / stance / review_points")
    summary = _text(output["summary"], "summary", max_len=500)
    stance = _text(output["stance"], "stance", max_len=40)
    if stance not in ALLOWED_STANCE:
        raise ModelOutputError(f"stance 不在允许集合内：{stance}")
    points = output["review_points"]
    if not isinstance(points, list) or not (MIN_ITEMS <= len(points) <= MAX_ITEMS):
        raise ModelOutputError(f"review_points 必须是 {MIN_ITEMS}-{MAX_ITEMS} 项")

    candidate_map = {item["candidate_id"]: item for item in draft["candidates"]}
    evidence_ids_all = {item["evidence_id"] for item in draft["evidence"]}
    critical = set(draft["critical_candidate_ids"])
    allowed_text = _allowed_numbers(draft)

    seen_ids: list[str] = []
    seen_priorities: list[int] = []
    for index, point in enumerate(points):
        if not isinstance(point, dict):
            raise ModelOutputError(f"review_points[{index}] 必须是对象")
        if set(point) != POINT_KEYS:
            raise ModelOutputError(
                f"review_points[{index}] 键必须正好是 {sorted(POINT_KEYS)}"
            )
        candidate_id = _text(point["candidate_id"], f"review_points[{index}].candidate_id",
                             max_len=20)
        if candidate_id not in candidate_map:
            raise ModelOutputError(f"未命中的候选不能入选：{candidate_id}")
        if candidate_id in seen_ids:
            raise ModelOutputError(f"候选重复入选：{candidate_id}")
        candidate = candidate_map[candidate_id]

        severity = point["severity"]
        if isinstance(severity, bool) or not isinstance(severity, int) or not (1 <= severity <= 5):
            raise ModelOutputError(f"review_points[{index}].severity 必须是 1-5 整数")
        floor = SEVERITY_FLOOR.get(candidate["severity_base"], 1)
        if severity < floor:
            raise ModelOutputError(
                f"{candidate_id} 严重度不得低于规则基线 {floor}"
            )

        priority = point["priority"]
        if isinstance(priority, bool) or not isinstance(priority, int) or not (1 <= priority <= 8):
            raise ModelOutputError(f"review_points[{index}].priority 必须是 1-8 整数")

        finding = _text(point["finding"], f"review_points[{index}].finding", max_len=400)
        why_manual = _text(point["why_manual"], f"review_points[{index}].why_manual", max_len=300)
        evidence_ids = _string_list(point["evidence_ids"], f"review_points[{index}].evidence_ids")
        rule_ids = _string_list(point["rule_ids"], f"review_points[{index}].rule_ids",
                                allow_empty=True)

        allowed_evidence = set(candidate["allowed_evidence_ids"])
        if not set(evidence_ids).issubset(allowed_evidence):
            outside = sorted(set(evidence_ids) - allowed_evidence)
            raise ModelOutputError(f"{candidate_id} 引用了候选授权范围外的证据：{outside}")
        if not set(evidence_ids).issubset(evidence_ids_all):
            raise ModelOutputError(f"{candidate_id} 引用了不存在的证据编号")
        if not set(rule_ids).issubset(set(candidate["rule_ids"])):
            outside_rules = sorted(set(rule_ids) - set(candidate["rule_ids"]))
            raise ModelOutputError(f"{candidate_id} 引用了候选授权范围外的规则：{outside_rules}")

        checks = point["pharmacist_checks"]
        if not isinstance(checks, list) or not (1 <= len(checks) <= MAX_CHECKS):
            raise ModelOutputError(
                f"review_points[{index}].pharmacist_checks 必须是 1-{MAX_CHECKS} 项"
            )
        for check_index, check in enumerate(checks):
            if not isinstance(check, dict):
                raise ModelOutputError(
                    f"review_points[{index}].pharmacist_checks[{check_index}] 必须是对象"
                )
            if set(check) != CHECK_KEYS:
                raise ModelOutputError(
                    f"review_points[{index}].pharmacist_checks[{check_index}] 键必须正好是 "
                    f"{sorted(CHECK_KEYS)}"
                )
            action = _text(check["action"],
                           f"review_points[{index}].pharmacist_checks[{check_index}].action",
                           max_len=200)
            owner = _text(check["owner"],
                          f"review_points[{index}].pharmacist_checks[{check_index}].owner",
                          max_len=20)
            if owner not in ALLOWED_OWNERS:
                raise ModelOutputError(
                    f"review_points[{index}].pharmacist_checks[{check_index}].owner "
                    f"必须是 {'/'.join(ALLOWED_OWNERS)} 之一"
                )
            due = _text(check["due"],
                        f"review_points[{index}].pharmacist_checks[{check_index}].due",
                        max_len=40)
            _check_no_advice(action, "pharmacist_checks.action")
            _check_numbers(action, allowed_text, "pharmacist_checks.action")
            _check_numbers(due, allowed_text, "pharmacist_checks.due")

        _check_no_advice(finding, "finding")
        _check_no_advice(why_manual, "why_manual")
        _check_numbers(finding, allowed_text, "finding")
        _check_numbers(why_manual, allowed_text, "why_manual")

        seen_ids.append(candidate_id)
        seen_priorities.append(priority)

    if len(set(seen_priorities)) != len(seen_priorities):
        raise ModelOutputError("priority 必须唯一")
    if seen_priorities != sorted(seen_priorities):
        raise ModelOutputError("review_points 必须按 priority 升序排列（1 最优先）")
    missing_critical = critical.difference(seen_ids)
    if missing_critical:
        raise ModelOutputError(f"关键候选未覆盖：{sorted(missing_critical)}")

    _check_numbers(summary, allowed_text, "summary")
    return {"summary": summary, "stance": stance, "review_points": points}


def model_config() -> dict[str, str]:
    from drug_interaction.domain.ai_settings import effective_config

    config = effective_config()
    base_url = config["base_url"].strip()
    model = config["model"].strip()
    api_key = config["api_key"].strip()
    if not base_url or not model:
        raise ModelConfigError("未配置运行时模型：LLM_BASE_URL 与 LLM_MODEL 必填")
    timeout_raw = config["timeout"].strip()
    try:
        timeout = float(timeout_raw)
    except ValueError as exc:
        raise ModelConfigError("LLM_TIMEOUT 必须是数字") from exc
    if timeout <= 0:
        raise ModelConfigError("LLM_TIMEOUT 必须大于 0")
    return {
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout": str(timeout),
    }


def model_status() -> dict[str, Any]:
    try:
        config = model_config()
    except ModelConfigError as exc:
        return {"configured": False, "reason": str(exc), "model": None}
    return {"configured": True, "reason": None, "model": config["model"],
            "host": urlparse(config["base_url"]).netloc}


def _endpoint(config: dict[str, str]) -> str:
    base = config["base_url"].rstrip("/")
    return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def chat_json(
    messages: list[dict[str, str]],
    *,
    retries: int = 1,
    config: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One OpenAI-compatible JSON completion; only transport failures retry."""
    cfg = config or model_config()
    endpoint = _endpoint(cfg)
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    attempt = 0
    while True:
        attempt += 1
        request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=float(cfg["timeout"])) as response:
                raw = response.read()
            break
        except urllib.error.HTTPError as exc:
            raise ModelCallError(f"模型接口返回 HTTP 错误：{exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt > retries:
                raise ModelCallError(f"模型接口网络错误：{exc}") from exc
            time.sleep(0.4)
    try:
        envelope = json.loads(raw.decode("utf-8"))
        content = envelope["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ModelCallError("模型响应外壳不合法") from exc
    if not isinstance(content, str):
        raise ModelCallError("模型消息体必须是 JSON 字符串")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ModelCallError(f"模型输出不是合法 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ModelOutputError("模型输出必须是 JSON 对象")
    return parsed


def probe_model() -> dict[str, Any]:
    try:
        cfg = model_config()
    except ModelConfigError as exc:
        return {"status": "absent", "detail": str(exc)}
    try:
        result = chat_json(
            [
                {"role": "system", "content": "只输出 JSON 对象。"},
                {"role": "user", "content": '返回 {"ok": true}'},
            ],
            config=cfg,
        )
    except (ModelCallError, ModelOutputError) as exc:
        return {
            "status": "failed",
            "detail": f"{type(exc).__name__}: {exc}",
            "host": urlparse(_endpoint(cfg)).netloc,
            "model": cfg["model"],
        }
    return {
        "status": "ok",
        "host": urlparse(_endpoint(cfg)).netloc,
        "model": cfg["model"],
        "sample": sorted(result)[:4],
    }


PLANNER_SYSTEM = (
    "你是用药互查的规划器，只做已命中项的复核组织与药师核查清单，不提供诊断、处方、加减量、"
    "停药或换药建议。每轮只输出一个 JSON 对象，且只有两种动作："
    '{"action":"tool","tool":"工具名","args":{...},"reason":"为何查它"} 或 '
    '{"action":"final","output":{summary,stance,review_points},"reason":"结论依据"}。'
    "必须先查证据再下结论：final 前至少成功调用一次工具；最多 5 步。"
    "final 的 output 必须严格符合：summary≤500字；stance ∈ action_required/monitor/"
    "insufficient_data；review_points 4-6 项，按 priority 升序且不得重复；"
    "每项含 candidate_id（只能来自候选）、severity（1-5 整数且不低于候选 severity_base）、"
    "finding≤400字、why_manual≤300字、evidence_ids（候选 allowed_evidence_ids 非空子集）、"
    "rule_ids（候选 rule_ids 子集，可空）、pharmacist_checks（1-4 项，每项 action/owner/due，"
    "owner ∈ 药师/医师/护士/患者）；必须覆盖 critical_candidate_ids。"
    "所有文本数字必须逐字来自硬事实、候选 facts 或证据原文；不得出现停药、停用、减量、"
    "加量、换药、改用、开具、处方、医嘱等处置用语。不要输出 Markdown 或额外键。"
)


def _trace_view(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    view: list[dict[str, Any]] = []
    for item in trace[-4:]:
        observation = item.get("observation")
        text = json.dumps(observation, ensure_ascii=False, sort_keys=True) if observation else ""
        view.append(
            {
                "step": item.get("step"),
                "action": item.get("action"),
                "tool": item.get("tool"),
                "args": item.get("args"),
                "ok": item.get("ok"),
                "observation_sha256": item.get("observation_sha256"),
                "observation": text[:1600],
                "error": item.get("error", ""),
            }
        )
    return view


def planner_messages(draft: dict[str, Any], state: dict[str, Any]) -> list[dict[str, str]]:
    payload = {
        "step": state.get("step"),
        "tools": state.get("tools"),
        "previous": _trace_view(state.get("trace") or []),
        "task": draft["model_task"],
        "artifact_kind": draft["artifact_kind"],
        "hard_facts": draft["hard_facts"],
        "candidates": draft["candidates"],
        "evidence": draft["evidence"],
        "critical_candidate_ids": draft["critical_candidate_ids"],
    }
    return [
        {"role": "system", "content": PLANNER_SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
    ]


def _messages(draft: dict[str, Any]) -> list[dict[str, str]]:
    system = (
        "你是用药互查复核助手，只做已命中相互作用的复核事项组织与药师核查清单，"
        "不提供诊断、处方、加减量、停药或换药建议。只允许从给定候选中选择事项，"
        "不能新增候选，不能改写剂量、每日总量、阈值、eGFR、过敏原、规则或证据编号。"
        "严重度只能等于或高于候选的 severity_base 下限。正式结论必须由药师在授权数据范围内复核。"
        "输出严格 JSON：summary（中文 500 字以内）、stance（action_required/monitor/"
        "insufficient_data）、review_points（4-6 项，按 priority 升序）。每项必须含 "
        "candidate_id、severity（1-5 整数）、priority（整数，1 最优先，不得重复）、"
        "finding（400 字以内）、why_manual（300 字以内，说明为什么必须人工核实）、"
        "evidence_ids（该候选 allowed_evidence_ids 的非空子集）、rule_ids（该候选 rule_ids 的"
        "子集，可为空）、pharmacist_checks（1-4 项，每项含 action/owner/due）。"
        "必须覆盖 critical_candidate_ids 全部候选。所有文本中的数字必须逐字取自硬事实、"
        "候选 facts 或证据原文，不得自行计算。不得出现停药、停用、减量、加量、换药、"
        "改用、开具、处方等处置用语。只输出 JSON，不要 Markdown。"
    )
    payload = {
        "task": draft["model_task"],
        "artifact_kind": draft["artifact_kind"],
        "hard_facts": draft["hard_facts"],
        "candidates": draft["candidates"],
        "evidence": draft["evidence"],
        "critical_candidate_ids": draft["critical_candidate_ids"],
        "notice": draft["notice"],
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False,
                                               separators=(",", ":"))},
    ]


def base_request_sha256(draft: dict[str, Any], model: str) -> str:
    """Reproduce the base model request hash from draft and model name."""
    payload = {
        "model": model,
        "messages": _messages(draft),
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    return sha256_value(payload)


def run_model(draft: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    config = model_config()
    base = config["base_url"].rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    payload = {
        "model": config["model"],
        "messages": _messages(draft),
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if config["api_key"]:
        headers["Authorization"] = f"Bearer {config['api_key']}"
    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    run_id = str(uuid.uuid4())
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=float(config["timeout"])) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise ModelCallError(f"模型接口返回 HTTP 错误：{exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelCallError(f"模型接口网络错误：{exc}") from exc
    elapsed_ms = int((time.monotonic() - started) * 1000)
    try:
        envelope = json.loads(raw.decode("utf-8"))
        content = envelope["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ModelCallError("模型响应外壳不合法") from exc
    if not isinstance(content, str):
        raise ModelCallError("模型消息体必须是 JSON 字符串")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ModelOutputError(f"模型输出不是合法 JSON：{exc}") from exc
    review = validate_model_output(parsed, draft)
    run = {
        "run_id": run_id,
        "provider": "openai-compatible",
        "model": config["model"],
        "host": urlparse(endpoint).netloc,
        "endpoint_path": urlparse(endpoint).path,
        "temperature": 0,
        "response_format": "json_object",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_ms": elapsed_ms,
        "request_sha256": sha256_value(payload),
        "output_sha256": sha256_value(review),
        "status": "validated",
    }
    return review, run
