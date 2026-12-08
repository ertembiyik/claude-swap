# Menu bar app (macOS): how it runs

Reference for `cswap menubar`. Installing it and everyday use are in the [README](../README.md#menu-bar-macos).

## Lifecycle

`cswap menubar` hands the menu bar to launchd and returns: it keeps running after you close the terminal, comes back at login and is restarted if it crashes. Running the command again only tells you it is already up. *Quit* in the menu stops it until the next login. *Settings → Start at login* turns the login start off, after which `cswap menubar` runs it for the current session only. `cswap menubar --uninstall-service` removes it altogether, and `cswap menubar --foreground` runs it attached to the terminal instead, for debugging.

```bash
cswap menubar --service-status      # running? pid? starts at login? auto-switch on?
cswap menubar --install-service     # register the login start again and restart it now
cswap menubar --uninstall-service   # stop it and remove the LaunchAgent
cswap menubar --foreground          # run attached to this terminal, for debugging
```

## Auto-switch

Enable *Settings → Auto-switch accounts* to run the same engine as [`cswap auto`](../README.md#automatic-switching) in the background; it shares the `autoswitch.*` settings, so the menu bar and CLI stay in sync. Off until you turn it on: `cswap menubar --auto-switch` turns it on from the terminal (`--no-auto-switch` off), and both that command and `--service-status` say which it is. The menu's first row says whether auto-switch is running, off, or stopped (click it to restart) and when usage was last refreshed; the title carries a ⚠ while a stopped engine waits for that click.

## Menu bar icon

By default the icon is two thin bars: the active account's session (5h) over its weekly (7d) limit, each filled with what is left, plus a mark at the end when any limit, a model's included, is used up. Hover for the account and numbers. *Settings → Menu bar shows → Text* brings back the account name and percentages, shaped by the other title settings. *Desktop windows* turns the menu bar into a launcher for the accounts' Desktop windows only: a window icon, one row per account with *Open*, or *Show*, *Restart* and *Close*, then *Open all*, *Close all*, *Refresh now* and *Quit*. That mode reads no usage and runs no auto-switch; each refresh still syncs the Code tab sessions. To leave it, set `"title_style"` in `menubar_settings.json` in the data directory to `"bars"` and restart the menu bar.

## Claude Desktop

The menu keeps to what you reach for: one row per account (name and its 5h · 7d usage, a `!` when any limit is hit; hover for the full breakdown; click to switch), then the accounts' [Desktop windows](desktop.md) with a check mark on the open ones, then *More* and *Quit*. Clicking a window row opens it, as `cswap desktop N` does, or brings that account's own window forward. Hold Option to turn an open one into *Restart*: Claude Desktop reads its sessions only when a window starts, so a restart is how a window picks up what the others changed, its No folder chats included (`cswap desktop --restart N` from the terminal). Everything else — rotating, adding and removing accounts, history, settings, *Open all* and *Close all* windows — is under *More*, which also says whether auto-switch is running and when usage was last read. A stopped auto-switch engine is the one state that comes back to the top, as a row to click.

## The wrapper app

`cswap menubar` runs from a small wrapper app, `/Applications/claude-swap Menubar.app`, that it builds (and refreshes after upgrades) on every start. The wrapper gives it the bundle identifier `com.claude-swap.menubar`, which menu bar managers (Dimble, Ice, Bartender, SaneBar) need to list, hide and order the icon. If `/Applications` is not writable the bundle lands in the data directory with a one-line warning; there, the first time a manager hides anything the icon goes down with it. Set `CLAUDE_SWAP_NO_BUNDLE=1` to run in the plain interpreter instead.

## Files

The plist lives at `~/Library/LaunchAgents/com.cswap.menubar.plist` while Start at login is on and in the data directory while it is off; logs go to `~/Library/Logs/com.cswap.menubar.{log,err}`.

## Upgrades

`cswap upgrade` restarts a running menu bar when the build changed; after an upgrade made some other way, the next `cswap menubar` notices the old build and restarts it.

## Environment

The service follows the `CLAUDE_CONFIG_DIR`, `CLAUDE_SECURESTORAGE_CONFIG_DIR` and `XDG_DATA_HOME` of the shell that set it up, and `--install-service` from a shell in another profile says what moved.

## Login Items & Extensions

If you switched it off under System Settings → General → Login Items & Extensions → Allow in the Background, `cswap menubar` still starts it when you ask, but says that macOS will not start it at login until you turn that back on.
