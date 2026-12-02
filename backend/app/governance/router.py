"""Read the offline evaluation artifact for the demo governance page."""

import json

from fastapi import APIRouter, Depends, HTTPException

from app.cards.auth import demo_identity
from app.config import project_path

router = APIRouter(prefix="/governance", dependencies=[Depends(demo_identity)])
METRICS_PATH = project_path("eval/out/metrics.json")


@router.get("/metrics")
def metrics():
    try:
        result = json.loads(METRICS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise HTTPException(503, "Evaluation metrics are unavailable") from error
    if not isinstance(result, dict):
        raise HTTPException(503, "Evaluation metrics are unavailable")
    return result
