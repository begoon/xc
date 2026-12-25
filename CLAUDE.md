# xc - two-panel console file manager

## Project overview

Single-file Python two-panel file manager with virtual filesystem support.

- `xc.py` - standalone uv script, all code in one file

## Architecture

- **VFS layer**: Abstract `VFS` base class with implementations: `LocalFS`, `TarFS`, `ZipFS`, `SevenZipFS`, `CompressedFS`, `JBaseFS`, `S3FS`, `GCSFS`, `OCIFS`, `GDriveFS`, `DropboxFS`, `SSHFS`, `SFTPFS`, `GrepFS`
- **Panel**: File list panel with VFS stack for nested navigation
- **App**: Top-level curses app managing two panels, menus, commands, keymaps

### VFS pattern

Each VFS implements: `probe()`, `enter()`, `read_dir()`, `read_file()`, `write_file()`, `mkdir_all()`, `leave()`.
Detection is probe-based: iterate `probes` list, first match wins. Add new VFS types to the `probes` list in `App.__init__`.

### Key conventions

- VFS config files: `.s3`, `.gcs`, `.oci`, `.gdrive`, `.dropbox`, `.ssh`, `.sftp` extensions with key=value content
- Macro expansion: `%f` (filename), `%F` (full path), `%x`/`%X` (without extension), `%m`/`%M` (tagged files), `%d`/`%D` (directory), `%&` (background)
- `%F` on non-local VFS: downloads to temp, runs command, uploads back on success if file changed

### OCIFS

- OCI Object Storage VFS, config extension `.oci`
- Config keys: `type=oci`, `bucket`, `OCI_BUCKET_NAMESPACE`, `OCI_USER`, `OCI_FINGERPRINT`, `OCI_TENANCY`, `OCI_REGION`, `OCI_KEY_BASE64` (inline base64 PEM) or `OCI_KEY_FILE` (path to PEM)
- Falls back to `oci.config.from_file()` if no key provided
- Uses `oci` SDK, pagination via `next_start_with`

### GDriveFS

- Google Drive VFS, config extension `.gdrive`
- Config keys: `type=gdrive`, `folder` (start folder ID; `root` = My Drive; empty = virtual root), `export`/`export.<kind>` (export formats), and either `key` (service account JSON path) or `client_id` + `client_secret` (OAuth "Desktop app" client), optional `account`
- Auth order: `key` → service account; else `client_id` → OAuth; else `google.auth.default()`
- `client_secret` goes through `resolve_secret()`: `op://...` is resolved with `op read --no-newline` (only when a new login is needed), anything else is used as is
- With `client_id`: `_gdrive_login` runs the OAuth2 loopback flow with PKCE (`http.server` on `127.0.0.1:0`, state check, 5 min timeout, Ctrl-C cancels), `access_type=online` (~1h token, no refresh token); token exchange/revoke via plain `urllib`
- Uses `google-api-python-client` Drive API v3
- Empty `folder` -> virtual root (`GItem.virtual`): `My Drive` (id `root`), `Shared with me` (`sharedWithMe = true` query), `Shared drives` (`drives().list()`, drive ID used as folder ID). Virtual root/`Shared with me`/`Shared drives` are read-only (`_check_writable`)
- Paths resolve by listing each parent (`_item()` -> `_children()`), cached in `_listing` (dir path -> {display name -> `GItem`}); `read_dir` always refreshes, writes/mkdir drop the parent listing
- Duplicate names in a listing get ` (2)`, ` (3)`... before the extension, ordered by (name, createdTime, id) so they are stable (`_gdrive_unique_name`); `/` in names becomes `_`
- Google-native files (`application/vnd.google-apps.*`, `GItem.native`) are exported: `gdrive_exports(cfg)` builds `GDriveFS.exports` (Google MIME -> (extension, export MIME)) from `export=<preset>` (`GDRIVE_EXPORT_PRESETS`: office/pdf/open/text) plus `export.<docs|sheets|slides|drawings>=<ext>` overrides validated against `GDRIVE_EXPORT_KINDS`; Apps Script/Jamboard use fixed `GDRIVE_EXPORT_FIXED`. `_display_name` appends the extension, `read_file` uses `export_media`, `write_file` refuses to overwrite native files, types without an export raise
- `App.set_error(msg)` / `App.show_info(msg)` -> `notify()`: logs (`status error: ...` / `status info: ...`) to `~/.xc/xc.log`, keeps the text in `err_msg` and queues it in `messages`. `run()` calls `flush_messages()` before each redraw: the queued messages (deduped, max 8, wrapped to 72) open one `OK` box via `open_dialog` (`Error`/red if any is an error, else `Information`; `dlg_center` centers the text). Nothing is drawn on the bottom line except `hint` (the Ctrl-C prompt). `Panel.on_info` reports `cancelled`
- Shortcuts resolve to `shortcutDetails.targetId`/`targetMimeType` in `_to_item`, so folder shortcuts are enterable
- All API calls use `supportsAllDrives=True` and `includeItemsFromAllDrives=True` for shared/team drives

