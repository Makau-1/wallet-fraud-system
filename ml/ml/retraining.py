# ml/retraining.py
# Retraining the fraud model from administrators' review decisions.
#
# A retrained model is a candidate. It is trained on the same PaySim
# training split, with the same parameters and seed, as the model in
# model_comparison.ipynb, plus the transactions that administrators have
# confirmed as fraud or dismissed. The candidate and the current model are
# then evaluated on the same held-out test set at about 1% fraud, so an
# administrator can compare them before deciding whether to promote the
# candidate. Nothing here replaces the current model by itself.

import hashlib
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
)
from sklearn.model_selection import train_test_split

from .features import build_features

ML_DIR = Path(__file__).resolve().parents[1]
DATA_PATH = ML_DIR / "data" / "paysim_processed.csv"

FEATURES = [
    "amount",
    "oldbalanceOrg",
    "newbalanceOrig",
    "oldbalanceDest",
    "newbalanceDest",
    "type_encoded",
    "balance_discrepancy",
]
LABEL = "isFraud"
THRESHOLD = 0.5

# The parameters of the Random Forest selected in Chapter Five.
RF_PARAMS = dict(
    n_estimators=200,
    max_depth=12,
    class_weight="balanced",
    random_state=42,
    n_jobs=-1,
)

# Reviewed transactions are few compared with the 39,422 PaySim training
# records, so each one counts as this many PaySim records.
DEFAULT_LIVE_WEIGHT = 20.0

# Live decisions are held back for a second comparison only when there
# are at least this many of each class.
MIN_PER_CLASS_FOR_HOLDOUT = 5


def load_split():
    """The notebook's stratified 80/20 split with random_state 42."""
    df = pd.read_csv(DATA_PATH)
    X, y = df[FEATURES], df[LABEL]
    return train_test_split(X, y, test_size=0.2, random_state=42, stratify=y)


def make_realistic_test(X_test, y_test, fraud_rate=0.01, seed=42):
    """The notebook's test set: every legitimate test record plus enough
    fraudulent ones for about 1% fraud (Section 5.4.1)."""
    legit_idx = y_test[y_test == 0].index
    fraud_idx_all = y_test[y_test == 1].index
    n_fraud = max(1, int(len(legit_idx) * fraud_rate / (1 - fraud_rate)))
    fraud_idx = (
        y_test.loc[fraud_idx_all]
        .sample(n=min(n_fraud, len(fraud_idx_all)), random_state=seed)
        .index
    )
    selected = legit_idx.union(fraud_idx)
    return X_test.loc[selected], y_test.loc[selected]


def evaluate(model, X, y, threshold=THRESHOLD):
    """Precision, recall, F1 and PR-AUC, with the confusion matrix."""
    if len(X) == 0:
        return None
    fraud_index = list(model.classes_).index(1)
    scores = model.predict_proba(X)[:, fraud_index]
    predicted = (scores >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, predicted, labels=[0, 1]).ravel()
    both_classes = len(set(int(v) for v in y)) == 2
    return {
        "records": int(len(y)),
        "fraud": int(np.sum(y)),
        "precision": round(float(precision_score(y, predicted, zero_division=0)), 4),
        "recall": round(float(recall_score(y, predicted, zero_division=0)), 4),
        "f1": round(float(f1_score(y, predicted, zero_division=0)), 4),
        "pr_auc": (
            round(float(average_precision_score(y, scores)), 4)
            if both_classes else None
        ),
        "tp": int(tp),
        "fp": int(fp),
        "fn": int(fn),
        "tn": int(tn),
    }


def examples_to_frame(examples, type_mapping):
    """Reviewed transactions sent by the website, rebuilt into the model's
    features with the shared features.py, so they are computed exactly as
    the training data and live scoring compute them."""
    rows, labels, skipped = [], [], 0
    for example in examples:
        try:
            rows.append(build_features(example, type_mapping, FEATURES))
            labels.append(1 if int(example["label"]) == 1 else 0)
        except (ValueError, KeyError, TypeError):
            skipped += 1
    return (
        pd.DataFrame(rows, columns=FEATURES),
        pd.Series(labels, dtype=int),
        skipped,
    )


def retrain(examples, type_mapping, current_model, live_weight=DEFAULT_LIVE_WEIGHT):
    """Train a candidate on PaySim plus the reviewed transactions and
    compare it with the current model on the same test data."""
    X_train, X_test, y_train, y_test = load_split()
    X_live, y_live, skipped = examples_to_frame(examples, type_mapping)
    fraud_labels = int(y_live.sum())
    legit_labels = int((y_live == 0).sum())

    # Hold back 30% of the reviewed transactions so the two models can
    # also be compared on the wallet's own decisions, when there are
    # enough of each class to do so.
    X_hold = y_hold = None
    if fraud_labels >= MIN_PER_CLASS_FOR_HOLDOUT and legit_labels >= MIN_PER_CLASS_FOR_HOLDOUT:
        X_live, X_hold, y_live, y_hold = train_test_split(
            X_live, y_live, test_size=0.3, random_state=42, stratify=y_live
        )

    X_all = pd.concat([X_train, X_live], ignore_index=True)
    y_all = pd.concat([y_train, y_live], ignore_index=True)
    weights = np.concatenate([
        np.ones(len(X_train)),
        np.full(len(X_live), float(live_weight)),
    ])

    candidate = RandomForestClassifier(**RF_PARAMS)
    candidate.fit(X_all, y_all, sample_weight=weights)

    X_real, y_real = make_realistic_test(X_test, y_test)
    comparison = {
        "paysim_test": {
            "candidate": evaluate(candidate, X_real, y_real),
            "current": evaluate(current_model, X_real, y_real),
        },
        "reviewed_holdout": None,
    }
    if X_hold is not None:
        comparison["reviewed_holdout"] = {
            "candidate": evaluate(candidate, X_hold, y_hold),
            "current": evaluate(current_model, X_hold, y_hold),
        }

    training = {
        "paysim_records": int(len(X_train)),
        "reviewed_used_for_training": int(len(X_live)),
        "reviewed_held_back": int(0 if X_hold is None else len(X_hold)),
        "reviewed_fraud": fraud_labels,
        "reviewed_legitimate": legit_labels,
        "skipped": int(skipped),
        "live_weight": float(live_weight),
    }
    return candidate, comparison, training


def version_tag(reviewed_count):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"rf-{stamp}-{reviewed_count}rev"


def file_version(path):
    """A stable name for a model file saved without one, such as the
    model exported by the notebook."""
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:8]
    return f"rf-original-{digest}"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
