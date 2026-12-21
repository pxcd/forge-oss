# Forge

Forge runs a repository-scoped workflow from OpenCode Desktop or the command line.
A Python 3.12 service handles dispatch, verification and cancellation. An OpenCode
2.4.2 server-side plugin registers `/forge`. The bridge forwards commands through
a private Unix socket. Desktop connects to the actual OpenCode server through
its Add server menu. Forge needs no MCP server or target-repo scaffold.

## Pilot

Use a **disposable Git checkout** approved for the selected cloud inference.
Forge accepts one requirement and an explicit set of existing tracked files.
Each job starts from a clean checkout, applies scoped replacements, runs its
ordered verification commands against one captured candidate, and leaves the
resulting changes available locally. Verification runs in the captured tree
without Git metadata. A project may explicitly stage copies of ignored
dependency directories into the verifier's workspace. Configure trusted
verifiers that keep source and copied dependencies read-only and put build
outputs in separate paths. Forge checks inputs between commands and does not
provide OS-level write isolation or detect a change restored inside one command.

Cartman plans and Stan reviews using GPT-6.2 Sol Medium. Butters and Kyle both
use Inkling 2 Mini in LM Studio, with separate sessions for coding and
independent QA. The four Forge worker sessions have tools denied, and the
bridge removes tools before inference. The LM Studio roles use JSON schemas and a two-step ceiling.
A one-step ceiling can inject an assistant prefill that Splash rejects. Forge applies the bounded edit and runs the configured verifier itself.
PASS requires the real exit status and both verdicts on the same snapshot.
Reviewers receive the full candidate diff, observed Git scope, and the frozen
verifier receipt with bounded output. A
verdict without the required fields blocks the run. Jobs stop on a failed gate,
an unsupported verdict or a transport timeout. Forge does not retry a worker
or rerun a gate. Native provider transport behavior remains OpenCode's.

The role sessions appear as named, standalone OpenCode sessions. OpenCode
2.4.2 auto-resumes a parent when a native child finishes, so Forge groups
sessions through their shared run ID instead. Use `/forge status` and
`/forge cancel` in the initiating session. To cancel from a CLI handoff, use
the run ID. The normal OpenCode Stop action applies to the selected OpenCode
session and is distinct from cancelling the entire Forge job.

### Local setup

Create a private directory for the dedicated OpenCode server and a separate
private state directory for Forge. Save the OpenCode template as
`$FORGE_OC_HOME/config/opencode/opencode.json`. Use your checkout’s absolute
`bridge` directory path and set its socket option to the absolute path of
`$FORGE_STATE/forge.sock`. The template includes the LM Studio loopback endpoint
and the Inkling 2 Mini model for Butters and Kyle. Use the dedicated server's
normal sign-in for Sol. Disable target checkout configuration discovery on
this server so native scaffold hooks remain owned by the main OpenCode server. Forge reads the target's project-owned AGENTS.md
for the assignment and passes relevant policy with the work and review.
Check that LM Studio can load the model with the configured 131,072-token
context before testing the full hybrid route.

Copy `forge.example.json` to a private config file and fill in the exact
canonical Git root, editable files and verifier arguments. Use `files` for
multi-file scope. Use an array of argument arrays for ordered checks, or one
argument array for a single check. Optional `dependencies` names ignored
top-level directories such as `node_modules` to copy into the verifier.
`tool_path` supplies an explicit tool search path when required. Set
`synthetic_cloud_ok` for synthetic fixtures or `public_cloud_ok` for a
disposable checkout approved to send public source and scoped verification
evidence to Cartman and Stan. Treat those fields as per-checkout approval.

Set `FORGE_OC_HOME`, `FORGE_STATE` and `FORGE_CONFIG` to those absolute paths.
Set `FORGE_OPENCODE_PASSWORD` privately. It is the server connection password,
separate from upstream provider credentials. Start the dedicated server:

