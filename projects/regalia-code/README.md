# Regalia Code

A pinned Code OSS distribution with Regalia branding and a built-in quests/arcs extension. Scope is project startup and learning progress. The dashboard remains the source of truth for plans, evidence, recall, completion, and XP.

## Windows app

The Windows package produces `dist/Regalia-Code-Setup-1.146.0-x64.exe`. Run it to install Regalia Code for your Windows account, then open **Regalia Code** from the Start menu. The unpacked app is also available at `VSCode-win32-x64/Regalia Code.exe`; keep its surrounding runtime files together.

The packaged editor includes Electron, Node, and the built-in Regalia extensions. Editing works independently of the dashboard and does not require the source checkout, Python, a system Node installation, or the development launcher. Start the dashboard when using quests/arcs. The editor automatically connects to a running local dashboard; **Regalia: Connect Dashboard** lists open dashboards and also accepts a manual address.

Rebuild the app and per-user installer from this folder with:

```powershell
.\package.ps1
```

The script uses upstream's minified Windows packaging and Inno Setup tasks, then copies the installer and its SHA-256 checksum to `dist/`. Use `./package.ps1 -InstallerOnly` to rebuild the installer from an existing packaged app with the matching version and commit. It does not sign the installer; release signing requires a code-signing certificate.

