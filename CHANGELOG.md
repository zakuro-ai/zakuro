# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Version reconciliation (see [#233]).** The only published GitHub Release is
> `v0.2.0`. Versions `0.2.1`–`0.2.23` were stamped into `zakuro/__init__.py` by
> the `chore(release): … [skip release]` bot commits but were never published as
> GitHub Releases. The **[0.2.23]** entry below consolidates everything
> developed across that range. Going forward, the single source of truth for the
> version is `__version__` in `zakuro/__init__.py`, and each published release
> gets its own section here.

## [Unreleased]

### Changed — BREAKING: money, not credits (ADR 0027)

Zakuro credits (zkcr) are removed from every Zakuro project. Every balance,
price, charge and budget is real money in yen (decimal, up to 6 fractional
digits). 1 old credit = ¥150; all defaults are multiplied by 150. This is a
flag-day change: no backward-compatible aliases. Upgrade together with `zc`.

- `BrokerProcessor.get_credits()` → `get_balance()`, `add_credits(amount)` →
  `add_balance(amount)` (amount in yen); broker routes `/credits/{user}[/add]` →
  `/balance/{user}[/add]`.
- Response header `X-Zakuro-Credits-Remaining` → `X-Zakuro-Balance`
  (`X-Zakuro-Cost` is unchanged, now in yen). HTTP 402 now reads
  "Insufficient balance".
- `processor_options["budget_credits"]` → `processor_options["budget"]` (yen),
  sent as `budget` in `X-Zakuro-Requirements`.
- `ChatResult.charged_zkcr` → `ChatResult.charged`. The value comes from the
  `charged_zkcr` field the hub's `/infer` and `/transcribe` responses send (in
  yen despite the legacy name); a broker `/infer` reply's `charged` is still
  accepted.
- Worker defaults: `ZAKURO_PRICE_PER_HOUR` 3.6 → 540 (¥540/h),
  `ZAKURO_MIN_CHARGE` 0.001 → 0.15 (¥0.15).
- `Compute.price_per_hour` is documented in yen/h; the suggested
  `AdaptiveCompute(cost_coefficient=…)` starting point is now `0.0033`
  (was `0.5` per USD-ish unit).
- Docker: `docker/init-credits.sh` → `docker/init-balance.sh`; seed amounts,
  worker prices and the `users.balance` column (was `credits_balance`) are in
  yen. JWT scope example `admin:credits` → `admin:balance`.

### Added

- `Model.predict(inputs)` / `Model.predict(file=...)` calls the hub's
  `POST /api/models/{id}/predict` for models trained in L'Atelier (JSON
  `{"inputs": ...}` body or a multipart `file` upload) and returns the hub's
  task-shaped JSON answer — the call the hub's model-page snippets show.

### Fixed

- `ChatResult.charged` and `TranscriptResult.charged` were always `0.0` on the
  hub path: the hub's `/infer` and `/transcribe` send `charged_zkcr`. The SDK
  now reads `charged_zkcr`, falling back to `charged`.
- Hub `Model.chat()` sent the API key over plain `http://` to a non-loopback,
  non-mesh hub; it now raises `InsecureTransportError` first, like
  `transcribe()` and `predict()` (ZAKURO-0017).

## [0.2.34] - 2026-12-30

### Fixed
- A worker started by `Worker.spawn()` can import modules from the caller's script folder.
- A broker's HTTP 415 refusal raises `BrokerError` with the broker's message and code.
- `zk.AdaptiveCompute` now says that it is not part of the public package.
- `Task` reconciliation no longer reports agreement while a batch may still be charged.
- The README steps to run on another machine use the `zc` install script.

### Changed
- `Dataset.to_pandas()` gives CSV and TSV columns a type. Before, every column was text.

## [0.2.24] - 2026-09-07