```sh
XDG_CONFIG_HOME="$FORGE_OC_HOME/config" \
XDG_DATA_HOME="$FORGE_OC_HOME/data" \
XDG_STATE_HOME="$FORGE_OC_HOME/state" \
XDG_CACHE_HOME="$FORGE_OC_HOME/cache" \
OPENCODE_SERVER_PASSWORD="$FORGE_OPENCODE_PASSWORD" \
OPENCODE_DISABLE_PROJECT_CONFIG=1 \
FORGE_STATUS_SECRET="$FORGE_STATUS_SECRET" \
opencode serve --hostname 127.0.0.1 --port 18779
```

In a shell at the Forge checkout root, set `FORGE_ROOT` to that checkout’s
absolute path. Keep it set for the CLI examples below. With the dedicated
server running, start Forge using its project-local launcher:

```sh
FORGE_ROOT="$(pwd -P)"
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" --config "$FORGE_CONFIG" start
```

Add `http://127.0.0.1:18779` in Desktop with the server password. In a session whose location
is the configured fixture root, enter `/forge <requirement>`. The socket CLI
can check the service with `status` and stop it with `stop`, using the same
`--state` argument as above.

### Use the Desktop composer

Run native OpenCode on a private upstream port (for example `18780`) using its
dedicated config and credentials. Point `forge.json` at that upstream and start
Forge normally. Use the same private `FORGE_STATUS_SECRET` (at least 24 ASCII
characters) in the dedicated OpenCode and gateway processes. Keep the
`forge-status` provider URL pointed at the gateway’s loopback port. Run the
gateway from the Forge checkout:

```sh
python3.12 -m forge.gateway --port 18779 --upstream-port 18780 --state "$FORGE_STATE"
```

Connect Desktop to the gateway on `127.0.0.1:18779` using the dedicated
OpenCode password. Open a configured project, create a new chat, and send a
plain task prompt. The gateway preserves the native message and starts a local status stream in the same chat. A submission starts one
Forge job using the native message ID. The parent chat streams progress and
the terminal result from Forge’s receipts with no model inference. The named
worker chats still carry the actual model calls. Retrying the same message ID
reuses its admission receipt. Task prompts only target explicitly
configured Git roots, and failures do not start a native fallback turn.

`/ship` still requires an explicit command and confirmation. The pilot
accepts plain text without attachments, agent mentions, or selected skills.
Use the Forge commands for workflow controls on this connection.

### Invoke from Codex

The CLI creates the initiating OpenCode session at the exact configured root
and returns the run and session IDs as JSON. Give it the task, acceptance
criteria and any relevant checkpoint in the goal. A handoff goes through the
same workflow as `/forge`.

```sh
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" run \
  --repo "$FIXTURE_ROOT" --goal 'Set the fixture value to 2.'
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" watch --run-id "$FORGE_RUN_ID"
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" cancel --run-id "$FORGE_RUN_ID"
```

The state directory retains `<run-id>/run.json` and `gate.log`. Cancellation
halts future phases and interrupts an active worker or verification process.
Any completed edit remains available for inspection. A service interruption
without a terminal receipt is reported as BLOCKED on the next status lookup.

### Prepare delivery

```sh
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" prepare \
  --run-id "$FORGE_RUN_ID" --base main
```

This checks the reviewed candidate, exact current feature branch, local base,
and allowed dirty paths. Gitleaks scans each reviewed file's full candidate
contents. Forge records the patch and file hashes, verification results, and
reviewer session IDs in `delivery.json`. The receipt covers changes to an
existing feature branch directly off the local base. It is local preparation
and does not establish hosted CI, PR approval, or merge authorization.

### Ship through GitHub

The Forge bridge also registers `/ship` on the dedicated OpenCode server. Run
it in the chat that started a passing Forge job. Review the full patch in the
native question and choose **Ship this patch**. The Forge gateway shows shipping
progress and the final result in that same Desktop chat. From Codex or a shell,
the same operation is available in two calls:

```sh
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" ship --run-id "$FORGE_RUN_ID"
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" ship --run-id "$FORGE_RUN_ID" --confirm "$PREVIEW_TOKEN"
"$FORGE_ROOT/bin/forge" --state "$FORGE_STATE" ship-status --run-id "$FORGE_RUN_ID"
```

Enable GitHub delivery per checkout by adding a `shipping` object to its Forge
policy. For a repo that enforces separate owner acceptance, use a policy like:

