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
the commands, and how to wait for and read your answer. Beside it, `panescope_decide.py` is the one command the
skill names: `post`, `list`, `show` and `withdraw`, with the exit codes of `panescope decide` (0 done, 2 refused,
3 an answer that could not be verified). It is a single file that needs only Python 3.10 or later, so the same
skill folder works on this machine and on machines without Panescope (Linux, macOS, Windows).

Copy the folder into your agent's skills folder. For Claude Code:

```bash
mkdir -p ~/.claude/skills
cp -r docs/skills/panescope-decide ~/.claude/skills/
```

Other agents that read skill files take the same folder; one that does not can be pointed at
`skills/panescope-decide/SKILL.md` in its instructions.

### Set up a machine

Each machine has a config, `~/.config/panescope-decide/config.json` (on Windows the same path under the user's
folder, `C:\Users\<you>\.config\panescope-decide\config.json`). On the Panescope machine itself it names the
local command, run as the user the service runs as:

```json
{"command": ["panescope", "decide"]}
```

On another machine it names the panel's address, and the machine's decisions certificate lies beside it as
`cert.pem` and `key.pem`:

```bash
# on the Panescope machine
panescope cert new build-box --scope decisions
# copy ~/.config/panescope/ca/devices/build-box/cert.pem and key.pem to the other machine over SSH, then there:
mkdir -p ~/.config/panescope-decide && chmod 700 ~/.config/panescope-decide
chmod 600 ~/.config/panescope-decide/cert.pem ~/.config/panescope-decide/key.pem
```

```json
{"url": "https://panel.example.org", "server_ca": "ca.pem"}
```

- `url`: `https://` and the host, with a port if it is not 443, nothing else. Any other address is refused, so the
  key and the answers never travel in clear text.
- `server_ca` (optional): the CA that signed the panel's own certificate, as a file beside the config. Without it
  the client trusts the system's CAs, which is right when the panel sits behind a proxy with a public
  certificate. A standalone panel's certificate is signed by its own CA: copy `panescope cert ca-cert` into
  `ca.pem`.

The client uses only a decisions certificate (`OU=decisions`) and takes the machine's name from it; a full-access
certificate is refused, because it would open every terminal on the panel. On Linux and macOS it also refuses a
key that other users can read, and a config, certificate or folder that they can write (`chmod 600` for the
files, `700` for the folder). On Windows the user's own folder already keeps other users out; nothing more is
checked there. The key is handed to the TLS library and never printed.

The client sends only what a strict proxy in front of the panel lets through: the decision routes, no `%`, `..` or
`//` in the request line, and a query only on the list, of plain characters. A folder that does not fit (one with
a space, say) is filtered on the machine itself, by the same rule. It sends the panel's `Origin` and
`Content-Type: application/json` with every post and withdrawal, and refuses a post over 64 KiB before sending it.
