"""FastAPI entry point for drug_interaction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from drug_interaction import __version__
from drug_interaction.domain.ai_settings import (
    clear_key,
    probe_saved,
    save_settings,
    settings_view,
)
from drug_interaction.domain.analysis import build_draft as build_facts_draft
from drug_interaction.domain.analysis import sample_case_path
from drug_interaction.domain.engine import (
    CaseValidationError,
    ConfirmError,
    ModelCallError,
    ModelConfigError,
    ModelOutputError,
    confirm_bundle,
    export_json,
    export_markdown,
    make_review_bundle,
    run_agent_review,
)
from drug_interaction.domain.model import model_status, run_model
from drug_interaction.domain.plan import PlanError
from drug_interaction.domain.store import ReviewStore

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = sample_case_path()
PKG = Path(__file__).resolve().parents[1]

app = FastAPI(title="用药互查", version=__version__)
templates = Jinja2Templates(directory=str(PKG / "templates"))
app.mount("/static", StaticFiles(directory=str(PKG / "static")), name="static")

STANCE_LABELS = {
    "action_required": "需药师行动",
    "monitor": "继续观察",
    "insufficient_data": "数据不足",
}


def _sample_case() -> dict[str, Any]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def page(request: Request, name: str, context: dict[str, Any] | None = None) -> HTMLResponse:
    base = {"request": request, "version": __version__}
    base.update(context or {})
    return templates.TemplateResponse(request=request, name=name, context=base)


@app.get("/", response_class=HTMLResponse)
def landing(request: Request) -> HTMLResponse:
    return page(request, "landing.html", {"title": "用药互查", "active": "home"})


@app.get("/app", response_class=HTMLResponse)
def workbench(request: Request) -> HTMLResponse:
    return page(
        request,
        "app_home.html",
        {"title": "工作台", "active": "app", "record_count": ReviewStore().count()},
    )


@app.get("/records", response_class=HTMLResponse)
def record_list(request: Request) -> HTMLResponse:
    rows = []
    for record in ReviewStore().list():
        rows.append(
            {
                "review_id": record["review_id"],
                "title": record["title"],
                "case_id": record["case_id"],
                "stance": STANCE_LABELS.get(record["review"]["stance"], record["review"]["stance"]),
                "as_of": record["as_of"],
                "points": len(record["review"]["review_points"]),
            }
        )
    return page(
        request,
        "records.html",
        {"title": "复核单库", "active": "records", "records": rows},
    )


@app.get("/records/{review_id}", response_class=HTMLResponse)
def record_detail(request: Request, review_id: str) -> HTMLResponse:
    record = ReviewStore().get(review_id)
    if not record:
        raise HTTPException(status_code=404, detail="未找到复核单")
    counts = record["hard_facts"]["counts"]
    metrics = [
        ("在用药品 / 全部药品", f"{counts['active_count']} / {counts['medication_count']}"),
        ("相互作用命中", str(counts["interaction_hits"])),
        ("成分重复", str(counts["duplicate_ingredients"])),
        ("剂量超限", str(counts["dose_exceeded"])),
        ("过敏冲突", str(counts["allergy_conflicts"])),
        ("肾功能阈值", str(counts["renal_flags"])),
        ("给药数据缺口", str(counts["missing_fields"])),
    ]
    titles = {item["candidate_id"]: item["title"] for item in record["candidates"]}
    return page(
        request,
        "record_detail.html",
        {
            "title": record["title"],
            "active": "records",
            "record": record,
            "metrics": metrics,
            "candidate_titles": titles,
            "stance": STANCE_LABELS.get(record["review"]["stance"], record["review"]["stance"]),
            "patient": record["hard_facts"]["patient"],
        },
    )


@app.get("/assistant", response_class=HTMLResponse)
def assistant(request: Request) -> HTMLResponse:
    return page(request, "assistant.html", {"title": "模型对照", "active": "assistant"})


@app.get("/settings/ai", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    return page(
        request,
        "settings_ai.html",
        {"title": "AI 设置", "active": "settings", "view": settings_view()},
    )


@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request) -> HTMLResponse:
    return page(request, "help.html", {"title": "帮助", "active": "help"})


@app.get("/api/sample")
def api_sample() -> dict[str, Any]:
    return _sample_case()


@app.get("/api/model-status")
def api_model_status() -> dict[str, Any]:
    return model_status()


@app.get("/api/stats")
def api_stats() -> dict[str, int]:
    records = ReviewStore().list()
    return {
        "records": len(records),
        "confirmed": len(records),
        "agent_records": sum(1 for record in records if record.get("stage") == "agent"),
    }


@app.post("/api/intake")
def api_intake(case: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        return build_facts_draft(case)
    except CaseValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/agent")
def api_agent(case: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        return run_agent_review(case)
    except CaseValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ModelConfigError as exc:
        raise HTTPException(status_code=503, detail=f"模型未配置：{exc}") from exc
    except ModelCallError as exc:
        raise HTTPException(status_code=502, detail=f"模型调用失败：{exc}") from exc
    except (PlanError, ModelOutputError) as exc:
        raise HTTPException(status_code=422, detail=f"模型输出不合规：{exc}") from exc


@app.post("/api/review")
def api_review(case: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        draft = build_facts_draft(case)
    except CaseValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        review, model_run = run_model(draft)
        return make_review_bundle(case, review, model_run)
    except ModelConfigError as exc:
        raise HTTPException(status_code=503, detail=f"模型未配置：{exc}") from exc
    except ModelCallError as exc:
        raise HTTPException(status_code=502, detail=f"模型调用失败：{exc}") from exc
    except ModelOutputError as exc:
        raise HTTPException(status_code=422, detail=f"模型输出不合规：{exc}") from exc


@app.post("/api/confirm")
def api_confirm(bundle: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        return confirm_bundle(bundle)
    except (ConfirmError, ModelOutputError, CaseValidationError, PlanError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/reviews/{review_id}")
def api_review_get(review_id: str) -> dict[str, Any]:
    record = ReviewStore().get(review_id)
    if record is None:
        raise HTTPException(status_code=404, detail="未找到复核单")
    return record


@app.get("/api/settings")
def read_settings() -> dict[str, Any]:
    return settings_view()


@app.post("/api/settings")
def write_settings(payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        return save_settings(
            str(payload.get("base_url", "")),
            str(payload.get("model", "")),
            payload.get("api_key") if isinstance(payload.get("api_key"), str) else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/settings/probe")
def probe_settings() -> dict[str, Any]:
    try:
        return probe_saved()
    except ModelConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ModelCallError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/settings/clear")
def clear_settings() -> dict[str, Any]:
    return clear_key()


def _disposition(extension: str, review_id: str, filename: str) -> dict[str, str]:
    return {
        "Content-Disposition": (
            f"attachment; filename={review_id}.{extension}; "
            f"filename*=UTF-8''{quote(filename)}"
        )
    }


@app.get("/api/reviews/{review_id}/export.json")
def api_export_json(review_id: str) -> Response:
    record = ReviewStore().get(review_id)
    if record is None:
        raise HTTPException(status_code=404, detail="未找到复核单")
    return Response(
        export_json(record),
        media_type="application/json; charset=utf-8",
        headers=_disposition("json", review_id, f"用药互查复核单-{review_id}.json"),
    )


@app.get("/api/reviews/{review_id}/export.md")
def api_export_markdown(review_id: str) -> PlainTextResponse:
    record = ReviewStore().get(review_id)
    if record is None:
        raise HTTPException(status_code=404, detail="未找到复核单")
    return PlainTextResponse(
        export_markdown(record),
        media_type="text/markdown; charset=utf-8",
        headers=_disposition("md", review_id, f"用药互查复核单-{review_id}.md"),
    )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "version": __version__}
