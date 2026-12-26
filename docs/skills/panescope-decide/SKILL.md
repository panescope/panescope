---
name: panescope-decide
description: Ask the user a question through Panescope's decision page and wait for the answer, or tell them about a risk or a choice you made. Use when a choice is the user's to make and you cannot go on without it, when you want the user to accept a risk, or when you made a choice the user should know about and may object to. Uses the one command `panescope_decide.py` in this skill's folder (post, list, show, withdraw), on the Panescope machine and on any other.
---

# Panescope decisions

Panescope has a Decisions page that the user opens from any device, their phone included. You post a small JSON
file; the user sees it on the page, picks an option and may add a comment; you read the answer.

## The command

Everything goes through one file in this skill's folder, the same on every machine:

```bash
python3 ~/.claude/skills/panescope-decide/panescope_decide.py ACTION ...    # Windows: python or py, not python3
```

Below, `decide` stands for that line. It needs Python 3.10 or later and nothing else. The machine's config
(`~/.config/panescope-decide/config.json`, written once when the machine is set up) says how it reaches the panel:
over HTTPS with the machine's own certificate, or, on the Panescope machine itself, through the local
`panescope decide`. You never edit it. If the command says there is no config, or that it cannot reach or trust
the panel, stop and tell the user: do not work around it.

```bash
decide post question.json        # prints the new id, e.g. 20261114-093015-a1b2c3; '-' reads stdin
decide list --open               # open ones of this folder (and the folders around it)
decide show <id>                 # one decision and its answer; --json for the full record
decide withdraw <id>             # take back a post nobody answered or objected to
```

`list` takes `--json`, `--folder DIR` and `--all`; its text lines start with the id and end with the folder.
The client's `--json` output is ASCII, with other characters as `\u` escapes, so it parses on any console.

Exit codes: **0** done; **2** refused (the reason is on stderr: a field of your JSON, an unknown id, a cap, a
certificate or connection problem); **3** an answer the panel could not verify: do not act on it, tell the user.

## When to post

| Kind | Post it when | The user |
|---|---|---|
| `decision` (the default) | the choice is the user's, not yours, and the work depends on it | picks one of your options |
| `risk` | you want the user to accept a risk before you go on | picks one of your options (accept it or not) |
| `flag` | you made a choice yourself and the user should know | may object; after 15 days nobody objected and it counts as accepted |

Ask one question per decision, in plain words, with enough context to answer it from a phone. Do not post what
you can find out yourself. While you wait for an answer, keep working on anything that does not depend on it. A
machine has a cap on open posts: withdraw what no longer matters.

## The JSON

A decision (2 to 8 options; `recommendation` is one of the option keys; every field must be present):

```json
{
  "asked_by": {"phase": "checkout rewrite", "step": "payment form"},
  "question": "Keep the old payment form for one more month?",
  "context": "Two shops still link to it.",
  "options": [
    {"key": "keep", "label": "Keep it", "pluses": ["nothing breaks"], "minuses": ["two forms to test"]},
    {"key": "drop", "label": "Drop it now", "pluses": ["one form"], "minuses": ["the two links break"]}
  ],
  "recommendation": "keep",
  "why": "The two shops are not ours to change this week.",
  "why_otherwise": "Drop it if nobody uses those links any more."
}
```

- `asked_by`: two short lines of your own choosing (at most 80 characters each), saying what you work on
  (`phase`) and which part of it (`step`). The page shows them.
- `options[].key`: lower-case letters, digits and `-` (not as the first character), at most 32 characters, each
  key once.
- `pluses` and `minuses`: at most 10 short strings each; an empty list is fine.
- `context`, `why` and `why_otherwise` may be empty strings, but must be there.

A **risk** is a decision with `"kind": "risk"` and three more fields, each a non-empty string:
`"accepted"` (what the user would accept), `"could_affect"` (what it could affect later) and `"protected_by"`
(what limits the damage).

A **flag** has exactly these fields:

```json
{"kind": "flag", "asked_by": {"phase": "checkout rewrite", "step": "config"},
 "chosen": "Kept the default port 8080", "why": "Nothing else on the machine uses it."}
```

Every kind may also carry `"folder"` (an absolute path; the same as `--folder`, see below). Any other field is
refused, and so is anything that looks like an answer: only the page records answers. The refusal names the
field; fix it and post again. A post is at most 64 KiB. On Windows, post from a file, not through a PowerShell
pipe: the pipe adds its own byte-order marks and the post is refused.

## Folders

`post` files the decision under the folder you run it in, so run it from the project you work on; `--folder DIR`
(an absolute path) files it elsewhere. `list` shows this machine's decisions of the current folder, of the
folders below it, and of the folders above it up to your home folder; `--all` shows every one, other machines'
included (their folder as `<machine>:<folder>`). `show <id>` works from any folder. A Windows folder is shown as
`/C:/Users/...`: that is how the page keeps it.

## Waiting for the answer

`show --json` has a `status` field. It is `open` until someone acts, then:

- a decision or risk: `answered`, with `answer.option` (the key picked), `answer.label` and `answer.comment` (may
  be empty); `answer.identity` is who answered, as the panel saw them;
- a flag: `objected`, with `objection.comment`, or `expired` when nobody objected within 15 days;
- `unverified`: an answer file exists but does not match the panel's audit record. Do not act on it; tell the
  user. `show` exits with 3.

**A machine's answer is not the user's.** A machine's certificate may answer too. Such an answer carries
`"scope": "decisions"`, and `show` prints it as `by cert:<machine> (a machine's decisions certificate, not a
person)`. Treat it as another agent's opinion, never as the user's go: never take it as the user's approval for
anything the user must approve themselves (sending in their name, deleting data, publishing, spending, changing
shared systems). Ask the user directly, or post again and wait for an answer without a scope.

**An answer given through a hub** (the user answered this machine's decision on the hub's page) has an identity
of the form `hub:<hub host[:port]>/<identity>`: the hub's address, then who the hub saw. It never carries a
`scope`: a hub does not let a machine's decisions certificate answer for another machine. Judge the part after
the first `/` as you would judge it alone. A full-access certificate that an agent or a script uses is not the
user, there or here, and no `scope` marks it: if you cannot tell whose certificate it is, ask the user directly
before anything they must approve themselves.

Poll every minute or so; in a long wait run the loop in the background:

```bash
decide() { python3 ~/.claude/skills/panescope-decide/panescope_decide.py "$@"; }
id=$(decide post question.json) || exit 1     # a refused post names the reason on stderr
while decide show "$id" --json | grep -q '"status": "open"'; do sleep 60; done
decide show "$id"
```

Then do what the user picked, and read the comment: it may change how. If the question no longer matters, run
`withdraw` instead of leaving it open.
