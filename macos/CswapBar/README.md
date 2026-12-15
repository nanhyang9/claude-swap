# Claude Swap Bar (native macOS menu bar app)

A small SwiftUI menu bar app for claude-swap. Click the icon and a panel opens
with every account's 5-hour / 7-day usage (bars, reset countdowns, per-model
limits), the ChatGPT (Codex) plan usage, and buttons to switch accounts. The
menu bar itself shows the active account's 5h · 7d percentages.

The app is self-contained: `build-app.sh` puts a Python runtime
([python-build-standalone](https://github.com/astral-sh/python-build-standalone),
pinned and checksum-verified) with claude-swap from this checkout inside the
`.app`, and the app drives that copy (`list --json`, `chatgpt --json`,
`switch N`). Credentials, locking and API pacing are claude-swap's own code, so
nothing is reimplemented and **claude-swap does not need to be installed
separately**. Claude Code itself is still needed (it is what you log in with).

## Install from the DMG (no build needed)

Every push that touches the app (or the bundled claude-swap) builds a disk
image in GitHub Actions (Apple Silicon, macOS 13 or later):

1. Open the repository's **Actions** tab → workflow **macOS app** → the
   latest successful run, and download the **claude-swap-bar-dmg** artifact
   (a zip with `Claude-Swap-Bar-arm64.dmg`; you need to be signed in to
   GitHub).
2. Open the DMG and drag **Claude Swap Bar** onto **Applications**.
3. The app is ad-hoc signed, not notarized by Apple, so macOS blocks the
   first launch of a downloaded copy. Clear the download mark once:

   ```bash
   xattr -dr com.apple.quarantine "/Applications/Claude Swap Bar.app"
   ```

   (or open it, then System Settings → Privacy & Security → *Open Anyway*).
4. Open Claude Swap Bar; its percentages appear in the menu bar.

To update, quit the running app and repeat. Opening the app while it runs
shows its panel. To package a DMG locally after building:
`./make-dmg.sh` (writes `build/Claude-Swap-Bar-<arch>.dmg`).

Intel Macs: build it yourself as below.

## Building it yourself

### Requirements

- macOS 13 (Ventura) or later
- Xcode or the Xcode Command Line Tools (`xcode-select --install`) to build
- Internet access while building (downloads the ~25 MB Python runtime once,
  then installs claude-swap's dependencies from PyPI)

### Build and install

```bash
cd macos/CswapBar
./build-app.sh --install     # builds, copies to /Applications, launches it
```

`./build-app.sh` alone leaves the app in `build/Claude Swap Bar.app` (about
85 MB). The app is ad-hoc signed, which is enough to run it on the Mac that
built it. To pick up a newer claude-swap, pull and run the script again.

### Using the same claude-swap from a terminal

The bundle contains a `cswap` launcher for its copy. Linking it onto your PATH
keeps the terminal and the app on one version:

```bash
mkdir -p ~/.local/bin
ln -sf "/Applications/Claude Swap Bar.app/Contents/Resources/bin/cswap" ~/.local/bin/cswap
```

If you already have claude-swap installed with uv/pipx, prefer one or the
other: both copies share the same data directory, and two different versions
working on it is not something claude-swap is tested for.

## Using it

- **Click the icon**: the panel opens under it. The active account is
  expanded; click any other account to expand it. Claude, ChatGPT
  and Antigravity cards fold the same way.
- **Header** (always visible): Refresh, Settings, Quit. Refresh re-reads
  all enabled services immediately. Provider limits and account locks still apply.
- **Add account**: opens Terminal, runs `claude auth login` (sign in in the
  browser with the account to add) and imports the login with `cswap add`.
  The current login is saved first so it is not lost. Claude Code stays
  signed in to the new account; switch back from the list. If Claude Code is
  already signed in to the account, *Import current login* does it without
  Terminal.
- **On an account**: *Switch*, *Sign in again…* (same Terminal flow,
  pre-filled with the account's email, for an expired login) and the trash
  button to remove it from Claude Swap.
- **Switch to best**: moves to the account with the most quota left
  (`cswap switch --strategy best`).
- **Bars** are green under 50%, amber to 75%, orange to 90%, red above; each
  window shows the time left and the reset date and time.

In the panel, drag any card (Claude accounts, ChatGPT, Antigravity) onto
another to reorder them.

**Menu bar display** (Settings) chooses which accounts and services appear in
the menu bar. For an enabled row, the 5h / 7d checkboxes hide a window (the last
visible one stays on), and each Antigravity group gets its own row. Drag the
enabled rows to change their left-to-right order. The space between items can
be set from 4 to 16 points (default 8).

Only full Claude logins show usage: setup-tokens are inference-only (Claude
Code itself reads usage only for tokens with the `user:profile` scope) and API
keys have no plan quota. The app therefore adds accounts by signing in; tokens
and API keys can still be added from the command line with
`cswap setup-token`, and switch like any other account.

## Background refresh

The app normally checks Claude every 3 minutes, ChatGPT every 5 minutes
and Antigravity accounts every 10 minutes. Claude can
request 1-minute checks during urgent periods. Rate limits take priority.
Older external CLIs without schedule data retain 1-minute Claude checks.
Services due together share a single `cswap snapshot --json --providers
claude,chatgpt,antigravity` invocation with only the due names included.

Automatic checks pause while the display or Mac sleeps, the user session
is inactive or the screen is locked. Lock detection uses the undocumented
macOS screen lock and unlock notifications. If unavailable, sleep and session
signals still work. The last resume triggers one refresh. Closing the panel
discards unfinished edits and keeps account expansion choices for this run.

## Antigravity accounts

Use `cswap antigravity add` to save the current login or
`cswap antigravity login` to sign in interactively. Reopen the panel within
10 minutes of starting sign-in from the app to check the result.
`cswap antigravity list --json` includes the active login even when unsaved.
Removing an account removes only the saved copy. Collapsing a model group
applies across cards and persists across launches.

A refresh uses the normal agy session for the active login. For each saved
unified login, Claude Swap runs the official agy CLI in a temporary HOME
with a private Keychain. It verifies the Keychain paths before loading the
account and removes the temporary environment after the request. When the
session is near expiry, agy can renew it. Claude Swap checks the account
identity and the original saved login before saving the renewal.

If independent lookup fails or the account uses an older login format,
the card can show a cached reading for up to six hours with its original
timestamp. The CLI marks it as `cached: true` in JSON. Removing a saved
account clears that reading. Pending recovery blocks reads and switching.

### Sync Antigravity with Orca

Use **Switch** at the bottom of an inactive card to change both the shared terminal `agy` login and Orca's
selection for new agents. Save your current login first with
`cswap antigravity add`. Switching requires unified logins, Orca in
`/Applications` and a unique matching email in each list. Wait until
other sign-ins finish. Existing chats can retain their previous login.
Start a new agent if a running chat has not picked up the change.

**ORCA** marks Orca's selection. **ACTIVE** reflects the last observed CLI
login. The menu bar follows the active login. Refresh after signing in
outside the app. If the two disagree, use **Switch** on the desired inactive
account or the sync icon on the active card to keep the current agy login. Check both indicators after any failure.
The selection and CLI status cannot prove which account an existing
chat uses for a particular request.

## Relation to `cswap menubar`

`cswap menubar` is the Python (rumps) menu bar with a classic drop-down menu
and the background auto-switch engine. This app is a separate, native
alternative with a richer panel. It has no auto-switch engine of its own:
run `cswap auto` (or keep `cswap menubar` with auto-switch on) for that.
Running both menu bar items at once works but shows two icons.