### SSHFS server helper

- `SSHFS` lists with `ls -la` and reads with `cat` (no python needed); metadata, symlinks and uploads run `ssh_helper(argv)` on the server: `ssh_helper_command(*args)` sends `inspect.getsource(ssh_helper)` via `python3 -c` with the arguments `shlex.quote`d. Subcommands `stat`, `setmeta`, `symlink`, `write`; errors exit with one line (`<cmd>: <error>`), no traceback
- `ssh_helper` is a normal, black-formatted function but must stay self-contained: stdlib imports inside it, no globals from xc.py, no annotations, Python 3.6 syntax. `SSHHelperTests` (tests/test_transfer.py) checks the 3.6 grammar, that every global the bytecode loads (nested functions too) is a builtin (not `inspect.getclosurevars`: on 3.11 it reports local imports as globals), and runs every subcommand through `/bin/sh`
- `SSHFS._run`/`_popen` take `what=` to name the command in the log instead of the helper source

### SFTPFS

- SFTP VFS via paramiko for SFTP-only accounts (`SSHFS` runs `ls`/`cat`/`python3` and needs a shell), config extension `.sftp`, label `SFTP`
- `sftp_config()` reads `host` (required; name or `~/.ssh/config` alias), `user`, `port`, `identity`, `root`; `sftp_connect_args()` merges it with `paramiko.SSHConfig` (file wins), supports `ProxyCommand`, refuses `ProxyJump`
- `sftp_load_key()`: paramiko reads only OpenSSH/PKCS#1, so PKCS#8 (`BEGIN PRIVATE KEY`) keys are converted via `cryptography`; passed as `pkey`, agent and `look_for_keys` still on. `AutoAddPolicy` + system known_hosts = accept-new
- `sftp()` reconnects when the transport dropped; paths are `root/path` (`.` when no root)
- `read_file`: `getfo` into `ProgressWriter`; `write_file`: `putfo` to `.xc-copy-<pid>-<name>` then `posix_rename` (fallback remove + rename), temp removed on any exception (cancel). mtimes far in the future (`Jan 1 0001` wrapped) count as unknown
- Tests: `tests/test_sftp.py` runs a local paramiko SFTP-only server and logs in with a PKCS#8 key

### DropboxFS

- Dropbox VFS via the API (not the local sync folder), config extension `.dropbox`
- Config keys: `type=dropbox`, `app_key` (required, Dropbox app with PKCE enabled), optional `root`, `account` (session name, default = config basename), `team=1` (Business team space via `with_path_root`)
- Auth: OAuth2 PKCE copy-paste flow (`_dropbox_login`), no app secret, `token_access_type="online"` (short-lived ~4h access token, no refresh token)
- Uploads > 32 MB use upload sessions; paths are `"/" + root/path`, root itself is `""`

### OAuth sessions (Dropbox, GDrive)

- Tokens are never written to disk. `OAUTH_SESSIONS` maps `"kind:account"` to `OAuthSession` (token, expiry, `revoke` callable) for the life of the process; `VFS.session` points at it for OAuth-backed remotes
- `oauth_session()` reuses a live session (dropping/revoking one that expired or has a different client id); `_MainScreen` wraps the browser login on the plain terminal (`curses.endwin()`), then restores curses
- `DropboxFS._client()` / `GDriveFS._client()` raise "login expired; re-open the remote" once `session.live()` is false
- `oauth_logout(key)` revokes and forgets; `App.action_oauth_logout` also calls `Panel.leave_session(key)` on both panels to unwind back to the local FS; the `r` remotes menu adds `logout <kind>:<account>` for each live session
- Dropbox accounts are identified by `account_id`, never email (several accounts can share one email). `DropboxFS.enter` logs it and `oauth_pin_account()` binds the `dropbox:<account>` label to it in `OAUTH_ACCOUNT_IDS` for the life of the process (survives token expiry, in memory only); a later login as a different `account_id` is logged out and refused. `App.action_oauth_logout` clears the binding, and the `r` menu also offers `logout` for labels that are only bound
- `entry()` calls `oauth_logout_all()` in `finally` (revoke on exit, 5s timeout per call)
- `display_path()` appends `session.time_left()` to the label (`Dropbox 3h42m`); `App.run` uses a 30s `getch` timeout while any session is live

### Error messages

- `error_text(e)` turns exceptions into short message-box text: Google `HttpError` -> `"<status>: <Google message>"`, Dropbox `ApiError` -> `user_message_text` or the union tag path (`dropbox: path/not_found`), anything else `str(e)`. Used by `Panel.report_error` and the `set_error(...)` exception sites; the log keeps the full exception.

