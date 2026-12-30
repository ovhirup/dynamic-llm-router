# Demo sample

For a tested local job with no AI CLI or account, follow the
[README quickstart](../../README.md#quickstart-no-ai-account-needed) after installation:

```sh
sh examples/demo/setup.sh --quickstart /tmp/dlr-quickstart
```

Run from the DLR checkout with its virtual environment active. Use a new path on
each run: an existing destination is refused. The script uses only Python, Git,
and the installed router. It creates an isolated demo policy, an unmetered custom
worker named `demo`, and state beside the sample. It runs doctor, preflight,
and a run-job that adds negate and its test, then prints the committed job JSON.
The worker is deterministic Python, with no model or signed-in account. Tests
and leak checks run normally. It never pushes or changes the sample's main.

To create just the sample and three sibling clones for the advanced recording
walk-through, run:

```sh
sh examples/demo/setup.sh "$HOME/dlr-demo/sample"
```

This creates a tiny Python package, a passing unittest suite, `DONE_CHECK.md`, and
committed task files. The local clones are `repo-codex`, `repo-cursor`, and
`repo-claude` beside the sample. No network or package installs are involved.
A second run refuses if the sample or a clone already exists.

The tasks each have a done check and allowed paths. `run-parallel.sh` starts
three jobs, one per clone, and saves watch frames. Those jobs use real signed-in
worker CLIs and the `llm-router` command on PATH; they are separate from the
account-free quickstart. See the [demo guide](../../docs/demo.md).
