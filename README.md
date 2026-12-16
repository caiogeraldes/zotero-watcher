# zotero-watcher

Watches a BibTeX/BibLaTeX file and keeps Zotero in sync with it through the
**Zotero 10+ local API** (`http://127.0.0.1:23119`): new entries are added,
entries it previously added are updated when their `.bib` record changes, and
Zotero items whose entry disappeared from the `.bib` are removed (permanently
deleted).  Pre-existing Zotero items that merely matched an entry by citation
key/DOI are never modified or deleted.

Pure Python standard library; no dependencies.

## Requirements

- Zotero 10+ running on the same machine.
- In Zotero: **Settings → Advanced → "Allow other applications on this computer to
  communicate with Zotero"** enabled (otherwise the local API answers `403`).
- On the first write Zotero shows an **"Allow / Always Allow / Deny"** dialog naming
  `zotero-watcher`:
  - **Always Allow** → the key is remembered in the state file and reused
    indefinitely.
  - **Allow** → single-use key; Zotero will ask again for the next write (each
    batch/collection creation).

## Configuration

Nothing personal is baked into the script.  The bibliography path and the root
directory for relative `file` paths are supplied by CLI options or environment
variables (CLI wins over environment):

| environment variable | CLI option | meaning |
| --- | --- | --- |
| `ZOTERO_WATCHER_BIB` | `FILE` position / `-f` | BibTeX file to watch (required) |
| `ZOTERO_WATCHER_ATTACHMENTS_ROOT` | `--attachments-root DIR` | root directory for relative `file` paths; absolute paths are used as-is. If unset, relative paths are skipped with a warning |
| `ZOTERO_WATCHER_COLLECTION` | `--collection NAME` | collection to put new items in (created if missing) |
| `ZOTERO_WATCHER_STATE_FILE` | `--state-file PATH` | state file (default `~/.local/state/zotero-watcher/state.json`) |
| `ZOTERO_WATCHER_BASE_URL` | `--base-url URL` | Zotero local API URL (default `http://127.0.0.1:23119`) |
| `ZOTERO_WATCHER_NOTIFY` | — | import notifications: `hypr` (Hyprland built-in `hyprctl notify`), `notify-send` (mako/dunst/libnotify), `auto` (hypr if in a Hyprland session, else notify-send), or unset/`0` |
| `ZOTERO_WATCHER_NOTIFY_TIMEOUT_MS` | — | notification timeout in ms (default `5000`) |
| `ZOTERO_WATCHER_NO_REMOVE` | `--no-remove` | disable deleting Zotero items for entries removed from the `.bib` |
| `ZOTERO_WATCHER_ALLOW_MASS_DELETE` | `--allow-mass-delete` | bypass the safety refusal for large deletions (>10 entries or >10% of managed entries in one sync) |

An `EnvironmentFile` (`KEY=VALUE` lines) is a convenient way to keep these settings
outside the script, e.g. for a systemd unit.

## Usage

```sh
# Watch a bibliography (poll every 1 s; retries every 60 s if Zotero is down)
ZOTERO_WATCHER_BIB=~/refs/biblio.bib \
ZOTERO_WATCHER_ATTACHMENTS_ROOT=~/docs \
./zotero-watcher

# or pass them as arguments
./zotero-watcher ~/refs/biblio.bib --attachments-root ~/docs

# One-shot sync, then exit
./zotero-watcher ~/refs/biblio.bib --attachments-root ~/docs --once

# Show what would be added without writing to Zotero
./zotero-watcher ~/refs/biblio.bib --dry-run
./zotero-watcher ~/refs/biblio.bib --dry-run --dump-json   # planned Zotero item JSON to stdout

# Put new items into a collection (created if it does not exist)
./zotero-watcher ~/refs/biblio.bib --collection "Papers"
```

### Options

