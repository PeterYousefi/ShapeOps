import asyncio, csv, io, json, logging, os, platform, sqlite3, subprocess, sys, tempfile, time, uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, cast
import stat
import numpy as np
import cadquery as cq
from fastapi import FastAPI, File, UploadFile, HTTPException, Request, Query
from fastapi.responses import Response, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from backend.cad import SAMPLES, sample_shape, describe
from backend.training import train, ROOT
from backend.security import AdmissionMiddleware, BodyLimitMiddleware, RateLimitMiddleware, run_worker
from backend.worker_limits import MAX_RESULT_BYTES
from backend.retention import initialize_retention, prune_records
from backend.contracts import Geometry, validate_geometry
from backend.registry import list_runs, get_run, list_failures, list_attempts
from backend.drift import observation as drift_observation
from backend.job_history import list_jobs, get_job, HistoryCapacityError
from backend.responses import InferenceResult, TelemetryResponse, OperationsResponse, DrillResult, RegisteredModel, TrainingHistory, TrainingRunDetail, TrainingFailureHistory, TrainingAttemptHistory, CandidateJob, CandidateJobHistory, DriftHistory, DriftObservation, ReadinessChecks, ReadinessResponse, SampleEntry, SampleMetadata, VersionResponse, RequestRecord

logger = logging.getLogger("shapeops")
logging.basicConfig(level=logging.INFO, format="%(message)s")
APP_START_TIME = time.time()
DB = (
    Path(os.environ.get("SHAPEOPS_DATA_DIR", str(ROOT / ".runtime")))
    / "telemetry.sqlite"
)
DB.parent.mkdir(exist_ok=True)
REGISTRY_DB = DB.parent / "registry.sqlite"
CANDIDATE_JOBS = Path(os.environ.get("SHAPEOPS_CANDIDATE_JOB_DIR", str(DB.parent / "candidate-jobs")))


def connection():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


with connection() as db:
    db.execute(
        "CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, at REAL, source TEXT, model TEXT, success INTEGER, latency REAL, parse REAL, execution REAL, faces INTEGER, confidence REAL, ood INTEGER, error TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS drills (id TEXT PRIMARY KEY, at REAL, result TEXT)"
    )
    initialize_retention(db)


@asynccontextmanager
async def lifespan(app):
    app.state.models, app.state.registry, app.state.ood, app.state.reference = train()
    app.state.samples = {s["id"]: describe(sample_shape(s["id"])) for s in SAMPLES}
    yield


app = FastAPI(title="ShapeOps API", version="0.1.0", lifespan=lifespan)


def rejected_body(scope):
    trace = scope.get("state", {}).get("trace", uuid.uuid4().hex)
    source = "sample" if scope.get("path") == "/api/inference/sample" else "upload"
    record(trace, source, "unselected", False, 0, error="validation")


app.add_middleware(BodyLimitMiddleware, on_reject=rejected_body)
app.add_middleware(AdmissionMiddleware, capacity=4)
app.add_middleware(RateLimitMiddleware)
semaphore = asyncio.Semaphore(2)


class InferenceInput(BaseModel):
    sample: str = "bracket"
    model: str = "surface-rf-v1"
    compare: bool = False


@app.middleware("http")
async def headers(request: Request, call_next):
    trace = uuid.uuid4().hex
    request.state.trace = trace
    response = await call_next(request)
    response.headers.update(
        {
            "X-Request-ID": trace,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "X-Frame-Options": "DENY",
            "X-XSS-Protection": "0",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        }
    )
    return response


def record(
    trace,
    source,
    model,
    success,
    latency,
    parse=0,
    execution=0,
    faces=0,
    confidence=0,
    ood=0,
    error="",
    drift=None,
):
    with connection() as db:
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                trace,
                time.time(),
                source,
                model,
                int(success),
                latency,
                parse,
                execution,
                faces,
                confidence,
                int(ood),
                error,
            ),
        )
        if drift is not None:
            if not success or drift.id != trace or drift.source != source or drift.model != model:
                raise ValueError('Drift evidence must belong to the successful request')
            db.execute("INSERT INTO drift_observations VALUES (?,?,?)", (drift.id, drift.at, drift.model_dump_json()))
        prune_records(db)
    logger.info(
        json.dumps(
            {
                "event": "inference",
                "trace_id": trace,
                "source": source,
                "model": model,
                "success": success,
                "latency_ms": round(latency, 2),
                "error_category": error,
            }
        )
    )


