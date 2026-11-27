# ml/app.py
import json
import os
import shutil
import threading
from pathlib import Path
from typing import List, Literal, Optional

import joblib
import pandas as pd
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .features import load_type_mapping, build_features
from . import retraining


# --------------------------------------------------
# 1. Locate the model and type-mapping file
# --------------------------------------------------

# app.py is inside the nested ml folder.
# The model and data folder are in its parent directory.
ML_DIR = Path(__file__).resolve().parents[1]

MODEL_PATH = ML_DIR / "fraud_model.pkl"
MAPPING_PATH = (
    ML_DIR / "data" / "paysim_processed.type_mapping.json"
)

# Retraining (Section 5.5.13): a retrained model waits as a candidate
# until an administrator promotes it; replaced models are archived so
# the previous one can be restored.
CANDIDATE_PATH = ML_DIR / "fraud_model_candidate.pkl"
ARCHIVE_DIR = ML_DIR / "model_archive"
HISTORY_PATH = ML_DIR / "model_history.json"


# --------------------------------------------------
# 2. Load the saved model bundle
# --------------------------------------------------

if not MODEL_PATH.exists():
    raise FileNotFoundError(
        f"Fraud model not found: {MODEL_PATH}"
    )

if not MAPPING_PATH.exists():
    raise FileNotFoundError(
        f"Type mapping not found: {MAPPING_PATH}"
    )

def load_bundle(path):
    """Load a saved model bundle and check that it can be used."""
    loaded = joblib.load(path)

    # The notebook saves the model type as "model_type"; accept "type" too.
    loaded_type = loaded.get("type") or loaded.get("model_type")

    if loaded_type not in ("random_forest", "isolation_forest"):
        raise ValueError(
            f"Unsupported model type: {loaded_type}"
        )

    loaded["type"] = loaded_type
    loaded["threshold"] = float(loaded["threshold"])
    loaded.setdefault("version", retraining.file_version(path))
    loaded.setdefault("trained_at", None)
    loaded.setdefault("training", None)
    loaded.setdefault("comparison", None)
    return loaded


bundle = load_bundle(MODEL_PATH)
candidate = load_bundle(CANDIDATE_PATH) if CANDIDATE_PATH.exists() else None

model = bundle["model"]
feature_order = bundle["features"]
model_type = bundle["type"]
threshold = bundle["threshold"]

# Scoring and model changes never run at the same moment.
lock = threading.Lock()

type_mapping = load_type_mapping(MAPPING_PATH)


# --------------------------------------------------
# 3. Create the FastAPI application
# --------------------------------------------------

app = FastAPI(
    title="Wallet Fraud Detection API",
    description=(
        "Machine-learning service for wallet transaction "
        "fraud detection."
    ),
    version="1.0.0",
)


# --------------------------------------------------
# 4. Validate incoming transactions
# --------------------------------------------------

class Txn(BaseModel):
    type: Literal["TRANSFER", "CASH_OUT"]

    amount: float = Field(gt=0, allow_inf_nan=False)
    oldbalanceOrg: float = Field(ge=0, allow_inf_nan=False)
    newbalanceOrig: float = Field(ge=0, allow_inf_nan=False)
    oldbalanceDest: float = Field(ge=0, allow_inf_nan=False)
    newbalanceDest: float = Field(ge=0, allow_inf_nan=False)


# --------------------------------------------------
# 5. Health-check endpoint
# --------------------------------------------------

@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": model_type,
        "model_version": bundle["version"],
        "threshold": threshold,
        "feature_count": len(feature_order),
    }


# --------------------------------------------------
# 6. Fraud-scoring endpoint
# --------------------------------------------------

@app.post("/score")
def score(t: Txn):
    try:
        # Convert the request into the features used during training.
        payload = (
            t.model_dump()
            if hasattr(t, "model_dump")
            else t.dict()
        )

        values = build_features(
            payload,
            type_mapping,
            feature_order,
        )

        # Preserve the exact feature order and names.
        X = pd.DataFrame(
            [values],
            columns=feature_order,
        )

        with lock:
            current_model = model
            current_type = model_type
            current_threshold = threshold
            current_version = bundle["version"]

        # Random Forest: probability of the fraud class (label 1).
        if current_type == "random_forest":
            classes = list(current_model.classes_)

            if 1 not in classes:
                raise RuntimeError(
                    "The model has no class labelled 1."
                )

            fraud_index = classes.index(1)

            fraud_score = float(
                current_model.predict_proba(X)[0][fraud_index]
            )

            score_is_probability = True

        # Isolation Forest: higher anomaly score means
        # a more anomalous transaction, not a fraud probability.
        else:
            fraud_score = float(
                -current_model.score_samples(X)[0]
            )

            score_is_probability = False

        flagged = fraud_score >= current_threshold

        return {
            "fraud_score": fraud_score,
            "flagged": bool(flagged),
            "model": current_type,
            "model_version": current_version,
            "threshold": current_threshold,
            "score_is_probability": score_is_probability,
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


# --------------------------------------------------
# 7. Model management: retraining from review decisions
# --------------------------------------------------
# These endpoints change which model scores transactions, so they accept
# requests only from this computer, where the application server runs.
# The service itself listens on the loopback address only (Section 5.2.3).

class ReviewedTxn(Txn):
    label: int = Field(ge=0, le=1)


class RetrainRequest(BaseModel):
    examples: List[ReviewedTxn] = Field(default_factory=list)
    live_weight: float = Field(
        default=retraining.DEFAULT_LIVE_WEIGHT, ge=1, le=200
    )
    actor: Optional[str] = None


class ActionRequest(BaseModel):
    actor: Optional[str] = None


def require_local(request: Request):
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(
            status_code=403,
            detail="Model management is available only from this computer",
        )


def describe(b):
    if b is None:
        return None
    return {
        "version": b["version"],
        "type": b["type"],
        "threshold": b["threshold"],
        "trained_at": b.get("trained_at"),
        "training": b.get("training"),
        "comparison": b.get("comparison"),
    }


def read_history():
    if not HISTORY_PATH.exists():
        return []
    try:
        return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def add_history(action, version, actor, details=None):
    # Called with the lock held, so two changes never interleave.
    history = read_history()
    history.append({
        "at": retraining.now(),
        "action": action,
        "version": version,
        "by": actor or "administrator",
        "details": details,
    })
    tmp = HISTORY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(history[-200:], indent=2), encoding="utf-8")
    os.replace(tmp, HISTORY_PATH)


