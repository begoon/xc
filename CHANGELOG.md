# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/),
and this project loosely follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.67] - 2026-12-25

### Added

- `R` (also Tools -> Open repository on GitHub) opens the GitHub page of the
  repository in the active panel. HTTPS and SSH remotes are supported; if they
  lead to different repositories, a menu asks which one to open.

## [0.2.66] - 2026-12-25

### Added

- `~/work` is one of the default bookmarks (`b`, then `k`) when it exists.

### Changed

- The default bookmarks no longer include a personal directory.
- The help window is one line shorter at the top and at the bottom, the same
  height as the PATH window.

## [0.2.65] - 2026-12-25

### Added

- File viewer: `v` (also File -> Preview in the other panel) shows the file
  under the cursor in the opposite panel and follows the cursor. Binary files
  open as a hex dump, everything else as text. `Tab` moves to the viewer:
  - `v` switches between text and hex;
  - `w` wraps or unwraps long lines (`Left`/`Right` scroll sideways);
  - `f` shows the viewer over both panels;
  - `i` shows file information, including the type found by the Unix `file`
    program;
  - `Esc` closes it.

### Changed

- The function key bar leaves out keys that have no action.

## [0.2.64] - 2026-12-24

### Added

- `M` (also Options -> Hide Modified) hides or shows the Modified column in
  the active panel; file names get the freed space. Saved per panel.

## [0.2.63] - 2026-12-22

### Changed

- `.` shows or hides dot files in the active panel only, and the setting is
  saved per panel. The previous shared setting is applied to both panels.

## [0.2.62] - 2026-12-20

### Changed

- The inactive panel's top border no longer has `┬` junctions where the column lines meet it, same as the active panel (mc style).

## [0.2.61] - 2026-12-20

### Added

- `F` clears the panel filter (also Search -> clear filter).
- `y` copies the file name only (or the tagged names) to the clipboard;
  `Y` still copies the full path.
- `g` opens "Go to directory..." straight from the panels.

### Changed

- `Tab` completion on the command line with several matches opens a
  scrollable popup instead of a list that did not fit: arrows and `Tab`
  select, `Enter` inserts, typing narrows the list, `Esc` returns to the
  line.
- The quick search prompt (`/`) is shown on the panel's bottom line, where
  the file details are, instead of the command line.
- Key names in the help window (`h`, `F1`) are yellow.
- An active panel filter is shown as white on red `[*.py]` in the panel
  title, and stays visible when the title is shortened.

## [0.2.60] - 2026-12-20

Re-release of 0.2.59, which did not reach PyPI because a test of the SSH
helper failed on Python 3.11.

### Fixed

- The SSH helper self-containment test works on Python 3.11.

## [0.2.59] - 2026-12-20

### Added

- `P` changes permissions (chmod) straight from the panels.
- The environment variables view (`k`) has a filter like the processes
  view: words that must all match `KEY=value`, `-word` to exclude.
- The PATH viewer (`o`) and its executables list have the same filter. In
  the PATH list it also matches the programs in each directory, so
  `python3` shows where every `python3` lives.

- Much more detail in `~/.xc/xc.log`: a session header (version,
  Python, ncurses, terminal), keys and actions, menus, dialogs, directory
  listings with timings, archives and remotes opened and left, transfers
  with size and speed, copy/move/delete summaries, searches, shell command
  exit codes, config reloads, SSH and SFTP connections, and tracebacks for
  errors and crashes. Library debug output is off unless `XC_LOG=debug`.

- SFTP remotes (`.sftp`) for accounts that allow SFTP only, such as web
  hosting, where an `.ssh` remote cannot run commands. `host` can be an
  `~/.ssh/config` alias; PKCS#8 keys (`BEGIN PRIVATE KEY`) work. Uploads
  are atomic and cancellable, like SSH.

### Changed

- Closer to Midnight Commander: the panel path sits on the left of the
  top border, directories are shown as `/name` (and `/..`) instead of
  `name/`, column lines end without `┴` at the bottom line and no longer cut into
  the double border of the active panel, menus have double frames, and the delete and overwrite dialogs
  and the "copied" message show the file name in quotes on its own line;
  long paths in message boxes no longer wrap at hyphens.
- Key hints on the bottom frame of the processes, PATH and environment
  windows look like the F-key bar: `Enter Executables  Esc Close`, keys in
  the key color (red in `borland`), labels in the label color.