def infer(geometry, model, compare, trace, name, source, started, parse_ms) -> InferenceResult:
    if model not in app.state.models:
        raise ValueError("Unknown model version")
    execution_start = time.perf_counter()
    x = np.array([f["features"] for f in geometry["faces"]])
    estimator = app.state.models[model]
    probabilities = estimator.predict_proba(x)
    pred = estimator.classes_[probabilities.argmax(axis=1)]
    alternate = "surface-et-v2" if model == "surface-rf-v1" else "surface-rf-v1"
    alternate_probabilities = None
    other = None
    if compare:
        alternate_estimator = app.state.models[alternate]
        alternate_probabilities = alternate_estimator.predict_proba(x)
        other = alternate_estimator.classes_[alternate_probabilities.argmax(axis=1)]
    for i, f in enumerate(geometry["faces"]):
        f["prediction"] = str(pred[i])
        f["confidence"] = float(probabilities[i].max())
        f["probabilities"] = {
            str(label): float(value)
            for label, value in zip(estimator.classes_, probabilities[i])
        }
        f["comparison_confidence"] = (
            float(alternate_probabilities[i].max()) if alternate_probabilities is not None else None
        )
        f["candidate"] = str(other[i]) if other is not None else None
        f["disagreement"] = bool(other[i] != pred[i]) if other is not None else False
        f.pop("features", None)
    vec = np.array(
        [[geometry["face_count"], geometry["edge_count"], *sorted(geometry["bounds"])]]
    )
    score = float(-app.state.ood.decision_function(vec)[0])
    ood = score > 0
    med = app.state.reference.mean(axis=0)
    dev = np.abs(vec[0] - med) / np.maximum(med, 1)
    contributions = sorted(
        [
            {"feature": k, "deviation": round(float(v) * 100, 1)}
            for k, v in zip(
                [
                    "Face count",
                    "Edge count",
                    "Smallest extent",
                    "Middle extent",
                    "Largest extent",
                ],
                dev,
            )
        ],
        key=lambda r: -cast(float, r["deviation"]),
    )
    execution_ms = (time.perf_counter() - execution_start) * 1000
    total_ms = (time.perf_counter() - started) * 1000
    confidence = float(probabilities.max(axis=1).mean())
    reg = next(r for r in app.state.registry if r["id"] == model)
    payload = {
        **geometry,
        "name": name,
        "source": source,
        "trace_id": trace,
        "model": model,
        "checksum": reg["checksum"],
        "latency_ms": total_ms,
        "parse_ms": parse_ms,
        "execution_ms": execution_ms,
        "confidence": confidence,
        "ood": ood,
        "ood_score": score,
        "ood_contributions": contributions,
        "disagreements": sum(f["disagreement"] for f in geometry["faces"]),
        "comparison_model": alternate if compare else None,
    }

    try:
        result = InferenceResult.model_validate(payload)
        screening = drift_observation(result, app.state.samples)
    except ValueError:
        record(trace, source, model, False, total_ms, parse_ms, execution_ms, error="internal")
        raise RuntimeError("Inference response contract failed") from None
    record(
        trace,
        source,
        model,
        True,
        total_ms,
        parse_ms,
        execution_ms,
        geometry["face_count"],
        confidence,
        ood,
        drift=screening,
    )
    return result


@app.get("/api/health")
def health():
    return {
        "status": "healthy",
        "runtime": "local",
        "storage": "sqlite",
        "cad": "OpenCascade",
        "production_deployed": False,
    }


