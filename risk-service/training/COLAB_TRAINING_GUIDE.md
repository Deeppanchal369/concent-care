# Free ML Training Guide (Google Colab / Kaggle)

This folder contains **3 honest, zero-fabrication, reproducible clinical ML pipelines**:

| Script | Dataset | Period | Status |
| :--- | :--- | :--- | :--- |
| `train_readmission_v2.py` | UCI Diabetes 130-US Hospitals | 1999–2008 | Ready to run immediately (CSV already in `data/raw/`) |
| `train_nhanes_cardiometabolic.py` | **CDC NHANES Cycle L** | **2021–2023 (latest public)** | Ready to run immediately (downloads directly from `wwwn.cdc.gov`) |
| `train_mimic_iv_v31.py` | **MIMIC-IV v3.1** | **2008–2022** | Ready to run once PhysioNet DUA files are placed in `data/mimic/raw/` |

## Run for Free on Google Colab (No GPU Required)

1. Open [colab.research.google.com](https://colab.research.google.com) → **New Notebook**.
2. Clone your repo and install dependencies:
   ```python
   !git clone https://github.com/Deeppanchal369/concent-care.git
   %cd concent-care
   !pip install -q scikit-learn pandas numpy joblib httpx xgboost lightgbm shap
   ```
3. **Run Option A — Upgraded 30-Day Readmission v2 (multi-model + calibration + fairness + SHAP):**
   ```python
   !python risk-service/training/train_readmission_v2.py
   ```
4. **Run Option B — Modern CDC NHANES 2021–2023 Cardiometabolic Screening Model:**
   ```python
   !python risk-service/training/train_nhanes_cardiometabolic.py
   ```
5. Download the generated `.joblib` files from `risk-service/models/` and JSON model cards from `risk-service/evaluation/` to commit back to your repo.

## MIMIC-IV v3.1 Access Steps (Free, Legitimate Credentialing)

1. Create an account at [physionet.org](https://physionet.org/).
2. Complete the **CITI "Data or Specimens Only Research"** course.
3. Sign the **PhysioNet Credentialed Health Data Use Agreement (DUA)**.
4. Download `patients.csv.gz`, `admissions.csv.gz`, `diagnoses_icd.csv.gz` (and optionally `icustays.csv.gz`) from [MIMIC-IV v3.1](https://physionet.org/content/mimiciv/3.1/) into `risk-service/data/mimic/raw/`.
5. Run:
   ```python
   !python risk-service/training/train_mimic_iv_v31.py
   ```

## Strong Interview Talking Points

- **Zero patient leakage**: `GroupShuffleSplit` splits by `patient_nbr` / `subject_id` so the same patient never appears in both train and test.
- **No target leakage in NHANES**: HbA1c and fasting glucose are used *only* to label ground truth and strictly excluded from input features.
- **Model calibration**: Probabilities are calibrated via `CalibratedClassifierCV` and evaluated with **Brier score** alongside `ROC-AUC` and `PR-AUC`.
- **Fairness audit**: Subgroup `ROC-AUC` and positive rate are computed across age buckets and gender.
- **Explainability**: Tree models export `shap.TreeExplainer` global/local importance support.
- **Strict data governance**: MIMIC-IV pipeline refuses to fabricate synthetic patient records when authorized files are missing.