# Replaced models wait in ARCHIVE_DIR as a stack: each file name starts
# with a sequence number, so the most recently replaced model is always
# the one with the highest number, whatever the file times say.
def archive_stack():
    if not ARCHIVE_DIR.exists():
        return []
    files = [p for p in ARCHIVE_DIR.glob("*.pkl") if p.name[:4].isdigit()]
    return sorted(files, key=lambda p: p.name)


def archived_versions():
    return [p.stem.split("_", 1)[1] for p in archive_stack()]


def push_archive(version):
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    stack = archive_stack()
    number = int(stack[-1].name[:4]) + 1 if stack else 1
    shutil.copyfile(MODEL_PATH, ARCHIVE_DIR / f"{number:04d}_{version}.pkl")


def use_as_current(new_bundle):
    global bundle, model, feature_order, model_type, threshold
    bundle = new_bundle
    model = new_bundle["model"]
    feature_order = new_bundle["features"]
    model_type = new_bundle["type"]
    threshold = new_bundle["threshold"]


# Only one retraining runs at a time.
retrain_lock = threading.Lock()


@app.get("/model")
def model_status(request: Request):
    require_local(request)
    with lock:
        return {
            "current": describe(bundle),
            "candidate": describe(candidate),
            "archive": archived_versions()[-10:],
            "history": list(reversed(read_history()))[:20],
        }


@app.post("/model/retrain")
def model_retrain(body: RetrainRequest, request: Request):
    global candidate
    require_local(request)

    if not retrain_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A retraining is already running")
    try:
        with lock:
            current = bundle
        if current["type"] != "random_forest":
            raise HTTPException(
                status_code=409,
                detail="Retraining is available for the Random Forest model only",
            )
        if not retraining.DATA_PATH.exists():
            raise HTTPException(
                status_code=409,
                detail="The processed PaySim data (ml/data/paysim_processed.csv) is missing",
            )

        examples = [
            e.model_dump() if hasattr(e, "model_dump") else e.dict()
            for e in body.examples
        ]

        new_model, comparison, training = retraining.retrain(
            examples, type_mapping, current["model"], body.live_weight
        )

        new_bundle = {
            "model": new_model,
            "features": retraining.FEATURES,
            "type": "random_forest",
            "model_type": "random_forest",
            "threshold": retraining.THRESHOLD,
            "version": retraining.version_tag(len(examples)),
            "trained_at": retraining.now(),
            "training": training,
            "comparison": {**comparison, "against": current["version"]},
        }
        tmp = CANDIDATE_PATH.with_suffix(".tmp")
        joblib.dump(new_bundle, tmp)

        with lock:
            os.replace(tmp, CANDIDATE_PATH)
            candidate = load_bundle(CANDIDATE_PATH)
            add_history("retrained", new_bundle["version"], body.actor, training)
            return {"candidate": describe(candidate)}
    finally:
        retrain_lock.release()


@app.post("/model/promote")
def model_promote(body: ActionRequest, request: Request):
    global candidate
    require_local(request)
    with lock:
        if candidate is None:
            raise HTTPException(status_code=404, detail="There is no candidate model to promote")
        previous = bundle["version"]
        promoted = candidate
        push_archive(previous)
        os.replace(CANDIDATE_PATH, MODEL_PATH)
        use_as_current(promoted)
        candidate = None
        add_history("promoted", promoted["version"], body.actor, {"replaced": previous})
        return {"current": promoted["version"], "replaced": previous}


@app.post("/model/rollback")
def model_rollback(body: ActionRequest, request: Request):
    require_local(request)
    with lock:
        stack = archive_stack()
        if not stack:
            raise HTTPException(status_code=404, detail="There is no earlier model to go back to")
        latest = stack[-1]
        replaced = bundle["version"]
        restored = load_bundle(latest)
        restored["version"] = latest.stem.split("_", 1)[1]
        # The model being replaced is kept aside, so it is never lost,
        # but it is not put back on the stack.
        rejected = ARCHIVE_DIR / "rolled_back"
        rejected.mkdir(exist_ok=True)
        shutil.copyfile(MODEL_PATH, rejected / f"{replaced}.pkl")
        os.replace(latest, MODEL_PATH)
        use_as_current(restored)
        add_history("rolled back", restored["version"], body.actor, {"replaced": replaced})
        return {"current": restored["version"], "replaced": replaced}


@app.delete("/model/candidate")
def model_discard(request: Request, actor: Optional[str] = None):
    global candidate
    require_local(request)
    with lock:
        if candidate is None:
            raise HTTPException(status_code=404, detail="There is no candidate model")
        version = candidate["version"]
        CANDIDATE_PATH.unlink(missing_ok=True)
        candidate = None
        add_history("discarded", version, actor)
        return {"discarded": version}
