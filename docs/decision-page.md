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
