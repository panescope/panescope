# The decision page

Scripts and coding agents on the machine post questions with `panescope decide post`; you answer them on the
Decisions page from any device. The README shows the commands and a question's JSON; this page covers folders and
the skill that teaches an agent to use the page.

## Folders

Every decision carries the folder it was posted from. `panescope decide post` fills it in with the current folder,
as your shell shows it (a folder reached through a symlink keeps the symlink's path). The JSON's own `"folder"` or
`--folder DIR` (an absolute path) file it elsewhere.

`panescope decide list`, run in a folder, shows the decisions of:

- that folder;
- every folder below it;
- the folders above it, up to your home folder. Outside your home folder no folder above is shown.

So in `/home/alex/projects/shop/api` you see the decisions of `api` and its subfolders, of `shop`, of `projects` and
of `/home/alex`, but not those of `/home/alex/projects/blog`. Folders are compared by whole names:
`/home/alex/projects/shop2` is not below `/home/alex/projects/shop`.

`list --all` shows every decision, whatever its folder; `list --folder DIR` lists as if run in `DIR`. `show <id>`
works from any folder. In the text output of `list` the id is the first field and the folder the last.

The page shows every decision by default, each with its folder. Its filter lists the folders that have decisions,
with your projects named, and narrows the page to one of them by the same rule.

Decisions posted before folders existed have none: only `--all` and the page's "All folders" show them, unless
`unfiled_folder` in the `[decisions]` table of `panescope.toml` names the folder they count as.

## Posts from other machines

An agent on another machine posts over the API with a certificate for the decision page only
(`panescope cert new <name> --scope decisions`, [install.md](install.md)). It sends the same JSON as
`panescope decide post`, with `"folder"` set to the folder on that machine (a Windows folder as `/C:/Users/…`:
forward slashes, the drive first; the panel stores `/c:\Users\…` in that form too, with the drive letter in
upper case):

| Route | What it does |
|---|---|
| `POST /api/decisions` | posts; the answer is the decision, with its id. The same checks as `panescope decide post` |
| `GET /api/decisions?machine=NAME` | that machine's decisions; add `&folder=DIR` for one of its folders |
| `GET /api/decisions/{id}` | one decision and its answer |
| `DELETE /api/decisions/{id}` | withdraws a post nobody answered; a machine withdraws only its own |

The panel, not the poster, writes the machine's name (the certificate's) into the decision's `machine` field. A
folder belongs to one machine: the page's filter and `?folder=` keep machines apart, and `panescope decide list`
in a folder lists this server's decisions only (`list --all` shows every machine's, the folder as
`<machine>:<folder>`). For another machine, the folders above a folder are shown up to that machine's home
folder, read from the path (`/home/<user>`, `/Users/<user>`, `/C:/Users/<user>`).

The certificate may also answer and object. Such an answer is recorded with `"scope": "decisions"` and shown as
the machine's, on the page and by `panescope decide show`: it is never your answer.

A machine may have at most `max_open_per_machine` open posts in the `[decisions]` table (50 by default), and
make as many posts per hour; past either the post is refused with 429, so an agent stuck in a loop cannot fill
the page.

## The skill for your agent

[`skills/panescope-decide/SKILL.md`](skills/panescope-decide/SKILL.md) tells a coding agent when to post (a choice
that is yours to make, a risk for you to accept, a choice it made that you may object to), the JSON of each kind,
the four commands, and how to wait for and read your answer.

Copy the folder into your agent's skills folder. For Claude Code:

```bash
mkdir -p ~/.claude/skills
cp -r docs/skills/panescope-decide ~/.claude/skills/
```

Other agents that read skill files take the same folder; one that does not can be pointed at `skills/panescope-decide/SKILL.md` in its
instructions. The agent needs `panescope` on its `PATH` and must run as the user the service runs as.
