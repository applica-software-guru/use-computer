---
title: "Configuration"
status: synced
author: ""
last-modified: "2026-11-30T00:00:00.000Z"
version: "2.5"
---

# Configuration

Configuration is what makes adding a backend target an edit rather than a code change — and
`config show` is what makes a misconfiguration debuggable in one command.

## Project root

The project root is discovered by **walking up from the current directory the way git finds its
own**: the first ancestor containing a `.use-computer` directory wins. That directory holds:

- `config.toml` — **committed**. Profiles and settings.
- `.env` — **gitignored**. Secrets: VNC passwords, hosts that are not public.
- `secrets.toml` — **gitignored**, and present only when a secret was stored with `--project`.
  Named values the agent types without reading; see [Secrets](#secrets).

When no project root is found, XDG fallbacks apply: the XDG **config** directory for
`config.toml` and the XDG **data** directory for anything stored. Never a cache directory —
configuration is not disposable.

## Creating one: `config init`

The only way to get a config should not be to already know how to write one.

```bash
use-computer config init                                       # asks
use-computer config init --backend vnc --host 10.0.0.5         # doesn't
use-computer config init --backend local --allow-local
```

**Interactive**, when stdin is a TTY. The questions go to stderr, so the output contract is
untouched: which backend; for `vnc` the host and port, then optionally a password entered hidden;
for `local` the opt-in **asked out loud**, because that backend moves this machine's pointer, and
declining aborts rather than writing a profile that cannot run; finally the profile name,
defaulting to the backend name.

**Non-interactive**, from flags, so an agent can do it and so it scripts. Flags win over
prompting: given `--backend`, nothing is asked. Missing required information — `vnc` with no host,
`local` without `--allow-local` — is a usage error, not a prompt on a pipe. There is deliberately
no `--password` flag, because a password on a command line lands in shell history; interactive
setup prompts for it, and otherwise the command reports the environment variable to set.

**Then it probes.** After writing, `init` opens the backend it just configured, asks for the
screen, and reports the geometry and the scale. A scale that cannot be derived is the most
expensive failure this tool has — every click lands in the wrong place and nothing about it looks
like a scaling bug — so setup is where it should surface, not the first click. `--no-probe` skips
it.

It refuses to overwrite an existing config without `--force`, and `--dir` chooses where
`.use-computer` is created. Adding a profile to an existing config is a manual edit: `init`
creates a config, it does not merge into one.

## Named profiles

```toml
default-profile = "laptop"
delay = 0.1

[profiles.laptop]
backend = "local"
allow-local = true

[profiles.staging]
backend = "vnc"
host = "10.0.0.5"
port = 5900
```

### Selecting one

Three steps, in order:

1. `--use <profile>`, or `USE_COMPUTER_DEFAULT_PROFILE`.
2. `default-profile`, from any config layer.
3. **Exactly one profile defined? That is the profile.** Counted across the project config and the
   global config together — a project file with one profile and a global file with another is two,
   not one.

The third step exists because the caller that runs this tool most often is an agent, and an agent
has nothing to choose with: no result it can read distinguishes `laptop` from `staging`. A profile
names a machine and a backend, which is a fact about the installation settled once by whoever set
it up — not a decision to be made per command. When only one is defined there is nothing to
disambiguate, so there is nothing to ask.

**It grants nothing.** `allow-local` remains a separate opt-in, so a lone `local` profile that has
not given it is selected and still refuses. The refusal that matters is untouched.

**And it is not invisible.** The choice is attributed like every other resolved value, so
`config show` names the layer it came from. A profile chosen by counting is fine; a profile chosen
silently is the kind of thing that is discovered at the worst moment.

**It has a cost, and it is the right one.** The day a second profile is added, bare commands that
worked yesterday become ambiguous. One machine is the common case; two machines means somebody is
paying attention, and the refusal below tells them exactly what to do.

### When it cannot pick

**One instruction, never a menu.** Three alternatives is a question, and an agent answers a
question about a profile by guessing a name. So the refusal branches on what is actually true:

- **No configuration at all** — the machine was never set up. Name `use-computer config init`, and
  nothing else.
- **A config that declares no profiles** — name the file and say to add a `[profiles.<name>]`
  section with a `backend`. Not `config init`: a config already exists, and `init` refuses to
  overwrite one.
- **Several profiles, none marked default** — neither the tool nor the agent can pick. List the
  names that exist and say that `default-profile` has to be set. The list is for the person
  reading the transcript; it is not an invitation to choose one at random.

Neither message is something an agent should work around. Guessing a profile name, or running
`config init` on somebody's machine to get past an error, is worse than stopping.

## Secrets

A password or a token is stored once, by name, and from then on it is typed without ever being
read — the invariant and its limits are in [safety.md](safety.md). This section is where the value
actually lives.

```bash
use-computer secret set gh-token        # prompts, hidden, when stdin is a TTY
pass show gh/token | use-computer secret set gh-token
use-computer secret list
use-computer secret rm gh-token
playwright-cli fill e12 "$(use-computer secret get gh-token)"
```

**The value is never an argument.** An argument is visible in `ps` for the life of the process and
is written to the shell history verbatim — the same reason `config init` has no `--password` flag.
From a TTY the command prompts with the input hidden; from a pipe it reads a single line.

`secret list` prints names, where each one is stored and when it was set. It never prints a value,
not clamped and not behind a flag. `secret get` prints exactly one value, raw, for a shell
substitution to hand to another command — see [safety.md](safety.md) for why that is the only way
it is meant to run.

### Where it is stored

A `0600` file, **global by default**: `secrets.toml` in the XDG config directory. A credential is a
fact about the person at the machine rather than about the repository, and a file outside the
working tree cannot be committed by accident.

`--project` writes it to `.use-computer/secrets.toml` instead, for a credential that genuinely
belongs to one piece of work. That file is covered by the `.gitignore` this tool already writes into
its own directory, next to `.env` and `screens/`.

**The values are encrypted, and the key is deliberately somewhere else:**

```
~/.config/use-computer/secrets.toml       the ciphertext — the directory people sync
~/.local/share/use-computer/secret.key    the key — the directory they do not
```

That separation is the feature, not a detail. A key beside the data is theatre: whatever copies one
copies the other, so a `~/.config` pushed to a dotfiles repository would carry both halves. The XDG
**data** directory is already established in this tool as the place for things that are not
configuration, and it is not what a dotfiles repository tracks.

Names and timestamps stay in clear text, because `secret list` has to work without the key and
hiding *which* credentials exist was never the point.

`USE_COMPUTER_SECRET_KEY_FILE` moves the key — onto a removable drive, or into a directory with a
different sync policy. The key is 32 random bytes, minted on the first `secret set` and never on a
read, written `0600` at creation. **There is no recovery.** Lose it and the secrets are gone;
`secret set` is how they come back, and an escrow copy would only be a second copy of the thing
being protected.

[safety.md](safety.md) says what this is worth and what it is not — it is narrower than the word
"encrypted" suggests.

`--secret NAME` looks in the project store first and the global store second — the same direction
everything else layers. `USE_COMPUTER_SECRET_<NAME>` supplies the value from the environment for a
machine with nobody sitting at it, at the same precedence as the rest of the `env` layer, and is
written nowhere.

### When it is missing

```
error: no secret named 'gh-token'. Ask the user to run `use-computer secret set gh-token`.
Do not ask them for the value here.
```

The second sentence is not decoration. The obvious repair for a missing secret — asking the user to
paste it into the conversation — is the precise failure the whole mechanism exists to prevent, and
it is what a helpful agent does by default unless it has been told otherwise.

`--dry-run` resolves whether the name **exists** and fails on one that does not. A rehearsal that
could not catch a typo in a secret's name would be a rehearsal of the wrong batch.

## Where screenshots go

`screenshot-dir` sets the directory screenshots are written to when no explicit path was given. It
resolves through the same layers as everything else and defaults to **`.use-computer/screens/`**
when a project root exists, and to the XDG **data** directory otherwise — never a cache directory,
because a screenshot of somebody's desktop is not disposable.

Beside the work that produced them: easy to open, easy to throw away, and separate from another
project's. Under `.use-computer/` rather than a second hidden directory at the root, because the
tool already owns that one — it sits next to `config.toml` and `.env`, where somebody already looks
for this tool's things.

**This used to be forbidden, for a reason that has not gone away.** A capture is the whole desktop —
open conversations, mail, whatever is on the screen — and in a working tree one `git add -A`
commits it. So the answer travels with the setting rather than being left as a warning:
`.use-computer/.gitignore` is written when the directory is created, containing `.env`,
`secrets.toml` and `screens/`. It also closes a gap that predates all of this — `.env` has been
*described* as gitignored since the beginning and nothing ever made it so.

The tool never touches a `.gitignore` outside its own directory, and never overwrites one that
already exists. Editing the project's is the user's business, not a side effect of taking a
picture.

Files are named by capture time and action, `20260904T103012.481Z-click.png`, so they sort and do
not collide.

`screenshot-cursor` (default `true`) draws the mouse pointer into every picture the tool writes —
see [actions.md](actions.md). Set it to `false` for a run or a profile that never wants it:
pixel-for-pixel comparison against a reference image, or captures that will be shown to a person.
`screenshot --no-cursor` turns it off for one capture. It never affects change detection, which
compares pointer-free frames either way.

## Getting rid of them

```bash
use-computer prune                # remove them
use-computer prune --dry-run      # say what would go, remove nothing
use-computer prune --keep 20      # leave the most recent 20
```

```
removed 34 screenshots (12.4 MB) from /work/.use-computer/screens, left 1 file this tool did not write
```

**It removes only files it recognises as its own** — the timestamped names it writes — and never
the directory itself. That is the whole safety of the command: `screenshot-dir` is configurable,
and the first person to point it at their Pictures folder must not lose anything. Anything else in
there is counted out loud, because silence would look like it had been deleted.

`--keep N` keeps the most recent N by the timestamp **in the name**, not by the filesystem: the
name is the record, which is why it was made to sort.

There is deliberately **no automatic pruning**. A cap that quietly deleted the screenshot an agent
was about to read would be a worse bug than a directory that grows.

**The directory is named once per run, not once per file.** A path is 23 tokens, and a batch of
five verified actions would repeat the same directory in every one of them — 70 tokens of it, five
times what the whole closing line costs. So when a run wrote more than one screenshot to the same
place, the action lines carry filenames and the closing line says where they are. One file keeps
its whole path: there is nothing to save, and an indirection to read would cost more than it
returns.

## Reading the tree

Three settings bound what `tree` returns, resolved through the same layers as everything else:

| Key | Default | Meaning |
| --- | --- | --- |
| `tree-max-nodes` | `400` | The node budget. Beyond it the tree is truncated and says so. |
| `tree-depth` | `20` | Maximum depth from the scope root. |
| `tree-max-text` | `200` | Longest `name` or `value` a node reports. |
| `tree-fallback` | `true` | Capture a screenshot when the tree cannot answer. |

These exist for the same reason base64 screenshots were removed: a tree poured into an agent's
context is expensive and looks useful.

None of these is what made the tree affordable, though. **The shape did**: a terser node, and
counting what is off screen instead of expanding it, took one measured window from 19,752 bytes to
3,777. A budget bounds the worst case; it does not make the ordinary case cheap.

**Two budgets, because nodes are the wrong unit on their own.** A terminal or an editor reports its
entire buffer as one node's `value` — thirteen kilobytes from a single node defeats a budget of
four hundred. `tree-max-text` bounds what each node carries; `tree-max-nodes` bounds how many there
are. A `name` and a `value` identify an element, they are not a way to read its contents.

## Precedence

Highest to lowest:

1. CLI flags
2. Environment variables (`USE_COMPUTER_` prefix)
3. `.env` files
4. The selected profile
5. Top-level config keys
6. The global (XDG) config
7. Field defaults

This orders the **values**. Which profile is selected is settled before any of it, by the three
steps above.

The secret store is **not** one of these layers. It is keyed by name rather than by field, nothing
in it can override a setting, and it resolves on its own two steps — project store, then global.

## `config show`

Prints **every resolved value and the layer it came from**, naming the exact environment variable
that would override it, and **masking secrets**. It warns on stderr about unknown keys —
**including keys inside profiles that are not selected**, because a typo in an unused profile is
exactly the kind of thing that is discovered at the worst moment.

It says nothing about the secret store, not even the names. `config show` reports resolved
configuration, and the store is not configuration — `secret list` is where the names live.

## Agent Notes

- Settings are a pydantic-settings model under the `USE_COMPUTER` env prefix.
- The layer of each value must be tracked as data, not reconstructed for display — `config show`
  reports what the resolution actually did.
