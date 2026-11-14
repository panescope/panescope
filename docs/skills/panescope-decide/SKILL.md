---
name: panescope-decide
description: Ask the user a question through Panescope's decision page and wait for the answer, or tell them about a risk or a choice you made. Use when a choice is the user's to make and you cannot go on without it, when you want the user to accept a risk, or when you made a choice the user should know about and may object to. Uses the `panescope decide` command (post, list, show, withdraw).
---

# Panescope decisions

Panescope has a Decisions page that the user opens from any device, their phone included. You post a small JSON
file with `panescope decide post`; the user sees it on the page, picks an option and may add a comment; you read
the answer with `panescope decide show`. Run the commands as the same user as the Panescope service, on the same
machine.

## When to post

| Kind | Post it when | The user |
|---|---|---|
| `decision` (the default) | the choice is the user's, not yours, and the work depends on it | picks one of your options |
| `risk` | you want the user to accept a risk before you go on | picks one of your options (accept it or not) |
| `flag` | you made a choice yourself and the user should know | may object; after 15 days nobody objected and it counts as accepted |

Ask one question per decision, in plain words, with enough context to answer it from a phone. Do not post what
you can find out yourself. While you wait for an answer, keep working on anything that does not depend on it.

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
refused, and so is anything that looks like an answer: only the page records answers. The
command names the field it refused; fix it and post again.

## The commands

```bash
panescope decide post question.json        # prints the new id, e.g. 20261114-093015-a1b2c3; '-' reads stdin
panescope decide list --open               # open ones of this folder (and the folders around it)
panescope decide show <id>                 # one decision and its answer; --json for the full record
panescope decide withdraw <id>             # take back a post nobody answered or objected to
```

`list` takes `--json`, `--folder DIR` and `--all`; its text lines start with the id and end with the folder.

**The folder is filled in for you.** `post` files the decision under the folder you run it in, so run it from
the project you work on. Pass `--folder DIR` (an absolute path) to file it elsewhere. `list` shows the decisions
of the current folder, of the folders below it, and of the folders above it up to your home folder; `--all`
shows every one. `show <id>` works from any folder.

## Waiting for the answer

`show --json` has a `status` field. It is `open` until the user acts, then:

- a decision or risk: `answered`, with `answer.option` (the key the user picked), `answer.label` and
  `answer.comment` (may be empty); `answer.identity` is who answered, as the server saw them;
- a flag: `objected`, with `objection.comment`, or `expired` when nobody objected within 15 days;
- `unverified`: an answer file exists but does not match the audit record. Do not act on it; tell the user.
  `show` exits with 3 in that case.

Poll every minute or so; in a long wait run the loop in the background:

```bash
id=$(panescope decide post question.json) || exit 1     # a refused post names the field on stderr
while panescope decide show "$id" --json | grep -q '"status": "open"'; do sleep 60; done
panescope decide show "$id"
```

Then do what the user picked, and read the comment: it may change how. If the question no longer matters, run
`withdraw` instead of leaving it open.
