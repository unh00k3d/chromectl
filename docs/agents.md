# Coding agents

## Claude Code

```bash
chromectl skill install
```

This writes a [skill](https://code.claude.com/docs/en/skills) to `~/.claude/skills/chromectl`. From the next session on,
Claude Code knows when chromectl helps and how to use it, in every project. The [setup wizard](installation.md#the-setup-wizard)
offers the same. After an update, `chromectl upgrade` renews it.

## Other agents

```bash
chromectl skill install --dir ./skills       # writes ./skills/chromectl/SKILL.md
chromectl skill print                        # to stdout, for wherever your agent reads instructions
chromectl cheat --json                       # every command and option as data
```

[AGENTS.md](../AGENTS.md) in this repository is the whole interface in one file. The command lists in it and in the skill
are generated from the program, so they are never out of date.

## What works well

- **`--json` on every command,** and decisions by `error.kind`. See [Scripting and JSON](scripting.md).
- **One `run` instead of six commands.** The agent gets all results in one answer.
- **`read` and `snapshot` instead of `html` and screenshots.** They need a fraction of the tokens.
- **`wait --text` instead of sleeping.**
- **`--max` for `watch`, `console` and `intercept`,** which otherwise never return.
- **A browser of its own:** `chromectl start --name agent --auto-port`, then `-i agent` on every call.

## Give it no more than it needs

An agent that can use a browser can do what the browser is logged in to do. Prefer a fresh profile, and hand over single
logins with [`auth load`](scripting.md#move-a-login). `--copy-profile` gives it everything you are logged in to. Text on a
web page can try to give the agent instructions, so be careful with accounts that matter.