- SSH remotes run one Python helper on the server for metadata, symlinks
  and uploads instead of inline snippets; its errors are reported as one
  line instead of a Python traceback.
- Messages are shown in a modal box with an `OK` button instead of the
  bottom line: errors in a red box, information in the regular gray one.
  Messages that arrive together (for example the errors of a group copy)
  share one box.

## [0.2.58] - 2026-12-19

### Changed

- The input history list in dialogs no longer pops up by itself: `Down`
  opens it on the newest entry and walks to older ones, `Up` goes back and
  closes it, `Enter` keeps the entry, `Esc` restores the typed text.

## [0.2.57] - 2026-12-19

Re-release of 0.2.56, which did not reach PyPI because its tests needed the
cloud SDKs.

### Changed

- New screenshot of the Turbo Vision layout in the README.

### Fixed

- The S3, GCS and Dropbox transfer tests are skipped when the SDK is not
  installed.

## [0.2.56] - 2026-12-19

### Added

- Turbo Vision layout: a menu bar (`F9`, or `Esc` + first letter) with
  File, Edit, Go, Search, Tools, Options and Help menus, a function key bar
  at the bottom, double frame on the active panel, column headers with the
  sort mark, a scroll bar, a file info line and free space in each panel.
  Menus pop up at the cursor, cascade and show each item's shortcut; dialogs
  have centered buttons with shadows, a close box, history buttons and
  checkboxes.
- Midnight Commander function keys: `F1` help, `F2` user menu, `F3` view,
  `F4` edit, `F5` copy, `F6` move, `Shift-F6` rename, `F7` mkdir,
  `Shift-F4` touch, `F8` delete, `F9` menu bar, `F10` quit.
- `~/.xc/xc.conf` now also configures `keys` (bind any key to an action,
  `menu:`, `cmd:`, `pager:` or `bg:` target), `menus` (user menu on `F2`,
  replace built-in menus, submenus), `bookmarks`, `editor`, `viewer` and
  `pause`. It is re-read when it changes; `Tools` > `Edit ~/.xc/xc.conf`
  opens it. The help screen is generated from the active key table.
- A progress box with a bar, speed and time left for copy, move, delete
  and remote downloads/uploads. `Esc` or `Ctrl-C` cancels in the middle of
  a file on every VFS; a cancelled copy leaves no partial target, an SSH
  upload keeps the existing file, and a move keeps its sources.
- Sorting by name, extension, size or time, reversed (`,`), dot files
  toggle (`.`), panel filter (`f`), previous directory (`-`), directory
  history (`H`), swap panels (`w`), invert tags (`*`), `Insert` to tag,
  copy path to clipboard (`Y`, also over ssh via OSC 52). Sort, hidden and
  history are saved.
- Command line: `Ctrl-R` reverse search, `Ctrl-P`/`Ctrl-N` history, `Tab`
  completion of paths and commands, `Delete`, `Home`, `End`, `Ctrl-W`;
  a trailing `&` runs in the background; `"pause"` waits after a command.
- Find dialogs (`s`, `S`) with case, regular expression, hidden files and
  `.gitignore` options; `S` uses ripgrep when it is installed.
- Quick search (`/`) matches substrings and walks matches with
  `Ctrl-S`/`Ctrl-R`.
- `%%` macro for a literal `%`.

### Changed

- Remote reads and writes stream in chunks (S3, GCS, OCI, Google Drive,
  Dropbox, SSH), so large files no longer time out over SSH and transfers
  can be interrupted.
- Default bookmarks only list directories that exist.
- Tags survive panel reloads; copied files are untagged after a copy.
- Shell commands reload the panels once afterwards and run in the local
  directory of the active panel.

### Fixed

- Box-drawing lines no longer turn into `PPPP` or gaps in terminals
  whose terminfo has `rep` (a bug in the ncurses 6.0 bundled with uv's
  Python); `Ctrl-L` repaints the whole screen.
- `Delete` and other function keys no longer insert characters such as
  `Ŋ` in input fields.
- Macros such as `%f` are now expanded in `;` and `:` commands.
- Errors in the status line are cleared by the next key.
- `%&` really runs a command in the background.
- README: removed the nonexistent `h`/`l` navigation keys and the
  "no config file" note; search results are a flat list.

## [0.2.55] - 2026-12-18

### Fixed

- Copying a folder to a directory on SSH, S3, GCS, OCI and other remotes
  now creates the folder there instead of putting its files straight into
  the destination; copying a single file into a remote directory works too.
  Overwrite prompts now also work for names at the top level of a remote.

