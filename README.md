# dev-kit

dev-kit is a Python CLI and coding-agent skill for picking up where the last development session left off. It keeps the next step, task history, verified project notes, and architecture decisions in Markdown alongside your code. It uses only the Python standard library, so there is nothing else to install.

- [The problem it solves](#the-problem-it-solves)
- [How many tokens it saves](#how-many-tokens-it-saves)
- [Quick start](#quick-start)
- [Example workflow](#example-workflow)
- [What gets stored](#what-gets-stored)
- [Command reference](#command-reference)
- [Use as an agent skill](#use-as-an-agent-skill)
- [Limits](#limits)
- [Development](#development)

## The problem it solves

A coding agent starts each new session without knowing what happened in the last one. You explain the project again, or the agent rereads files to work out where things stand. People have the same trouble when they return to a project after a few weeks or take over someone else’s work.

| Without a record | With dev-kit |
| --- | --- |
| The agent rereads code to find out what was in progress | `load --brief` prints the next step, open tasks, blockers, and unresolved hypotheses |
| A fix that already failed gets tried again | Hypotheses are logged, then marked confirmed or refuted, and `search` finds them |
| A task is called done but nobody checked it | `task done` needs `--evidence`, such as a test result |
| Nobody remembers why a choice was made | Decision records keep the reasons, including for decisions that were later replaced |
| Notes describe files that no longer exist | `check` lists notes that mention missing files, folders, npm scripts, or make targets |
| History stays in one tool’s chat log | Everything is Markdown in your repository, readable by any agent or person |

It is most useful for work that spans several sessions, agents, or people. A quick question or one-off edit doesn’t need it.

## How many tokens it saves

An agent can resume from `load --brief`, which stays small as the project history grows. Each list in it stops at 10 lines of 240 characters and tells the agent where to find the rest.

The table compares it with reading every Markdown file in the kit. The sample kits were built with dev-kit’s own commands, using two new tasks, several log entries, one note, and one handoff per session.

| Sessions recorded | `load --brief` | Full `load` | Every file in the kit | Saved by `load --brief` |
| ---: | ---: | ---: | ---: | ---: |
| 5 | 530 | 940 | 5,200 | 90% |
| 20 | 1,000 | 1,400 | 19,300 | 95% |
| 50 | 1,500 | 2,600 | 48,100 | 97% |
| 100 | 1,500 | 4,300 | 95,200 | 98% |

These are token counts from the `o200k_base` tokenizer. Other models count differently, so treat them as estimates. In a 50-session kit with much longer entries, the brief was about 2,300 tokens.

**The percentages compare two ways of reading the same history.** They don’t mean your total token bill drops by that much. The saving compared with not using dev-kit depends on how much code your agent would otherwise reread, and that hasn’t been measured.

You can weigh that against what dev-kit costs:

| What the agent reads | Tokens | When |
| --- | ---: | --- |
| Skill name and description | 75 | Every session |
| `SKILL.md` | 720 | When the agent uses the skill |
| `load --brief` | 500 to 1,500 | When resuming work |
| `references/tracking.md` | 1,100 | Only if the agent needs the detailed guide |
| `references/knowledge.md` | 700 | Only if the agent needs the detailed guide |

Resuming typically costs 1,200 to 2,200 tokens, about the same as reading a 200-line source file. If the handoff spares the agent more reading than that, you come out ahead. For scale, reading this repository’s `devkit.py` once takes about 16,500 tokens. Recording tasks, notes, and handoffs also uses some tokens, which aren’t included here.

To check your own kit, count the characters and divide by 3 for a rough token count.

```sh
python3 ../dev-kit/devkit.py load --brief | wc -c
find docs/dev-kit -name '*.md' -exec cat {} + | wc -c
```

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

In the next session, run `python3 ../dev-kit/devkit.py load --brief` from the project root. The output starts like this.

```text
=== Handoff
Last handoff: 2026-12-25 16:10
Git: branch main @ 1f72680, 1 uncommitted file(s)
Task: T-989689a2ae1a4231
Next step: Run make test before starting the next change
Blockers: none
In progress: nothing
Changed this session: Documented the local test command

=== Task context
- [x] T-989689a2ae1a4231 Document the local test command · added 2026-12-25 · started 2026-12-25 · done 2026-12-25 · evidence: make test passed and show setup lists it under Test
Last verified result: 2026-12-25 make test passed and show setup lists it under Test
```

The rest lists open tasks, unresolved hypotheses, recent task history, knowledge topics, and decisions. It also warns you if the handoff was written on a different Git branch. Pass `--task ID` to focus on a different task.

## What gets stored

| Path under `docs/dev-kit/` | Contents |
| --- | --- |
| `STATUS.md` | Latest handoff, including changes, blockers, and the next step |
| `TASKS.md` | Open tasks and completed or dropped tasks, with verification evidence for completed work |
| `knowledge/` | Verified facts about architecture, design, security, production, setup, conventions, and gotchas |
| `decisions/` | Numbered architecture decision records, including superseded decisions |
| `sessions/` | Append-only daily logs for progress, findings, hypotheses, and handoffs |

Commit these files with the project so the notes travel with the code. Refer to credentials by environment variable name or vault path when writing notes. dev-kit refuses text that looks like a password, token, or private key.

When branches merge, Git keeps both sides of `TASKS.md` and the daily logs, and the next full `load` reconciles copies of the same task. If `STATUS.md` conflicts, `load` shows both handoffs so you can choose the next step.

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
| **Set up** | |
| `where` | Print the kit’s path without creating anything |
| `init` | Create the kit, or add any missing files to an existing one |
| **Read** | |
| `load --brief` | Read the latest handoff and a short preview of tasks, history, and decisions |
| `load` | See all open tasks, the latest log, and entry counts per topic, and repair tasks after a merge |
| `show setup` | Print one knowledge topic |
| `search "test command" --limit 20` | Find lines containing all the words, showing up to 20 matches |
| `recap --since YYYY-MM-DD` | Generate a Markdown progress summary |
| **Track tasks** | |
| `task add "Title" --parent ID` | Add a task, optionally as a follow-up to another one |
| `task start ID` | Mark a task as in progress |
| `task done ID --evidence "Result"` | Complete a task with proof that it works |
| `task drop ID --evidence "Reason"` | Close a task you won’t do |
| `task move ID --top` | Reorder open tasks, or use `--before ID` to place one before another |
| `task list --read-only --all` | See open, completed, and dropped tasks without applying merge repairs |
| `task show ID --read-only` | Read a task’s details and linked log entries without applying merge repairs |
| **Record** | |
| `log "Finding" --kind finding --task ID` | Record a finding and link it to a task |
| `log "Possible cause" --kind hypothesis` | Record an unproven idea and get an ID for it |
| `log "Result" --kind refuted --resolves ID` | Settle a hypothesis, using `confirmed` or `refuted` |
| `note TOPIC "Fact" --source FILE` | Add a verified fact, or correct one with `--replace "old text"` |
| `forget TOPIC "text" --reason "Why"` | Remove a fact that is no longer true and log the reason |
| `decision new "Decision title"` | Create a decision record to fill in |
| `decision supersede OLD NEW --reason "Why"` | Replace a decision and keep the original |
| `handoff --changed "Work" --next "Step"` | Save the next step, with optional `--in-progress`, `--blockers`, and `--task` |
| **Maintain** | |
| `check` | Flag knowledge entries that reference missing files, folders, npm scripts, or make targets |

Log entries can also use `--kind progress`, which is the default, or `--kind blocker`.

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

The hook expects the skill in `.claude/skills/dev-kit/` and the kit in `docs/dev-kit/`, and prints nothing if the project has no kit. `load --brief` only reads the kit. Commit `.claude/settings.json` to share the hook with your team, or use `.claude/settings.local.json` to keep it to yourself. The command needs a POSIX shell. The summary then uses tokens in every session, including ones that don’t need it.

## Limits

- dev-kit only knows what gets recorded. If a session ends without a handoff, the next one starts from the previous handoff, which may be out of date.
- `check` finds references to things that are missing. It can’t tell whether a note is still true, so confirm important facts against the code.
- The credential check matches common patterns and can miss a secret. Review the notes before committing them.
- On macOS and Linux, commands lock the kit so parallel sessions don’t overwrite each other. Windows has no locking, so run one command at a time there.

## Development

Run the tests from the root of this repository.

```sh
python3 -m unittest -v test_devkit
```

GitHub Actions runs them on Linux, macOS, and Windows with Python 3.8 and the latest Python 3 release.

## License

dev-kit is available under the [MIT License](LICENSE).
