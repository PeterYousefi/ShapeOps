# Inference response contract

Both sample and upload inference use the same strict Pydantic `InferenceResult` response model, documented in `/openapi.json` and `/docs`. Existing JSON field names and original CAD face IDs are preserved. Face outputs include real class probabilities, primary/alternate confidence, triangle positions and comparison flags; internal numerical feature vectors are forbidden in the public response.

Validation rejects nonfinite values, out-of-range confidences, malformed triangle arrays, reordered/missing face IDs, inconsistent probability/summary values and contradictory comparison metadata. It enforces the existing face/mesh/extent budgets. Probabilities are checked for internal numerical consistency; this does not calibrate them or establish industrial accuracy. Source labels remain sample/upload. Registry/history, telemetry and operations contracts are described below.

The result is validated before recording successful telemetry. Invalid internal output records an internal failure and raises a generic server error, without sending validation payload details to the client. Existing unsupported-input validation remains separate. Latency metadata retains its existing inference timing boundary; client/serialization latency is not claimed.

Implementation references: [FastAPI response models](https://fastapi.tiangolo.com/tutorial/response-model/), [Pydantic model validators](https://docs.pydantic.dev/latest/concepts/validators/) and [strict/finite/extra configuration](https://docs.pydantic.dev/latest/api/config/). Behavior is verified against the repository's pinned FastAPI/Pydantic versions; upstream latest documentation is not treated as proof that an example passed locally.


## Telemetry and isolated operations

Telemetry and Prometheus now share a validated TelemetryResponse window. Counts must match the retained rows, flags/probabilities/timings must be finite and bounded, and successful-request percentile/OOD metrics remain null when no successful requests exist. Populated windows require consistent percentile ordering and OOD rate. Existing retained-window gauges and JSON field names remain unchanged; this is not lifetime production telemetry.

Single request trace lookup at `GET /api/telemetry/requests/{trace_id}` retrieves the stored `RequestRecord` for a specific correlation ID (`trace_id` or `X-Request-ID`). The response schema validates request timestamps, model identity, source classification (`sample` or `upload`), inference latency, face count, and drift screening metrics. If the requested trace ID is not found in the local telemetry SQLite store, the endpoint responds with HTTP 404 Not Found.

Prometheus exposition at `GET /metrics` also includes the `shapeops_process_uptime_seconds` gauge, which tracks the continuous elapsed runtime in seconds since API process startup.

OperationsResponse and DrillResult document the actual local-only state and isolated check results. Drill summaries must match their executed checks and validate before SQLite persistence. The current response contract allows no production release history and retains Not deployed status; promotion remains independently blocked with HTTP 403. This schema is not an implementation of authenticated administrative controls. Stored drill results are validated when read; corrupt/partial records fail instead of being silently filled with fabricated defaults. The old retention test fixture was updated to a complete, explicitly labeled unit drill record.

Single drill record lookup at `GET /api/operations/drills/{drill_id}` retrieves the stored `DrillResult` for a specific 12-character hexadecimal drill identifier. The response contract exposes the timestamp `at`, overall boolean `passed`, structured `checks` array, execution `duration_ms`, and fixed scope statement. Unknown drill identifiers return HTTP 404 Not Found.

Prometheus exposition at `GET /metrics` also exposes `shapeops_completed_drills_total` tracking retained incident drill executions in SQLite, alongside `shapeops_cached_samples_total` and `shapeops_process_uptime_seconds`.


## Model registry and completed training history

Registry entries now expose RegisteredModel, and completed history exposes TrainingHistory/TrainingRunDetail in OpenAPI. The manifest contract preserves every existing field, including runtime parameters as JSON values, package/tree/estimator/dataset/source/environment digests, real evaluation metrics, limitations and pure release gates. It checks finite bounded metrics, positive evaluation/training row counts, unique supported class/feature labels and strict gate booleans. Stable/candidate describes local model roles, not authorization to release.

History validates UUID-format run identities, finite chronological timestamps, one to sixteen unique model references/manifests per completed run and at most one hundred unique summary runs. Current registry entries carry run_id; immutable historical manifests retain their original shape without that later association field. Both history summary and detail verify journal manifest hashes and model identity bindings through read-only SQLite transactions. Invalid internal records fail response validation rather than receiving invented defaults. Missing run details still return 404 and invalid query limits return 422. The completed-run endpoint remains distinct from attempt lifecycle, documented below; neither endpoint provides cloud durability, external estimator loading or production promotion.

Direct model card lookup at `GET /api/registry/models/{model_id}` returns the active `RegisteredModel` manifest for a specific model identifier (e.g. `surface-rf-v1` or `surface-et-v2`). The response exposes estimator checksums, content-addressed package ID, training/evaluation row counts, cross-validation metrics, algorithm hyperparameters, and pure release gate evaluations. Requests for unknown or unregistered model IDs return HTTP 404 Not Found.



TrainingFailureHistory at GET /api/registry/failures documents actual handled baseline initialization failures, with bounded query limits and chronological finite timestamps. Only a closed category enum is exposed; no raw diagnostic details or fabricated past records. Failed attempts remain separate from successful run/model snapshots. POST is unsupported. Capture limits and possible completed-snapshot/report-failure overlap are documented in models.md.

TrainingAttemptHistory at `GET /api/registry/attempts` exposes append-only baseline-initialization start and terminal events from the local registry journal. A completion requires a real training `run_id`; handled failures expose only a safe category and no exception diagnostics. If a persisted start has no terminal event, the read-only response reports `interrupted`, an inference from the missing event rather than process-liveness telemetry. Reads are bounded, use a read-only transaction, and do not migrate a legacy database that lacks the event table. This records synchronous baseline initialization only; it is not a durable candidate-worker scheduler or cloud job queue. POST is unsupported.

CandidateJobHistory and CandidateJob document read-only saved local job discovery at /api/registry/candidate-jobs and its ID detail route. State-dependent candidate/finish requirements and safe scope are validated. Discovery and file reads are bounded independently of query limits; corrupt files are rejected, not repaired. Saved running metadata is not a liveness assertion. No job-creation POST or promotion authority is exposed.

DriftHistory at GET /api/drift exposes actual retained local geometry screening. DriftObservation/DriftFeature validate finite feature evidence, reference scale, derived deviation, unique feature names and warning/OOD consistency. Success request IDs/source/model bind persistence; no failed-request geometry or past backfill. Stored reference/method identity prevents silently rewriting historical comparisons. This is screening history, not calibrated industrial drift significance.


## Operational readiness and inspection contracts

ReadinessResponse at `GET /api/ready` documents live runtime readiness checks for container orchestrators and health monitors. Unlike the shallow `/api/health` process liveness check, readiness evaluates: (1) whether model instances are actively initialized in application state, (2) whether all pre-computed CAD sample geometries are cached and ready for zero-latency inference, and (3) whether the local SQLite telemetry store is reachable and writable. When all conditions are satisfied, it returns HTTP 200 with typed boolean breakdown `ReadinessChecks`; if any check is unfulfilled, it responds with HTTP 503 Service Unavailable.

SampleEntry at `GET /api/samples/{key}` provides typed catalog lookup for procedural reference CAD parts, returning `id`, `name`, and human-readable feature `description`. If the specified sample key is not found or not initialized in memory, the endpoint responds with HTTP 404 Not Found.

SampleMetadata at `GET /api/samples/{key}/metadata` provides lightweight structural inspection for procedural reference parts prior to requesting full mesh buffers. It exposes `key`, human-readable `label`, `face_count`, `vertex_count`, `triangle_count`, uncompressed `byte_size`, and axis-aligned 3D `bounding_box` dimensions. Invalid sample keys return HTTP 404 Not Found.

Sample STEP downloads at `GET /api/samples/{key}/download` stream real procedural ISO-10303 STEP CAD part files (`application/step`). Because reference geometry is deterministic and immutable, responses include `Cache-Control: public, max-age=86400, immutable` headers to avoid redundant surface re-tessellation and file serialization across client sessions.


Streaming CSV export at `GET /api/telemetry/export.csv` provides RFC 4180-compliant export of retained request telemetry. Queries are bounded by `limit` (1 to 1000 rows). To prevent formula injection attacks when opened in spreadsheet software (CSV Excel Macro Injection / CWE-1236), string cells containing leading command prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`) are defensively sanitized with a leading single quote prefix (`'`). Export responses enforce `Cache-Control: no-store` to prevent caching dynamic operational logs in downstream proxies.

VersionResponse at `GET /api/version` provides typed runtime platform and engine inspection. It exposes semantic `version`, `app_name`, underlying `cad_engine` (OpenCASCADE), runtime `python_version`, host `os_platform`, active `models_count`, cached `samples_count`, process `uptime_seconds`, and operational `status` enum (`operational` or `degraded`).


## Defensive HTTP response headers

All HTTP responses emitted by the application enforce baseline defense-in-depth headers:
- `X-Content-Type-Options: nosniff` to block MIME confusion attacks.
- `X-Frame-Options: DENY` to defend against framing and clickjacking.
- `Referrer-Policy: same-origin` to prevent leaking request paths across origins.
- `X-XSS-Protection: 0` to disable problematic legacy browser filter heuristics per modern OWASP guidelines.
- `Cross-Origin-Opener-Policy: same-origin` to isolate the top-level browsing context.
- `Permissions-Policy: camera=(), microphone=(), geolocation=()` to restrict unnecessary hardware access.
- `X-Request-ID: <hex32>` providing correlation identifiers bound to the telemetry SQLite store.