## [0.2.54] - 2026-12-17

### Added

- Borland (Turbo Vision) color theme, now the default: yellow on blue
  panels, light gray dialogs and menus with bright white frames, green
  buttons and dark gray shadows. Press `T` to switch between `borland` and
  the previous `classic` colors; the choice is saved in `~/.xc/xc.json`, and
  `XC_THEME=borland|classic` overrides it.

## [0.2.53] - 2026-12-15

### Changed

- Dropbox: identify the logged-in account by `account_id` (logged at
  login). A remote's label stays bound to the first account it logged in as
  for the session, so a re-login as a different Dropbox account (several can
  share one email) is refused until you log out from the remotes menu.

## [0.2.52] - 2026-12-14

### Fixed

- Pad and truncate file names by terminal cells, so names with combining
  marks (macOS stores `й` and `ё` decomposed) or wide characters fill the
  whole row.

## [0.2.51] - 2026-12-09

### Added

- Browse RAR and RAR5 archives and copy files out, including from remotes and
  nested archives. Requires a 7-Zip build with RAR codecs.

## [0.2.50] - 2026-12-04

### Fixed

- Mark TAR hard links with `&` and display the size of their targets.

## [0.2.49] - 2026-12-03

### Added

- Browse jBASE J3 and JP hashed files in the same way as J4 and JR ones.

## [0.2.48] - 2026-12-03

### Added

- Browse jBASE J4 and JR hashed files: records are directories that hold
  their attributes, values and subvalues. Read-only.

## [0.2.47] - 2026-12-02

### Changed

- Publish tagged releases through GitHub Actions with Trusted Publishing.
  Verify the distributions on TestPyPI before publishing the same files to
  PyPI.

## [0.2.46] - 2026-12-02

### Fixed

- Resolve relative copy and move destinations from the active directory when
  both panels are local, so entering a new filename creates a sibling copy.
- Prompt for a path or filename when the local destination is empty.

## [0.2.45] - 2026-11-28

### Added

- Browse UNIX-compressed `.tar.Z` and `.taz` archives in the TAR VFS.
- Show status messages while opening archives, reading selected archive files,
  transferring remote files, and calculating directory sizes.

## [0.2.44] - 2026-11-26

### Added

- `.7z` archives open as a read-only VFS through the 7-Zip command line
  program (`7zz`, `7z` or `7za`), also from remotes. Modes, modification
  times and symlinks are preserved on copy, and tagged files are extracted in
  one 7-Zip run. Password-protected archives are reported as unsupported.

## [0.2.43] - 2026-11-25

### Added

- Configurable `Enter` associations in `~/.xc/xc.conf` (JSON list of
  `{"ext", "cmd", "pager"}`), checked after built-in behaviour and before the
  built-in associations. Commands use the usual macros, and `%F` on a remote
  VFS uses a temporary local copy.
- The cursor position of both panels is saved on exit and restored on start.

### Fixed

- A panel inside an archive or remote at exit reopens in the local directory
  it was entered from, with the cursor on that file, instead of falling back
  to the start directory.

## [0.2.42] - 2026-11-25

### Added

- `mkdir` puts the cursor on the new directory (the first part of a nested
  path).
- `b` `b` bookmark jumps to `~/Dropbox`.

### Fixed

- `Enter` after `/` quick search opens symlinks to directories (e.g.
  `~/Dropbox`) instead of putting the name on the command line.

## [0.2.41] - 2026-11-24

### Changed

- Google Drive folders show their modified time, so folders with the same
  name (e.g. several `Takeout` exports) can be told apart.

## [0.2.40] - 2026-11-24

### Added

- Google Docs, Sheets, Slides and Drawings are shown as `.docx`, `.xlsx`,
  `.pptx` and `.png` and exported to that format when copied or viewed.
  Forms and other types without an export format report a clear error, and
  native files cannot be overwritten by an upload.
- Status-line errors are also written to `~/.xc/xc.log`.
- `export=office|pdf|open|text` in a `.gdrive` file chooses the export
  format for Google files, and `export.docs`, `export.sheets`,
  `export.slides` and `export.drawings` override it per type (e.g.
  `export.sheets=csv`).
- `Enter` on `.docx`, `.xlsx`, `.pptx`, `.odt`, `.ods` and `.odp` files opens
  them as zip archives (when they really are ZIP files).