```json
{
  "repository": "owner/repo",
  "base": "main",
  "checks": {
    "Build and test": "github-actions",
    "AI review": "github-actions"
  },
  "review_check": "AI review",
  "record_review": true,
  "owner_acceptance": true
}
```

The repo must have one GitHub `origin` for fetch and push, squash merges
enabled, and strict branch protection enforced for admins, with force-push and
branch deletion disabled on the default branch. Strict protection requires the
exact reviewed feature head to stay up to date at merge time. Pin the exact check
names and GitHub App slugs. The existing authenticated `gh` account must be
authorized to publish and to invoke the repo's exact-head review recorder.
Forge uses the standalone `.github/scripts/record-ai-review.py` from the
verified default branch. The recorder runs in an isolated receipt directory and
must support `--repo`, `--pr`, `--head`, `--base`, `--model`, `--verdict`, and
`--report` without relying on checkout-relative files. Use the bundled
`.github/workflows/ai-review.yml` protocol. It publishes an immutable exact-head
artifact and an `AI review receipt` check with external ID
`ai-review-v1:<pr>:<head>:<base>:<run>` and the complete submitted report in
the summary. If the required check is the separate `AI review` gate, its
external ID is `ai-review-gate:<pr>` and its summary links the exact receipt
on a `Receipt: <check URL>` line. Forge installs neither the workflow nor any
GitHub privileges in downstream projects.

Forge revalidates the approved patch before staging, scans full contents of the
changed files, commits the exact patch, and pushes only a matching or new
feature branch. A fresh Stan session reviews the committed PR diff. Forge pins
the squash-merge request to that head and waits for the configured CI and
new review check. After merge, it fast-forwards the clean local default
branch, verifies the merged tree, and cleans up the local feature branch.
Remote deletion follows the repository's GitHub auto-delete setting. Keep one
operator in control of the PR and its target during a shipment. GitHub's
squash API pins the head SHA. Forge checks the target and verifies the merged
parent and tree, but GitHub offers no atomic target-ref precondition.

`/ship status`, `/ship resume`, and `/ship cancel` inspect or control the
shipment. When project policy requires separate owner acceptance, finish the
applicable manual checks and send `/ship accept <exact-head>`. The CLI
equivalents are `ship-status`, `ship-resume`, `ship-cancel`, and
`ship-accept --head <exact-head>`, each with the Forge run ID. Forge stores
checkpoints in `shipment.json`. If the branch, base, or policy changed,
start a fresh review. If a merge already occurred and local verification
blocks, the checkpoint preserves that merged commit.

This path currently ships a passing Forge run with an uncommitted patch on
a feature branch directly off the local default branch. Unrelated changes,
oversized previews, and outgoing commit stacks block preparation. The
checkout's manual checks and protected-branch rules still apply.

### Add an OpenCode command

Put one module per slash command in `bridge/commands/` and list it in
`bridge/commands/index.js`. Each module declares its name and description,
turns the arguments into a Forge request, and formats the response. The
registry supplies the current OpenCode session and sends status messages
without starting inference. Reuse an existing Python action when it fits.
Add new workflow behavior on the Python side so Desktop and CLI callers
can share it.

### Checks

```sh
python3.12 -m unittest discover -s tests -v
PYTHONPATH=. python3.12 tests/native_smoke.py
```

The native smoke test covers the slash command, the Codex CLI, interruption
of an active native worker, approval and cancellation of the native `/ship` form, and submission of a
plain prompt through the gateway. Shipping acceptance uses a disposable Git remote and a fake
GitHub host. OpenCode sessions are real and model responses are simulated. It needs neither cloud credentials nor a loaded local model.

### Boundary

This is a single-writer pilot for trusted fixtures. OpenCode permissions
prevent worker tool actions. The Python verifier runs as the local OS user and
therefore must be explicitly configured by that user. It has no OS sandbox.
The checkout authorization covers system context OpenCode may attach to a
session in addition to the explicit request. Use trusted disposable checkouts.
Production migration and changing a repo’s GitHub protections remain separate.

## License

Forge is licensed under the [Apache License, Version 2.0](LICENSE).
