"""
Modern Cardiometabolic / Diabetes Risk Pipeline (CDC NHANES 2021-2023 Cycle).

Downloads the official public CDC NHANES 2021-2023 SAS Transport (.XPT) files
directly from https://wwwn.cdc.gov/Nchs/Nhanes/2021-2022/ (no login, no DUA).
Refuses to fabricate synthetic data if CDC download is unavailable.

Predicts elevated cardiometabolic / diabetes risk defined from real measured
clinical criteria:
    HbA1c >= 6.5% OR fasting plasma glucose >= 126 mg/dL OR physician-diagnosed diabetes.

NOTE: HbA1c and glucose are used ONLY to construct the outcome label (ground truth)
and are strictly EXCLUDED from model input features to prevent target leakage!
Input features use non-invasive / routine clinic measurements:
    age, gender, BMI, waist circumference, systolic BP, diastolic BP, resting pulse.

Usage (local or Google Colab):
    pip install scikit-learn pandas numpy joblib httpx xgboost lightgbm shap
    python risk-service/training/train_nhanes_cardiometabolic.py
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    f1_score,
    roc_auc_score,
)
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

SCRIPT_DIR = Path(__file__).resolve().parent
RISK_SERVICE_DIR = SCRIPT_DIR.parent
RAW_DIR = RISK_SERVICE_DIR / "data" / "nhanes" / "raw"
MODELS_DIR = RISK_SERVICE_DIR / "models"
EVAL_DIR = RISK_SERVICE_DIR / "evaluation"

# Official CDC NHANES August 2021 - August 2023 (Cycle L) public data files
NHANES_BASE = "https://wwwn.cdc.gov/Nchs/Data/Nhanes/Public/2021/DataFiles"
NHANES_FILES = {
    "DEMO_L.XPT": f"{NHANES_BASE}/DEMO_L.xpt",  # Demographics (age, gender)
    "BMX_L.XPT": f"{NHANES_BASE}/BMX_L.xpt",    # Body measures (BMI, waist)
    "BPXO_L.XPT": f"{NHANES_BASE}/BPXO_L.xpt",  # Oscillometric BP & pulse
    "GHB_L.XPT": f"{NHANES_BASE}/GHB_L.xpt",    # Glycohemoglobin (HbA1c - label only)
    "GLU_L.XPT": f"{NHANES_BASE}/GLU_L.xpt",    # Fasting glucose (label only)
    "DIQ_L.XPT": f"{NHANES_BASE}/DIQ_L.xpt",    # Diabetes questionnaire (label only)
}

INPUT_FEATURES = [
    "age",
    "is_female",
    "bmi",
    "waist_cm",
    "systolic_bp",
    "diastolic_bp",
    "pulse_bpm",
]


def _download_if_missing() -> None:
    import httpx

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    for local_name, url in NHANES_FILES.items():
        dest = RAW_DIR / local_name
        if dest.exists() and dest.stat().st_size > 10_000:
            continue
        print(f"Downloading {local_name} from CDC NHANES...")
        resp = httpx.get(url, follow_redirects=True, timeout=60.0)
        if resp.status_code != 200:
            raise RuntimeError(
                f"Failed to download {url} (HTTP {resp.status_code}). "
                "Verify CDC NHANES URL at https://wwwn.cdc.gov/nchs/nhanes/continuousnhanes/default.aspx?Cycle=2021-2023. "
                "No synthetic data will be fabricated."
            )
        dest.write_bytes(resp.content)
        print(f"  Saved {dest.name} ({len(resp.content) / 1024:.1f} KB)")


def _load_merged_cohort() -> pd.DataFrame:
    demo = pd.read_sas(RAW_DIR / "DEMO_L.XPT")[["SEQN", "RIDAGEYR", "RIAGENDR"]]
    bmx = pd.read_sas(RAW_DIR / "BMX_L.XPT")[["SEQN", "BMXBMI", "BMXWAIST"]]
    bpx = pd.read_sas(RAW_DIR / "BPXO_L.XPT")[
        ["SEQN", "BPXOSY1", "BPXOSY2", "BPXODI1", "BPXODI2", "BPXOPLS1"]
    ]
    ghb = pd.read_sas(RAW_DIR / "GHB_L.XPT")[["SEQN", "LBXGH"]]
    glu = pd.read_sas(RAW_DIR / "GLU_L.XPT")[["SEQN", "LBXGLU"]]
    diq = pd.read_sas(RAW_DIR / "DIQ_L.XPT")[["SEQN", "DIQ010"]]

    df = demo.merge(bmx, on="SEQN", how="left")
    df = df.merge(bpx, on="SEQN", how="left")
    df = df.merge(ghb, on="SEQN", how="left")
    df = df.merge(glu, on="SEQN", how="left")
    df = df.merge(diq, on="SEQN", how="left")

    # Adults only (>= 18 years) with at least one real diabetes ground-truth marker
    df = df[df["RIDAGEYR"] >= 18].copy()
    has_label = df["LBXGH"].notna() | df["LBXGLU"].notna() | df["DIQ010"].isin([1, 2])
    df = df[has_label].copy()

    # Label: Diabetes / elevated glycemic risk (HbA1c >= 6.5% OR FPG >= 126 OR diagnosed)
    df["target"] = (
        (df["LBXGH"] >= 6.5) | (df["LBXGLU"] >= 126.0) | (df["DIQ010"] == 1)
    ).astype(int)

    # Non-invasive clinical input features (NO HbA1c / glucose leakage!)
    df["age"] = df["RIDAGEYR"]
    df["is_female"] = (df["RIAGENDR"] == 2).astype(int)
    df["bmi"] = df["BMXBMI"]
    df["waist_cm"] = df["BMXWAIST"]
    df["systolic_bp"] = df[["BPXOSY1", "BPXOSY2"]].mean(axis=1)
    df["diastolic_bp"] = df[["BPXODI1", "BPXODI2"]].mean(axis=1)
    df["pulse_bpm"] = df["BPXOPLS1"]

    return df


def _build_models() -> Dict[str, Any]:
    models: Dict[str, Any] = {
        "logistic_regression": Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                ("clf", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=42)),
            ]
        ),
        "random_forest": Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "clf",
                    RandomForestClassifier(
                        n_estimators=300,
                        max_depth=10,
                        min_samples_leaf=15,
                        class_weight="balanced_subsample",
                        n_jobs=-1,
                        random_state=42,
                    ),
                ),
            ]
        ),
        "hist_gradient_boosting": HistGradientBoostingClassifier(
            max_depth=5, learning_rate=0.05, max_iter=250, random_state=42
        ),
    }

    try:
        from xgboost import XGBClassifier  # type: ignore

        models["xgboost"] = XGBClassifier(
            n_estimators=300,
            max_depth=4,
            learning_rate=0.04,
            subsample=0.85,
            colsample_bytree=0.85,
            eval_metric="logloss",
            random_state=42,
        )
    except ImportError:
        pass

    try:
        from lightgbm import LGBMClassifier  # type: ignore

        models["lightgbm"] = LGBMClassifier(
            n_estimators=300,
            num_leaves=23,
            learning_rate=0.04,
            class_weight="balanced",
            random_state=42,
            verbose=-1,
        )
    except ImportError:
        pass

    return models


def main() -> None:
    _download_if_missing()
    df = _load_merged_cohort()

    X = df[INPUT_FEATURES]
    y = df["target"].values
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, stratify=y, random_state=42
    )

    print(
        f"NHANES 2021-2023 adult cohort: {len(df):,} participants | "
        f"Positive rate: {y.mean():.4f} | Train: {len(X_train):,} | Test: {len(X_test):,}"
    )

    benchmark: Dict[str, Dict[str, float]] = {}
    fitted: Dict[str, Any] = {}
    best_name, best_auc = "", -1.0

    for name, model in _build_models().items():
        model.fit(X_train, y_train)
        probs = model.predict_proba(X_test)[:, 1]
        metrics = {
            "roc_auc": round(float(roc_auc_score(y_test, probs)), 4),
            "pr_auc": round(float(average_precision_score(y_test, probs)), 4),
            "brier_score": round(float(brier_score_loss(y_test, probs)), 4),
            "f1_at_0_5": round(float(f1_score(y_test, (probs >= 0.5).astype(int), zero_division=0)), 4),
        }
        benchmark[name] = metrics
        fitted[name] = model
        print(f"  {name}: ROC-AUC={metrics['roc_auc']} PR-AUC={metrics['pr_auc']} Brier={metrics['brier_score']}")
        if metrics["roc_auc"] > best_auc:
            best_auc = metrics["roc_auc"]
            best_name = name

    calibrated = CalibratedClassifierCV(fitted[best_name], method="sigmoid", cv=3)
    calibrated.fit(X_train, y_train)
    cal_probs = calibrated.predict_proba(X_test)[:, 1]
    cal_metrics = {
        "roc_auc": round(float(roc_auc_score(y_test, cal_probs)), 4),
        "pr_auc": round(float(average_precision_score(y_test, cal_probs)), 4),
        "brier_score": round(float(brier_score_loss(y_test, cal_probs)), 4),
    }

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    EVAL_DIR.mkdir(parents=True, exist_ok=True)

    artifact = MODELS_DIR / "nhanes_2021_2023_cardiometabolic.joblib"
    joblib.dump(
        {
            "model": calibrated,
            "base_model_name": best_name,
            "feature_names": INPUT_FEATURES,
            "dataset": "CDC NHANES 2021-2023 (Cycle L)",
            "model_version": "cardiometabolic-nhanes-v1.0",
            "trained_at": datetime.now(timezone.utc).isoformat(),
        },
        artifact,
    )

    card = {
        "model_key": "cardiometabolic-nhanes-2021-2023",
        "model_version": "v1.0",
        "dataset": "CDC NHANES 2021-2023 (Cycle L, official public survey)",
        "source_url": "https://wwwn.cdc.gov/nchs/nhanes/continuousnhanes/default.aspx?Cycle=2021-2023",
        "cohort_size": int(len(df)),
        "positive_rate": round(float(y.mean()), 4),
        "input_features": INPUT_FEATURES,
        "leakage_control": "HbA1c (LBXGH) and fasting glucose (LBXGLU) used ONLY for outcome labeling, excluded from input features.",
        "selected_model": best_name,
        "benchmark": benchmark,
        "calibrated_metrics": cal_metrics,
        "limitations": (
            "Cross-sectional US population survey screening model. "
            "Advisory screening decision-support only; not a clinical diagnosis."
        ),
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }
    card_path = EVAL_DIR / "nhanes_2021_2023_metrics.json"
    with open(card_path, "w", encoding="utf-8") as f:
        json.dump(card, f, indent=2)

    print(f"\nSaved NHANES model -> {artifact}")
    print(f"Saved model card   -> {card_path}")


if __name__ == "__main__":
    main()