- Archives inside remote VFS (Google Drive, Dropbox, SSH, ...) can be entered:
  xc works on a temporary copy that is deleted when leaving or exiting.

## [0.2.39] - 2026-11-24

### Added

- Google Drive OAuth login: with `client_id`/`client_secret` (and no `key`)
  in a `.gdrive` file, xc logs in through the browser (loopback redirect with
  PKCE). The token lasts about 1 hour and is kept in memory only, like
  Dropbox: the time left is shown in the panel header, it is revoked on exit,
  and `logout gdrive:<account>` in the `r` menu revokes it.
- `client_secret` may be a 1Password `op://` reference, resolved with
  `op read` when a login is needed.
- A `.gdrive` without `folder` opens on a virtual top level with `My Drive`,
  `Shared with me` and `Shared drives`. `folder=root` starts in My Drive.
- Google Drive shortcuts are followed, so folder shortcuts can be entered.
  Items with the same name are shown as `name (2).ext`, `name (3).ext`, ...

### Changed

- Google Drive and Dropbox API errors are shown as short messages in the
  status line (e.g. Google's own explanation) instead of raw exceptions.
- `.gdrive` paths are resolved by listing parent folders, so names with
  quotes and duplicates are handled correctly.

## [0.2.38] - 2026-11-24

### Added

- Dropbox remote: `.dropbox` config files (`type=dropbox`, `app_key=...`,
  optional `root`, `account`, `team=1`) browse Dropbox through its API, not
  the local sync folder. Login uses the OAuth2 PKCE copy-paste flow in the
  browser, with no app secret.
- The Dropbox login is a short-lived (about 4 hours) token kept in memory
  only, never written to disk. The panel header shows the time left, live
  tokens are revoked when xc exits, and `logout dropbox:<account>` in the `r`
  remotes menu revokes it explicitly and returns the panel to the local
  directory.

### Fixed

- The `r` remotes menu now also lists `.oci` and `.gdrive` files (and
  `.dropbox`), not only `.s3`, `.gcs` and `.ssh`.

## [0.2.37] - 2026-11-23

### Added

- `=` changes the inactive panel to the active panel's directory, leaving any
  archive or remote VFS it was in. It works only when the active panel shows a
  local directory.

## [0.2.36] - 2026-11-21

### Changed

- The shell installer looks for `~/bin` first, then `~/.local/bin`. If neither
  directory exists, it saves `~/xc` and prints Bash setup instructions.
- Refresh the README screenshot and resolve the PyPI token through 1Password
  when running `just publish`.

## [0.2.35] - 2026-11-21

### Changed

- Restore both panel directories and the active side on startup. Command-line
  folders override the active panel first and the other panel second.
- Save the session when quitting with a second Ctrl-C.

## [0.2.34] - 2026-09-21

### Fixed

- Advance the version so installations of the older GitHub code labelled
  `0.2.33` can self-update to the file metadata fixes.
- Record the current PyPI releases and associate this release with the
  `v0.2.34` Git tag.

## [0.2.33] - 2026-09-21

This is the PyPI publication date. GitHub code had already used `0.2.33`
since June 2, before the metadata fixes were added. The published wheel
and source archive match `xc.py` at commit `e8e84c9`.

### Fixed

- Preserve local file permissions, timestamps, ownership, symlinks, and
  supported native metadata during copying. Use native renames for local
  moves when possible; retain move sources if metadata preservation fails.
- Restore stored modes, timestamps, and symlinks during TAR/ZIP extraction,
  including tagged extraction, and preserve modes and timestamps over SSH.
- Preserve executable permissions in remote-command temporary files and
  upload SSH mode changes. Document backend metadata limitations.

### Added

- Regression tests for metadata preservation and move safety.
- Optional `.env` loading and a `PYPI_TOKEN` default for `just publish`.

### Changed

- Earlier GitHub changes included overwrite confirmation for copy, move,
  and rename; command-line panel directories; modal input dialogs with
  history; cancellable group operations; and navigation out of unreadable
  directories. These changes were not previously recorded here.

## [0.2.26] - 2026-04-24

### Changed

- Help panel (`h`) is now laid out in two columns (Navigation+Menus,
  Commands+Viewers+Other), reducing its height.

## [0.2.25] - 2026-04-24

### Added

- `k` opens an environment variables viewer modal showing all vars from
  the current process environment, sorted by key; long values are
  middle-truncated with `...` in the list, and the full value of the
  selected variable is displayed below the list.
- `Ctrl-R` refreshes the env list.

### Changed

- `k` is no longer bound to vim-style "cursor up" in the main panel
  (use `Up` or `Ctrl-P`). It now opens the env viewer.

## [0.2.24] - 2026-04-24

### Changed

- In the processes modal (list and env sections) and in the PATH viewer
  (paths and executables modals), `Left` / `Right` now act as
  `PgUp` / `PgDn` for consistency with the main panels.

## [0.2.23] - 2026-04-24

### Added

- `o` opens a PATH viewer modal listing each entry in `$PATH` with the
  number of executable files it contains, or `missing` if the directory
  does not exist.
- Pressing Enter on an existing PATH entry opens a second scrollable
  modal listing the executables in that directory.
- `Ctrl-R` refreshes the PATH listing.

## [0.2.22] - 2026-04-24

### Added

- `p` opens a process modal listing all running processes with PID, user,
  command (middle-truncated with `...`), and listening TCP/UDP ports.
- Filter input at the top: space-separated words all must match command
  or ports (or pid/user); words prefixed with `-` exclude matches.
- Full command line of the selected process is shown below the list.
- Environment variables of the selected process are shown below the
  command line (via `/proc/<pid>/environ` on Linux, `ps eww` on macOS).
- `Tab` cycles focus between filter, list and env sections; when env is
  focused, arrow/PgUp/PgDn/Home/End scroll the env list.
- `k` (in list focus) or `Ctrl-K` (any focus) sends SIGKILL to the
  selected process after a `y/N` confirmation.
- `Ctrl-R` refreshes the process list.

## [0.2.21] - 2026-04-23

### Changed

- In `/` type-search mode, Enter now steps into the item if it is a
  directory; for files the behaviour is unchanged (puts the name on the
  command line).
- Removed the `v` view menu; its items are folded into a combined
  edit/view menu on `e`: `e` vi, `m` mcedit, `v` mcview, `l` less,
  `j` jq, `x` xxd (plus `c` cot on macOS).

## [0.2.20]

Rough backfill reconstructed from git history. Dates and version
boundaries are approximate — only the current version is tracked
accurately.

### Added

- Two-panel console file manager in a single `xc.py` uv script.
- SSH VFS (`SSHFS`).
- Compressed/archive VFS (tar, tar.gz, tar.xz, zip).
- Grep/search VFS (`GrepFS`) with incremental results and panelised view.
- Remotes with `~`/`$HOME` resolution in `key=` values.
- OCI Object Storage VFS (`OCIFS`).
- Google Drive VFS (`GDriveFS`).
- File associations (including Linux).
- Command line history.
- Help screen.
- Self-update and version check.
- Install script.
- Publish to PyPI.
- Colouring for dotfiles, directories, and extensions; nc/mc-style
  palette.

### Changed

- Search results now open in a panel.
- Editor associations moved to a dedicated editors list.
- Various README updates and `CLAUDE.md` documentation.

### Fixed

- `tar.gz` read performance.
- Install script issues.
- Miscellaneous small fixes.

[Unreleased]: https://github.com/begoon/xc/compare/v0.2.52...HEAD
[0.2.52]: https://github.com/begoon/xc/compare/v0.2.51...v0.2.52
[0.2.51]: https://github.com/begoon/xc/compare/v0.2.50...v0.2.51
[0.2.50]: https://github.com/begoon/xc/compare/v0.2.49...v0.2.50
[0.2.49]: https://github.com/begoon/xc/compare/v0.2.48...v0.2.49
[0.2.48]: https://github.com/begoon/xc/compare/v0.2.47...v0.2.48
[0.2.47]: https://github.com/begoon/xc/compare/v0.2.46...v0.2.47
[0.2.46]: https://github.com/begoon/xc/compare/v0.2.45...v0.2.46
[0.2.45]: https://github.com/begoon/xc/compare/v0.2.44...v0.2.45
[0.2.36]: https://github.com/begoon/xc/compare/v0.2.35...v0.2.36
[0.2.35]: https://github.com/begoon/xc/compare/v0.2.34...v0.2.35
[0.2.34]: https://github.com/begoon/xc/compare/e8e84c9...v0.2.34
[0.2.33]: https://github.com/begoon/xc/tree/e8e84c9
[0.2.21]: https://github.com/begoon/xc/compare/v0.2.20...v0.2.21
[0.2.20]: https://github.com/begoon/xc/releases/tag/v0.2.20