| option | meaning |
| --- | --- |
| `FILE` | BibTeX file to watch (or `$ZOTERO_WATCHER_BIB`) |
| `--once` | parse and sync once, then exit |
| `--dry-run` | parse/dedupe and log what would be added; no writes, no state changes |
| `--dump-json` | with `--dry-run`: dump planned Zotero item JSON to stdout |
| `--collection NAME` | find or create collection `NAME`, put new items in it |
| `--attachments-root DIR` | base directory for relative paths in `file` fields |
| `--no-attachments` | do not create linked-file attachments from `file` fields |
| `--no-remove` | do not delete Zotero items when their entry disappears from the `.bib` |
| `--allow-mass-delete` | allow removing more than 10 entries / 10% of managed entries in one sync |
| `--base-url URL` | Zotero local API URL (default `http://127.0.0.1:23119`) |
| `--state-file PATH` | state file (default `~/.local/state/zotero-watcher/state.json`) |
| `--interval SECS` | file poll interval (default 1.0) |
| `--retry-interval SECS` | retry interval when Zotero is unreachable/disabled (default 60) |
| `-v` | debug logging (includes dropped unsupported fields) |

## Behaviour

- **Watching**: polls the file's `mtime`/size (stat is cheap; the file is only
  re-read when it changes). A file-change sync also re-runs if a previous attempt
  failed.
- **Parsing**: BibTeX/BibLaTeX with `@string` macros, `@comment`, `@preamble`,
  braces/quotes/bare values, `#` concatenation, nested braces and `%` comments
  outside entries. `crossref` is resolved, including cross-reference targets that
  are only `ids = {...}` aliases; the parent entry's `title` becomes the child's
  `booktitle`, and the parent's `date`/`publisher`/`editor`/... are inherited.
- **Mapping** to Zotero item types: `article`→`journalArticle`, `book`/`mvbook`/
  `collection`/`proceedings`/`manual`→`book`, `incollection`/`inbook`→`bookSection`,
  `inproceedings`/`conference`→`conferencePaper`, `phdthesis`/`mastersthesis`/
  `thesis`→`thesis`, `online`/`electronic`→`webpage`, `unpublished`→`manuscript`,
  `report`→`report`, `software`→`computerProgram`, `dataset`→`dataset`,
  `preprint`→`preprint`, `misc`→`document`, unknown types fall back to `document`.
  Fields are filtered against the Zotero schema for the target type, so writes are
  not rejected for unsupported fields. LaTeX markup (`\'e`, `\&`, `\emph{...}`,
  `\hyphen{}`, nesting braces, etc.) is converted to plain Unicode text.
  Names are parsed from BibTeX (`Last, First`, `First Last`, `von Last`,
  `{Institutional Author}`, `and others`). `keywords` become Zotero tags.
- **Deduplication / new entries** — a new entry is skipped if:
  1. its citation key is already in the state file's `imported` map;
  2. Zotero has an item with the same `citationKey` (native field or a
     `Citation Key: ...` line in `extra`);
  3. an item with the same DOI exists in Zotero (falls back to `extra`/`citationKey`
     semantics).
  Matched pre-existing items are recorded in state (`source: present`/`doi`) and
  are never modified or deleted by the watcher (a later deletion in Zotero isn't
  resurrected either).
- **Updating entries** — for every entry the watcher itself added (`source: added`),
  the state file keeps a snapshot of the item payload last derived from the `.bib`.
  When the `.bib` record changes, only the fields that changed are updated in
  Zotero (fields removed from the entry are cleared, `keywords`/`creators` are
  replaced when changed, and the configured collection is ensured).  Untouched
  fields keep manual Zotero edits; renames (new citation key, same DOI) remove the
  old item and add the new one.  Attachment specs are tracked too: if `file`
  changes, old watcher-created linked-file attachments are deleted and new ones
  created.  Entries synced by older versions get a baseline snapshot on the first
  run without touching Zotero.
- **Removing entries** — when a citation key the watcher added disappears from the
  `.bib`, its Zotero item and watcher-created child attachments are permanently
  deleted (`DELETE /api/users/0/items/<key>` with `If-Unmodified-Since-Version`)
  and the key is dropped from state.  Safety rails: an empty/unparseable `.bib`
  never deletes anything; deletions larger than 10 entries or 10% of managed
  entries in one sync are refused with a warning unless `--allow-mass-delete` is
  given; `--no-remove` disables deletion entirely.  Items matched as
  `present`/`doi` are never deleted.
