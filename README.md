# xc

A two-panel console file manager inspired by Midnight Commander, written in Python.

![xc](https://raw.githubusercontent.com/begoon/xc/main/xc.png)

The file viewer (`v`), here showing a hex dump:

![xc file viewer](https://raw.githubusercontent.com/begoon/xc/main/xc-viewer.png)

## Intro

The Python version of xc is a single self-contained script (`xc.py`) that runs via [uv](https://docs.astral.sh/uv/). This means:

- **Zero setup** -- no virtualenv, no `pip install`, no `requirements.txt`. Just run `uvx xcfm`.
- **Inline dependencies** -- the script header declares its own dependencies (`boto3`, `google-cloud-storage`, `oci`, `google-api-python-client`), and uv resolves and caches them automatically on the first run.
- **Reproducible** -- uv pins the Python version (`>=3.11`) and handles isolation, so the script works the same way on any machine.
- **Single file to deploy** -- copy `xc.py` to a server, a dotfiles repo, or a USB stick. There is nothing else to carry.

### Installing uv

```sh
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Homebrew
brew install uv

# Windows
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

After installing, run the file manager with:

```sh
uvx xcfm
```

Or download the script and make it executable as "xc":

```sh
curl -fsSL https://raw.githubusercontent.com/begoon/xc/main/install.sh | sh
```

Or download the script directly:

```sh
curl -LO https://raw.githubusercontent.com/begoon/xc/main/xc.py
chmod +x xc.py
uv run xc.py
```

Or directly from a cloned repo:

```sh
uv run xc.py
```

The script has a shebang line, so you can rename it, make it executable, and put it on your PATH:

```sh
cp xc.py ~/.local/bin/xc
chmod +x ~/.local/bin/xc
xc
```

### Command line

```sh
xc [folder1 [folder2]]
```

| Argument  | Meaning                                          |
| --------- | ------------------------------------------------ |
| `folder1` | Directory to open in the **active** panel        |
| `folder2` | Directory to open in the other (inactive) panel  |
| `-u`      | Self-update from GitHub and exit                 |

With no arguments, `xc` restores both panel directories and remembers which panel was active. Use `xc .` or `xc folder1` to override just the active panel. With `xc f1 f2`, the active panel opens `f1` and the other panel opens `f2`. Paths may be relative and may use `~`.

### Development

The `pyproject.toml` in the repository is only used for local development tooling (e.g. `black` formatter settings). It is **not** needed to run xc -- `xc.py` is fully self-contained with its own inline dependency declarations.

### Log

xc writes a log to `~/.xc/xc.log` (the last 10 MB are kept). Each session starts with a `==== xc <version> start` line with the Python, ncurses, terminal and screen details, then records the keys and the actions they ran, menu items, dialogs with their values, directory listings with timings, opened and closed archives and remotes, copies and transfers with sizes and speed, searches, shell commands with their exit codes, messages, and errors with their tracebacks. Libraries (boto3, paramiko, Google, OCI, ...) log only warnings; run `XC_LOG=debug xc` to include their full debug output, such as SSH handshakes and HTTP requests. Text typed into the command line and dialogs is logged as entered (commands, paths), so check the log before sharing it.

### Self-update

To update xc to the latest version from GitHub:

```sh
xc -u
```

This fetches the latest `xc.py` from the repository, compares versions, and replaces the current binary if a newer version is available. The previous version is saved as `xc.prev` next to the executable.

## User manual

### Dual-panel concept

xc shows two file panels side by side, Turbo Vision style: a menu bar on top, the active panel framed with a double line, a function key bar at the bottom. One panel is **active**, the other is **inactive**. You navigate files in the active panel and use the inactive panel as a target for file operations like copy and move. Press `Tab` to switch the active panel, `w` to swap the two panels, and `=` to show the active directory in the other panel too.

Each panel has column headers (the sorted column is marked with `↑`/`↓`), a scroll bar when the list is longer than the panel, and a status line under the list with the permissions, size, date and name of the file under its cursor. The bottom frame shows the position and either the free disk space or the number and size of the tagged files.

On first launch, the active panel opens in the current working directory and the other panel opens in your home directory. These defaults also apply when a panel’s saved directory is missing.

### Messages

Errors (a failed copy, a missing directory, a non-zero exit code) are shown in a red message box, and information (`dot files hidden`, `12 matches`, `cancelled`) in a gray one; `Enter`, `Space` or `Esc` closes it. Messages that arrive together, such as the errors of a group copy, are shown in one box.

### Menu bar and function keys

`F9` opens the menu bar (`File`, `Edit`, `Go`, `Search`, `Tools`, `Options`, `Help`); `Left`/`Right` move between the menus, a letter or `Enter` picks an item, `Esc` closes. `Esc` followed by a menu's first letter (`Alt-F`, `Alt-G`, ... in terminals that send `Esc` for `Alt`) opens that menu directly. Menu items show their keyboard shortcut on the right; items with `►` open a submenu.

The bottom line lists what `F1`..`F10` do. The defaults follow Midnight Commander:

| Key        | Action                        |
| ---------- | ----------------------------- |
| `F1`       | Help (all keys, generated from the current key table) |
| `F2`       | User menu (from `~/.xc/xc.conf`) |
| `F3`       | View (`viewer`, default `less %F`); enters a directory |
| `F4`       | Edit (`editor`, default `$VISUAL`/`$EDITOR`/`vi`) |
| `F5`       | Copy                          |
| `F6`       | Move                          |
| `Shift-F6` | Rename                        |
| `F7`       | Make directory                |
| `Shift-F4` | Create an empty file          |
| `F8`       | Delete                        |
| `F9`       | Menu bar                      |
| `F10`      | Quit                          |

Menus that open from a key (`x`, `e`, `b`, `r`, `,`, `H`, `F2`) pop up at the cursor.

### Navigation

| Key                    | Action                                       |
| ---------------------- | -------------------------------------------- |
| `Up` / `Ctrl-P`        | Move cursor up                               |
| `Down` / `Ctrl-N` / `j`| Move cursor down                             |
| `Enter`                | Enter directory, open VFS or run association |
| `Backspace`            | Go to parent directory (or exit VFS)         |
| `Left` / `Right`       | Page up / page down                          |
| `PgUp` / `PgDn`        | Page up / page down                          |
| `Home` / `Ctrl-A` / `^`| Jump to first file                           |
| `End` / `Ctrl-E` / `G` | Jump to last file                            |
| `Ctrl-D` / `Ctrl-U`    | Half-page down / up                          |
| `Ctrl-L`               | Reload both panels                           |
| `Tab`                  | Switch active panel                          |
| `-`                    | Previous directory (like `cd -`)             |
| `H`                    | Directory history menu (saved across sessions) |
| `=`                    | Open active directory in other panel         |
| `w`                    | Swap the panels                              |
| `,`                    | Sort menu: name, extension, size, time, reverse |
| `.`                    | Show / hide dot files in the active panel    |
| `M`                    | Show / hide the Modified column in the active panel |
| `f`                    | Filter the panel by a glob (e.g. `*.py`; empty clears) |
| `F`                    | Clear the panel filter                       |
| `R`                    | Open the repository on GitHub in the browser |
| `T`                    | Toggle color theme (`borland` / `classic`)   |
| `h` / `F1`             | Help                                         |
| `q` / `F10`            | Quit                                         |

The sort order, the dot file setting and the Modified column setting are per panel; they and the directory history are saved in `~/.xc/xc.json`. The filter is shown in the panel title in white on red (`[*.py]`), so an active filter is hard to miss, and keeps directories visible; `F` clears it. All keys can be changed in `~/.xc/xc.conf` (see [Configuration](#configuration-xcconf)).

### File operations (`x`)

Press `x` to open the **command** menu (or use the function keys above):

| Key | Action                                                              |
| --- | ------------------------------------------------------------------- |
| `c` | **Copy** (`F5`) -- copy file or tagged files from active to inactive panel |
| `m` | **Move** (`F6`) -- move (rename) file or tagged files                      |
| `d` | **Delete** (`F8`) -- delete file or tagged files                           |
| `k` | **Mkdir** (`F7`) -- create a new directory                                 |
| `t` | **Touch** (`Shift-F4`) -- create an empty file                             |
| `p` | **Chmod** (`P`) -- change file permissions                                 |
| `r` | **Rename** (`Shift-F6`) -- rename the selected file                        |
| `g` | **Chdir** (`g` in the panels) -- type a path to navigate to             |

`Y` copies the full path of the file under the cursor (or of the tagged files) to the clipboard, and `y` copies just the file name(s), with `pbcopy`, `wl-copy`, `xclip` or `xsel`, or with the OSC 52 escape sequence, which most terminals support even over ssh.

Copy and move operations use the inactive panel's current path as the default destination. A prompt lets you edit the destination before confirming.
When both panels are local, replace the destination with a new filename to make a copy in the active directory. Relative paths also start from the active directory.

Local copies preserve permission bits (including executable and read-only modes),
access/modification times, ownership, symlinks, and supported native metadata.
On macOS this includes ACLs, extended attributes/resource forks, and file flags;
on Linux it includes extended attributes and POSIX ACLs exposed through them.
Directory attributes are restored after copying their contents. Overwriting a
file uses the source's attributes. A permission or metadata error is reported
and prevents a move from deleting its source.

Local moves use a filesystem rename when possible, preserving the original
inode and its attributes. Cross-filesystem moves and directory merges use the
metadata-preserving copy path, then delete only fully copied sources.

TAR, 7z, RAR and Unix ZIP extraction preserves stored modes, modification times, and
symbolic links, for both individual and tagged entries. Archive ownership,
ACLs, and extended attributes are not restored. Plain compressed files inherit
the compressed file's permissions; gzip uses its stored timestamp when present.

SSH transfers preserve modes, access/modification times, and symlinks, and
require `python3` on the remote host. Remote editing also preserves executable
permissions in the temporary copy and uploads mode changes. SSH does not transfer
native ownership, ACLs, or extended attributes between hosts. Cloud object/Drive
backends transfer contents but cannot restore POSIX attributes; xc reports this
limitation. Moves to non-local backends retain the local source to avoid losing
metadata. Transfer a TAR archive when these attributes need to travel together.

Copying creates new files: hard-link relationships and creation/change times are
not preserved by the copy path. Native moves preserve hard-link relationships.

### Input history in dialogs

Fields with a `▐↓▌` button remember what you entered before (copy and move targets, mkdir and rename names, search patterns, ...). Press `Down` to open the history list: the newest entry is put in the field, further `Down`s go to older entries and `Up` back to newer ones; `Up` from the newest entry closes the list and restores what you typed. `Enter` keeps the entry and closes the list, `Esc` closes the list. History is saved across sessions.

### Overwrite confirmation

If a copy, move, or rename target already exists, a confirmation dialog appears showing the size and modification time of both the new and the existing file (directories are shown as `<DIR>`):

| Button      | Action                                                       |
| ----------- | ------------------------------------------------------------ |
| `Overwrite` | Replace the existing file                                    |
| `Skip`      | Leave the existing file and continue with the remaining ones |
| `All`       | Overwrite this and all further conflicts without asking      |
| `Cancel`    | Stop the remaining operation (`Esc` does the same)           |

Buttons respond to their first letter (`o`, `s`, `a`, `c`), `Tab`/arrow keys, and `Enter`. Rename shows only `Overwrite` / `Cancel`.

On move, a source file is deleted only after it has been fully copied -- skipped, cancelled, or failed files always keep their originals. Existence checks work on remote VFS too (the target directory listing is fetched once per operation).

### Tagging and group operations

Press `Space` (or `Insert`) on a file to **tag** it (marked with `+`). Tagged files are used as the source for copy, move, delete, and chmod. If nothing is tagged, the operation applies to the file under the cursor.

| Key               | Action                                              |
| ----------------- | --------------------------------------------------- |
| `Space`/`Insert`  | Toggle tag on current file and move down            |
| `+`               | Tag all files in current directory                  |
| `_`               | Untag all                                           |
| `*`               | Invert the tags                                     |
| `i`               | Calculate sizes of tagged (or selected) directories |

Tags survive reloading the panel (after a shell command, `Ctrl-L`, ...). After a copy, the files that were copied are untagged, as in Midnight Commander.

### Progress and cancelling

Copies, moves, deletes and downloads show a progress box with the current file, a progress bar, the speed and the time left. Press `Esc` or `Ctrl-C` to cancel at any point, also in the middle of a large file and on every remote (SSH, S3, GCS, OCI, Google Drive, Dropbox):

- a local destination is written to a temporary file next to the target and renamed only when complete, so a cancelled copy leaves nothing behind;
- uploads are aborted before the object is created (S3, OCI), or the resumable/session upload is never finished (GCS, Google Drive, Dropbox);
- an SSH upload only replaces the target after the expected number of bytes arrived; a cancelled one leaves an existing file unchanged;
- downloads (also for `%F` commands and archives opened from a remote) stop at once.

Remote downloads and uploads are streamed in chunks, so large files work over SSH without a time limit. On a move, the sources are kept when the copy was cancelled. `Esc` also stops the directory size calculation (`i`) and searches.

### Bookmarks (`b`)

Press `b` to open the **bookmark** menu for quick jumps to common directories: home, desktop, downloads, documents, `~/github`, `~/work`, Dropbox, the temp directory and `/` (only those that exist). Define your own list with `bookmarks` in `~/.xc/xc.conf`. `H` shows the recently visited directories and `-` goes back to the previous one.

### Remotes (`r`)

Press `r` to open the **remote** menu. This scans `~/.xc/remotes/` for VFS config files (`.s3`, `.gcs`, `.oci`, `.gdrive`, `.dropbox`, `.ssh`, `.sftp`) and presents them as a selector. Choosing a remote opens it on the active panel, just like pressing `Enter` on a VFS config file.

This lets you keep all your remote connections in one place and access them from any directory without navigating to where the config files live.

Example setup:

```text
~/.xc/remotes/
  production.s3
  analytics.gcs
  storage.oci
  shared-drive.gdrive
  webserver.ssh
  hosting.sftp
```

### Editor (`e`) and view (`F3`, `F4`)

`F3` views the file with `viewer` and `F4` edits it with `editor` from `~/.xc/xc.conf` (defaults: `less %F`, and `$VISUAL`, `$EDITOR` or `vi` with `%F`). Press `e` for a menu of other editors and viewers (`vi`, `mcedit`, `mcview`, `less`, `jq`, `xxd`). These launch external commands with the current file path substituted via macros (see below). On remote VFS (SSH, S3, GCS, OCI, GDrive, Dropbox), the file is automatically downloaded to a temp location, opened locally, and uploaded back if modified.

### Preview (`v`)

`v` shows the file under the cursor in the opposite panel and keeps the focus in the file list. While the preview is open it follows the cursor: moving to another file shows that file. Press `v` again to close it.

In archives and on remotes the next file is read once the cursor rests for a moment, and files over 8 MB are read only when you press `v`.

Binary files (NUL bytes, invalid UTF-8 or many control characters in the first 8 KB) open as a hex dump with offsets, bytes and characters; everything else opens as wrapped text (UTF-8, or UTF-16 with a BOM). Press `Tab` to move to the preview:

| Key                 | Action                                              |
| ------------------- | --------------------------------------------------- |
| `v`                 | Switch between text and hex                         |
| `w`                 | Wrap or unwrap long text lines; kept for the next files until you quit |
| `Left` / `Right`    | Scroll sideways when lines are not wrapped, otherwise page up / down |
| `i`                 | File information: path, size, date, mode, owner, and the type found by the Unix `file` program; `i` again goes back |
| Panel movement keys | Scroll (`Up`, `Down`, `PgUp`, `PgDn`, `Home`, `End`, ...) |
| `Space`             | Page down                                           |
| `f`                 | Full screen: the preview takes the space of both panels; `f`, `Esc` or `Tab` brings the panels back |
| `Esc` / `q`         | Close the preview (`Esc` leaves full screen first)  |

Only the first 1 MB of a file is shown; use `F3` for the rest. The preview also works inside archives and on remotes, where `Esc` cancels a long read. File commands and menus are off while the preview is the active panel, since its file list is hidden.

### File associations (`Enter`)

`Enter` on a file goes through these steps, first match wins:

1. Built-in behaviour: directories (and symlinks to them), executables, and virtual filesystems (archives, Office files as zip, `.s3`/`.gdrive`/`.dropbox`/... configs).
2. Your associations from `~/.xc/xc.conf`.
3. Built-in associations: on macOS `.jpeg .jpg .png .mov .mp4 .pdf` run `open %f`; on macOS and Linux `.json` runs `cat %f | jq`.

`~/.xc/xc.conf` is a JSON file:

```json
{
  "associations": [
    {
      "ext": [".rk", ".rkr", ".rks", ".pki", ".gam"],
      "cmd": "bunx rk86@latest --online %F"
    },
    { "ext": "csv", "cmd": "column -s, -t < %F", "pager": true }
  ]
}
```

| Key     | Description                                                                                          |
| ------- | ---------------------------------------------------------------------------------------------------- |
| `ext`   | Extension or list of extensions; case-insensitive, the leading dot is optional                       |
| `cmd`   | Command to run, with [macros](#macros) (`%F` full path, `%f` name, `%x` name without extension, ...) |
| `pager` | `true` pipes the output through `less` like `:`; default `false` runs it in the terminal like `;`    |

Entries are checked top to bottom, so a configured extension also overrides a built-in association (e.g. your own `.pdf` viewer). xc re-reads the file when it changes, so no restart is needed; an invalid file is reported in an error box. On a remote VFS, `%F` is a temporary local copy that is uploaded back if the command changes it (see [Remote file editing](#remote-file-editing)).

### Running shell commands

There are two command-line modes:

| Key | Mode       | Behavior                                       |
| --- | ---------- | ---------------------------------------------- |
| `;` | **Direct** | Run a command interactively in the terminal    |
| `:` | **Piped**  | Run a command; output is piped through `less`  |

Both modes expand [macros](#macros) (`%f`, `%F`, `%m`, ...). The command runs in the active panel's current directory (inside an archive or a remote, in the local directory it was opened from). If the command exits with a non-zero code, the exit code is shown in an error box. A trailing `&` (or `%&`) runs the command in the background without terminal output. Afterwards both panels are reloaded (the other one only when it is a local directory).

| Key (command line)  | Action                                                     |
| ------------------- | ---------------------------------------------------------- |
| `Tab`               | Complete the path (or command) before the cursor; with nothing typed, insert the file name. Several matches open a popup (see below) |
| `Ctrl-R`            | Reverse search in the history; `Ctrl-R` again for older matches, `Enter` runs, `Esc` cancels |
| `Ctrl-P` / `Ctrl-N` | Previous / next command from the history                   |
| `Esc` `Enter`       | Insert the tagged file names (or the current one)          |
| `Esc` `h`           | History list                                               |
| `Up` / `Down`       | Move the panel cursor                                      |
| `Ctrl-A` / `Ctrl-E` / `Home` / `End` | Start / end of the line                   |
| `Ctrl-U` / `Ctrl-K` / `Ctrl-W` / `Delete` | Delete to the start / to the end / the word before / the character |

When `Tab` finds several matches, it inserts their common start and opens a **completion popup** above the word: a scrollable list (folders end with `/`) with a `3/60` counter. `Up` / `Down`, `PgUp` / `PgDn`, `Home` / `End` and `Tab` / `Shift-Tab` move; `Enter` inserts the selected name (a folder gets `/`, a file a space); typing or `Backspace` edits the line and narrows the list; `Esc` closes it and returns to the line.

With `"pause": "error"` in `~/.xc/xc.conf`, xc waits for a key after a `;` command that failed (`"always"` after every command; the default `"never"` returns at once, and `Esc` `Esc` shows the output).

### Alternate screen and command output

xc runs on the terminal's **alternate screen** -- the panels never mix with your shell's scroll buffer. When you run a shell command (`;` or `:`), xc temporarily switches back to the **main screen** so the command's output is preserved in the normal scroll buffer.

To review previous command output without running anything:

| Key                | Action                          |
| ------------------ | ------------------------------- |
| `Esc` `Esc`        | Switch to main screen           |
| `Ctrl-O`           | Switch to main screen           |
| `Esc` or `Ctrl-O`  | Return to panels (main screen)  |

Once on the main screen you can scroll through your terminal's history as usual. Press `Esc` or `Ctrl-O` to return to the file panels.

### Search (`/`)

Press `/` to start a quick search. Type characters: the cursor jumps to the first name starting with them, or else to the first name containing them (any case). `Ctrl-S` or `Down` goes to the next match, `Ctrl-R` or `Up` to the previous one; the `Search:` prompt and the match count replace the file details on the panel's bottom line. `Enter` enters a directory (or puts a file name on the command line), `Esc` stops, and any other key stops the search and does its usual job.

### Search (`s` / `S`)

Press `s` to find files by name, or `S` to find files containing a text. A dialog asks for:

- **File name** -- a glob pattern (e.g. `*.py`; `*` for all), matched against the file name only. `Down` opens the list of earlier patterns.
- **Text** (`S` only) -- the text to look for.
- **Case sensitive**, **Regular expression** (`S` only), **Hidden files and folders**, and, with ripgrep, **Skip .gitignore'd files** -- checkboxes (`Space` toggles, `Tab` moves); the choices are kept for the session.

With [ripgrep](https://github.com/BurntSushi/ripgrep) (`rg`) on `PATH` the search uses it, which is much faster on large trees; otherwise it is done in Python. Binary files are skipped. Hidden files and folders are skipped unless the checkbox is set (`.git` always is).

| Pattern   | Meaning                                          | Example              |
| --------- | ------------------------------------------------ | -------------------- |
| `*`       | Matches everything                               | `*.py` -- all Python |
| `?`       | Matches any single character                     | `?.txt` -- `a.txt`   |
| `[seq]`   | Matches any character in *seq*                   | `[abc].py`           |
| `[!seq]`  | Matches any character **not** in *seq*           | `[!.]cfg`            |

The progress is shown in the bottom line and the number of matches in a message box at the end; press `Esc` to stop and keep what was found. Results are displayed as a flat list of relative paths (GREP) on the current panel; `Enter` on a result goes to its directory with the cursor on the file, `..` goes back.

Search works only on local filesystems.

### Processes (`p`)

Press `p` to open a modal showing all running processes with PID, user, full command line (middle-truncated with `...` to fit), and any listening TCP/UDP ports.

The layout is:

- **Filter input** at the top — space-separated words. All words must appear in the command line, ports, pid, or user. A word prefixed with `-` excludes matches containing that word.
- **Process list** with the filtered results.
- **Full command line** of the selected process, below the list.
- **Environment variables** of the selected process at the bottom (read from `/proc/<pid>/environ` on Linux, or `ps eww` on macOS).

| Key                                | Action                                             |
| ---------------------------------- | -------------------------------------------------- |
| `Tab`                              | Cycle focus: filter → list → env                   |
| `Up` / `Down`                      | Navigate one entry up / down                       |
| `PgUp` / `PgDn` / `Left` / `Right` | Navigate one page up / down                        |
| `Home` / `End`                     | Jump to first / last entry                         |
| letters / `Backspace`              | Edit the filter                                    |
| `k` (list focus) / `Ctrl-K`        | Send `SIGKILL` (`kill -9`) with `y/N` confirmation |
| `Ctrl-R`                           | Refresh the process list                           |
| `Esc`                              | Close the modal                                    |

Listening ports are gathered via `lsof -iTCP -sTCP:LISTEN -iUDP`. On machines where `lsof` is restricted or not installed, the ports column will simply be empty.

### Open on GitHub (`R`)

Press `R` (or `Tools` → `Open repository on GitHub`) in a git repository, or in any directory below its root, to open its GitHub page in the browser. HTTPS and SSH remotes (`https://github.com/owner/repo.git`, `git@github.com:owner/repo.git`, `ssh://...`) are supported. If the remotes lead to different GitHub repositories, for example `origin` and `upstream`, a menu asks which one to open. Remotes on other hosts are ignored. Requires `git`.

### PATH viewer (`o`)

Press `o` to open a modal listing every directory in `$PATH` with the number of executable files it contains. Missing directories are flagged as `missing` (dimmed and coloured as errors).

Press `Enter` on an existing entry to open a second modal showing a scrollable list of the executables in that directory.

Both lists have a **filter** at the top, like the processes and environment views: space-separated words must all match, and a `-word` excludes. In the PATH list a word matches the directory or the names of the executables in it, so `python3` lists every directory that has a `python3`-like program, and the count column shows how many of its executables match (`3 of 42`). `Enter` opens the directory with an empty filter of its own, which matches executable names.

| Key                                   | Action                             |
| ------------------------------------- | ---------------------------------- |
| letters / `Backspace`                 | Edit the filter                    |
| `Ctrl-W`                              | Clear the filter                   |
| `Up` / `Down`                         | Navigate one entry up / down       |
| `PgUp` / `PgDn` / `Left` / `Right`    | Navigate one page up / down        |
| `Home` / `End`                        | Jump to first / last entry         |
| `Enter`                               | Show executables in selected path  |
| `Ctrl-R`                              | Rescan `$PATH`                     |
| `Esc`                                 | Close (inner modal first)          |

### Environment variables (`k`)

Press `k` to open a modal listing every variable from the current process environment, sorted by key. Each row is `KEY=value`; long values are middle-truncated with `...` in the list. The full value of the selected variable is displayed below the list.

The **filter** at the top works like the one in the processes view: type space-separated words, and only variables whose `KEY=value` contains all of them (case-insensitive) are listed; a word prefixed with `-` hides variables that contain it. For example `path -brew` lists `PATH`-like variables that do not mention `brew`. The bottom frame shows `N of M vars` while filtering.

| Key                                   | Action                             |
| ------------------------------------- | ---------------------------------- |
| letters / `Backspace`                 | Edit the filter                    |
| `Ctrl-W`                              | Clear the filter                   |
| `Up` / `Down`                         | Navigate one entry up / down       |
| `PgUp` / `PgDn` / `Left` / `Right`    | Navigate one page up / down        |
| `Home` / `End`                        | Jump to first / last entry         |
| `Ctrl-R`                              | Refresh the env list               |
| `Esc`                                 | Close the modal                    |

### Command history

In command-line mode (`;` or `:`), `Ctrl-R` searches the history and `Ctrl-P`/`Ctrl-N` walk it. `Esc` then `h` opens a history list: `Up` / `Down` to browse, `Enter` to accept, `Esc` to cancel. History is persisted across sessions (up to 100 entries).

### Configuration (`~/.xc/xc.conf`)

Keys, menus, bookmarks and the editor/viewer are configured in `~/.xc/xc.conf` (JSON), next to the [file associations](#file-associations-enter). xc re-reads the file when it changes; mistakes are reported in an error box and the rest of the file still applies. `Tools` → `Edit ~/.xc/xc.conf` opens it in your editor (and creates an example on first use).

```json
{
  "editor": "vim %F",
  "viewer": "bat --paging=always %F",
  "pause": "error",
  "keys": {
    "k": "up",
    "K": "env-viewer",
    "ctrl-g": "pager:git log --oneline -30",
    "F3": "menu:user",
    "Y": null
  },
  "menus": {
    "user": [
      {"key": "s", "label": "git status", "cmd": "git status", "pager": true},
      {"key": "z", "label": "zip tagged", "cmd": "zip -r archive.zip %m"},
      {"label": "-"},
      {"key": "t", "action": "sort-time"},
      {"key": "b", "label": "Bookmarks", "menu": "bookmark"}
    ]
  },
  "bookmarks": [
    {"key": "w", "label": "work", "path": "~/work"},
    {"key": "l", "label": "logs", "path": "/var/log"}
  ]
}
```

| Key         | Meaning |
| ----------- | ------- |
| `editor`    | Command for `F4` (with [macros](#macros)) |
| `viewer`    | Command for `F3` |
| `pause`     | `never` (default), `error` or `always`: wait for a key after a `;` command |
| `keys`      | Key → action. Keys: a character (`x`, `Y`, `-`), `F1`..`F12`, `Shift-F1`..`Shift-F12`, `Ctrl-A`..`Ctrl-Z`, `Up`, `Down`, `Left`, `Right`, `PgUp`, `PgDn`, `Home`, `End`, `Enter`, `Tab`, `Backspace`, `Space`, `Insert`, `Delete` (case-insensitive). Actions: a built-in action name, `menu:<name>`, `cmd:<command>` (runs on the terminal), `pager:<command>` (output in `less`), `bg:<command>` (background). `null` unbinds a key |
| `menus`     | Menu name → items. A menu named like a built-in one (`command`, `edit/view`, `file`, `go`, `search`, `tools`, `help`) replaces it; `user` is the `F2` menu. Each item has `key` (one character), `label`, and one of `cmd` (with optional `"pager": true` or `"background": true`), `action`, `menu` (a submenu) or `path` (go to a directory). `{"label": "-"}` is a separator |
| `bookmarks` | Items for the `b` menu (`key`, `label`, `path`); replaces the default list |

The built-in action names are shown by `F1` and are: `up`, `down`, `page-up`, `page-down`, `half-page-up`, `half-page-down`, `top`, `bottom`, `enter`, `parent`, `switch-panel`, `back`, `dir-history`, `chdir`, `sync-panels`, `swap-panels`, `reload`, `tag`, `tag-all`, `untag-all`, `invert-tags`, `dir-size`, `view`, `edit`, `copy`, `move`, `mkdir`, `delete`, `rename`, `touch`, `chmod`, `copy-path`, `copy-name`, `menu-bar`, `user-menu`, `command-menu`, `edit-menu`, `bookmarks`, `remotes`, `sort-menu`, `quick-search`, `filter`, `clear-filter`, `find-files`, `grep`, `shell`, `pager`, `main-screen`, `processes`, `path-viewer`, `env-viewer`, `edit-config`, `toggle-hidden`, `toggle-modified`, `toggle-theme`, `sort-name`, `sort-ext`, `sort-size`, `sort-time`, `sort-reverse`, `help`, `quit`.

The help screen (`F1`) lists the keys as they are bound, including yours, and the menus show each item's shortcut, so they stay in sync with your configuration.

### Virtual filesystems

Entering certain files opens them as virtual directories:

| Extension                                         | VFS     | Description                             |
| ------------------------------------------------- | ------- | --------------------------------------- |
| `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`             | TAR     | Browse tar archives                     |
| `.tar.Z`, `.taz`                                  | TAR     | Browse UNIX-compressed tar archives (needs `gzip`) |
| `.zip`                                            | ZIP     | Browse zip archives                     |
| `.7z`                                             | 7Z      | Browse 7z archives (needs 7-Zip)        |
| `.rar`                                            | RAR     | Browse RAR archives (needs 7-Zip with RAR codecs) |
| `.docx`, `.xlsx`, `.pptx`, `.odt`, `.ods`, `.odp` | ZIP     | Browse Office documents as zip archives |
| `.gz`, `.bz2`, `.xz`, `.lzma`                     | \-      | View compressed single files            |
| jBASE J3, J4, JP and JR files (any name)          | (type)  | Browse jBASE hashed files (read-only)   |
| `.s3`                                             | S3      | Browse Amazon S3 buckets                |
| `.gcs`                                            | GCS     | Browse Google Cloud Storage buckets     |
| `.oci`                                            | OCI     | Browse Oracle Cloud Object Storage      |
| `.gdrive`                                         | GDrive  | Browse Google Drive folders             |
| `.dropbox`                                        | Dropbox | Browse Dropbox via its API              |
| `.ssh`                                            | SSH     | Browse remote servers over SSH          |
| `.sftp`                                           | SFTP    | Browse SFTP-only accounts (hosting)     |

Office documents (`.docx`, `.xlsx`, `.pptx` and OpenDocument `.odt`, `.ods`, `.odp`) are ZIP containers: `Enter` opens them like a zip archive to browse their XML, media and other parts (only if the file really is a ZIP; encrypted Office files are not). 7z archives are read through the 7-Zip command line program (`7zz`, `7z` or `7za` on `PATH`, e.g. `brew install sevenzip` or `apt install 7zip`); without it `.7z` files fall through to the associations.

Press `Enter` on a RAR archive to browse it and use the normal copy commands
to extract files. RAR browsing requires `7zz` or `7z` on `PATH` with the RAR
codecs. Password-protected 7z and RAR archives are unsupported.

Homebrew's 7-Zip build can list RAR archives. Homebrew omits the decompression
code because the unRAR license restricts using that code to recreate the RAR
compression algorithm. The official 7-Zip command-line build includes the
decoders under that license. [Homebrew build recipe](https://github.com/Homebrew/homebrew-core/blob/main/Formula/s/sevenzip.rb) · [7-Zip license](https://github.com/ip7z/7zip/blob/main/DOC/License.txt#L647)

On macOS, unpack the official console download and install its `7zz` as
`~/bin/7z` if `~/bin` is on your `PATH`. `xc` looks for a build with the RAR
codecs even when Homebrew's build comes first on `PATH`.
[Official 7-Zip downloads](https://www.7-zip.org/download.html)

Archives (tar, zip, 7z, RAR, Office, `.gz`/`.bz2`/`.xz`) inside another archive or a remote such as Google Drive, Dropbox or SSH can be entered too. xc makes a temporary copy and deletes it when you leave the archive or exit xc.

jBASE hashed files (J3, J4, JP and JR, as TAFC writes them) are recognised by their content, not their name. `Enter` shows each record as a directory named by its key. Inside are its attributes, numbered from 1: an attribute with several values is a directory of values, and a value with several subvalues is a directory of subvalues. Numbers are zero padded so that they sort in order. In key names `/`, `%` and control characters are shown as `%XX`. The view is read-only, and works for files on the local disk only.

VFS config files (`.s3`, `.gcs`, `.oci`, `.gdrive`, `.dropbox`, `.ssh`, `.sftp`) are simple `key=value` text files. The path header shows the VFS type, e.g. `~/servers/prod.ssh (SSH)`.

**S3 example** (`production.s3`):

```text
type=s3
bucket=my-data-bucket
AWS_PROFILE=production
AWS_REGION=eu-west-1
```

`AWS_PROFILE` selects a named profile from `~/.aws/credentials`. You can also specify `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` inline, but using a profile is recommended. If all credentials are omitted, the default AWS credential chain is used.

**GCS example** (`analytics.gcs`):

```text
type=gcs
bucket=my-analytics-bucket
key=service-account.json
```

The `key` path can be relative (resolved from the active panel's current directory), absolute, or use `~`, `$HOME`, or `$(HOME)` to refer to the home directory. If omitted, application default credentials are used.

**OCI example** (`storage.oci`):

```text
type=oci
bucket=my-bucket
OCI_BUCKET_NAMESPACE=mynamespace
OCI_USER=ocid1.user.oc1..aaa...
OCI_FINGERPRINT=aa:bb:cc:...
OCI_TENANCY=ocid1.tenancy.oc1..aaa...
OCI_REGION=uk-london-1
OCI_KEY_FILE=my-key.pem
```

`OCI_KEY_FILE` is a path to a PEM private key file. Alternatively, use `OCI_KEY_BASE64` to embed the key inline as base64. If neither is provided, the default OCI config (`~/.oci/config`) is used.

**Google Drive example** (`me.gdrive`), logging in as yourself:

```text
type=gdrive
client_id=1234567890-abc.apps.googleusercontent.com
client_secret=GOCSPX-...
folder=1Z_NJ0-LAPzaO7eursL92DWPmFKQT3lpK
```

With `client_id` (and no `key`), xc logs in through the browser with OAuth2 (PKCE, loopback redirect to `http://127.0.0.1:<random port>`). Create the client in the Google Cloud Console: enable the Google Drive API, configure the OAuth consent screen, and create an OAuth client ID of type **Desktop app**. Google requires the client secret for desktop apps but does not treat it as confidential. `client_secret` may be a 1Password reference (`op://vault/item/field`), resolved with `op read` when a login is needed; any other value is used as is. The login is a short-lived access token (about 1 hour, no refresh token) kept in memory only, exactly like Dropbox below: the panel header shows the time left, the token is revoked when xc exits, and `logout gdrive:<account>` in the `r` remotes menu revokes it explicitly. `account` defaults to the config file name without the extension.

Without `folder`, the top level mirrors the Drive sidebar with three virtual folders: `My Drive`, `Shared with me` and `Shared drives`. `Shared with me` is a flat list of individual files and folders that other people own and shared with you directly. `Shared drives` has one folder per Google Workspace shared drive you are a member of; those files belong to the organisation, and each drive is a full tree you can write to according to your role. The top level, `Shared with me` and `Shared drives` themselves are read-only; inside any real folder you can copy, upload and create folders as usual. `folder=root` starts directly in My Drive, and `folder=<ID>` (the ID from the folder URL) starts in that folder.

Items with the same name in one folder are shown as `report.pdf`, `report (2).pdf`, ... (oldest first). Shortcuts are followed, so a shortcut to a folder can be entered. Google Docs, Sheets, Slides and Drawings are not real files: they are exported when copied or viewed, and the panel shows them with the extension of the export format (e.g. `Plan.docx`). Their size shows as 0 because Google does not report it, Google limits exports to 10 MB, and they cannot be overwritten by an upload. Forms, Sites and other Google types without an export format are listed without an extension and cannot be copied.

The export format is set per `.gdrive` file with a preset:

| `export=`          | Docs    | Sheets  | Slides  | Drawings |
| ------------------ | ------- | ------- | ------- | -------- |
| `office` (default) | `.docx` | `.xlsx` | `.pptx` | `.png`   |
| `pdf`              | `.pdf`  | `.pdf`  | `.pdf`  | `.pdf`   |
| `open`             | `.odt`  | `.ods`  | `.odp`  | `.svg`   |
| `text`             | `.md`   | `.csv`  | `.txt`  | `.svg`   |

and optional per-type overrides:

```text
export=office
export.sheets=csv
export.slides=pdf
```

| Key                | Formats                                                    |
| ------------------ | ---------------------------------------------------------- |
| `export.docs`      | `docx`, `odt`, `pdf`, `rtf`, `txt`, `md`, `html`, `epub`   |
| `export.sheets`    | `xlsx`, `ods`, `pdf`, `csv`, `tsv`                         |
| `export.slides`    | `pptx`, `odp`, `pdf`, `txt`, `png`, `jpg`, `svg`           |
| `export.drawings`  | `png`, `jpg`, `svg`, `pdf`                                 |

An unknown preset or unsupported format is reported when the remote is opened. CSV/TSV export only the first sheet of a spreadsheet, and PNG/JPG/SVG only the first slide of a presentation. Several `.gdrive` files with the same `account` share one login, so you can keep e.g. `me.gdrive` (Office) and `me-pdf.gdrive` (`export=pdf`) side by side.

With neither `key` nor `client_id`, Google application default credentials are used (e.g. after `gcloud auth application-default login`).

With a service account instead (`shared.gdrive`):

```text
type=gdrive
folder=1Z_NJ0-LAPzaO7eursL92DWPmFKQT3lpK
key=service-account.json
```

The `key` path points to a service account JSON credentials file (relative paths are resolved from the config file's directory). The service account only sees what was shared with its email address; without `folder`, those items appear under `Shared with me`, and shared drives it is a member of under `Shared drives`. Shared drives and folders shared from other accounts are supported.

**Dropbox example** (`me.dropbox`):

```text
type=dropbox
app_key=<your Dropbox app key>
root=/Work
account=me
```

`app_key` is the key of a Dropbox app you register in the [App Console](https://www.dropbox.com/developers/apps) (Scoped access, Full Dropbox, scopes `files.metadata.read/write` and `files.content.read/write`, with "Allow public clients (PKCE)" enabled); the app secret is not needed. Other keys are optional. `root` is the Dropbox folder shown as the top level (default: the whole Dropbox). When you open the remote, xc opens a browser at the Dropbox authorization page and asks for the code it shows (OAuth2 with PKCE, no app secret involved). xc gets a short-lived access token only (about 4 hours, no refresh token) and keeps it in memory: nothing is written to disk, and the login is gone when xc exits or the token expires, after which opening the remote asks you to log in again. `account` (default: the config file name without the extension) names the login, so several config files can share one. The panel header shows the time left, e.g. `me.dropbox/Work (Dropbox 3h42m)`. When xc exits, live Dropbox tokens are revoked. To log out explicitly, pick `logout dropbox:<account>` in the `r` remotes menu: it revokes the token at Dropbox, forgets it, and moves any panel showing that remote back to the local directory it was opened from. `team=1` shows the team space of a Dropbox Business account.

**SSH example** (`prod.ssh`):

```text
kind=ssh
host=prod-server
user=deploy
identity=~/.ssh/id_ed25519
port=22
```

Only `host` is required. All other fields are optional -- SSH will pick them up from `~/.ssh/config`. The `host` value can be an SSH config alias. The `identity` path supports `~`, `$HOME`, and `$(HOME)` prefixes.

An `.ssh` remote runs commands on the server (`ls`, `cat`, and `python3` for uploads), so it needs shell access. For accounts that allow SFTP only, such as most web hosting (the server answers "exec request failed" to `ssh host ls`), use an `.sftp` remote.

**SFTP example** (`hosting.sftp`):

```text
kind=sftp
host=my-hosting
```

`host` is a host name or an `~/.ssh/config` alias, whose `HostName`, `User`, `Port`, `IdentityFile` and `ProxyCommand` are used (`ProxyJump` is not supported). Optional keys: `user`, `port`, `identity` (they override the SSH config) and `root` (the remote directory shown as the top level). Keys in OpenSSH, PEM and PKCS#8 (`BEGIN PRIVATE KEY`) format work, as do keys in the SSH agent; passphrase-protected key files only through the agent. Unknown host keys are accepted, a changed key of a host in `~/.ssh/known_hosts` is refused. Uploads go to a temporary file that is renamed over the target when complete, so a cancelled upload leaves the target as it was; modes and times are copied, as with SSH. The connection uses paramiko and is reopened when it drops.

### Remote file editing

The `%F` macro works transparently on remote VFS (SSH, S3, GCS, OCI, GDrive). When you run a command like `vi %F` on a remote file, xc automatically:

1. Downloads the file to a local temp location
2. Runs the command against the local copy
3. If the command exits successfully and the file was modified, uploads it back

This means editors, viewers, and any shell command work on remote files the same way as local ones.

## Macros

Editor, view, menu, key binding and shell command modes (`;` and `:`) all support macro expansion. Macros are prefixed with `%` and let you refer to the current file, directory, or tagged selection in your commands.

| Macro | Description                                            |
| ----- | ------------------------------------------------------ |
| `%f`  | Current file name                                      |
| `%F`  | Current file full path                                 |
| `%x`  | Current file name without extension                    |
| `%X`  | Current file full path without extension               |
| `%d`  | Current directory name                                 |
| `%D`  | Current directory full path                            |
| `%m`  | Tagged file names (space-separated, shell-quoted)      |
| `%M`  | Tagged file full paths (space-separated, shell-quoted) |
| `%&`  | Run command in the background (no terminal output)     |
| `%%`  | A literal `%`                                          |

### Quoting

All macros are automatically shell-quoted. To disable quoting, prefix the macro letter with `~`:

| Macro  | Description                 |
| ------ | --------------------------- |
| `%~f`  | File name, unquoted         |
| `%~F`  | File path, unquoted         |
| `%~m`  | Tagged file names, unquoted |
| `%~M`  | Tagged file paths, unquoted |

### Examples

```text
vi %F          →  vi '/home/user/hello world.txt'
less %F        →  less '/home/user/notes.md'
tar czf %x.tar.gz %~f  →  tar czf 'mydir.tar.gz' mydir
echo %m        →  echo 'file1.txt' 'file2.txt'
cp %M /tmp %&  →  cp '/home/user/a.txt' '/home/user/b.txt' /tmp  (background)
```
