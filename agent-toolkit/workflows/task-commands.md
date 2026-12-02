# Coordinate a task

The devbox image provides `devbox-workflow` on PATH. For a checkout-based Ubuntu installation, use the documented toolkit dependencies and create the matching launcher as the intended user:

```sh
source_cli="$(pwd -P)/agent-toolkit/workflow_cli.py"
launcher="$HOME/.local/bin/devbox-workflow"
mkdir -p "$HOME/.local/bin"
test "$launcher" -ef "$source_cli" || ln -sT -- "$source_cli" "$launcher"
export PATH="$HOME/.local/bin:$PATH"
devbox-workflow guide
```

Keep the checkout at that path for updates. To remove this user launcher, use `test -L "$launcher" && test "$launcher" -ef "$source_cli" && rm -- "$launcher"` with the same paths. The toolkit installer updates and removes the personal workflow guides through its existing manifest. Project task records stay with their checkout.

Run coordinator commands from the primary Git checkout or a directory inside it. The active Codex, Claude or Copilot session assigns its native workers and records their handoffs. `assign` records ownership. `handoff` prints a packet the coordinator can give the selected worker or independent reviewer. These commands make no provider calls. Records in `.devbox-workflow/` persist in the project directory across container restarts. Its local ignore file keeps the ledger out of ordinary Git commits. Use `status TASK --json` to export a task's evidence.

## Plan and assign

Declare the exact files or directories, acceptance criteria, and check commands up front. Use `--depends-on TASK` for an existing prerequisite. Extra criteria, checks and paths each take another flag. A check is parsed as an executable plus arguments and runs from the integrated checkout. Use the project's real test command. Shell pipelines require an explicitly declared shell command.

```sh
devbox-workflow add TASK-12 --title "Return the weather summary" \
  --path src/weather.py --path tests/test_weather.py \
  --criterion 'AC-1=The endpoint returns the documented weather summary' \
  --check 'weather=python3 -B -m unittest discover -s tests -p test_weather.py'
devbox-workflow assign TASK-12 --owner codex-coder-1 --role coder
devbox-workflow handoff TASK-12
```

For an implementation the user authorized following a Council decision, add `--council decisions/<run-id>` to `add`. This links the verified, agreed candidate and report. A discussion-only request ends at its decision report.

An unfinished prerequisite or another active task owning an overlapping path blocks assignment. For jobs with conflicting scopes, serialize the assignments. Each project permits three active coder assignments and five active assignments in total. In a shared checkout, ownership coordinates assignments and the workers follow their handoffs. For enforced checks on the paths brought back by a worker, create a managed worktree.

## Isolate and integrate when needed

From the primary checkout, use an unused sibling directory. The worktree starts at committed HEAD. The worker gets its path via a new handoff, writes there, and commits its changes in that checkout. Run the integration command from the primary checkout after the worker finishes.

```sh
devbox-workflow worktree TASK-12 --at ../weather-task-12
devbox-workflow handoff TASK-12
# After the worker's commit:
devbox-workflow integrate TASK-12
```

The tool checks the worker's history and changed paths and requires a clean task worktree. Resolve integration conflicts in the task worktree, commit the resolution, then retry. A successful integration retains the worktree. After delivery, its owner can run `git worktree unlock ../weather-task-12` and `git worktree remove ../weather-task-12`.

## Verify and close

Stop writes in the review scope. Capture the integrated snapshot and have an independent reviewer evaluate exactly that version. Give them the review handoff. Run the declared checks, record the actual evidence for each criterion, then record the reviewer's returned verdict and identity.

```sh
revision=$(devbox-workflow submit TASK-12)
devbox-workflow check TASK-12 weather
devbox-workflow handoff TASK-12 --for reviewer
# Substitute the observed evidence and actual reviewer identity:
devbox-workflow accept TASK-12 AC-1 --snapshot "$revision" --evidence 'tests/test_weather.py verified the response body'
devbox-workflow review TASK-12 --snapshot "$revision" --reviewer claude-reviewer-1 --verdict approve
devbox-workflow complete TASK-12
devbox-workflow status TASK-12
```

For an actionable defect, record `review --verdict changes_requested --finding 'R-1=location, defect, evidence and closure criterion'` with the task ID, reviewer and snapshot. This returns ownership to implementation. Integrate the fix and submit again. The coordinator records the independent recheck with `devbox-workflow resolve TASK-12 R-1 --reviewer claude-reviewer-1 --snapshot "$revision" --evidence 'actual verification'` using the **new** snapshot. Re-run the checks and criterion verification and obtain approval for that snapshot. For other changes after submission, `revise TASK-12` reopens implementation. To give up an unfinished assignment, `cancel TASK-12 --reason TEXT` releases its paths and preserves its record.

`status TASK-12 --json` exposes the declared command, actual exit status, snapshots, recorded acceptance evidence, findings, and reviewer verdicts. `complete` refuses stale or incomplete evidence. An interrupted check stays pending until the coordinator inspects its effects and explicitly runs `check TASK-12 weather --retry`. Normal test output goes to the terminal. Preserve any required raw logs in ignored build output or outside the checkout. When a check passes, cite the observation that demonstrates the criterion.

The snapshot covers Git HEAD, the index, tracked files and nonignored new files. The root workflow state directory and ignored untracked build outputs are excluded. Submodules, nested checkouts and unresolved index conflicts require a different verification workflow. Whole-project verification means unrelated source changes can require a new submission. Completion retains the historical snapshot as evidence. Reviewer identity and the quality of a check are evaluated by the coordinator. All agents sharing an OS user have that user's filesystem permissions.