### Added
- `zk.dataset("zc://owner/name")` — resolve, download and `.load()` marketplace
  datasets from the SDK; `zc dataset get` is the CLI counterpart ([#257]).
- `Authorization: Bearer` on `/infer` via `api_key=` or `ZAKURO_API_KEY`, so
  remote-mode brokers accept SDK inference calls ([#255]).
- `zakuro-wire` 0.2.0 (EnvelopeV2 / ChunkFrame / V2Message) and a crates.io
  publish workflow for workspace crates ([#256]).
- BSD-3-Clause `LICENSE` file ([#236]).
- Repository governance: `CODEOWNERS`, issue/PR templates, `SECURITY.md`, `CONTRIBUTING.md` ([#223]).

### Changed
- Public-repo CI now runs on GitHub-hosted runners; the benchmark job is manual-only ([#214], [#215], [#219], [#220]).
- All GitHub Actions are pinned to commit SHAs ([#237]).

### Fixed
- Cap `sentry-sdk` below 3 in the `observability` extra: 3.0 dropped the `send_default_pii` option, so `init_sentry` raised `TypeError: Unknown option 'send_default_pii'` whenever `SENTRY_DSN` was set (and mypy failed CI).
- `pip-audit` CVE exit codes are surfaced instead of being swallowed ([#238]).
- Removed broken notebook links from the README ([#239]).
- Added the missing `ci-local` task and clarified the contributor docs ([#240]).
- Repaired the PR pipeline (uv/go-task setup, deterministic NOTICE, SOPS check) ([#217], [#221]).

## [0.2.23] - 2026-05-17

Consolidated development line since `v0.2.0` (supersedes the unpublished
`0.2.1`–`0.2.22` source bumps).

### Added
- **Adaptive compute** — Adam-style context-aware worker allocator ([#93]); node lifecycle, warmup, and mesh-adaptation bench ([#95]); health-aware dispatch with a background probe thread ([#96]); performance-drift detection with soft demotion ([#97]); bandwidth- and price-aware routing plus public API ([#104]); region/rack-aware topology hints ([#108]); per-dispatch allocation decision log with a non-blocking writer ([#176]).
- **Transports** — QUIC transport, `zk.Worker`, and in-process standalone mode ([#92]); QUIC retry-on-failure with a 5 s idle timeout ([#100]).
- **Wire protocol** — `zakuro-wire` v0.2 `EnvelopeV2` + `ChunkFrame` substrate and streaming reassembler ([#174], [#175]); Python postcard + HMAC codec ([#117]); `safe_loads` on `/execute` and the QUIC handler ([#117]); `PayloadCache` with `bsdiff4` delta-apply ([#174]).
- **Auth & transport security** — Ed25519 JWT verification with FastAPI scope middleware, wired onto `/execute` and `/info` ([#116]); mTLS substrate (cert loading, peer identity) wired into uvicorn and aioquic ([#115]); SOPS + age in-tree secret encryption ([#118]).
- **Observability** — structured JSON logging via structlog ([#125]); Prometheus `/metrics` endpoint and collectors ([#124]); OpenTelemetry tracing via OTLP/HTTP ([#123]); Sentry integration for worker and client ([#128]); SLOs, burn-rate alerts, and a Grafana overview ([#127], [#129]).
- **Worker & ops** — `/live` and `/ready` probes, continuous-bench CI, the stability policy, and mkdocs docs site ([#151]); hardware-capability reporting on `/info`; CLI args and a module entry point for programmatic launch; full platform image on the compute base with an s6 worker service; `linux/arm64` multi-arch images; two-node Tailscale isolation for dev meshes.

### Changed
- Cross-repo coherence mechanisms locking `zakuro` ↔ `zc` state ([#166]).

## [0.2.0] - 2026-02-15

Distributed compute with broker integration — the first published release on the
0.2 line. See the [v0.2.0 GitHub Release](https://github.com/zakuro-ai/zakuro/releases/tag/v0.2.0).

[Unreleased]: https://github.com/zakuro-ai/zakuro/compare/v0.2.0...HEAD
[0.2.23]: https://github.com/zakuro-ai/zakuro/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/zakuro-ai/zakuro/releases/tag/v0.2.0

[#233]: https://github.com/zakuro-ai/zakuro/issues/233
[#92]: https://github.com/zakuro-ai/zakuro/pull/92
[#93]: https://github.com/zakuro-ai/zakuro/pull/93
[#95]: https://github.com/zakuro-ai/zakuro/pull/95
[#96]: https://github.com/zakuro-ai/zakuro/pull/96
[#97]: https://github.com/zakuro-ai/zakuro/pull/97
[#100]: https://github.com/zakuro-ai/zakuro/pull/100
[#104]: https://github.com/zakuro-ai/zakuro/pull/104
[#108]: https://github.com/zakuro-ai/zakuro/pull/108
[#115]: https://github.com/zakuro-ai/zakuro/issues/115
[#116]: https://github.com/zakuro-ai/zakuro/issues/116
[#117]: https://github.com/zakuro-ai/zakuro/issues/117
[#118]: https://github.com/zakuro-ai/zakuro/issues/118
[#123]: https://github.com/zakuro-ai/zakuro/issues/123
[#124]: https://github.com/zakuro-ai/zakuro/issues/124
[#125]: https://github.com/zakuro-ai/zakuro/issues/125
[#127]: https://github.com/zakuro-ai/zakuro/issues/127
[#128]: https://github.com/zakuro-ai/zakuro/issues/128
[#129]: https://github.com/zakuro-ai/zakuro/issues/129
[#151]: https://github.com/zakuro-ai/zakuro/pull/151
[#166]: https://github.com/zakuro-ai/zakuro/pull/166
[#174]: https://github.com/zakuro-ai/zakuro/issues/174
[#175]: https://github.com/zakuro-ai/zakuro/issues/175
[#176]: https://github.com/zakuro-ai/zakuro/issues/176
[#214]: https://github.com/zakuro-ai/zakuro/pull/214
[#215]: https://github.com/zakuro-ai/zakuro/pull/215
[#217]: https://github.com/zakuro-ai/zakuro/pull/217
[#219]: https://github.com/zakuro-ai/zakuro/pull/219
[#220]: https://github.com/zakuro-ai/zakuro/pull/220
[#221]: https://github.com/zakuro-ai/zakuro/pull/221
[#223]: https://github.com/zakuro-ai/zakuro/pull/223
[#236]: https://github.com/zakuro-ai/zakuro/pull/236
[#237]: https://github.com/zakuro-ai/zakuro/pull/237
[#238]: https://github.com/zakuro-ai/zakuro/pull/238
[#239]: https://github.com/zakuro-ai/zakuro/pull/239
[#240]: https://github.com/zakuro-ai/zakuro/pull/240