### SevenZipFS

- Read-only `.7z` VFS (label `7Z`) that shells out to the first of `7zz`/`7z`/`7za` on `PATH` (`sevenzip_program()`); `probe` matches the `.7z` extension or `SEVENZIP_MAGIC`, and returns False when no program is installed (falls through to associations)
- Listing: `l -slt -ba -p -- <archive>` parsed by `parse_7z_listing()` into `SevenZipEntry` (unix mode from the `Attributes` `ls`-style token via `parse_unix_mode()`, `D` attribute = dir, `Modified` is local time)
- Every call passes `-p` (empty password) so 7-Zip never prompts on the terminal and `stdin=DEVNULL`; password errors become "encrypted archives are not supported"
- `read_file`: `e -so -spd -p -- <archive> <path>`; `-spd` disables wildcards so names with `*`/`[` are literal. 7-Zip exits 0 for a missing name, so `_check_readable` checks `_entries` first and the output length is checked against `Size`
- `read_files` (tagged copy batch, symlink targets on enter): one `e -so -spd -i@<listfile>` run; the output is the selected files back to back in archive order (`_order`) and is split by listed sizes
- `_copy_tagged` batches any source with `file_paths()`/`read_files()`/`_batch_data` (`TarFS`, `SevenZipFS`)

### JBaseFS

- Read-only VFS for jBASE J4 (`JBC__HS4`), JR (`JBC__HSR`), J3 (`JBC__HS3`) and JP (`JBC__HSP`) hashed files, labelled by type; `probe` matches the 8-byte magic only, so it is first in `probes`. The formats are described in the `jbc-internals` repository (`J4-FORMAT.md`, `JR-FORMAT.md`)
- `J4Reader`/`JRReader`/`J3Reader` (`JBaseReader`) scan groups, and `JPReader` is `J3Reader` with 8-byte file offsets; `enter` indexes every record once as `JBaseRecord` (group offset + offset in the group), bodies are read on demand with the last record cached
- Paths are `record/attribute/value/subvalue`; a node is a directory when it contains a lower mark (`JBASE_MARKS`), positions are zero padded for `sort_files`, keys are escaped by `jbase_name()`
- `Panel.enter` checks the magic before running an executable file: jBASE data files often have execute bits
- Local files only: not in `enter_archive_copy()`'s `archive_types`, which pre-checks by name

### Archives in Office files and remotes

- `ZipFS.probe` also accepts `ZipFS.OFFICE_EXTS` (`.docx .xlsx .pptx .odt .ods .odp`) when the header is `ZIP_MAGIC` (`PK\x03\x04`); encrypted (OLE) Office files fall through
- `Panel.enter` on a non-local VFS (no `disk_path`) calls `enter_archive_copy()`: archive probes (TarFS/ZipFS/SevenZipFS/CompressedFS) are pre-checked by name, the file is downloaded via `fs.read_file` to a `tempfile.mkstemp` copy, and the archive VFS gets `owned_temp`
- `VFS.release()` = `leave()` + delete `owned_temp`; all panel/app stack unwinds call `release()`. `TEMP_COPIES` tracks live copies and `remove_temp_copies()` runs in `entry()`'s `finally`

### File associations

- `Panel.enter` falls through to `find_association(f.ext())` after dirs, dir symlinks, executables and VFS probes; it calls `on_run` (= `App.run_assoc` -> `App.action_run(cmd, fire_and_forget)`), so `%F` on a non-local VFS goes through `_action_run_remote` (temp copy, upload back if changed)
- `find_association`: `user_associations()` from `~/.xc/xc.conf` (JSON `{"associations": [{"ext": str|[str], "cmd": str, "pager": bool}]}`) first, then the built-in `ASSOCIATIONS` table; extensions normalized by `_norm_ext` (lowercase, leading dot)
- `user_associations()` caches by (mtime_ns, size) in `_user_assoc_cache` and raises `OSError("xc.conf: ...")` on invalid content, reported via `Panel.report_error`
- `pager` default false -> `Assoc.fire_and_forget=True` (run in the terminal, no `less`)

### Screen switching

- App uses curses alternate screen; external commands run on the main screen so output stays in scroll buffer
- ESC ESC in panel mode (or Ctrl-O) switches to main screen to review command output
- ESC (or Ctrl-O) in main screen returns to panels
- Bare ESC detection uses `select()` with 50ms timeout to distinguish from escape sequences

### GrepFS

- Flat list VFS showing search results as relative paths in a single level
- `add_path()` appends results incrementally; panel redraws live during search
- ESC during search keeps partial results; ENTER on a result leaves GrepFS and navigates to that file's directory with cursor on the file
- Rendered via `render_grep_result()`: paths truncated from the left with `...` if too wide

