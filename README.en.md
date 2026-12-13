# 用药互查

规则库驱动，不做诊断只做核查. This repository is an independent task tool for the "医疗/健康" domain, not a generic chat wrapper.

## Stage

Stage A: original repository skeleton. The runtime model path is not implemented yet. The CLI and Web entry points currently validate input, summarize deterministic facts, and emit a `model_pending` draft only. Stage B will add the real model call, confirmation, persistence, and export.

## Core model task

> 结合用药清单判读已命中相互作用的需复核点并组织药师核查事项

Formal artifact: 用药互查复核单

The model performs semantic judgement, evidence selection, attribution, routing, or generation. Amounts, ratios, thresholds, and eligibility are computed by code first and cannot be rewritten by the model. Missing model configuration, timeouts, invalid output, and unknown references keep an explicit failure state; they never fabricate success.

## Quick start

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
python -m drug_interaction intake --input examples/drug-interaction-case.json --out draft.json
uvicorn drug_interaction.iface.web:app --reload
```

## Author

Seraphina Quinn · GitHub @wuSeraphina Quinn105-jpg · MarlysVervaeke@outlook.com