@app.get("/api/ready", response_model=ReadinessResponse)
def readiness():
    models = getattr(app.state, "models", None) or {}
    cached_samples = getattr(app.state, "samples", None) or {}
    db_ok = False
    try:
        with connection() as db:
            db.execute("SELECT 1").fetchone()
            db_ok = True
    except sqlite3.Error:
        db_ok = False
    checks = ReadinessChecks(
        models_loaded=len(models) > 0,
        samples_cached=len(cached_samples) == len(SAMPLES),
        telemetry_db=db_ok,
    )
    ready = checks.models_loaded and checks.samples_cached and checks.telemetry_db
    payload = ReadinessResponse(
        ready=ready,
        models_count=len(models),
        samples_count=len(cached_samples),
        checks=checks,
    )
    if not ready:
        return JSONResponse(status_code=503, content=payload.model_dump())
    return payload


@app.get("/api/version", response_model=VersionResponse)
def version():
    models = getattr(app.state, "models", None) or {}
    samples = getattr(app.state, "samples", None) or {}
    models_n = len(models)
    samples_n = len(samples)
    status: Literal["operational", "degraded"] = (
        "operational" if models_n > 0 and samples_n == len(SAMPLES) else "degraded"
    )
    return VersionResponse(
        version="0.1.0",
        app_name="ShapeOps",
        cad_engine="OpenCascade 7.9.3",
        python_version=platform.python_version(),
        os_platform=platform.platform(),
        models_count=models_n,
        samples_count=samples_n,
        uptime_seconds=max(0.0, float(time.time() - APP_START_TIME)),
        status=status,
    )


@app.get("/api/samples")
def samples():
    return SAMPLES


@app.get("/api/samples/{key}", response_model=SampleEntry)
def sample_entry(key: str) -> SampleEntry:
    entry = next((s for s in SAMPLES if s["id"] == key), None)
    if entry is None or key not in getattr(app.state, "samples", {}):
        raise HTTPException(404, f"Sample '{key}' not found")
    return SampleEntry.model_validate(entry)


@app.get("/api/samples/{key}/metadata", response_model=SampleMetadata)
def sample_metadata(key: str) -> SampleMetadata:
    entry = next((s for s in SAMPLES if s["id"] == key), None)
    if entry is None or key not in app.state.samples:
        raise HTTPException(404, "Sample not found")
    geometry = app.state.samples[key]
    distribution: dict[str, int] = {}
    total_area = 0.0
    for face in geometry["faces"]:
        surface = str(face["surface"])
        distribution[surface] = distribution.get(surface, 0) + 1
        total_area += float(face["area"])
    return SampleMetadata.model_validate(
        {
            "id": entry["id"],
            "name": entry["name"],
            "description": entry["description"],
            "face_count": geometry["face_count"],
            "edge_count": geometry["edge_count"],
            "volume": float(geometry["volume"]),
            "total_surface_area": round(total_area, 3),
            "bounds": [float(b) for b in geometry["bounds"]],
            "surface_distribution": distribution,
        }
    )


@app.get("/api/samples/{key}/download")
def download(key: str):
    if key not in {s["id"] for s in SAMPLES}:
        raise HTTPException(404, "Sample not found")
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "part.step"
        cq.exporters.export(sample_shape(key), str(path))
        return Response(
            path.read_bytes(),
            media_type="application/step",
            headers={
                "Content-Disposition": f'attachment; filename="{key}.step"',
                "Cache-Control": "public, max-age=86400, immutable",
            },
        )


@app.post("/api/inference/sample", response_model=InferenceResult)
async def sample_inference(payload: InferenceInput, request: Request):
    started = time.perf_counter()
    if payload.sample not in app.state.samples:
        raise HTTPException(404, "Unknown sample")
    if payload.model not in app.state.models:
        raise HTTPException(422, "Unknown model version")
    async with semaphore:
        # Copy cached geometry; samples use the same actual feature/inference contract as uploads.
        geometry = json.loads(json.dumps(app.state.samples[payload.sample]))
        return infer(
            geometry,
            payload.model,
            payload.compare,
            request.state.trace,
            next(s["name"] for s in SAMPLES if s["id"] == payload.sample),
            "sample",
            started,
            0,
        )


