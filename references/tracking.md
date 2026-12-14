# Tasks, sessions, and handoffs

See [DevKit](../SKILL.md) for when to use the kit. Examples use `devkit.py` as shorthand for running the script next to `SKILL.md` from the project root.

## Find and resume work

```sh
devkit.py where
devkit.py load --brief
devkit.py load --brief --task "$task_id"
devkit.py task list --read-only --all
devkit.py task show "$task_id" --read-only
devkit.py search "rate limit" --limit 20
```

`where` honors `DEV_KIT_DIR`, then looks for an existing kit within the current Git repository. A nested repository uses its own kit. A new kit defaults to `docs/dev-kit/` at the Git root, or at the current directory outside Git. Run `init` from the intended project root when the user requests setup or persistent tracking.

A brief load shows the latest handoff date and commit when available, plus previews of open work, unresolved hypotheses, knowledge topics, and decisions. It uses the task linked in the handoff by default when one is available. Pass `--task ID` to focus on a different task. Check the date on recorded blockers and confirm whether they still apply. Pass `--tail 0` to omit the recent log or task history. Follow the output's pointers for the full records.

## Track tasks

```sh
devkit.py task add "Build upload endpoint"
devkit.py task start "$task_id"
devkit.py task add "Add rate limiting to upload" --parent "$task_id"
devkit.py task done "$task_id" --evidence "pytest tests/test_upload.py passed 6 tests"
devkit.py task drop "$follow_up_id" --evidence "The gateway already rate-limits the upload route"
devkit.py task move "$another_task_id" --top
```

Set `task_id` and the other example variables to the IDs on the last line of the corresponding `task add` calls. Use a test result, command output, or behavior you observed for `--evidence`, which is required for completion. Done and dropped tasks stay under `## Done` in `TASKS.md`. `task show` includes follow-up tasks and log entries mentioning the ID.

### Repair after a merge

`TASKS.md` and daily session logs use Git's union merge. Newly created tasks and hypotheses receive independent IDs. Existing numeric IDs still work. Full `load` reconciles copies of the same task, such as when one branch completed it and the other kept it open.

If two distinct records share a legacy ID, use the source branches to check which log entries, resolutions, and parent links belong to each record. Reconcile the IDs and their links together after reviewing that history. Commands that target the shared ID report the ambiguity. Previously logged renumbering is flagged when reading either task's history.

### Recover an interrupted write

Retry the same command or run full `load` to finish an interrupted task write or handoff. Read-only commands show the pending-write warning without applying changes. Repeating a completion with the same evidence returns the recorded result. For task creation or a handoff that may be retried after a lost response, pass `--request-id` with an identifier unique to that action, such as a UUID. Reuse the identifier when retrying. If recovery reports that the target file changed, compare the local `.devkit/pending.json` journal with the current file before resolving the conflict.

## Log meaningful events

```sh
devkit.py log "Uploads over 10 MB fail, possibly at the gateway" --kind hypothesis --task "$task_id"
devkit.py log "Gateway logs show the configured body-size limit rejected the request" --kind confirmed --resolves "$hypothesis_id"
devkit.py log "Waiting on access to staging logs" --kind blocker --task "$task_id"
```

The daily logs in `sessions/` preserve the history of events. Use `--kind finding` for a verified observation. When evidence settles a hypothesis, use `--kind confirmed` or `--kind refuted` with `--resolves` and the ID from the original hypothesis. The resolution inherits that hypothesis's task link. A transient failure belongs in progress or blockers until there is evidence it is a property of the project.

Record external effects such as an authorized deploy or migration after they happen. Include the environment, operation, and observed result so another session can verify the effect before deciding whether to repeat it.

## Hand off or recap

```sh
devkit.py handoff \
  --task "$task_id" \
  --changed "Upload endpoint and its tests are complete" \
  --in-progress "Gateway rate limit configuration" \
  --blockers "Waiting on staging log access" \
  --next "Open deploy/gateway.conf and check the configured request limit against the staging logs"
devkit.py recap --since YYYY-MM-DD --no-knowledge
```

A handoff rewrites `STATUS.md` and adds a session log entry. Include the file or subsystem, an action, and how to verify the result. The CLI captures the branch and commit when Git metadata is available. `recap` produces a Markdown starting point for a progress report or PR description. Review it for the intended audience before sharing it.
