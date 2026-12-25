# dev-kit

dev-kit is a Python CLI and coding-agent skill for picking up where the last development session left off. It keeps the next step, task history, verified project notes, and architecture decisions in Markdown alongside your code.

## Quick start

You’ll need Git to clone the repository and Python 3.8 or later to run the CLI. From the root of the project you want to track, run these commands.

```sh
git clone https://github.com/sanjay-np/dev-kit.git ../dev-kit
python3 ../dev-kit/devkit.py where
python3 ../dev-kit/devkit.py init
python3 ../dev-kit/devkit.py load
```

`where` prints the destination before `init` creates any project files. It will usually be `docs/dev-kit/` under your project root. `init` can be run again safely, and `load` prints a summary of the kit. If you already have a checkout, use its path to `devkit.py` in the examples.

## Example workflow

This example records the test command and leaves a handoff for a project with a `make test` target.

```sh
task_id=$(python3 ../dev-kit/devkit.py task add "Document the local test command" | tail -n 1)
python3 ../dev-kit/devkit.py task start "$task_id"
make test
python3 ../dev-kit/devkit.py note setup "Run make test from the project root." \
  --section Test --source Makefile
python3 ../dev-kit/devkit.py show setup
python3 ../dev-kit/devkit.py task done "$task_id" \
  --evidence "make test passed and show setup lists it under Test"
python3 ../dev-kit/devkit.py handoff \
  --task "$task_id" \
  --changed "Documented the local test command" \
  --next "Run make test before starting the next change"
```

In the next session, run `python3 ../dev-kit/devkit.py load --brief` from the project root. Under **Next step**, you’ll see “Run make test before starting the next change.” The summary also shows the linked task, its last verified result, and unresolved hypotheses. Pass `--task ID` to focus on a different task.

## What gets stored

| Path under `docs/dev-kit/` | Contents |
| --- | --- |
| `STATUS.md` | Latest handoff, including changes, blockers, and the next step |
| `TASKS.md` | Open tasks and completed or dropped tasks, with verification evidence for completed work |
| `knowledge/` | Verified facts about architecture, design, security, production, setup, conventions, and gotchas |
| `decisions/` | Numbered architecture decision records, including superseded decisions |
| `sessions/` | Append-only daily logs for progress, findings, hypotheses, and handoffs |

Commit these files with the project so the notes travel with the code. Refer to credentials by environment variable name or vault path when writing notes.

`init` warns you if Git ignores the kit. If your `.gitignore` excludes `docs`, add these lines after that rule to keep the kit and leave everything else in `docs/` ignored.

```gitignore
!/docs/
/docs/*
!/docs/dev-kit/
```

The CLI uses `DEV_KIT_DIR` when set. Otherwise it looks upward within the current Git repository for an existing kit, then uses `docs/dev-kit/` at that repository's root. Outside Git, it looks upward for an existing kit and falls back to `docs/dev-kit/` in the current directory.

## Command reference

| Command | Use it to |
| --- | --- |
| `load --brief` | Read the latest handoff and a short preview of tasks, history, and decisions |
| `task list --read-only --all` | See open, completed, and dropped tasks without applying merge repairs |
| `task show ID --read-only` | Read a task’s details and linked log entries without applying merge repairs |
| `log "Finding" --kind finding --task ID` | Record a finding and link it to a task |
| `search "test command" --limit 20` | Find lines containing all the words, showing up to 20 matches |
| `decision new "Decision title"` | Create a decision record to fill in |
| `check` | Flag knowledge entries that reference missing files, folders, npm scripts, or make targets |
| `recap --since YYYY-MM-DD` | Generate a Markdown progress summary |

Run `python3 ../dev-kit/devkit.py --help` for all commands or add `--help` after a command to see its options.

## Use as an agent skill

Copy `SKILL.md`, `devkit.py`, `LICENSE`, and `references/` into the skill directory for your agent. The paths below are relative to the project root.

| Agent | Project skill directory | Documentation |
| --- | --- | --- |
| Codex | `.agents/skills/dev-kit/` | [Codex skills](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills) |
| Claude Code | `.claude/skills/dev-kit/` | [Claude Code skills](https://code.claude.com/docs/en/skills#choose-where-skills-load) |

For example, to install the skill for Codex using the checkout from Quick start, run the following from your project root.

```sh
skill_dir=.agents/skills/dev-kit
mkdir -p "$skill_dir"
cp ../dev-kit/SKILL.md ../dev-kit/devkit.py ../dev-kit/LICENSE "$skill_dir/"
cp -R ../dev-kit/references "$skill_dir/"
```

For Claude Code, use `.claude/skills/dev-kit` as `skill_dir`. To create a kit, ask the agent to set up DevKit or to track progress across sessions. For an existing kit, ask, “Use dev-kit to load this project’s context and summarize the next step.” See the [skill workflow](SKILL.md) for guidance on recording findings and leaving handoffs.

### Load the kit automatically in Claude Code

By default, the agent decides when to use the skill. To give it the latest handoff at the start of every session, add this optional [`SessionStart` hook](https://code.claude.com/docs/en/hooks#sessionstart) to `.claude/settings.json` in your project. If the file already has a `hooks` section, add the `SessionStart` entry to it.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "cd \"$CLAUDE_PROJECT_DIR\" && if [ -f docs/dev-kit/TASKS.md ]; then python3 .claude/skills/dev-kit/devkit.py load --brief 2>&1; fi",
            "timeout": 30
          }
        ]
      }
    ]
  }
}
```

The hook expects the skill in `.claude/skills/dev-kit/` and the kit in `docs/dev-kit/`, and prints nothing if the project has no kit. `load --brief` only reads the kit. Commit `.claude/settings.json` to share the hook with your team, or use `.claude/settings.local.json` to keep it to yourself. The command needs a POSIX shell.

## License

dev-kit is available under the [MIT License](LICENSE).