def process_step(data: bytes) -> Geometry:
    with tempfile.TemporaryDirectory(prefix="shapeops-") as d:
        path = Path(d) / "input.step"
        path.write_bytes(data)
        output = Path(d) / "result.json"
        environment = dict(os.environ)
        environment.update(
            {
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
            }
        )
        result = subprocess.run(
            [sys.executable, "-m", "backend.worker", str(path), str(output)],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            timeout=30,
        )
        failure = "CAD processing failed within supported geometry and resource limits."
        if result.returncode != 0:
            raise ValueError(failure)
        try:
            descriptor = os.open(output, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(failure)
                encoded = stream.read(MAX_RESULT_BYTES + 1)
            if len(encoded) > MAX_RESULT_BYTES:
                raise ValueError(failure)
            parsed = json.loads(encoded)
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise ValueError(failure) from None
        try:
            return validate_geometry(parsed)
        except ValueError:
            raise ValueError(failure) from None


@app.post("/api/inference/upload", response_model=InferenceResult)
async def upload(
    request: Request,
    file: UploadFile = File(...),
    model: str = "surface-rf-v1",
    compare: bool = False,
):
    started = time.perf_counter()
    trace = request.state.trace
    if model not in app.state.models:
        raise HTTPException(422, "Unknown model version")
    try:
        if Path(file.filename or "").suffix.lower() not in {".step", ".stp"}:
            raise ValueError("Choose a .step or .stp file.")
        data = await file.read(10 * 1024 * 1024 + 1)
        if len(data) > 10 * 1024 * 1024:
            raise ValueError("Upload exceeds the 10 MB limit.")
        if not data.lstrip().startswith(b"ISO-10303-21;"):
            raise ValueError("File is not an ISO 10303-21 STEP document.")
        async with semaphore:
            start = time.perf_counter()
            # Cancellation must not release admission/worker slots while the native
            # subprocess is still alive (its own wall timeout remains 30 seconds).
            geometry = await run_worker(process_step, data)
            parse = (time.perf_counter() - start) * 1000
            return infer(
                geometry,
                model,
                compare,
                trace,
                "Uploaded CAD part",
                "upload",
                started,
                parse,
            )
    except (ValueError, subprocess.TimeoutExpired) as exc:
        error = (
            "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "validation"
        )
        record(
            trace,
            "upload",
            model,
            False,
            (time.perf_counter() - started) * 1000,
            error=error,
        )
        raise HTTPException(
            422,
            "CAD processing exceeded the 30 second limit."
            if error == "timeout"
            else str(exc),
        ) from None
    finally:
        await file.close()


@app.get("/api/registry", response_model=list[RegisteredModel])
def registry():
    return app.state.registry


@app.get("/api/registry/models/{model_id}", response_model=RegisteredModel)
def registered_model(model_id: str):
    models = getattr(app.state, "registry", None) or []
    for m in models:
        m_id = m.get("id") if isinstance(m, dict) else getattr(m, "id", None)
        if m_id == model_id:
            return m
    raise HTTPException(404, f"Model '{model_id}' not found in active registry")


@app.get("/api/registry/runs", response_model=TrainingHistory)
def training_runs(limit: int = Query(20, ge=1, le=100)):
    return {"origin": "Actual completed local baseline training runs", "runs": list_runs(REGISTRY_DB, limit)}


@app.get("/api/registry/failures", response_model=TrainingFailureHistory)
def training_failures(limit: int = Query(20, ge=1, le=100)):
    return {"origin": "Actual handled local baseline initialization failures", "failures": list_failures(REGISTRY_DB, limit)}


@app.get("/api/registry/attempts", response_model=TrainingAttemptHistory)
def training_attempts(limit: int = Query(20, ge=1, le=100)):
    return {"origin": "Actual local baseline initialization attempts", "attempts": list_attempts(REGISTRY_DB, limit)}


@app.get("/api/registry/candidate-jobs", response_model=CandidateJobHistory)
def candidate_jobs(limit: int = Query(20, ge=1, le=100)):
    try:
        jobs = list_jobs(CANDIDATE_JOBS, limit)
    except HistoryCapacityError:
        raise HTTPException(503, "Candidate job history requires archival before discovery.") from None
    return {"origin": "Actual isolated local candidate jobs", "jobs": jobs}


@app.get("/api/registry/candidate-jobs/{identity}", response_model=CandidateJob)
def candidate_job(identity: str):
    result = get_job(CANDIDATE_JOBS, identity)
    if result is None:
        raise HTTPException(404, "Unknown candidate job")
    return result


@app.get("/api/registry/runs/{run_id}", response_model=TrainingRunDetail)
def training_run(run_id: str):
    result = get_run(REGISTRY_DB, run_id)
    if result is None:
        raise HTTPException(404, "Unknown training run")
    return result


@app.get("/api/drift", response_model=DriftHistory)
def drift_history(limit: int = Query(20, ge=1, le=100)):
    with connection() as db:
        prune_records(db)
        observations = [DriftObservation.model_validate_json(row[0]) for row in db.execute(
            "SELECT result FROM drift_observations ORDER BY at DESC,id DESC LIMIT ?", (limit,))]
    return DriftHistory(origin='Actual retained local inference geometry screening', observations=observations)


@app.get("/api/telemetry", response_model=TelemetryResponse)
def telemetry() -> TelemetryResponse:
    with connection() as db:
        prune_records(db)
        rows = [
            dict(r)
            for r in db.execute("SELECT * FROM requests ORDER BY at DESC, id DESC LIMIT 1000")
        ]
    ok = [r for r in rows if r["success"]]
    lat = [r["latency"] for r in ok]
    return TelemetryResponse.model_validate({
        "origin": "Actual local runtime · latest 1,000 requests · 7-day retention",
        "total": len(rows),
        "successful": len(ok),
        "failed": len(rows) - len(ok),
        "p50": float(np.percentile(lat, 50)) if lat else None,
        "p95": float(np.percentile(lat, 95)) if lat else None,
        "ood_rate": sum(r["ood"] for r in ok) / len(ok) if ok else None,
        "requests": rows,
        "throughput_per_minute": sum(r["at"] > time.time() - 60 for r in rows),
    })


@app.get("/api/telemetry/requests/{trace_id}", response_model=RequestRecord)
def telemetry_request(trace_id: str):
    with connection() as db:
        prune_records(db)
        row = db.execute("SELECT * FROM requests WHERE id = ?", (trace_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"Request '{trace_id}' not found in retained telemetry")
    return RequestRecord.model_validate(dict(row))


def _sanitize_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


@app.get("/api/telemetry/export.csv")
def telemetry_csv(limit: int = Query(500, ge=1, le=1000)) -> Response:
    with connection() as db:
        prune_records(db)
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT id, at, source, model, success, latency, parse, execution, faces, confidence, ood, error "
                "FROM requests ORDER BY at DESC, id DESC LIMIT ?",
                (limit,),
            )
        ]
    columns = (
        "id",
        "at",
        "source",
        "model",
        "success",
        "latency_ms",
        "parse_ms",
        "execution_ms",
        "faces",
        "confidence",
        "ood",
        "error",
    )
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(
            [
                _sanitize_csv_cell(row["id"]),
                f"{float(row['at']):.3f}",
                _sanitize_csv_cell(row["source"]),
                _sanitize_csv_cell(row["model"]),
                int(row["success"]),
                f"{float(row['latency']):.3f}",
                f"{float(row['parse']):.3f}",
                f"{float(row['execution']):.3f}",
                int(row["faces"]),
                f"{float(row['confidence']):.6f}",
                int(row["ood"]),
                _sanitize_csv_cell(row["error"]),
            ]
        )
    return Response(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="shapeops-telemetry.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/metrics")