- **File attachments**: a non-empty `file` field becomes a Zotero **linked-file
  child attachment** on the newly imported item (`itemType: attachment`,
  `linkMode: linked_file`, absolute `path`, `contentType` guessed from the
  extension or from a `title:path:mime` record, `title` = filename or record
  title). Relative paths resolve against `--attachments-root` /
  `$ZOTERO_WATCHER_ATTACHMENTS_ROOT`; absolute paths are used as-is.
  Multiple `;`-separated records are supported. Only files that exist on disk are
  attached; missing paths (or relative paths with no root configured) are skipped
  and counted (warning at end of sync).  Attachment keys are stored in the state
  entry under `attachments`.
- **Notifications**: when `ZOTERO_WATCHER_NOTIFY` is set, each sync that adds
  entries sends a desktop notification ("Zotero: imported N new entries: …").
  `hypr` uses Hyprland's built-in `hyprctl notify` (needs `HYPRLAND_INSTANCE_SIGNATURE`
  in the environment); `notify-send` uses the desktop notification daemon (mako,
  dunst, …); `auto` picks `hypr` when running inside Hyprland and `notify-send`
  otherwise. Failed imports send an error notification. Disabled unless the
  variable is set; notification errors are ignored.
- **Writing**: up to 50 items per `POST /api/users/0/items` batch with the required
  `Zotero-Server-ID`, `Zotero-Write-Token` (32 hex chars) and `Zotero-API-Key`
  headers. Handles `401` (re-authorize, e.g. consumed single-use key), `412`/`428`
  (stale server ID → refresh), `429` (`Retry-After`), `403` denied. If Zotero
  rejects a `citationKey` value (e.g. non-ASCII keys), the item is retried with the
  key moved to `extra: "Citation Key: <key>"` — subsequent runs still dedupe
  against it.
- **State** (`~/.local/state/zotero-watcher/state.json`): remembered API key,
  `Zotero-Server-ID`, and `imported` map citationKey → `{itemKey, source}`.
  Delete a key from `imported` to allow re-import; delete the whole file to reset.

## Nix flake

```sh
# run directly
nix run github:<you>/zotero-watcher -- --help

# or add as a flake input and use its package
inputs.zotero-watcher.url = "github:<you>/zotero-watcher";
# inputs.zotero-watcher/nixpkgs.follows = "nixpkgs";
```

`packages.<system>.default` installs `bin/zotero-watcher` with its Python
interpreter patched in, so it runs in a service without `python3` on `PATH`.

## Install as a systemd user service

```sh
mkdir -p ~/.config/systemd/user
cp zotero-watcher.service ~/.config/systemd/user/
# edit ExecStart/EnvironmentFile paths if needed, then:
systemctl --user daemon-reload
systemctl --user enable --now zotero-watcher.service
journalctl --user -u zotero-watcher -f
```

`zotero-watcher.service` reads its settings from
`~/.config/zotero-watcher.env` (see Configuration above).

## Tests

```sh
python3 test_zotero_watcher.py
# optional: validate mapping against a real bibliography
ZOTERO_WATCHER_TEST_BIB=/path/to/biblio.bib python3 test_zotero_watcher.py
```

22 tests: parsing/mapping (including optional real-bibliography validation against
the embedded Zotero schema), dedupe by state/citationKey/DOI, single-use vs
remembered keys, stale-key re-authorization, citationKey→extra fallback, collection
creation, Local API disabled, auth denied, dry-run, `file`→linked-file attachments
+ `keywords`→tags, missing/disabled attachments, `file` field parsing,
environment/CLI configuration precedence, Hyprland notification on import, updating
entries on `.bib` changes (fields, tags, attachments), removing entries deleted from
the `.bib`, `--no-remove` and mass-delete safety, rename via DOI, empty-bib
protection, and a watch-mode subprocess test.  Uses a local mock Zotero server; no
network or real Zotero needed.
