<p align="center">
  <img alt="Zakuro" src="imgs/zakuro-banner.png">
</p>

<h3 align="center">Run Python functions on local or remote Zakuro workers with zero boilerplate.</h3>

<p align="center">
  <a href="https://pypi.org/project/zakuro-ai/"><img alt="PyPI" src="https://img.shields.io/pypi/v/zakuro-ai?color=blue"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-3.10%2B-blue">
  <img alt="License" src="https://img.shields.io/github/license/zakuro-ai/zakuro.svg?color=blue">
</p>

<p align="center">
  <a href="https://docs.zakuro-ai.com"><b>Documentation</b></a> •
  <a href="https://docs.zakuro-ai.com/start/quickstart">Quickstart</a> •
  <a href="https://docs.zakuro-ai.com/reference/python-sdk">API reference</a> •
  <a href="CHANGELOG.md">Changelog</a>
</p>

---

Decorate a function, point Zakuro at local worker processes or mesh nodes, and dispatch calls or batched `Task`s over HTTP or QUIC. Your function code doesn't change.

## Try it in one command

```bash
git clone https://github.com/zakuro-ai/zakuro && cd zakuro
uv run demo.py
```

[`uv`](https://docs.astral.sh/uv/getting-started/installation/) installs the published `zakuro-ai` package into a throwaway environment and starts three workers on your machine. They count the primes below 100,000,000 in 200 chunks, and a third of the way in one worker is killed with no warning. On an Apple-silicon Mac it takes 6 s from `git clone` to this, install included (17 s on a 2017 Intel laptop):

```
   50/200 [######..................]   calls sent: w0  21   w1  19   w2  25
  !! killing worker-1 (pid 41675) mid-job

   75/200 [#########...............]   calls sent: w0  31   w1  29   w2  35
  100/200 [############............]   calls sent: w0  46   w1  37 (down)   w2  49
  ...
  200/200 [########################]   calls sent: w0 103   w1  37 (down)   w2 100

  primes below 100,000,000: 5,761,455  (known answer 5,761,455) -- correct
  200/200 calls succeeded, 0 lost; 1 call(s) hit the dead worker and were resent elsewhere
  worker-1 marked down; finished in 3.1 s
```

No GPU, no Docker, no account.

## Reproduce on Google Colab (CLI)

Reproduce the quickstart, HTTP vs QUIC transport benchmark, worker failover, and QUIC resilience checks on a fresh Google Colab VM from your terminal with [`google-colab-cli`](https://github.com/googlecolab/google-colab-cli):

```bash
uv tool install google-colab-cli
colab run --timeout 0 examples/colab_repro.py
```

`colab run` provisions a Colab runtime, executes [`examples/colab_repro.py`](examples/colab_repro.py), prints the measured table, and automatically releases the VM on completion. Pass `--suite transport --requests 1000 --concurrency 16` to tune individual suites, or run the script locally with `uv run examples/colab_repro.py`.

## Use it

```bash
pip install 'zakuro-ai[worker]'
```

```python
import zakuro as zk

@zk.fn
def square(x: int) -> int:
    return x * x

worker = zk.Worker.spawn()                               # start a worker on this machine
print(square.to(worker.compute(verify=False))(7))        # → 49, executed on the worker
worker.stop()
```

A spawned worker can import the modules in your script's folder. If you start `zakuro-worker` yourself, set `PYTHONPATH` to your code's folder.

To run across your own machines, install `zc`, the Zakuro broker and CLI, on each one. There are prebuilt binaries for Linux (x86-64 and arm64, glibc) and Apple-silicon Macs:

```bash
curl -fsSL https://get.zakuro-ai.com/zc | bash
zc login                               # sign in in the browser, with the same account everywhere
sudo -E "$(command -v zc)" connect     # join the mesh
```

On each machine that will run your functions, also start a worker with `zc share`. It needs Docker or Incus (`zc doctor` says what is missing). It offers the machine to the mesh, and `zc unshare` stops it.

Run `zc login` as yourself, not with `sudo`: it also gives this machine its own mesh identity. Joining the mesh brings up a WireGuard tunnel, so it needs `wireguard-tools` (apt or Homebrew) and root. `-E` keeps your sign-in, and the full path is there because `sudo` may not look where `zc` was installed.

Then address a machine on the mesh by its node, not its IP. `zc ls` shows each node's `zc://` address (in Python, `.uri` on each entry of `zk.nodes()`), and the address survives the machine moving:

```python
square.to(zk.Compute(uri="zc://node-dd715b7f0a1c2e34", verify=False))(7)
```

**A plain Python function runs only on machines signed in to your own account.** A machine of another account, including one in a shared squad, refuses it with `UNTRUSTED_CLOUDPICKLE_FORBIDDEN`, because running it would execute your pickled code there.

A node with no free worker of its own forwards the call to another machine, which is paid, so give it a budget in yen: `square.to(zk.Compute(uri="zc://node-dd715b7f0a1c2e34", verify=False, processor_options={"budget": 10}))(7)`. Without one the broker answers `BUDGET_REQUIRED`. A budget does not lift the rule above.

Everything else is in the **[documentation](https://docs.zakuro-ai.com)**: [install options](https://docs.zakuro-ai.com/install/zakuro), [concepts](https://docs.zakuro-ai.com/zakuro/concepts), [choosing a transport](https://docs.zakuro-ai.com/guides/choosing-a-transport), [the zc broker](https://docs.zakuro-ai.com/zc/broker) and the [Python API reference](https://docs.zakuro-ai.com/reference/python-sdk). For ML training on top of Zakuro, see [Sakura](https://github.com/zakuro-ai/sakura).

---

<p align="center">
  If Zakuro is useful to you, a ⭐ helps other people find it, and it's the easiest way to follow new releases.<br>
  <a href="CONTRIBUTING.md">Contributing</a> • <a href="SECURITY.md">Security</a> • <a href="LICENSE">BSD-3-Clause</a>
</p>