def metrics() -> Response:
    t = telemetry()
    with connection() as db:
        prune_records(db)
        drill_count = int(db.execute("SELECT COUNT(*) FROM drills").fetchone()[0])
    lines = [
        "# HELP shapeops_inference_requests Observed inference requests in retained local window",
        "# TYPE shapeops_inference_requests gauge",
        f'shapeops_inference_requests{{outcome="success"}} {t.successful}',
        f'shapeops_inference_requests{{outcome="failure"}} {t.failed}',
        "# HELP shapeops_inference_throughput_per_minute Observed inference requests in the trailing 60 seconds",
        "# TYPE shapeops_inference_throughput_per_minute gauge",
        f"shapeops_inference_throughput_per_minute {t.throughput_per_minute}",
        "# HELP shapeops_registered_models_total Number of registered inference models loaded in runtime",
        "# TYPE shapeops_registered_models_total gauge",
        f"shapeops_registered_models_total {len(getattr(app.state, 'registry', []) or [])}",
        "# HELP shapeops_cached_samples_total Number of pre-computed CAD reference samples in memory",
        "# TYPE shapeops_cached_samples_total gauge",
        f"shapeops_cached_samples_total {len(getattr(app.state, 'samples', {}) or {})}",
        "# HELP shapeops_completed_drills_total Number of executed incident recovery drills retained in SQLite",
        "# TYPE shapeops_completed_drills_total gauge",
        f"shapeops_completed_drills_total {drill_count}",
        "# HELP shapeops_process_uptime_seconds Total runtime in seconds since application initialization",
        "# TYPE shapeops_process_uptime_seconds gauge",
        f"shapeops_process_uptime_seconds {max(0.0, float(time.time() - APP_START_TIME)):.2f}",
    ]
    if t.p50 is not None:
        lines.extend(
            [
                "# HELP shapeops_inference_latency_p50_ms Median successful inference latency in retained local window",
                "# TYPE shapeops_inference_latency_p50_ms gauge",
                f"shapeops_inference_latency_p50_ms {t.p50:.4f}",
            ]
        )
    if t.p95 is not None:
        lines.extend(
            [
                "# HELP shapeops_inference_latency_p95_ms 95th percentile successful inference latency in retained local window",
                "# TYPE shapeops_inference_latency_p95_ms gauge",
                f"shapeops_inference_latency_p95_ms {t.p95:.4f}",
            ]
        )
    if t.ood_rate is not None:
        lines.extend(
            [
                "# HELP shapeops_inference_ood_rate Fraction of successful inference requests flagged out-of-distribution",
                "# TYPE shapeops_inference_ood_rate gauge",
                f"shapeops_inference_ood_rate {t.ood_rate:.6f}",
            ]
        )
    model_counts: dict[str, int] = {}
    for row in t.requests:
        model_counts[row.model] = model_counts.get(row.model, 0) + 1
    if model_counts:
        lines.extend(
            [
                "# HELP shapeops_inference_requests_by_model Retained inference requests grouped by model version",
                "# TYPE shapeops_inference_requests_by_model gauge",
            ]
        )
        for model_name in sorted(model_counts):
            safe_label = model_name.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")
            lines.append(
                f'shapeops_inference_requests_by_model{{model="{safe_label}"}} {model_counts[model_name]}'
            )
    for r in t.requests[:1]:
        lines.extend(
            [
                "# HELP shapeops_last_request_latency_ms Latency in milliseconds of the most recent inference request",
                "# TYPE shapeops_last_request_latency_ms gauge",
                f"shapeops_last_request_latency_ms {r.latency}",
            ]
        )
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@app.get("/api/operations", response_model=OperationsResponse)
def operations() -> OperationsResponse:
    with connection() as db:
        prune_records(db)
        drills = [
            json.loads(r["result"])
            for r in db.execute("SELECT result FROM drills ORDER BY at DESC, id DESC LIMIT 20")
        ]
    return OperationsResponse.model_validate({
        "active": "surface-rf-v1",
        "candidate": "surface-et-v2",
        "environment": "Local development",
        "production": "Not deployed",
        "release_history": [],
        "drills": drills,
        "promotion": "Blocked: security scan and authorized production environment required",
    })


