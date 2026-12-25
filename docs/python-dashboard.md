# Python estate dashboard
The existing static Hugging Face Space remains unchanged. This parallel Python WSGI service is a candidate for the reviewed frontend/backend migration, not a deployed replacement.

## Run and verify
Python 3.12+ standard library, no package installation needed for local verification.

```sh
python -B -m unittest discover -s tests -v
python -B -O -m unittest discover -s tests -q
python -B python_dashboard.py
```

Open http://127.0.0.1:8000/ . Local server only; for a production deploy use an independently qualified, pinned WSGI runner, process/connection limits, HTTPS reverse proxy, owner-approved deployment window and independent source/readback test. Do not expose the standard-library local server to the internet.

## Contract
* GET / — accessible server-rendered HTML with no JavaScript, all third-party values escaped.
* GET /api/snapshot — current public HF listing snapshot, per-kind counts, pagination completeness, 24h update count over all complete model records, latest 15, observation window and SHA256 of the normalized record before its digest field. The digest is not a signature.
* GET /healthz — process liveness only.
* GET /readyz — 200 only while a complete snapshot is in the process-local cache; 503 before first successful refresh, on partial data or after expiry. A GET / or /api/snapshot triggers a bounded synchronous refresh. The cache is intentionally non-durable; on restart, truth is unknown until a complete fresh read. No authoritative state or user data stored.
* GET /style.css — local stylesheet. Other paths 404; non-GET 405.

Fixed public HF origin and organization, no Hub token, no user-controlled URLs, no redirect, explicit public-row validation, bounded page/body/time limits, no retry within a refresh, 403/429 halts further listing calls and honors numeric Retry-After. Production egress configuration supplies an approved proxy if required; TLS validation remains enabled. Per-process 60s refresh lock/cache reduces duplicate requests. Unknown/failed lists have null counts, never zero. Duplicate IDs fail closed. The most recent 15 are display only; if any required model timestamp is absent or beyond observation start the 24h statistic is unknown. Listing results are non-atomic and public-only; do not compare directly with authenticated census counts. No model weights, private assets or credentials fetched.

Sources: https://huggingface.co/docs/huggingface_hub/main/package_reference/hf_api and https://docs.python.org/3/library/urllib.request.html. No third-party code copied.

## Production admission
Keep current Space unchanged until independent review, exact CI, verified live route/source binding, operator-approved startup warm/readback, bounded real WSGI server concurrency and timeouts, public egress/rate-limit test, mobile/accessibility test, and rollback to the old static deployment. A live HF response is not proof of deployed Python service. Multi-process cache coordination and durable historical analytics, if requested, require a separate versioned backend and owner-approved existing infrastructure.
