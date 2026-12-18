"""
Ultrasound image classifier for polycystic ovarian morphology (PCOM).

Trained on the Kaggle "PCOS ultrasound" dataset (folders `infected` /
`noninfected`). Images are converted to small grayscale arrays and fed
through a StandardScaler -> PCA -> SVM pipeline, which keeps the model a
few MB with no deep-learning runtime in the Docker image.

The trained model is committed under `backend/models/` (the dataset is not)
so the image does not need the dataset at build time. Retrain with:

    python train_ultrasound.py /path/to/Ultrasound
"""

from __future__ import annotations

import io
import json
import os
from datetime import datetime, timezone

import joblib
import numpy as np
from PIL import Image, ImageFilter, ImageOps

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.path.join(BASE_DIR, "models")
MODEL_PATH = os.path.join(MODEL_DIR, "ultrasound_model.joblib")
METRICS_PATH = os.path.join(MODEL_DIR, "ultrasound_metrics.json")
GATE_PATH = os.path.join(MODEL_DIR, "ultrasound_gate.json")

# --------------------------------------------------------------------------- #
# Ultrasound gate: is the upload an ultrasound scan at all?
#
# The PCOM classifier always answers "infected" or "noninfected", even for a
# selfie, so uploads are screened first. Two checks:
#   1. Colour: B-mode ultrasound is greyscale (a little coloured overlay text
#      is fine), so an image with many saturated pixels is rejected.
#   2. Appearance: a small vector of intensity / speckle-texture statistics
#      is compared with the training scans by Mahalanobis distance; images
#      far outside that distribution are rejected. The mean, inverse
#      covariance and threshold are fitted on the dataset (fit_gate).
# --------------------------------------------------------------------------- #
GATE_SIZE = 256
# An image is "colour" only if many pixels are saturated AND their hues vary:
# a scan photographed off a monitor is often tinted (one hue), which is fine.
MAX_COLOUR_FRACTION = 0.15
MAX_CHROMA_SPREAD = 0.15


def colour_stats(img: Image.Image) -> tuple[float, float]:
    """(share of saturated pixels, spread of chroma once a global tint is removed)."""
    rgb_img = ImageOps.exif_transpose(img).convert("RGB").resize((128, 128))
    hsv = np.asarray(rgb_img.convert("HSV"), dtype=np.int16)
    fraction = float(np.mean((hsv[..., 1] > 60) & (hsv[..., 2] > 40)))

    rgb = np.asarray(rgb_img, dtype=np.float32)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    lum = rgb.mean(axis=-1) + 1
    rg, yb = (r - g) / lum, (0.5 * (r + g) - b) / lum
    lit = lum > 20
    spread = float(np.hypot(rg[lit].std(), yb[lit].std())) if lit.any() else 0.0
    return fraction, spread


def is_colour_image(fraction: float, spread: float) -> bool:
    return fraction > MAX_COLOUR_FRACTION and spread > MAX_CHROMA_SPREAD


def gate_features(img: Image.Image) -> np.ndarray:
    """Intensity histogram + speckle-texture statistics of a greyscale image."""
    gimg = (ImageOps.exif_transpose(img).convert("L")
            .resize((GATE_SIZE, GATE_SIZE), Image.Resampling.BILINEAR))
    g = np.asarray(gimg, dtype=np.float32)
    blur = np.asarray(gimg.filter(ImageFilter.GaussianBlur(2)), dtype=np.float32)
    resid = np.abs(g - blur)  # fine-grained speckle

    hist = np.histogram(g, bins=8, range=(0, 256))[0] / g.size
    tissue = (g > 30) & (g < 230)
    r = resid[tissue] if tissue.sum() > 100 else np.zeros(1)
    rhist = np.histogram(r, bins=[0, 2, 4, 8, 16, 32, 256])[0] / max(r.size, 1)

    # Tissue in a scan is speckled everywhere; photos have smooth regions.
    n = GATE_SIZE // 16
    blocks_t = tissue.reshape(n, 16, n, 16).mean(axis=(1, 3))
    blocks_r = resid.reshape(n, 16, n, 16).mean(axis=(1, 3))
    full = blocks_t > 0.8
    smooth = float(np.mean(blocks_r[full] < 3)) if full.any() else 1.0

    border = np.concatenate([g[:8].ravel(), g[-8:].ravel(),
                             g[:, :8].ravel(), g[:, -8:].ravel()])
    border_dark = float(np.mean(border < 30))
    return np.concatenate([hist, rhist, [smooth, border_dark, g.std() / 255]])


