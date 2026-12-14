"""Read-only tool registry over deterministic drug-interaction facts and candidates."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from typing import Any

TOOL_VERSION = "1.0"
TOOL_STEP_LIMIT = 5


class ToolError(ValueError):
    """A tool name, argument or selection is invalid."""


class ToolNotFoundError(ToolError):
    """The requested tool is not registered."""


class ToolArgumentError(ToolError):
    """The arguments do not match the tool contract."""


def _sha(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _require_str(args: dict[str, Any], key: str) -> str:
    if key not in args:
        raise ToolArgumentError(f"missing argument: {key}")
    value = args[key]
    if not isinstance(value, str) or not value.strip():
        raise ToolArgumentError(f"argument {key} must be a non-empty string")
    return value.strip()


def _require_one(args: dict[str, Any], keys: tuple[str, ...]) -> None:
    extra = [key for key in args if key not in keys]
    if extra:
        raise ToolArgumentError(f"unexpected arguments: {sorted(extra)}")


class ToolRegistry:
    def __init__(self, draft: dict[str, Any], case: dict[str, Any]) -> None:
        self.draft = draft
        self.case = case
        self.facts = draft["hard_facts"]
        self._tools: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
            "case_profile": (
                "用药清单与核查概况：案号、标题、基准日、患者年龄性别、在用药品数、各类命中计数、关键候选编号",
                self._case_profile,
            ),
            "patient_profile": (
                "患者年龄、性别、体重、eGFR、ALT、妊娠/哺乳、过敏史与对应证据编号",
                self._patient_profile,
            ),
            "medication_detail": (
                "按药品编号读取名称、成分、单次剂量、每日次数、每日总量、起止日期、途径、适应证、过敏原与证据编号",
                self._medication_detail,
            ),
            "interaction_hit": (
                "按命中编号读取相互作用规则、成分对、涉及药品、基线严重度与证据编号",
                self._interaction_hit,
            ),
            "dose_summary": (
                "按成分读取每日总量、每日上限、是否超限、超量值与涉及药品",
                self._dose_summary,
            ),
            "candidate_detail": (
                "按候选编号读取类型、基线严重度、标题、事实、允许证据、规则编号与来源",
                self._candidate_detail,
            ),
            "evidence_lookup": (
                "按 E 编号读取证据类型、引用对象与原文",
                self._evidence_lookup,
            ),
            "rule_lookup": (
                "按规则编号读取相互作用/禁忌规则或剂量上限的原文、严重度、处置与来源生效日",
                self._rule_lookup,
            ),
        }

    @property
    def names(self) -> list[str]:
        return sorted(self._tools)

    def describe(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "description": desc}
            for name, (desc, _) in sorted(self._tools.items())
        ]

    def call(self, name: Any, args: Any) -> dict[str, Any]:
        if not isinstance(name, str) or name not in self._tools:
            raise ToolNotFoundError(f"unknown tool: {name!r}")
        if not isinstance(args, dict):
            raise ToolArgumentError("arguments must be an object")
        _, handler = self._tools[name]
        observation = handler(args)
        return {
            "tool": name,
            "args": copy.deepcopy(args),
            "observation": copy.deepcopy(observation),
            "observation_sha256": _sha(observation),
        }

    def _case_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        _require_one(args, ())
        facts = self.facts
        patient = facts["patient"]
        return {
            "case_id": facts["case_id"],
            "title": facts["title"],
            "as_of": facts["as_of"],
            "synthetic": facts["synthetic"],
            "patient": {
                "age": patient["age"],
                "sex": patient["sex"],
                "weight_kg": patient["weight_kg"],
                "egfr": patient["egfr"],
                "pregnant": patient["pregnant"],
                "allergies": patient["allergies"],
            },
            "counts": facts["counts"],
            "critical_candidate_ids": facts["critical_candidate_ids"],
            "candidate_count": len(facts["candidates"]),
            "source_count": len(facts["source_refs"]),
        }

    def _patient_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        _require_one(args, ())
        patient = dict(self.facts["patient"])
        patient["alt_u_l"] = self.facts["patient"].get("alt_u_l")
        patient["lactating"] = self.facts["patient"].get("lactating")
        patient["evidence_id"] = next(
            (item["evidence_id"] for item in self.facts["evidence"] if item["kind"] == "patient"),
            "",
        )
        return patient

    def _medication_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        med_id = _require_str(args, "med_id")
        _require_one(args, ("med_id",))
        for med in self.case["medications"]:
            if med["med_id"] != med_id:
                continue
            total = None
            if med.get("times_per_day") is not None:
                total = round(float(med["dose_mg"]) * float(med["times_per_day"]), 2)
            evidence_id = next(
                (
                    item["evidence_id"]
                    for item in self.facts["evidence"]
                    if item["kind"] == "medication" and item["ref_id"] == med_id
                ),
                "",
            )
            return {
                "med_id": med["med_id"],
                "name": med["name"],
                "ingredient": med["ingredient"],
                "dose_mg": med["dose_mg"],
                "times_per_day": med.get("times_per_day"),
                "daily_total_mg": total,
                "start_date": med["start_date"],
                "end_date": med.get("end_date"),
                "route": med["route"],
                "indication": med["indication"],
                "allergen": med.get("allergen"),
                "evidence_id": evidence_id,
            }
        raise ToolArgumentError(f"unknown medication: {med_id}")

    def _interaction_hit(self, args: dict[str, Any]) -> dict[str, Any]:
        hit_id = _require_str(args, "hit_id")
        _require_one(args, ("hit_id",))
        hits = self.facts["computed"]["interaction_hits"]
        for hit in hits:
            if hit["hit_id"] != hit_id:
                continue
            rule = next(
                (
                    item
                    for item in self.case["interaction_rules"]
                    if item["rule_id"] == hit["rule_id"]
                ),
                None,
            )
            if rule is None:
                raise ToolArgumentError(f"rule missing for hit: {hit_id}")
            rule_evidence = next(
                (
                    item["evidence_id"]
                    for item in self.facts["evidence"]
                    if item["kind"] == "rule" and item["ref_id"] == hit["rule_id"]
                ),
                "",
            )
            return {
                "hit_id": hit["hit_id"],
                "rule_id": hit["rule_id"],
                "ingredients": hit["ingredients"],
                "med_ids": hit["med_ids"],
                "severity": hit["severity"],
                "mechanism": rule["mechanism"],
                "management": rule["management"],
                "source_id": rule["source_id"],
                "rule_evidence_id": rule_evidence,
            }
        raise ToolArgumentError(f"unknown interaction hit: {hit_id}")

    def _dose_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        ingredient = _require_str(args, "ingredient")
        _require_one(args, ("ingredient",))
        for check in self.facts["computed"]["dose_checks"]:
            if check["ingredient"] == ingredient:
                return dict(check)
        raise ToolArgumentError(f"no dose check for ingredient: {ingredient}")

    def _candidate_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        candidate_id = _require_str(args, "candidate_id")
        _require_one(args, ("candidate_id",))
        for item in self.draft["candidates"]:
            if item["candidate_id"] == candidate_id:
                return {
                    "candidate_id": item["candidate_id"],
                    "kind": item["kind"],
                    "severity_base": item["severity_base"],
                    "title": item["title"],
                    "med_ids": item["med_ids"],
                    "rule_ids": item["rule_ids"],
                    "source_ids": item["source_ids"],
                    "allowed_evidence_ids": item["allowed_evidence_ids"],
                    "facts": item["facts"],
                }
        raise ToolArgumentError(f"candidate not triggered or unknown: {candidate_id}")

    def _evidence_lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        evidence_id = _require_str(args, "evidence_id")
        _require_one(args, ("evidence_id",))
        for item in self.draft["evidence"]:
            if item["evidence_id"] == evidence_id:
                return dict(item)
        raise ToolArgumentError(f"unknown evidence id: {evidence_id}")

    def _rule_lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        rule_id = _require_str(args, "rule_id")
        _require_one(args, ("rule_id",))
        for rule in self.case["interaction_rules"]:
            if rule["rule_id"] == rule_id:
                return {
                    "rule_id": rule["rule_id"],
                    "kind": "interaction",
                    "ingredient_a": rule["ingredient_a"],
                    "ingredient_b": rule["ingredient_b"],
                    "severity": rule["severity"],
                    "mechanism": rule["mechanism"],
                    "management": rule["management"],
                    "source_id": rule["source_id"],
                }
        for rule in self.case["contraindication_rules"]:
            if rule["rule_id"] == rule_id:
                return {
                    "rule_id": rule["rule_id"],
                    "kind": "contraindication",
                    "ingredient": rule["ingredient"],
                    "condition": rule["condition"],
                    "threshold_egfr": rule.get("threshold_egfr"),
                    "allergen": rule.get("allergen"),
                    "severity": rule["severity"],
                    "management": rule["management"],
                    "source_id": rule["source_id"],
                }
        for limit in self.case["dose_limits"]:
            if limit["limit_id"] == rule_id:
                return {
                    "rule_id": limit["limit_id"],
                    "kind": "dose_limit",
                    "ingredient": limit["ingredient"],
                    "max_daily_mg": limit["max_daily_mg"],
                    "source_id": limit.get("source_id"),
                }
        raise ToolArgumentError(f"unknown rule: {rule_id}")
