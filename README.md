---
title: SZL Estate Ops Dashboard
emoji: 🛰️
colorFrom: blue
colorTo: green
sdk: static
license: apache-2.0
---

# SZL Estate Ops Dashboard

Live dashboard over the public Hugging Face API for org **SZLHOLDINGS**: model/dataset/space counts, models updated in the last 24h, and a latest-modified models table. Static Space: zero backend, zero cost.

Authored by the SZL estate CTO seat on 2026-12-08. The *pattern* (org-activity dashboard Space fed by the HF API) is common on the Hub; all code and text here are original to the estate. Estate proof surface: https://a11oy.net - GitHub org: https://github.com/szl-holdings


---
Governance: SZLHOLDINGS estate asset, provenance-governed (measured truth doctrine).

## Scope and data boundary

This repository is a live dashboard over the public Hugging Face API for org SZLHOLDINGS. It is a static Space with zero backend. Its clinical status and data-acceptance rules are UNKNOWN; the excerpt does not state that it is non-clinical or specify whether PHI or patient data are accepted.

## What this is NOT

- It is not a backend service; the excerpt specifies a static Space with zero backend.
- It is not documented as covering organizations beyond SZLHOLDINGS or sources beyond the public Hugging Face API.
- It is not documented as providing outputs beyond model/dataset/space counts, models updated in the last 24h, and a latest-modified models table.
- It is not documented as non-clinical or as accepting PHI or patient data; those properties are UNKNOWN.

## Python dashboard candidate

The existing static Space remains the published frontend. To exercise the
separate read-only WSGI candidate locally, run `python -B python_dashboard.py`
and open http://127.0.0.1:8000/. The process health endpoint is
`/healthz`; `/readyz` requires a fresh complete public observation;
`/api/snapshot` returns the same data as the HTML view. Partial results
return HTTP 503 with their evidence state and time window.

A provider retry hold is respected independently from the 60-second local
snapshot lifetime. `Retry-After` accepts bounded decimal seconds or a valid
UTC HTTP-date (including the legacy HTTP-date forms); invalid values fall back
to 60 seconds. Past dates cannot produce a negative hold, and a longer
provider hold is not shortened to the snapshot lifetime. Expired data reports
UNKNOWN until the next permitted refresh. Date conversion uses the local UTC
clock when receiving the header; hold scheduling uses the monotonic clock.
The collector refuses ambiguous JSON and a page received after
the overall observation budget. Undated records make the model ordering
and 24-hour update count incomplete.

The caller waits at most eight seconds per provider fetch within the
35-second observation budget. DNS, response headers and body reads occupy one
process-local daemon worker slot. A timed-out caller discards the late result;
further fetches report `UPSTREAM_BUSY` until that slot's I/O unwinds. Python
cannot forcibly cancel a blocked syscall, so a permanently stuck worker
fails closed rather than spawning unlimited upstream requests. Timeout and
busy states stop the remaining kinds in that observation (without changing
ordinary non-throttling HTTP error handling), so an unseen late upstream
response cannot lead to new requests within that refresh. Production
supervision and worker recovery remain separate runtime qualification gates.

Run `python -B -m unittest discover -s tests -q` (also with `-O`).
The standard-library server is for local verification. This candidate
does not change the Hub SDK, deployment, or production runner.
