# Zakuro notebooks

Runnable, self-contained notebooks covering the public Zakuro Python SDK (software development kit) —
no GPU, no private wheel index, and no pre-configured cluster required.

## Notebooks

| # | Notebook | Needs | What you reproduce |
|---|---|---|---|
| 1 | [`01_quickstart.ipynb`](01_quickstart.ipynb) | `zakuro-ai` | `@zk.fn`, `@zk.cls`, standalone in-process fallback, advisory CPU/GPU hints, and memory-cap enforcement |
| 2 | [`02_workers_and_transports.ipynb`](02_workers_and_transports.ipynb) | `zakuro-ai[worker]` | Real `zakuro-worker` subprocesses, cross-process PID proof, stateful `RemoteProxy`, HTTP vs QUIC throughput/latency benchmark, and mid-job `SIGKILL` failover |
| 3 | [`03_quic_resilience.ipynb`](03_quic_resilience.ipynb) | `zakuro-ai[worker]` | QUIC `idle_timeout=5.0` dead-worker detection, respawn recovery, and transparent reconnect-and-retry on a held connection |

Each notebook automatically installs `zakuro-ai` / `zakuro-ai[worker]` if missing in the active kernel.

## Reproduce on Google Colab via Colab CLI (`google-colab-cli`)

Install the official [Google Colab CLI](https://github.com/googlecolab/google-colab-cli) (command-line interface; Linux and macOS):

```bash
uv tool install google-colab-cli
# or: pip install google-colab-cli
```

On first use, `colab` signs in via OAuth2 in your browser (or pass `--auth=adc` after authenticating with Google Cloud Application Default Credentials).

### Option A — One-shot reproduction script (`colab run`)

`colab run` provisions a fresh Colab virtual machine (VM), executes [`../examples/colab_repro.py`](../examples/colab_repro.py), streams its results to stdout, and automatically stops the VM when finished:

```bash
# Run all suites (quickstart, workers, HTTP vs QUIC benchmark, fault tolerance, QUIC resilience)
colab run --timeout 0 examples/colab_repro.py

# Run only the HTTP vs QUIC transport benchmark with custom request count
colab run --timeout 0 examples/colab_repro.py --suite transport --requests 1000 --concurrency 16

# Keep the VM long enough to download a structured JSON report, then stop it
colab run --keep -s zakuro-repro --timeout 0 examples/colab_repro.py --output-json /content/zakuro_repro.json
colab download -s zakuro-repro /content/zakuro_repro.json ./zakuro_repro.json
colab stop -s zakuro-repro
```

### Option B — Execute notebooks directly on a Colab session (`colab exec`)

`colab exec -f <notebook.ipynb>` runs every code cell on the remote Colab kernel and writes an executed copy with outputs to `<basename>_output.ipynb` next to the input file:

```bash
colab new -s zakuro-nb
colab install -s zakuro-nb 'zakuro-ai[worker]'
colab exec -s zakuro-nb -f notebooks/01_quickstart.ipynb --timeout 0
colab exec -s zakuro-nb -f notebooks/02_workers_and_transports.ipynb --timeout 0
colab exec -s zakuro-nb -f notebooks/03_quic_resilience.ipynb --timeout 0

# Optional: export full session history as a notebook or Markdown log
colab log -s zakuro-nb -o zakuro_session.ipynb

# Always release the VM when done
colab stop -s zakuro-nb
```

> Pass `--timeout 0` (or a higher limit in seconds) because `colab exec` / `colab run` default to a 30 s idle-output timeout.

## Run locally

```bash
# One-shot script locally (via uv)
uv run examples/colab_repro.py

# Or interactive JupyterLab
pip install 'zakuro-ai[worker]' jupyterlab
jupyter lab notebooks/01_quickstart.ipynb
```

For full documentation, see [docs.zakuro-ai.com](https://docs.zakuro-ai.com) or [`../docs/index.md`](../docs/index.md).