### Name truncation

- `shorten_name()` truncates long names as `beginning~.ext` (or `beginning~last3` if no extension)
- Used by `pad_or_truncate()` in panel file rows and by `draw_status_line()` for the file name
- Widths are terminal cells, not code points: `char_width()`/`text_width()` count combining marks as 0 (macOS names are NFD, e.g. `й` = `и` + U+0306) and East Asian wide chars as 2; `take_width()`/`take_width_end()` cut by cells. `draw_string`, `safe_addstr` and `render_grep_result` use them too

### Dimmed files

- `is_dimmed()` and `DIMMED_NAMES` set control which files appear dimmed (`A_DIM`)
- Currently: dot files, `node_modules`, `__pycache__`

### Color pairs

- Color constants: `CP_DEF`, `CP_CURSOR`, `CP_TAGGED`, `CP_BORDER`, `CP_STATUS`, `CP_CMDLINE`, `CP_ERR`, `CP_MENU`, `CP_MENUSEL`, `CP_DIR`, `CP_DIM`, plus `CP_FRAME` (modal frame/title), `CP_INPUT` (dialog fields), `CP_BUTTON`/`CP_BUTTONSEL` (dialog buttons)
- Initialized in `init_colors(theme)` from a per-theme pair table. `THEMES = ("borland", "classic")`: `borland` is Turbo Vision style (yellow on blue panels, light gray dialogs/menus, green buttons) and loads `EGA_PALETTE`/`EGA_BRIGHT` when `can_change_color()`; `classic` is the original cyan-on-blue look
- `EGA_PALETTE` is keyed by curses (ANSI) color numbers (1 = red, 4 = blue), not the DOS attribute order
- `pick_theme()`: `XC_THEME` env, then `theme` in `~/.xc/xc.json`, then `borland`; `T` (`App.action_toggle_theme`) cycles themes at runtime

### Processes modal (`p`)

- `get_processes()` uses `ps -axwwo pid=,user=,command=` to list processes with the full command line (no width truncation).
- `get_listen_ports()` parses `lsof -Fpn -P -n -iTCP -sTCP:LISTEN` and `-iUDP` output into a `pid -> ["tcp:port", ...]` map.
- `get_process_env(pid, command)`: reads `/proc/<pid>/environ` on Linux; on macOS uses `ps eww -p <pid> -o command=` and strips the known command prefix, parsing the trailing `KEY=VALUE` tokens.
- `filter_processes(procs, query)`: space-separated tokens, all must appear in `command + ports + pid + user` lowercased; tokens prefixed with `-` exclude matches.
- `shorten_middle(s, width)`: replaces the middle of a long string with `...` to fit `width`.
- Modal state on `App`: `proc_mode`, `proc_list`, `proc_filter`, `proc_cursor`, `proc_offset`, `proc_focus` (`filter`/`list`/`env`), `proc_env_cache`, `proc_env_offset`, `proc_kill_confirm`.
- `Tab` cycles `filter` → `list` → `env`; the env section is scrollable with Up/Down/PgUp/PgDn/Home/End when focused. `Left`/`Right` act as PgUp/PgDn in both the process list and the env scroll.
- `k` (list focus) or `Ctrl-K` (any focus) triggers a `y/N` kill confirmation drawn on the bottom border; accepted keystroke calls `os.kill(pid, 9)`.

### PATH viewer (`o`)

- `list_path_entries()` splits `$PATH` on `os.pathsep`, deduplicates, and counts executable files (`st_mode & 0o111`, non-dir) per directory. Missing directories produce a `PathEntry(exists=False)`.
- `list_executables(path)` returns sorted executable file names in a directory.
- `PathEntry.names` keeps the executables (from `list_executables`), `count = len(names)`. Filters: `path_filter` (outer, `filter_path_entries()` matches the path or any name) and `path_exe_filter` (inner, `filter_names()`); `current_path_filtered()`/`current_exe_filtered()`, cursors index the filtered lists. With a filter, the outer count column is `<matching names> of <count>`; `Enter` starts the inner filter empty
- List modal filters share `filter_words()`/`matches_words()` (words + `-word`), `edit_filter(buf, key)` (printable appends, Backspace, `Ctrl-W` clears) and `App._draw_filter_row()` (`> Filter: ...` with the text cursor)
- Modal state on `App`: `path_mode`, `path_entries`, `path_cursor`, `path_offset`, plus nested `path_exe_mode`, `path_exe_list`, `path_exe_cursor`, `path_exe_offset`, `path_exe_path`.
- Enter on an existing PATH entry opens a second modal (drawn on top via `draw_path_exe_modal`) with the executables list. Esc dismisses the inner modal first, then the outer one.
- `_draw_box(x0, y0, w, h, title)` is a helper used by both modals for the framed rectangle with centered title.
- Bottom-frame key hints use `App.draw_hints(right, y, [(key, label), ...], left)`: `" Enter Executables  Esc Close "` in the F-key bar colors (`CP_KEYNUM` keys, `CP_KEYLABEL` labels), right-aligned, dropping leading items that would overlap the left footer
- `Left`/`Right` act as PgUp/PgDn in both the paths and executables modals.