def fit_gate(dataset_dir: str, n_per_class: int = 2000, seed: int = 42) -> dict:
    """Fit the ultrasound gate on the training scans and save it as JSON."""
    rng = np.random.default_rng(seed)
    paths = []
    for folder in CLASSES:
        class_dir = os.path.join(dataset_dir, folder)
        files = sorted(f for f in os.listdir(class_dir)
                       if os.path.splitext(f)[1].lower() in IMAGE_EXTS)
        picked = rng.choice(files, min(n_per_class, len(files)), replace=False)
        paths += [os.path.join(class_dir, f) for f in picked]
    rng.shuffle(paths)

    feats, colours = [], []
    for path in paths:
        try:
            with Image.open(path) as img:
                feats.append(gate_features(img))
                colours.append(is_colour_image(*colour_stats(img)))
        except OSError:
            continue
    X = np.stack(feats)
    split = int(len(X) * 0.7)
    fit, held = X[:split], X[split:]

    mean = fit.mean(axis=0)
    cov = np.cov(fit, rowvar=False) + np.eye(X.shape[1]) * 1e-4
    inv_cov = np.linalg.inv(cov)
    d = held - mean
    held_scores = np.sqrt(np.einsum("ij,jk,ik->i", d, inv_cov, d))
    # Lenient: genuine scans from other machines vary more than this dataset.
    threshold = float(np.percentile(held_scores, 99.9) * 1.2)

    gate = {
        "fitted_at": datetime.now(timezone.utc).isoformat(),
        "n_images": int(len(X)),
        "mean": mean.tolist(),
        "inv_cov": inv_cov.tolist(),
        "threshold": round(threshold, 4),
        "held_out_pass_rate": round(float(np.mean(held_scores <= threshold)), 4),
        "colour_pass_rate": round(1 - float(np.mean(colours)), 4),
    }
    os.makedirs(MODEL_DIR, exist_ok=True)
    with open(GATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(gate, fh)
    return {k: v for k, v in gate.items() if k not in ("mean", "inv_cov")}

IMAGE_SIZE = 64
CLASSES = {"infected": 1, "noninfected": 0}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def image_to_features(img: Image.Image) -> np.ndarray:
    """Grayscale, equalise contrast, resize and flatten to [0, 1] floats."""
    img = ImageOps.exif_transpose(img).convert("L")
    img = ImageOps.equalize(img)
    img = img.resize((IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.BILINEAR)
    return np.asarray(img, dtype=np.float32).ravel() / 255.0


def bytes_to_features(data: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(data)) as img:
        return image_to_features(img)


def load_dataset(root: str) -> tuple[np.ndarray, np.ndarray]:
    X, y = [], []
    for folder, label in CLASSES.items():
        class_dir = os.path.join(root, folder)
        for fname in sorted(os.listdir(class_dir)):
            if os.path.splitext(fname)[1].lower() not in IMAGE_EXTS:
                continue
            try:
                with Image.open(os.path.join(class_dir, fname)) as img:
                    X.append(image_to_features(img))
                y.append(label)
            except OSError:
                continue  # skip unreadable files
    return np.stack(X), np.array(y)


def train_and_save(dataset_dir: str, seed: int = 42) -> dict:
    from sklearn.decomposition import PCA
    from sklearn.metrics import (
        accuracy_score,
        confusion_matrix,
        f1_score,
        precision_score,
        recall_score,
        roc_auc_score,
    )
    from sklearn.model_selection import train_test_split
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import SVC

    X, y = load_dataset(dataset_dir)
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=seed, stratify=y
    )

    model = make_pipeline(
        StandardScaler(),
        PCA(n_components=150, random_state=seed),
        SVC(kernel="rbf", C=10, gamma="scale", probability=True,
            class_weight="balanced", random_state=seed),
    )
    model.fit(X_train, y_train)

    y_pred = model.predict(X_test)
    y_proba = model.predict_proba(X_test)[:, 1]
    metrics = {
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "n_images": int(len(y)),
        "n_infected": int(y.sum()),
        "n_noninfected": int(len(y) - y.sum()),
        "image_size": IMAGE_SIZE,
        "accuracy": round(float(accuracy_score(y_test, y_pred)), 4),
        "precision": round(float(precision_score(y_test, y_pred)), 4),
        "recall": round(float(recall_score(y_test, y_pred)), 4),
        "f1": round(float(f1_score(y_test, y_pred)), 4),
        "roc_auc": round(float(roc_auc_score(y_test, y_proba)), 4),
        "confusion_matrix": confusion_matrix(y_test, y_pred).tolist(),
    }

    os.makedirs(MODEL_DIR, exist_ok=True)
    joblib.dump(model, MODEL_PATH, compress=3)
    with open(METRICS_PATH, "w", encoding="utf-8") as fh:
        json.dump(metrics, fh, indent=2)
    metrics["gate"] = fit_gate(dataset_dir, seed=seed)
    return metrics


class UltrasoundStore:
    def __init__(self) -> None:
        self.model = None
        self.metrics: dict | None = None
        self.gate: dict | None = None

    def load(self) -> None:
        if os.path.exists(MODEL_PATH):
            self.model = joblib.load(MODEL_PATH)
        if os.path.exists(METRICS_PATH):
            with open(METRICS_PATH, encoding="utf-8") as fh:
                self.metrics = json.load(fh)
        if os.path.exists(GATE_PATH):
            with open(GATE_PATH, encoding="utf-8") as fh:
                gate = json.load(fh)
            gate["mean"] = np.asarray(gate["mean"])
            gate["inv_cov"] = np.asarray(gate["inv_cov"])
            self.gate = gate

    def check_is_ultrasound(self, data: bytes) -> tuple[bool, dict]:
        """Screen an upload: (looks like an ultrasound scan?, diagnostics)."""
        with Image.open(io.BytesIO(data)) as img:
            fraction, spread = colour_stats(img)
            features = gate_features(img)
        info = {"colour_fraction": round(fraction, 4), "chroma_spread": round(spread, 4)}
        if is_colour_image(fraction, spread):
            return False, {**info, "reason": "colour"}
        if self.gate is None:  # no fitted gate: colour check only
            return True, info
        d = features - self.gate["mean"]
        score = float(np.sqrt(d @ self.gate["inv_cov"] @ d))
        info["distance"] = round(score, 3)
        if score > self.gate["threshold"]:
            return False, {**info, "reason": "appearance"}
        return True, info

    @property
    def available(self) -> bool:
        return self.model is not None

    def predict_proba(self, data: bytes) -> float:
        """Probability that the ultrasound shows polycystic morphology."""
        if self.model is None:
            raise RuntimeError("Ultrasound model not loaded.")
        features = bytes_to_features(data).reshape(1, -1)
        return float(self.model.predict_proba(features)[0, 1])


ultrasound_store = UltrasoundStore()
