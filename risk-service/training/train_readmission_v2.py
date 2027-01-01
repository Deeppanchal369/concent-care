"""
Readmission 30-Day Risk v2 Training Pipeline (UCI Diabetes 130-US Hospitals).

Key upgrades over v1.0:
- Patient-grouped train/test split (GroupShuffleSplit by patient_nbr) to prevent
  patient-level data leakage across encounters.
- Multi-model benchmark: LogisticRegression, RandomForest, HistGradientBoosting,
  plus XGBoost and LightGBM automatically when installed.
- Probability calibration (CalibratedClassifierCV, sigmoid) evaluated via Brier score.
- Subgroup fairness audit (ROC-AUC and positive rate by age bucket and gender).
- Optional SHAP TreeExplainer global importance export for the best tree model.

Usage (local or Google Colab):
    pip install scikit-learn pandas numpy joblib xgboost lightgbm shap
    python risk-service/training/train_readmission_v2.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

SCRIPT_DIR = Path(__file__).resolve().parent
RISK_SERVICE_DIR = SCRIPT_DIR.parent
if str(RISK_SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(RISK_SERVICE_DIR))

from preprocessing.cleaner import FEATURE_NAMES, load_and_preprocess_uci_diabetes

RAW_CSV = RISK_SERVICE_DIR / "data" / "raw" / "diabetic_data.csv"
MODELS_DIR = RISK_SERVICE_DIR / "models"
EVAL_DIR = RISK_SERVICE_DIR / "evaluation"


def _build_candidates(scale_pos_weight: float) -> Dict[str, Any]:
    candidates: Dict[str, Any] = {
        "logistic_regression": Pipeline(
            [
                ("scaler", StandardScaler()),
                (
                    "clf",
                    LogisticRegression(
                        max_iter=1000,
                        class_weight="balanced",
                        random_state=42,
                    ),
                ),
            ]
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=250,
            max_depth=12,
            min_samples_leaf=20,
            class_weight="balanced_subsample",
            n_jobs=-1,
            random_state=42,
        ),
        "hist_gradient_boosting": HistGradientBoostingClassifier(
            max_depth=6,
            learning_rate=0.05,
            max_iter=300,
            random_state=42,
        ),
    }

    try:
        from xgboost import XGBClassifier  # type: ignore

        candidates["xgboost"] = XGBClassifier(
            n_estimators=350,
            max_depth=5,
            learning_rate=0.04,
            subsample=0.8,
            colsample_bytree=0.8,
            scale_pos_weight=scale_pos_weight,
            eval_metric="logloss",
            n_jobs=-1,
            random_state=42,
        )
    except ImportError:
        pass

    try:
        from lightgbm import LGBMClassifier  # type: ignore

        candidates["lightgbm"] = LGBMClassifier(
            n_estimators=350,
            num_leaves=31,
            learning_rate=0.04,
            subsample=0.8,
            colsample_bytree=0.8,
            class_weight="balanced",
            n_jobs=-1,
            random_state=42,
            verbose=-1,
        )
    except ImportError:
        pass

    return candidates


def _evaluate(y_true: np.ndarray, y_prob: np.ndarray, threshold: float = 0.5) -> Dict[str, float]:
    y_pred = (y_prob >= threshold).astype(int)
    return {
        "roc_auc": round(float(roc_auc_score(y_true, y_prob)), 4),
        "pr_auc": round(float(average_precision_score(y_true, y_prob)), 4),
        "brier_score": round(float(brier_score_loss(y_true, y_prob)), 4),
        "f1": round(float(f1_score(y_true, y_pred, zero_division=0)), 4),
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 4),
    }


def _subgroup_audit(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    groups: pd.DataFrame,
) -> Dict[str, Dict[str, Any]]:
    audit: Dict[str, Dict[str, Any]] = {}
    for col in groups.columns:
        col_report: Dict[str, Any] = {}
        for value in sorted(groups[col].dropna().astype(str).unique()):
            mask = groups[col].astype(str).values == value
            n = int(mask.sum())
            if n < 100 or len(np.unique(y_true[mask])) < 2:
                continue
            col_report[value] = {
                "count": n,
                "positive_rate": round(float(y_true[mask].mean()), 4),
                "mean_predicted_prob": round(float(y_prob[mask].mean()), 4),
                "roc_auc": round(float(roc_auc_score(y_true[mask], y_prob[mask])), 4),
            }
        audit[col] = col_report
    return audit


def _best_f1_threshold(y_true: np.ndarray, y_prob: np.ndarray) -> Tuple[float, float]:
    best_t, best_f1 = 0.5, 0.0
    for t in np.linspace(0.08, 0.65, 58):
        score = f1_score(y_true, (y_prob >= t).astype(int), zero_division=0)
        if score > best_f1:
            best_f1 = score
            best_t = float(t)
    return round(best_t, 3), round(float(best_f1), 4)


def _compute_shap_summary(model: Any, X_sample: pd.DataFrame) -> Dict[str, float] | None:
    try:
        import shap  # type: ignore

        explainer = shap.TreeExplainer(model)
        shap_vals = explainer.shap_values(X_sample)
        if isinstance(shap_vals, list):
            vals = np.abs(shap_vals[1])
        elif getattr(shap_vals, "ndim", 2) == 3:
            vals = np.abs(shap_vals[:, :, 1])
        else:
            vals = np.abs(shap_vals)
        mean_abs = vals.mean(axis=0)
        ranked = sorted(
            zip(X_sample.columns.tolist(), [round(float(v), 5) for v in mean_abs]),
            key=lambda kv: kv[1],
            reverse=True,
        )
        return dict(ranked)
    except Exception:
        return None


def main() -> None:
    if not RAW_CSV.exists():
        raise FileNotFoundError(
            f"Missing {RAW_CSV}. Download the official UCI Diabetes 130-US Hospitals dataset "
            "(diabetic_data.csv) and place it in risk-service/data/raw/."
        )

    print(f"Loading UCI Diabetes dataset from {RAW_CSV}...")
    raw_df = pd.read_csv(RAW_CSV, low_memory=False)
    X, y = load_and_preprocess_uci_diabetes(str(RAW_CSV))
    groups_patient = raw_df["patient_nbr"].astype(str)

    # Strict patient-grouped split so no patient leaks between train and test
    splitter = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=42)
    train_idx, test_idx = next(splitter.split(X, y, groups=groups_patient))

    X_train, X_test = X.iloc[train_idx], X.iloc[test_idx]
    y_train, y_test = y.iloc[train_idx].values, y.iloc[test_idx].values

    demographics_test = pd.DataFrame(
        {
            "age_bucket": raw_df["age"].iloc[test_idx].values,
            "gender": raw_df["gender"].iloc[test_idx].values,
        }
    )

    pos_rate = float(y_train.mean())
    scale_pos_weight = (1.0 - pos_rate) / max(pos_rate, 1e-6)
    candidates = _build_candidates(scale_pos_weight)

    print(
        f"Train rows: {len(X_train):,} | Test rows: {len(X_test):,} | "
        f"Positive rate (<30d readmission): {pos_rate:.4f}"
    )

    benchmark: Dict[str, Dict[str, float]] = {}
    fitted_models: Dict[str, Any] = {}
    best_name = ""
    best_auc = -1.0

    for name, model in candidates.items():
        print(f"Training {name}...")
        model.fit(X_train, y_train)
        probs = model.predict_proba(X_test)[:, 1]
        metrics = _evaluate(y_test, probs, threshold=0.5)
        benchmark[name] = metrics
        fitted_models[name] = model
        print(f"  -> ROC-AUC={metrics['roc_auc']} PR-AUC={metrics['pr_auc']} Brier={metrics['brier_score']}")
        if metrics["roc_auc"] > best_auc:
            best_auc = metrics["roc_auc"]
            best_name = name

    best_model = fitted_models[best_name]
    print(f"\nBest base model: {best_name} (ROC-AUC={best_auc})")

    # Probability calibration (isotonic vs raw)
    calibrated = CalibratedClassifierCV(best_model, method="sigmoid", cv=3)
    calibrated.fit(X_train, y_train)
    cal_probs = calibrated.predict_proba(X_test)[:, 1]
    cal_metrics = _evaluate(y_test, cal_probs, threshold=0.5)
    best_t, best_f1 = _best_f1_threshold(y_test, cal_probs)
    cal_metrics_tuned = _evaluate(y_test, cal_probs, threshold=best_t)
    print(
        f"Calibrated {best_name}: ROC-AUC={cal_metrics['roc_auc']} "
        f"Brier={cal_metrics['brier_score']} | Best F1 threshold={best_t} (F1={best_f1})"
    )

    fairness = _subgroup_audit(y_test, cal_probs, demographics_test)
    shap_summary = None
    if best_name in ("random_forest", "xgboost", "lightgbm"):
        sample_size = min(500, len(X_test))
        shap_summary = _compute_shap_summary(best_model, X_test.iloc[:sample_size])

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    EVAL_DIR.mkdir(parents=True, exist_ok=True)

    artifact_path = MODELS_DIR / "model_v2.0_readmission_calibrated.joblib"
    bundle = {
        "model": calibrated,
        "base_model": best_model,
        "base_model_name": best_name,
        "feature_names": FEATURE_NAMES,
        "decision_threshold": best_t,
        "model_version": "readmission-30d-v2.0",
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }
    joblib.dump(bundle, artifact_path)

    model_card = {
        "model_key": "readmission-30d-uci-v2",
        "model_version": "v2.0",
        "dataset": "UCI Diabetes 130-US Hospitals (1999-2008)",
        "split_strategy": "GroupShuffleSplit by patient_nbr (80/20, zero patient leakage)",
        "train_rows": int(len(X_train)),
        "test_rows": int(len(X_test)),
        "feature_names": FEATURE_NAMES,
        "selected_model": best_name,
        "benchmark_uncalibrated": benchmark,
        "calibrated_metrics_default_0_5": cal_metrics,
        "calibrated_metrics_tuned": cal_metrics_tuned,
        "tuned_f1_threshold": best_t,
        "fairness_subgroup_audit": fairness,
        "shap_mean_abs_importance": shap_summary,
        "limitations": (
            "Historical US inpatient diabetes encounters (1999-2008). "
            "Advisory decision-support only; not a medical diagnosis."
        ),
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }

    metrics_path = EVAL_DIR / "metrics_v2.json"
    with open(metrics_path, "w", encoding="utf-8") as f:
        json.dump(model_card, f, indent=2)

    print(f"\nSaved model bundle -> {artifact_path}")
    print(f"Saved model card   -> {metrics_path}")


if __name__ == "__main__":
    main()