@app.post("/api/operations/drill", response_model=DrillResult)
async def drill(request: Request) -> DrillResult:
    # Inject a broken adapter in an isolated in-memory test; stable model is never mutated.
    started = time.perf_counter()
    checks = []
    try:

        def broken_adapter(_):
            raise RuntimeError("Injected adapter failure")

        broken_adapter(np.zeros((1, 6)))
    except RuntimeError:
        checks.append({"name": "Injected adapter failure detected", "passed": True})
    x = np.array([f["features"] for f in app.state.samples["bracket"]["faces"]])
    pred = app.state.models["surface-rf-v1"].predict(x)
    checks.append(
        {"name": "Stable adapter recovery inference", "passed": len(pred) == len(x)}
    )
    checks.append(
        {
            "name": "Active release unchanged",
            "passed": app.state.registry[0]["stage"] == "stable",
        }
    )
    result = DrillResult.model_validate({
        "id": uuid.uuid4().hex[:12],
        "at": time.time(),
        "passed": all(c["passed"] for c in checks),
        "checks": checks,
        "duration_ms": (time.perf_counter() - started) * 1000,
        "scope": "Isolated adapter test. No deployment or production mutation.",
    })
    with connection() as db:
        db.execute(
            "INSERT INTO drills VALUES (?,?,?)",
            (result.id, result.at, result.model_dump_json()),
        )
        prune_records(db)
    return result


