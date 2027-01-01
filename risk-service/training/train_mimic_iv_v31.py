"""
MIMIC-IV v3.1 (2008-2022) Authorized Training Pipeline.

Trains two clinical risk models ONLY when authorized PhysioNet DUA files are
present locally in risk-service/data/mimic/raw/:
  1. 30-Day Unplanned Hospital Readmission
  2. In-Hospital Mortality

STRICT DATA GOVERNANCE:
- NEVER fabricates synthetic patient data.
- Enforces patient-level GroupShuffleSplit by `subject_id` to prevent leakage.
- Requires official PhysioNet credentialing (CITI training + Data Use Agreement).

Required files in risk-service/data/mimic/raw/:
  - patients.csv.gz (or .csv)
  - admissions.csv.gz (or .csv)
  - diagnoses_icd.csv.gz (or .csv)
  - icustays.csv.gz (or .csv)  [optional, adds ICU exposure feature]

Usage once authorized files are downloaded:
    python risk-service/training/train_mimic_iv_v31.py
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
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

SCRIPT_DIR = Path(__file__).resolve().parent
RISK_SERVICE_DIR = SCRIPT_DIR.parent
MIMIC_RAW = RISK_SERVICE_DIR / "data" / "mimic" / "raw"
MODELS_DIR = RISK_SERVICE_DIR / "models"
EVAL_DIR = RISK_SERVICE_DIR / "evaluation"

REQUIRED = ["patients", "admissions", "diagnoses_icd"]


def _resolve_file(stem: str) -> Path | None:
    for ext in (".csv.gz", ".csv"):
        p = MIMIC_RAW / f"{stem}{ext}"
        if p.exists():
            return p
    return None


def _check_access() -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    missing = []
    for stem in REQUIRED:
        p = _resolve_file(stem)
        if p is None:
            missing.append(stem)
        else:
            found[stem] = p

    if missing:
        print("=" * 72)
        print("MIMIC-IV v3.1 CREDENTIALED DATA REQUIRED (NOT FOUND LOCALLY)")
        print("=" * 72)
        print(f"Missing files in {MIMIC_RAW}: {', '.join(missing)}")
        print("\nHow to obtain authorized access legally for free:")
        print("  1. Create an account at https://physionet.org/")
        print("  2. Complete the CITI 'Data or Specimens Only Research' training.")
        print("  3. Sign the PhysioNet Credentialed Health Data Use Agreement (DUA).")
        print("  4. Download MIMIC-IV v3.1 hosp/ files from:")
        print("     https://physionet.org/content/mimiciv/3.1/")
        print(f"  5. Place {', '.join(s + '.csv.gz' for s in REQUIRED)} into:")
        print(f"     {MIMIC_RAW}")
        print("\nExiting cleanly without fabricating synthetic patient data.")
        raise SystemExit(2)

    return found


def _build_cohort(paths: Dict[str, Path]) -> pd.DataFrame:
    patients = pd.read_csv(paths["patients"])[["subject_id", "gender", "anchor_age"]]
    admissions = pd.read_csv(paths["admissions"])[
        ["subject_id", "hadm_id", "admittime", "dischtime", "admission_type", "hospital_expire_flag"]
    ]
    diagnoses = pd.read_csv(paths["diagnoses_icd"])[["hadm_id", "icd_code"]]

    admissions["admittime"] = pd.to_datetime(admissions["admittime"], errors="coerce")
    admissions["dischtime"] = pd.to_datetime(admissions["dischtime"], errors="coerce")
    admissions = admissions.sort_values(["subject_id", "admittime"]).reset_index(drop=True)

    # Next admission time per patient for 30-day readmission target
    admissions["next_admittime"] = admissions.groupby("subject_id")["admittime"].shift(-1)
    gap_days = (admissions["next_admittime"] - admissions["dischtime"]).dt.total_seconds() / 86400.0
    admissions["readmit_30d"] = ((gap_days >= 0) & (gap_days <= 30)).astype(int)

    # Length of stay and prior admission history (strictly prior — no leakage!)
    admissions["los_days"] = (
        (admissions["dischtime"] - admissions["admittime"]).dt.total_seconds() / 86400.0
    ).clip(lower=0.0)
    admissions["prior_admissions"] = admissions.groupby("subject_id").cumcount()
    admissions["is_emergency"] = admissions["admission_type"].astype(str).str.contains("EMER|URGENT", case=False).astype(int)

    # Diagnosis count per admission
    diag_counts = diagnoses.groupby("hadm_id").size().rename("num_diagnoses")
    df = admissions.merge(patients, on="subject_id", how="left").merge(diag_counts, on="hadm_id", how="left")
    df["num_diagnoses"] = df["num_diagnoses"].fillna(0).astype(int)
    df["is_female"] = (df["gender"] == "F").astype(int)

    # Optional ICU exposure feature
    icu_path = _resolve_file("icustays")
    if icu_path is not None:
        icu = pd.read_csv(icu_path)[["hadm_id"]].drop_duplicates()
        icu["had_icu_stay"] = 1
        df = df.merge(icu, on="hadm_id", how="left")
        df["had_icu_stay"] = df["had_icu_stay"].fillna(0).astype(int)
    else:
        df["had_icu_stay"] = 0

    return df


def _train_task(df: pd.DataFrame, target_col: str, feature_cols: list[str], task_key: str) -> Dict[str, Any]:
    sub = df.dropna(subset=[target_col] + feature_cols).copy()
    if target_col == "readmit_30d":
        # Exclude in-hospital deaths from readmission denominator
        sub = sub[sub["hospital_expire_flag"] == 0].copy()

    X = sub[feature_cols]
    y = sub[target_col].astype(int).values
    groups = sub["subject_id"].values

    splitter = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=42)
    train_idx, test_idx = next(splitter.split(X, y, groups=groups))
    X_train, X_test = X.iloc[train_idx], X.iloc[test_idx]
    y_train, y_test = y[train_idx], y[test_idx]

    candidates: Dict[str, Any] = {
        "logistic_regression": Pipeline(
            [
                ("scaler", StandardScaler()),
                ("clf", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=42)),
            ]
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=250, max_depth=12, min_samples_leaf=20, n_jobs=-1, random_state=42
        ),
        "hist_gradient_boosting": HistGradientBoostingClassifier(
            max_depth=6, learning_rate=0.05, max_iter=300, random_state=42
        ),
    }

    try:
        from lightgbm import LGBMClassifier  # type: ignore

        candidates["lightgbm"] = LGBMClassifier(
            n_estimators=350, num_leaves=31, learning_rate=0.04, n_jobs=-1, random_state=42, verbose=-1
        )
    except ImportError:
        pass

    benchmark = {}
    fitted = {}
    best_name, best_auc = "", -1.0

    for name, model in candidates.items():
        model.fit(X_train, y_train)
        probs = model.predict_proba(X_test)[:, 1]
        metrics = {
            "roc_auc": round(float(roc_auc_score(y_test, probs)), 4),
            "pr_auc": round(float(average_precision_score(y_test, probs)), 4),
            "brier_score": round(float(brier_score_loss(y_test, probs)), 4),
        }
        benchmark[name] = metrics
        fitted[name] = model
        if metrics["roc_auc"] > best_auc:
            best_auc = metrics["roc_auc"]
            best_name = name

    calibrated = CalibratedClassifierCV(fitted[best_name], method="sigmoid", cv=3)
    calibrated.fit(X_train, y_train)
    cal_probs = calibrated.predict_proba(X_test)[:, 1]

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = MODELS_DIR / f"mimic_iv_v31_{task_key}.joblib"
    joblib.dump(
        {
            "model": calibrated,
            "base_model_name": best_name,
            "feature_names": feature_cols,
            "dataset": "MIMIC-IV v3.1 (2008-2022)",
            "model_version": f"{task_key}-mimic4-v1.0",
            "trained_at": datetime.now(timezone.utc).isoformat(),
        },
        out_path,
    )

    return {
        "task": task_key,
        "cohort_size": int(len(sub)),
        "positive_rate": round(float(y.mean()), 4),
        "selected_model": best_name,
        "benchmark": benchmark,
        "calibrated_roc_auc": round(float(roc_auc_score(y_test, cal_probs)), 4),
        "calibrated_pr_auc": round(float(average_precision_score(y_test, cal_probs)), 4),
        "calibrated_brier_score": round(float(brier_score_loss(y_test, cal_probs)), 4),
        "artifact": str(out_path.name),
    }


def main() -> None:
    paths = _check_access()
    print("Authorized MIMIC-IV v3.1 files verified. Building longitudinal cohort...")
    df = _build_cohort(paths)

    features = [
        "anchor_age",
        "is_female",
        "los_days",
        "prior_admissions",
        "is_emergency",
        "num_diagnoses",
        "had_icu_stay",
    ]

    results = {
        "dataset": "MIMIC-IV v3.1 (Beth Israel Deaconess Medical Center, 2008-2022)",
        "split_strategy": "GroupShuffleSplit by subject_id (80/20, zero patient leakage)",
        "tasks": {
            "readmission_30d": _train_task(df, "readmit_30d", features, "readmission_30d"),
            "in_hospital_mortality": _train_task(df, "hospital_expire_flag", features, "in_hospital_mortality"),
        },
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    report_path = EVAL_DIR / "mimic_iv_v31_metrics.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    print(f"\nMIMIC-IV v3.1 training complete. Metrics saved -> {report_path}")


if __name__ == "__main__":
    main()
