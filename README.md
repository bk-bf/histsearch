# histsearch

A kitty kitten that searches your shell history, your agent sessions (Claude Code, Codex and Antigravity) and your GitHub issues, pull requests and commits together. Ctrl+F opens it over the current window, and Enter either puts a command on your prompt, resumes a session, or reads an issue in place.

![histsearch searching for "rebase" across shell history, Claude messages and sessions](docs/screenshot.png)

## What it searches

| Tag | Source | Enter does |
|---|---|---|
| `sh` | your zsh history, from [atuin](https://atuin.sh)'s database | types the command on your prompt, unrun |
| `ses` | agent sessions and transcripts from Claude Code (`cc`), Codex (`cdx`) and Antigravity (`agy`). Press `Ctrl+T` in `ses` mode to toggle between one row per session and full-text message/command search | resumes that session (`claude --resume`, `codex resume`, `agy --resume`) |
| `gh` | open issues and pull requests of your GitHub account, and commits of the repos you are working in, through [`gh`](https://cli.github.com) | opens it in a viewer inside the popup |

Open issues and pull requests also show up in `all`. Rows are newest first. Search words match exactly, not fuzzily, so prose doesn't drown out results. A red `sh` tag means the command exited non-zero.

## Keys

| Key | |
|---|---|
| Enter | insert the command, or resume the session in a new tab |
| Alt+Enter | copy it instead |
| Ctrl+X | delete it, after a `y/n` in the prompt (see below) |
| Tab / Shift+Tab | cycle mode: `all` → `sh` → `ses` → `gh` |
| Ctrl+S / Ctrl+C | toggle shell-only / sessions-only |
| Ctrl+T | in `ses`: toggle between sessions and messages; in `gh`: cycle issues/PRs/commits |
| Ctrl+D | only entries from the directory you opened it in |
| Ctrl+P / Ctrl+N | earlier searches |
| Ctrl+R | refresh the list now, GitHub included |
| ? | show every key for the current mode |
| Esc | close |

Each new open restores your last query, mode and cursor row.

Ctrl+X on a `sh` row deletes every run of that command through atuin, so the deletion syncs. A run that shares its second with a longer command starting the same way is kept, and the footer says how many. On a message row it hides that message from histsearch. On a session row it **deletes the session's transcripts** (every merged continuation included).

### In `gh` mode

| Key | |
|---|---|
| Enter | read it in the popup (see below) |
| Ctrl+O | open it in your default browser (`xdg-open`) |
| Alt+Enter | copy its URL |
| Ctrl+D | step through the repos you are working in, then every other repo with open issues or pull requests, then all |
| Ctrl+T | all (issues, pull requests and commits) → issues → pull requests → commits |
| Ctrl+S / Alt+S | next sort column (age, type, id, title, repo) / flip the direction |
| Alt+C | switch between open and closed; a closed issue or merged pull request has a purple icon, a pull request closed unmerged a red one |

The viewer has pages, switched with Tab:

| Post | Pages |
|---|---|
| issue | body, comments, linked |
| pull request | body, comments, commits, diff, linked |
| commit | message, diff, linked |

"linked" lists the commits that reference an issue or pull request and the issues and pull requests that mention it, from GitHub's timeline; for a commit, the `#123` references in its message. On "commits" and "linked", the arrows move a cursor and Enter opens that entry in a viewer of its own; Esc returns to the one before, so an issue leads to a commit and on to its diff. Ctrl+O and Alt+Enter act on the selected entry there, and on the post itself elsewhere. The arrows, PgUp/PgDn, Space, `g` and `G` scroll text pages; Esc or `q` goes back.

"The repos you are working in" come from the focused pane. If it runs Claude Code, they are the repos that session has read, edited or run commands in, most recent first, so a session started in your home directory still finds them. A path that does not exist locally, such as one on a server reached over ssh, is matched by name against your GitHub repos. Without a Claude session, it is the repo of the current directory. The popup opens on the first of them. With none, `all` shows the commits of the repos with the most recent issue and pull request activity, fetched in the background.

Issues and pull requests come from `gh search` and are cached; the list shows the cache at once, and while the popup is open it asks GitHub again every 20 seconds and reloads the list when something changed. Commits come from the local clone's `git log`, or from the GitHub API for repos without one. Opening the browser from a pane that runs ssh or mosh works too, because the kitten runs in kitty on your machine.

## Configuration

`~/.config/histsearch/config.toml`, read on every press. Every key is optional; these are the defaults ([`config.example.toml`](config.example.toml)):

```toml
key = "ctrl+f"

passthrough = ["vim", "nvim", "vi", "view", "vimdiff", "gvim", "emacs", "emacsclient"]

herdr = true

gh_owners = []
```

- `key` opens the popup. After changing it, rerun `./install.sh` and reload kitty's config (Ctrl+Shift+F5).
- `passthrough` lists programs that get the key instead of the popup. Use `[]` to always open the popup.
- `gh_owners` lists the GitHub users or organisations whose issues and pull requests `gh` mode shows. Empty means the account `gh` is logged in as.
- `herdr` makes the popup look inside herdr panes: it checks the focused pane against `passthrough`, types commands into that pane, and resumes sessions in a new herdr tab. With `false`, herdr is treated like any other program.

## Install

Requires kitty, fzf (tested with 0.74), Python 3, and atuin hooked into zsh. Claude Code is optional, and so is the GitHub CLI, logged in, for `gh` mode.

```sh
./install.sh
```

That links this checkout to `~/.config/kitty/kittens/histsearch` and adds the key binding to `kitty.conf`, or updates the existing one.

For atuin, put this in `.zshrc`. The `CLAUDECODE` check keeps commands that Claude Code's agents run out of your history:

```sh
[[ -z $CLAUDECODE ]] && eval "$(atuin init zsh --disable-up-arrow --disable-ctrl-r)"
```

## How it works

| File | Runs in | Does |
|---|---|---|
| `main.py` | kitty itself (a no-UI kitten) | checks the foreground process; passes Ctrl+F through to editors or opens `ui.py` |
| `ui.py` | the overlay window | runs fzf, then acts on the choice back inside kitty (`handle_result`) |
| `hs.py` | plain `python3`, called by fzf | builds the index, prints rows and previews, switches modes |
| `ghmode.py` | imported by `hs.py` | fetches and caches GitHub data, finds the session's repos, renders previews and runs the viewer |

Transcripts are indexed into one TSV per session under `~/.cache/histsearch/ses/`. A session is only re-read when its transcript's size or mtime changes, so after the first build an open takes well under 100 ms. GitHub data is cached under `~/.cache/histsearch/gh/`. The last search and the `gh` filters live in `~/.local/state/histsearch/`, and so does `resumes.log`, one line per session resumed from the popup (time, directory, command), because atuin does not see those. atuin's database is opened read-only.