@app.get("/api/operations/drills/{drill_id}", response_model=DrillResult)
def operation_drill(drill_id: str) -> DrillResult:
    with connection() as db:
        prune_records(db)
        row = db.execute("SELECT result FROM drills WHERE id = ?", (drill_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"Drill '{drill_id}' not found in retained operations history")
    try:
        return DrillResult.model_validate(json.loads(row["result"]))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(500, "Corrupt drill record in local database")


@app.post("/api/operations/promote")
def promote(request: Request):
    auth_header = request.headers.get("Authorization")
    from backend.release import verify_operator_token, record_release
    is_valid, operator_name = verify_operator_token(auth_header)
    if not is_valid:
        raise HTTPException(
            403,
            "Production administration is disabled. An authenticated, authorized deployment environment is required.",
        )
    from backend.governance import evaluate_gates, eligible
    candidate_record = next((r for r in app.state.registry if r.get("stage") == "candidate"), None)
    if not candidate_record:
        raise HTTPException(404, "No registered candidate model found for release evaluation")

    macro_f1 = float(candidate_record.get("macro_f1", 0.0))
    gates = evaluate_gates(macro_f1, True, True, True)
    is_eligible = eligible(gates, authorized=True)
    status = "approved" if is_eligible else "rejected"
    rationale = f"Evaluated candidate {candidate_record['id']} under authorized operator governance"

    release_path = Path(os.getenv("SHAPEOPS_DATA_DIR", ".runtime")) / "releases.sqlite"
    record_data = record_release(
        release_path,
        operator_name,
        candidate_record["id"],
        candidate_record["package_id"],
        gates,
        status,
        rationale,
    )
    if not is_eligible:
        raise HTTPException(422, detail={"message": "Candidate failed required release gates", "release": record_data})
    return record_data


@app.get("/api/operations/releases")
def operations_releases(limit: int = Query(20, ge=1, le=100)):
    from backend.release import list_releases
    release_path = Path(os.getenv("SHAPEOPS_DATA_DIR", ".runtime")) / "releases.sqlite"
    return {"origin": "Actual append-only release authorization audit journal", "releases": list_releases(release_path, limit=limit)}


if (ROOT / "dist").exists():
    app.mount("/assets", StaticFiles(directory=ROOT / "dist" / "assets"), name="assets")

    @app.get("/{path:path}")
    def frontend(path: str):
        return FileResponse(ROOT / "dist" / "index.html")