### Modal input dialog

- All user input that used to prompt inline on the status/command line now goes through a centered modal dialog with a border and a drop shadow (`_draw_shadow`). Replaces the old `prompt_mode`/`copy_mode` inline editing.
- `open_dialog(title, labels, initials, buttons, action, message="", danger=False, hist_key=-1)` builds a dialog with 0, 1, or 2 stacked input fields plus buttons. `action` receives the list of field values on confirm.
- `show_prompt()` is now a thin wrapper that opens a single-field dialog (mkdir/touch/chmod/rename/chdir all use it unchanged).
- Copy/move: single file shows two fields (`from:` / `to:`); tagged shows one (`to:`) with a `Copy 3 tagged files to:` message. `_exec_copy_move()` runs the operation.
- Delete uses a red dialog (`danger=True`, `CP_DLG_RED`) with a confirmation message and `Delete`/`Cancel` buttons — no input field.
- Dialog state on `App`: `dlg_active`, `dlg_title`, `dlg_message`, `dlg_labels`, `dlg_fields`, `dlg_cursors`, `dlg_buttons`, `dlg_focus`, `dlg_danger`, `dlg_action`, `dlg_hist_keys`/`dlg_hist_idx`/`dlg_saved`.
- `handle_dialog_key`: `Tab`/`Shift-Tab` cycle focus over fields then buttons; `Enter` confirms (or cancels on the last button); `ESC` cancels; `Left`/`Right` switch buttons; on a field with history, `Down` opens/walks the history list (see below); with the list closed `Up` moves to the previous field. Convention: the last button cancels, any other confirms.

### Per-field input history

- Every dialog field can carry its own history. `open_dialog(..., hist_keys=[...])` takes one key per field (`""` = no history). `_dlg_confirm` records each non-empty field value into `App.input_history[key]` (newest-first, deduped, capped at 20) before running the action.
- `input_history: dict[str, list[str]]` is persisted in `~/.xc/xc.json`. Legacy two-slot `copy_history` is migrated on load to `copy.src` / `copy.dst`. `add_input_history(key, val)` maintains a list.
- Keys in use: copy/move single file → `copy.src`, `copy.dst`; tagged → `copy.dst`; `show_prompt` → `prompt.<slug>` via `slugify(title)` (e.g. mkdir → `prompt.mkdir`, rename → `prompt.rename_to`), so each prompt type has independent recall.
- `_dlg_history_items` returns the focused field's recent entries (newest-first, up to 8, unfiltered — pre-filled field text is NOT used as a filter); `_dlg_history_prev`/`_dlg_history_next` navigate them.
- The history list (`_draw_dlg_history`, below the dialog with its own shadow) is shown only while open (`dlg_hist_idx >= 0`). `_dlg_history_down`: the first `Down` opens it on the newest entry (saving the typed text in `dlg_saved`), later ones go older; `_dlg_history_up` goes newer and closes above the newest, restoring the typed text. While open, `Enter` keeps the entry and `Esc` restores the typed text; both close only the list (`_dlg_history_close`). Typing or `Tab` closes it keeping the text.
- `draw_dialog` centers the box, computes size from content, draws the shadow then the box (`_draw_box` now takes an optional `attr`), renders input fields with `CP_STATUS`, and reverse-highlights the focused button.

### Overwrite confirmation

