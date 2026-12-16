"""Reproducible surface-classification baseline on owned procedural solids."""

import hashlib, json, subprocess, platform, os, io, time, logging, sqlite3, uuid
from pathlib import Path
import numpy as np
import cadquery as cq
from sklearn.ensemble import (
    RandomForestClassifier,
    ExtraTreesClassifier,
    IsolationForest,
)
from sklearn.metrics import accuracy_score, f1_score, log_loss
import sklearn
import joblib
from backend.registry import record_run, record_failure, record_attempt_event
from backend.packages import publish_package
from backend.governance import evaluate_gates
from backend.cad import features, LABELS, describe, sample_shape

ROOT = Path(__file__).resolve().parents[1]


def train():
    """Persist actual initialization lifecycle events without storing diagnostics."""
    started_at = time.time()
    data_dir = Path(os.environ.get("SHAPEOPS_DATA_DIR", str(ROOT / ".runtime")))
    registry_path = data_dir / "registry.sqlite"
    attempt_id = uuid.uuid4().hex
    attempt_recorded = False
    try:
        record_attempt_event(registry_path, attempt_id, "started", occurred_at=started_at)
        attempt_recorded = True
        result = _train()
        records = result[1] if isinstance(result, tuple) and len(result) > 1 else []
        run_id = records[0].get("run_id") if records and isinstance(records[0], dict) else None
        record_attempt_event(registry_path, attempt_id, "completed", run_id=run_id)
        return result
    except Exception as error:
        category = "storage" if isinstance(error, (OSError, sqlite3.Error)) else "validation" if isinstance(error, ValueError) else "execution"
        if attempt_recorded:
            try:
                record_attempt_event(registry_path, attempt_id, "failed", category=category)
            except Exception:
                logging.getLogger(__name__).error("Failed to persist baseline initialization attempt status")
        try:
            record_failure(registry_path, started_at, category)
        except Exception:
            # A broken/full store cannot durably record its own failure. Preserve
            # the original exception and never claim that persistence succeeded.
            logging.getLogger(__name__).error("Failed to persist baseline initialization failure")
        raise