Installer builds require [Inno Setup 7](https://jrsoftware.org/inno-setup/downloads), which supports extended-length paths. The compiler bundled by the pinned upstream (6.4.1) fails on this checkout's nested dependency paths. Install the official compiler into `.tools/inno-setup-7`, or set `REGALIA_INNO_SETUP` to an existing Inno Setup 7 `ISCC.exe`. The build overlay supports this compiler override; no Windows path-policy changes are needed.

## Run from source

From this folder run:

```powershell
.\dev.ps1 -Build
```

Later launches use `./dev.ps1`, which incrementally rebuilds changed source before opening. The editor uses its own development profile in `.build/profile`. Open **Regalia** in the activity bar. Discovery follows the same vault when the desktop dashboard restarts on another port. If several dashboards are open on first connection, use **Connect Dashboard** to choose a vault.

The pinned upstream requires Node **24.22.1** (see `vscode/.nvmrc`), Corepack/pnpm **12.16.0**, Python, Visual Studio C++ Build Tools, a Windows SDK, and **MSVC 14.51 x64/x86 Spectre-mitigated libraries**. `dev.ps1` prefers the project-local Node download under `.tools` when present. Install the Spectre component through Visual Studio Installer → Build Tools → Modify → Individual components if the native build reports MSB8040. Full editor builds download and compile substantial upstream dependencies.

## Use

- Window controls use small SVG line icons for minimize, maximize/restore, and close. They retain their native actions and support keyboard focus. `window.controlsStyle` defaults to `custom`; an explicit user preference is respected.
- **Regalia Home** opens on startup when no editors are restored. It shows up to six recent projects from your editor history and work activity, plus persistent pinned projects. Click a project to reopen its folder or saved workspace directly. Use **Pin**, **Unpin**, **Pin a Project**, or **Pin Current Project** to keep favorites nearby. Removing a recent entry does not delete its files. Projects remain available while the dashboard is offline.
- Home lists quests and learning arcs from the connected dashboard. Click a title to reveal it in the sidebar, **Open Project** to resume a quest's linked folder, or **Actions** for an arc's next steps. **View All** opens the corresponding sidebar. Open Home anytime through **Regalia: Open Home**, the sidebar's Home button, or the Help menu. Its startup checkbox controls `regalia.home.showOnStartup`; an explicit `workbench.startupEditor` preference still takes precedence.
- **Quests** lists live quests. Expand a quest and stage to tick checkpoints. Stage actions start work, run closed-notes recall, or finish with evidence. The dashboard enforces learning gates and XP awards.
- **Open Quest Project** creates a vault project through the dashboard or links an existing local folder. It writes `.regalia/quest.json` and opens the folder. Previously linked projects reopen directly. Replacing another quest's marker asks before changing it.
- Opening a linked folder shows the current stage and checkpoint count in the status bar and records a resume on the server. New markers include the dashboard's stable vault identity so links survive port changes. A marker cannot change the configured dashboard address. Multi-root workspaces use the first linked folder.
- **Arcs** shows concept statuses. **Arc Actions** lets you answer the initial probe, build and accept the concept plan, plan later sections, or open its current quest. **Forge Next Quest** asks the server for the next eligible concepts. Practice, project reviews, attachments, and the guide remain available in the dashboard.
- Progress refreshes from the existing revision fingerprint while the editor is focused and the sidebar or linked project is active. Reads use the public redacted API; recall answers appear only after an attempt.
- **Set Up Project** runs when a new quest's folder is first opened. It also runs from the command palette, and **Regalia: New Project** starts a project without a quest.
  - It previews the files it would add: the stack template, TODO-only stub files, `CLAUDE.md`/`AGENTS.md` (with the course AI policy when there is one), Claude Code hooks, `.mcp.json`, `.regalia/checks.json` and `.regalia/bridge.cjs`.
  - It also lists the install commands and an optional `git init`. You pick what to keep, and existing files are never overwritten.
  - Stack templates live in the vault's `templates/stacks/<id>/`.
- **Start Stage** opens the stage's files.
- **Run Checks** and **Verify and Finish** run the stage's checks from `.regalia/checks.json` in a terminal tab. You approve the commands once for each version of that file.
  - Finishing uploads the log as evidence.
  - If a check fails, you can **Ask Quest Chat** or **Finish as Unverified**. The dashboard then shows the stage as unverified, with a link to the log.
- **Regalia Chat** is in the secondary side bar. For a linked quest, it uses the quest chat with **Hint** and **My attempt** on learn stages. Elsewhere it is a general Regalia chat, saved once per folder.
  - It shares your selection and problems by default, and the git diff when you opt in. The **Selection**, **Problems** and **Diff** chips toggle each one and show live counts.
  - Type `/` in the composer, or press the `/` button, for chat commands: `/explain`, `/fix`, `/review`, `/tests` (fill the composer and turn on the context they need), `/hint` and `/attempt` on learn stages, `/checks`, `/quest`, `/general`, `/pick`, `/new` and `/dashboard`. The same list is in **Regalia: Chat Commands…** and on the chat view's title bar.
  - Replies render Markdown: headings, lists and task lists, tables, quotes, links (opened in your browser), and code blocks with a language label and **Copy**. The context a message shared folds into **Shared context** under it. **Enter** sends; **Shift+Enter** starts a new line.
  - The tier dropdown in the chat header (or `/tier`) picks the model tier. A general chat keeps its tier on the dashboard copy, so the two stay in sync. Quest chat remembers its tier per folder; until you pick one, it uses the dashboard's default tier. Tiers that aren't set up on the dashboard are greyed out.
  - **Ask Regalia About Selection** and **Ask Regalia About This Error** are in the editor context menu.
- **Claude (Regalia)** is a terminal profile that starts `claude` with the quest context.
  - In a set-up project, Claude Code's hooks inject the current stage at session start, note the session's changes on the quest when it stops, and refresh the editor after Regalia tool calls.
  - The `regalia` MCP server offers `current_quest`, `tick_checkpoint`, `add_note`, `vault_search` and `read_vault_note`. Claude Code asks once before it starts a project's MCP server.
- **Dispatches** lists dashboard agent runs, with a notification when one needs you.
  - **Review Changes** opens each staged file in the native diff editor, without writing anything.
  - **Apply** and **Discard** ask for confirmation first.
- The dashboard's **Open in Regalia Code** button opens `regalia-code://regalia.regalia/open?quest=<id>`. `/chat?quest=<id>` opens that quest's chat.
- Files auto-save after a short delay (`files.autoSave: afterDelay`), so agent edits and the open editor don't drift apart.

Project opening requires the editor and dashboard to share the same local filesystem. Trust the project through the editor's normal workspace-trust flow before the extension runs. New quests/arcs use the dashboard's default model tier; configure an available planner there.

Local discovery reads per-user instance records (`%APPDATA%/Regalia/instances` on Windows) and verifies each address against `/api/editor/instance`. Stale records are ignored. The editor remembers the selected vault and reconnects while its sidebar or linked project is active; it asks you to choose if no prior connection disambiguates multiple vaults. A configured remote server keeps its address. Older Windows `Regalia.exe` dashboards can also be found through their listening ports; restart an updated dashboard to enable stable instance identities. `REGALIA_INSTANCE_DIR` overrides the shared registry location for isolated testing.

## Overlay workflow

```powershell
node regalia.mjs fetch
node regalia.mjs apply
node regalia.mjs status
node --test tests/*.test.cjs
```

`upstream.json` pins VS Code 1.146.0 at `69047191fc427f2f92828279aae1d90d8eeda7ab`. `vscode/`, local tools, generated builds, and profiles are ignored. Keep changes in `overlay/`; `apply` validates every target before writing, refuses unrelated edits in the upstream checkout, and is idempotent. To change upstream, update the pin deliberately and check the theme anchors and build prerequisites again.

The overlay includes application identifiers, an Open VSX gallery, a dedicated gold crown with code-bracket cutouts in platform formats, matching watermarks, default dark/light themes, and two dependency-free JavaScript extensions. Upstream runtime metadata, licensing, and notices are preserved. `extensions.verifySignature` defaults to off: signature checks need Microsoft's closed-source `@vscode/vsce-sign`, which this build does not ship, so with the check on every Open VSX install fails. Open VSX downloads still use HTTPS, and setting the option explicitly still applies. `product.json` also carries Microsoft's `extensionEnabledApiProposals` allowlist for 1.146, so Open VSX copies of Microsoft extensions can use the proposed APIs they rely on (Jupyter's kernel picker needs `notebookKernelSource`). At startup the Regalia extension copies `pet`, the Python environment locator that Open VSX's universal Python builds leave out, from a VS Code or Cursor install of the same extensions; it copies only a validly Microsoft-signed binary and asks you to reload.

Icon sources and exports live in `overlay/resources/`: `icon.svg`, the transparent 1024px `icon.png`, a nine-size Windows `icon.ico` (16–256px), and macOS `icon.icns`. Regenerate these plus the monochrome sidebar icon and all four welcome watermarks with `py -3 tools/generate-icons.py` on Windows or `python3 tools/generate-icons.py` elsewhere (requires Pillow), then run `node regalia.mjs apply`. Rebuild with `./package.ps1` to include the new branding in the packaged executable and installer.

The pinned upstream's local release packager omits Copilot SDK files materialized after npm installation, then requires them when preparing the built-in runtime. The guarded build overlay explicitly includes that SDK and its license in the packaged extension. The Windows artifact test checks this dependency and the editor's release checksums.

The tests exercise API failures, server action payloads, tree mapping, marker round trips and path confinement, then run the real Flask routes using disposable data and deterministic model workers. The dashboard test requires Flask and PyYAML from `dashboard/requirements.txt`. It uses `py -3` on Windows and `python3` elsewhere; `REGALIA_TEST_PYTHON` can select an explicit interpreter. It does not access personal quests, settings, or chats, and makes no model calls.

`tests/host.cjs` is an additional editor-host smoke runner. Pass its absolute path to the editor's `--extensionTestsPath`, using a disposable `--user-data-dir` and the two overlay extension directories as `--extensionDevelopmentPath` arguments. It verifies real activation, registered commands, live dashboard refresh, sidebar reveal, and both color-theme kinds. Set `REGALIA_TEST_SOURCE=1` when running inside the branded source build to also check the application name and default theme. Results go to `.build/host-results.json`.

`tests/host-integration.cjs` runs the same way and covers the integration features against the real dashboard routes, with deterministic model workers. Its results go to `.build/host-integration-results.json`, which records the extension path that was tested.
- **Overlay copy:** pass the overlay extensions as `--extensionDevelopmentPath`.
- **Bundled copy:** pass any empty stub extension folder as `--extensionDevelopmentPath`, so the packaged app's own extension runs.

`tests/home.test.cjs` checks local history, persistent pins, offline project opening, startup preferences, and dashboard-bound quest/arc actions. Set `REGALIA_TEST_HOME_UI=1` to also run its headless Edge interaction and layout check (uses the pinned checkout's Playwright dependency); dark, light, and narrow screenshots go to `.build/home-*.png`. The editor-host runner also verifies Home, native recent-folder history, and quest/arc opening. Set `REGALIA_TEST_HOME_STARTUP=1` with a fresh disposable profile to verify automatic Home startup.

`node --test tests/window-controls-ui.cjs` launches the packaged application in a fresh, isolated profile with its local debugger enabled. It checks Home without extension-development flags, verifies the three accessible SVG window controls, and exercises maximize, restore, minimize, and close. Its screenshot and result report go to `.build/window-controls-*.png` / `.json`. The guarded overlay keeps the source CSS and accessible button markup reproducible.

For extension development without building the full fork, launch an installed VS Code in a separate profile with both `overlay/extensions/regalia` and `overlay/extensions/regalia-theme` as `--extensionDevelopmentPath` arguments. Select **Regalia Dark** or **Regalia Light** there. This tests the same extension code, while the overlay build supplies the application branding.