- Copy/move/rename check whether the target already exists before writing. If it does, a red blocking dialog shows the target name plus `new:` / `existing:` lines (size or `<DIR>`, mtime) with buttons `Overwrite / Skip / All / Cancel` (rename: `Overwrite / Cancel`). First-letter hotkeys work; ESC = Cancel.
- `sync_choice(title, message, buttons, danger)` runs a blocking button-only dialog with its own key loop (usable mid-operation, unlike the async `open_dialog` state machine). `draw_dialog` supports multi-line messages (`\n`-separated; first line bold).
- `_vfs_stat(fs, path)` returns a `VFile` or `None`: `fs=None`/`LocalFS` uses `os.lstat`; other VFS list the parent dir, cached per operation in `_ow_dir_cache`. A top-level relative name lists `""` (the remote VFS root), not `"/"`.
- `do_copy` appends the source name when the destination is an existing directory: `os.path.isdir` locally, `_vfs_is_dir()` on other VFS (the VFS root `""`, the panel's own path, or a dir found via `_vfs_stat`)
- `_confirm_overwrite()` consults `overwrite_all` ("All" pressed earlier), prompts via `_ask_overwrite()`; Skip returns False, Cancel/ESC also sets `op_cancelled`. Both are reset in `_exec_copy_move`.
- `_copy_file`/`_copy_dir`/`do_copy` return True only if fully copied; `_copy_tagged` returns the fully-copied names. Move deletes only those sources, so skipped or failed files are never lost. In the TarFS batch path, overwrite questions are asked before extraction and `owners`/`dir_owners` map each entry back to its tagged name.

### Group operation progress / interrupt

- Copy/move/delete of multiple (or recursive) files report the current file in the progress box via `App.progress(msg)`, which draws it and calls `poll_cancel()`; byte progress inside a file comes from `transfer()` (see Transfers and cancel).
- `poll_cancel()` does a non-blocking `getch()` (under `nodelay(True)`); a bare ESC or Ctrl-C sets `self.op_cancelled`. `_copy_file`/`do_delete` call `progress()`; `_copy_dir` and the tagged/move loops check `op_cancelled` between items and bail early.
- On move, the source delete phase is skipped entirely if the copy was cancelled (no partial-copy data loss).
- `finish_op()` resets `op_cancelled` and sets the err line to `cancelled` when interrupted.

### Env variables viewer (`k`)

- `list_current_env()` returns `sorted(os.environ.items())`.
- Modal state on `App`: `envv_mode`, `envv_list`, `envv_cursor`, `envv_offset`, `envv_filter`.
- Filter row at the top like the processes modal: `filter_env(entries, query)` keeps `KEY=value` rows matching every word, `-word` excludes (`filter_words()`/`matches_words()` are shared with `filter_processes`). `current_env_filtered()`; the cursor indexes the filtered list. Printable keys edit the filter (no focus switching: the list has no letter commands), `Backspace` deletes, `Ctrl-W` clears.
- List rows render as `KEY=value` middle-truncated via `shorten_middle()`; below the list the full value wraps across a fixed-height area. An overflow indicator (`... +N chars`) appears on the last line if the value is longer than the full-value area.
- Bound to `k` (action `env-viewer`).

### Open on GitHub (`R`)

- `App.action_open_github`: `git_remotes()` (`git remote -v` in `Panel.local_dir()`, fetch URLs) -> `github_url()` (HTTPS/SSH/scp-like/git URLs of github.com to `https://github.com/owner/repo`, never passes the raw remote to the browser); different pages open the `github` menu, `origin` first. Tests: `tests/test_github.py`

### Keys, actions and xc.conf

- Clipboard: `Y` = `copy-path` (full paths), `y` = `copy-name` (names); both use `_clip_names()` (tagged, else the cursor file, never `..`) and `_copy_items()` (`copy_to_clipboard`, several items space-separated, `quote_if_needed` (double quotes when a name has a space); the info box lists them quoted one per line)

- `get_wch()` keys go through `to_key()`: characters become `CharKey` (an `int` subclass), function keys stay plain `int`; `is_text(key)` tells them apart (KEY_DC = 330 = 'Ŋ'). Compare text with `ord(...)` only after `is_text`
- `define_actions()` builds `self.actions` (name -> `Binding(name, label, section, func, keys, short)`). Default keys, the help screen (`help_lines`), the F-key bar (`key_bar_items`, `short` = bar label) and menu hints (`keys_for`) all come from it. Legacy `self.keymaps` is checked before `self.keytab`
- `parse_key_name()` parses `x`, `F1`..`F24`, `Shift-F1`..`F12` (-> F13+), `Ctrl-A`..`Z`, named keys. `run_target()` runs an action name or `menu:`/`cmd:`/`pager:`/`bg:` target
- `~/.xc/xc.conf` (JSON): `read_conf()`/`conf_value()` cache by (mtime, size); `refresh_config()` runs every loop iteration and re-applies `keys` (`apply_keys`), `menus` and `bookmarks` (`build_menus`) when the stamp changes; errors are reported as `xc.conf: ...`
- Menus: `build_menus()` defines `command`, `edit/view`, `bookmark`, `file`, `go`, `search`, `tools`, `help`, plus conf menus (`user` = F2). `dynamic_menu()` builds `sort`, `options`, `dir-history` on open. `MenuItem` has `hint`, `checked`, `submenu`; `menu_selector(name, anchor)` cascades from `menu_box`. `MENU_BAR` lists the bar menus; `open_bar(i)`, Left/Right switch

### Turbo Vision layout

- Row 0 menu bar (`draw_menu_bar`), panels on rows 1..h-3, row h-2 command/message line (`draw_cmd_line`), row h-1 F-key bar (`draw_key_bar`). `Panel.visible_rows = h - 5` (frame, header, info line)
- `draw_panel`: double frame (`FRAME_DOUBLE`) on the active panel, the path title on the left (`x + 2`, as in mc), column header with sort arrow, column lines meet the top border and the bottom separator without junctions on both frames, scroll bar, `draw_file_info` line, bottom frame with pos/count and free space or tagged size
- `disable_terminal_rep()` (start of `main`): ncurses < 6.1 (python-build-standalone ships 6.0) emits the terminfo `rep` capability for runs of non-ASCII chars with the code point cut to a byte (`═`→`P`, `─`→NUL). It NULLs `rep` in `cur_term`'s string table via ctypes (pointer from C `tigetstr`). Reproduce with a terminfo entry that has `rep` (pyte with plain macOS `xterm-256color` hides it)
- `render_file` shows directories as `/name` (`/..`), mc style. Menus (`draw_menu_box`) use double frames with `╟─╢` separators. Dialog messages quote file names on their own line via `quote_name()` (delete: `Delete file` / `"name"?`, centered); `flush_messages` wraps with `break_on_hyphens=False` so paths only break at the width; the copy-path message is `copied (<how>):` plus one quoted path per line
- `_draw_shadow` uses `chgat` (text shows through dimmed); `_draw_box(..., double=True)`; `draw_dialog` centers buttons (width 10, ▄/▀ shadows), `[■]` close box, `▐↓▌` history button, `[X]` checkboxes
- Extra color pairs `CP_HOTKEY`..`CP_KEYLABEL`, `CP_HISTSIDE*` and `CP_HELPKEY` (help key names, yellow) are defined in both themes

### Panel sort, filter, history

- `Panel.sort_mode`/`sort_reverse` (`SORT_MODES`), `show_hidden`, `hide_modified` (`M`, no Modified column: `render_file`/`panel_columns`), `filter` (fnmatch glob, dirs kept; `f` sets, `F` = `clear-filter`; drawn after the path in the top border as white on red `[glob]` via `CP_DLG_RED`, the path is cut first) applied by `arrange()`; `sort_panel_files()` keeps dirs first. `reload()` keeps cursor name, tags and dir sizes
- `Panel.chdir(path, select)` unwinds the VFS stack; `_note_chdir` -> `on_chdir` -> `App.note_dir` feeds `dir_history` (`H`) and `prev_dir` (`-`). `AppState` saves `sort`, `show_hidden`, `hide_modified` (all per panel; a single `show_hidden` bool from older versions applies to both), `dir_history`

### Preview (`v`)

- `App.action_preview` loads the active panel's file into `Preview` (`Panel.preview` of the other panel; its file list stays loaded underneath); `v` again closes it. `run()` follows the cursor: while `stale_preview()`, `get_wch` waits 0 ms (local/GrepFS) or `PREVIEW_FOLLOW_DELAY` and `follow_preview()` runs only when no key arrived. `load_preview()` never raises or opens a box: directories, errors, cancelled reads and followed non-local files over `PREVIEW_FOLLOW_LIMIT` give a `note` preview (`unloaded`: `v` loads it instead of closing). `_read_preview` reads at most `PREVIEW_LIMIT` + 1 bytes (local/GrepFS directly, regular files only; other VFS through `transfer()`)
- `looks_binary()` picks the initial mode from the first `PREVIEW_SAMPLE` bytes. `Preview.count(width)` lays out the rows (cached by mode, wrapping and width) and keeps the position when they change; `row(i, width)` renders one. `hex_columns()` fits 8 bytes per row with 5-digit offsets into an 80-column terminal's panel
- `draw_panel` hands over to `draw_preview`; `draw_scroll_bar` is shared
- With a preview in the active panel all keys go to `handle_preview_key`: scrolling reuses the keys bound to `up`, `page-down`, ..., and only `PREVIEW_ACTIONS` pass through, so that delete, move etc. never act on the hidden file list (`key_bar_items` blanks the others and `draw_key_bar` leaves out keys without a label)
- `w` toggles `Preview.wrap` (default from `App.preview_wrap`, session only). Unwrapped text scrolls sideways by `left` cells (`skip_cells()`, clamped by `clamp_left()` when drawn) with Left/Right; `_line_of` maps rows to text lines so that `count()` keeps the first line shown
- `f` toggles `Preview.full`: `draw()` then draws only the active panel, over the full width. `Esc` leaves full screen before closing; switching or swapping panels resets it
- `i` in the preview: `Preview.toggle_info()` puts a separate `Preview` with the `file_info()` text in `v.info`; drawing and scrolling use `v.info or v`. `sniff_file()` runs `file -b` on the local path (`-L`), or on the loaded data via stdin for other VFS
- Tests: `tests/test_preview.py`

### Command line

- `expand_macro(cmd, local_path=None)` is the single macro expander (`%%` = `%`). `action_run(cmd, fire_and_forget, background)` runs in `shell_cwd()` (the panel's local dir); a trailing `&` (not `&&`) or `%&` -> `run_background()`; `pause_after_run(rc)` follows conf `pause`; `reload_after_command()` reloads the active panel and a plain local other panel
- `Ctrl-R` (`handle_cmd_search_key`), `Ctrl-P`/`Ctrl-N` (`cmd_history_step`), `Tab` (`complete_cmd`)
- Completion popup: `completion_candidates()` -> (dir, typed prefix, sorted `(name, is_dir)`); one match is inserted, several insert the common prefix and fill `cmd_completions` (`comp_cursor`, `comp_offset`, `comp_typed`). `draw_completions` draws a framed scrollable list above the word (`cmd_cursor_x` from `draw_cmd_line`). `handle_cmd_key` routes to `handle_completion_key` first (Up/Down/PgUp/PgDn/Home/End/Tab/Shift-Tab, Enter inserts the rest + `/` or space, Esc closes); Backspace/printable keys go to the line (`handle_cmd_key_line`) and `refresh_completions()` narrows or closes the popup

### Transfers and cancel

- `OpCancelled(BaseException)` so SDK `except Exception`/retry code lets it through. `App.transfer(verb, name, size)` pushes a hook on `_transfer_hooks`; backends call `transfer_tick(pos)` which redraws the progress box (10 Hz) and raises `OpCancelled` on ESC/Ctrl-C (`poll_cancel`)
- `ProgressReader` (wraps a source, ticks on read, seekable), `ProgressWriter` (`BytesIO` that ticks on write), `upload_source(data)`, `stream_size(data)`, `TRANSFER_CHUNK`
- Backends stream: S3 `put_object(Body=upload_source())`, GCS `chunk_size` 8 MB resumable / `download_to_file(ProgressWriter)`, OCI `raw.stream` + `content_length`, GDrive `MediaIoBase*` chunks, Dropbox `iter_content` + 8 MB sessions, SSH `_popen` streaming (`cat` / `ssh_helper write`, which writes a temp file and replaces only after exactly N bytes; on cancel stdin is closed before kill)
- `_copy_file` wraps read/write in `self.transfer(...)`; `Panel.enter_archive_copy` and `_action_run_remote` use `Panel.transfer`/`end_transfer`. `progress()` shows the box for deletes; `finish_op()` calls `end_progress()`
- Tests: `tests/test_transfer.py` (fake S3/GCS HTTP servers with real SDKs, SSH via local shell, Dropbox/OCI fakes)

### Search

- `start_grep` opens a dialog with checkboxes (`open_dialog(..., checks=[...])`, values passed as `"x"`/`""`); options kept in `grep_opts`. `exec_grep` uses `_grep_rg` when `rg` is on PATH, else `_grep_python`; `search_ticker` handles progress/ESC
- Quick search (`handle_search_key`): prefix first, then substring; `Ctrl-S`/`Down` next, `Ctrl-R`/`Up` previous; other keys exit and are processed. The prompt is drawn by `draw_quick_search` on the active panel's info line (instead of `draw_file_info`), not on the command line

## Development

- `pyproject.toml` is for local dev tooling only (black settings); `xc.py` is self-contained
- Run `black xc.py` after edits

## Running

```sh
uv run xc.py
```

## State

App state saved to `~/.xc/xc.json` (panel paths, cursor file names and offsets, active panel, input/command history, per-panel sort, dot files and Modified column, directory history). `Panel.saved_place()` returns the local dir (the bottom of the VFS stack when inside one) plus the file under the cursor; `App.__init__` calls `restore_place()` only when the panel opened at the saved path.
Logs at `~/.xc/xc.log` (truncated to the last 10 MB at start).

### Logging

- `init_logging()`: the `xc` logger at DEBUG; the root logger (libraries) at WARNING unless `XC_LOG=debug`. `LogFormatter` writes `time.ms LEVEL logger [thread]: message` plus tracebacks. `sys.excepthook`/`threading.excepthook` log uncaught exceptions; `logging.captureWarnings`
- `log_startup()` writes the session header (version, args, python, ncurses, env); `main` logs screen size/colors/theme/rep; `entry` logs `exit (<reason>)`
- `notify()` attaches the traceback of the exception being handled to `status error` records; `Panel.report_error` logs fs/path with the traceback
- Logged: keys -> targets (`key_name()`, not text typed into fields), menu items, dialog open/ok (values)/close, `sync_choice` answers, overwrite answers, `Panel.load_dir` (fs, path, count, time), VFS open/leave, associations, `transfer()` start/outcome/bytes/rate, copy/move/delete start and summary, searches (options, backend, matches, time), shell commands (exit, time, cwd), config reloads, SSH commands (`_run`/`_popen`, exit, time, stderr), SFTP connect/reconnect. Use `fs_name(fs)` for the VFS name