def _train():
    started_at = time.time()
    rng = np.random.default_rng(42)
    x = []
    y = []
    groups = []
    for i in range(100):
        r = float(rng.uniform(2, 35))
        h = float(rng.uniform(5, 70))
        shapes = [
            cq.Solid.makeBox(r, h, r * 0.8),
            cq.Solid.makeCylinder(r, h),
            cq.Solid.makeCone(r, r * 0.3, h),
            cq.Solid.makeSphere(r),
            cq.Solid.makeTorus(r + 5, 2),
        ]
        for s in shapes:
            for f in s.Faces():
                label = LABELS.get(f.geomType(), "Other")
                if label == "Other":
                    continue
                x.append(features(f))
                y.append(label)
                groups.append(i)
    x = np.array(x)
    y = np.array(y)
    if not np.isfinite(x).all() or x.shape[1] != 6 or len(set(y)) != 5:
        raise ValueError(
            "Training dataset failed finite-feature or class-coverage validation"
        )
    # Split by generated parameter set to avoid identical solid leakage.
    train_mask = np.array(groups) < 80
    test_mask = ~train_mask
    digest = hashlib.sha256(
        json.dumps(
            {"x": x.tolist(), "y": y.tolist(), "groups": groups}, sort_keys=True
        ).encode()
    ).hexdigest()
    models = {}
    records = []
    configs = [
        (
            "surface-rf-v1",
            "stable",
            RandomForestClassifier(
                n_estimators=24,
                max_depth=3,
                max_features=1.0,
                class_weight="balanced",
                random_state=42,
            ),
        ),
        (
            "surface-et-v2",
            "candidate",
            ExtraTreesClassifier(n_estimators=64, max_depth=12, random_state=42),
        ),
    ]
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:
        commit = "uncommitted"
    source_paths = [
        ROOT / "backend" / name for name in ["cad.py", "training.py", "governance.py", "packages.py", "registry.py"]
    ]
    source_hash = hashlib.sha256(
        b"".join(p.read_bytes() for p in source_paths)
    ).hexdigest()
    lock_path = ROOT / "requirements.txt"
    environment_hash = (
        hashlib.sha256(lock_path.read_bytes()).hexdigest()
        if lock_path.exists()
        else "unlocked"
    )
    try:
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain", "--", "backend"], cwd=ROOT, text=True
            ).strip()
        )
    except Exception:
        dirty = True
    for name, stage, model in configs:
        model.fit(x[train_mask], y[train_mask])
        pred = model.predict(x[test_mask])
        # Hash a canonical representation of the actual trained trees, not a filename.
        trees = [
            {
                "nodes": {
                    field: t.tree_.__getstate__()["nodes"][field].tolist()
                    for field in t.tree_.__getstate__()["nodes"].dtype.names
                },
                "values": t.tree_.value.tolist(),
            }
            for t in model.estimators_
        ]
        canonical = json.dumps(trees, sort_keys=True).encode()
        sha = hashlib.sha256(canonical).hexdigest()
        serialized = io.BytesIO()
        joblib.dump(model, serialized)
        estimator_bytes = serialized.getvalue()
        package_sha = hashlib.sha256(estimator_bytes).hexdigest()
        record = {
            "id": name,
            "stage": stage,
            "framework": f"scikit-learn {sklearn.__version__}",
            "runtime": f"Python {platform.python_version()} · CPU",
            "algorithm": type(model).__name__,
            "parameters": model.get_params(),
            "checksum": sha,
            "package_checksum": package_sha,
            "heldout_log_loss": float(
                log_loss(
                    y[test_mask],
                    model.predict_proba(x[test_mask]),
                    labels=model.classes_,
                )
            ),
            "dataset_hash": digest,
            "license": "MIT (ShapeOps procedural data and training code)",
            "training_rows": int(train_mask.sum()),
            "evaluation_rows": int(test_mask.sum()),
            "accuracy": float(accuracy_score(y[test_mask], pred)),
            "macro_f1": float(f1_score(y[test_mask], pred, average="macro")),
            "git_commit": commit,
            "source_hash": source_hash,
            "git_dirty": dirty,
            "environment_hash": environment_hash,
            "classes": model.classes_.tolist(),
            "features": [
                "min curvature",
                "max curvature",
                "min curvature range",
                "max curvature range",
                "area",
                "edge count",
            ],
            "limitations": "Analytic surface baseline on synthetic solids. Not manufacturing-feature segmentation. Probabilities are uncalibrated; synthetic held-out metrics do not establish performance on industrial CAD.",
            "gates": evaluate_gates(
                float(f1_score(y[test_mask], pred, average="macro")), True, True, False
            ),
        }
        package_id = publish_package(
            Path(os.environ.get("SHAPEOPS_DATA_DIR", str(ROOT / ".runtime"))) / "models",
            canonical, estimator_bytes, record,
        )
        record["package_id"] = package_id
        models[name] = model
        records.append(record)
    reference = np.array(
        [
            [d["face_count"], d["edge_count"], *sorted(d["bounds"])]
            for d in [
                describe(sample_shape(s), False)
                for s in ["bracket", "flange", "housing", "shaft", "manifold"]
            ]
        ]
    )
    # Small procedural reference: screening only, no claim of production drift calibration.
    jitter = np.maximum(
        reference[rng.integers(0, 5, 250)] * (1 + rng.normal(0, 0.12, (250, 5))), 0.01
    )
    ood = IsolationForest(random_state=42, contamination=0.05).fit(jitter)
    run_id = record_run(
        Path(os.environ.get("SHAPEOPS_DATA_DIR", str(ROOT / ".runtime"))) / "registry.sqlite",
        started_at, records,
    )
    for record in records:
        record["run_id"] = run_id
    report = {
        "seed": 42,
        "dataset_hash": digest,
        "models": records,
        "reference": reference.tolist(),
        "scope": "Owned procedural analytic CAD. Parameter-group held-out split.",
    }
    report_directory = Path(os.environ.get("SHAPEOPS_REPORT_DIR", str(ROOT / "artifacts")))
    report_directory.mkdir(parents=True, exist_ok=True)
    (report_directory / "evaluation.json").write_text(json.dumps(report, indent=2))
    return models, records, ood, reference


if __name__ == "__main__":
    _, records, _, _ = train()
    print(
        json.dumps(
            [
                {
                    "id": r["id"],
                    "accuracy": r["accuracy"],
                    "macro_f1": r["macro_f1"],
                    "checksum": r["checksum"],
                }
                for r in records
            ],
            indent=2,
        )
    )
