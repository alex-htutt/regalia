---
date: 2026-11-17
tags: [area/projects, type/project]
status: active
topic: "Regalia Code OSS overlay with quests and learning arcs"
deadline:
related: ["[[dashboard/_context_dashboard.md]]"]
---

# Regalia Code

The latest Regalia chat proposed a lightweight overlay on a pinned VS Code checkout. The initial scope is quests, arcs, Regalia accents, and reducing project-startup friction.

## Macro plan

Ship a branded editor whose sidebar and project folders stay connected to the dashboard's existing quests and arcs. Keep XP, evidence, recall redaction, and learning gates on the server.

**Goal (revised 2026-11-18):** make Regalia Code the AI-native front end for hands-on work — a quest goes from creation to a configured, runnable, verifiable project with no manual setup, and Regalia chat and Claude Code share the quest's context in any project. Chat and agent integration are now in scope; mail stays out.

**Scope / milestones** (rough build order):

1. **Editor defaults that avoid stale buffers.** Auto-save on by default in the overlay, so external edits (Claude CLI) rarely collide with unsaved buffers. Check whether the Claude Code editor extension is on Open VSX for in-editor diff review (`/ide`).
2. **Quest setup on creation.** The quest plan gains a `setup` block: the model *picks* a deterministic stack template from the vault (`templates/stacks/<stack>/`) and fills per-stage checks, files to open, and purpose-named stub files — it never writes config from scratch. After **New Quest**, the editor waits for the plan and offers to open the project. A **Set Up Project** preview lists everything before writing: `.regalia/checks.json`, `.vscode/` settings/extensions/launch/tasks from the template, a `CLAUDE.md`/`AGENTS.md` (quest goal, current stage, macro/micro headings, MCP pointer), `.gitignore`, `git init`. Install commands (venv, deps) run with approval and visible output.
3. **Quest-linked run configuration and evidence.** `.regalia/checks.json` defines named checks (command, cwd, timeout, pass rule) and a stage → files/checks mapping keyed by index plus title fingerprint, flagging stale mappings after a replan. **Start Stage** opens the stage's files; **Run Checks** runs them in a terminal tab and captures exit code, duration, output tail, and git commit/dirty state. **Verify and Finish** runs checks first: a pass prefills the proof and uploads the log as quest evidence; a failure can go to quest chat (hint ladder applies) or finish anyway with a typed proof, marked **unverified** on the dashboard.
4. **Quest/arc chat in the right sidebar.** A webview over the existing `/api/quests/<qid>/chat` + `/api/chat/stream/<run_id>`, bound to the linked quest; turns can carry editor context (active file, selection, diagnostics, git diff). The server-side hint ladder still gates answers.
5. **General Regalia chat for any project.** The same panel over `/api/chats`, scoped per folder, with "Ask Regalia about this selection/error" context actions.
6. **Claude Code ↔ Regalia bridge.** A Regalia MCP server (pattern: `dashboard/mail_mcp.py`) exposing quest state, checkpoint ticks, evidence attachment, and vault search through the same gated routes. Hooks: `SessionStart` injects the current stage/checkpoints; `Stop` logs a session summary or diff as evidence; edit hooks nudge the sidebar to refresh.
7. **Wider integration.** "Open in Regalia Code" deep links from the dashboard (extension URI handler); dispatch plan approval and diff review in the native diff editor with run-finished notifications; a "Claude (Regalia)" terminal profile launching `claude` with quest context; a general **Regalia: New Project** command so non-quest projects get the same AI-native scaffolding.

**Constraints:**
- The server owns XP, recall redaction, hint ladder, and learning gates; no editor feature, MCP tool, or hook bypasses them.
- Commands run locally in the editor, never on the dashboard. Workspace trust is required, and a `checks.json` needs approval on first run and whenever its content hash changes.
- Evidence is a self-attested record with a log, not tamper-proof; logs are tail-capped, shown before upload, and stay in the local quest store.
- Stub files carry signatures and TODOs only — no solution code. Coursework quests carry the course's AI policy into the generated `CLAUDE.md` and keep assignment attachments beside the code.

## Micro plan

Home is implemented in `overlay/extensions/regalia/home.js`, `recent-projects.js`, and `media/home-client.js` / `home.css`. It combines local activity with the pinned upstream's `_workbench.getRecentlyOpened` history command, persists pins per editor profile, and opens folders or saved workspaces directly. Dashboard-bound shortcuts reuse the existing quest/arc tree and project actions. The extension defaults `workbench.startupEditor` to `none`, then opens Home only when no editors are restored and `regalia.home.showOnStartup` is enabled. Tests cover state persistence, offline actions, message routing, startup preferences, real editor history, and responsive themes.

`upstream.json` pins the source. `regalia.mjs` fetches, applies, and checks a guarded overlay. `overlay/product.json` and platform resources supply branding. `regalia-theme` supplies the dark/light palette, selected by the small default-theme source patch. The `regalia` extension uses `api.js` for HTTP, `model.js` for tree projections, `project.js` for guarded `.regalia/quest.json` markers, and `extension.js` for native sidebar actions, project opening, status, and revision sync. `tests/` verifies pure components and actual dashboard endpoints against disposable data. `dev.ps1` prepares and launches the Windows source build. Build commands and prerequisites are in [[projects/regalia-code/README.md]].

`regalia.mjs` also patches the `extensions.verifySignature` default to off in two places: the settings registry and the CLI install fallback. The open-source build lacks `@vscode/vsce-sign`, so with the check on every Open VSX install failed (found 2026-11-18). `patchSignatureDefault` is anchored to the pinned sources and tested in `tests/client.test.cjs`.

`overlay/product.json` carries Microsoft's `extensionEnabledApiProposals` map, copied from VS Code at the same commit (`69047191fc`). Without it, Jupyter's kernel sources and the Python extension's terminal and test APIs were refused (found 2026-11-18). Recopy it when the upstream pin moves. `pet.js` (extension startup and `extensions.onDidChange`) copies `python-env-tools/bin/pet` into the Open VSX universal builds of `ms-python.python` and `ms-python.vscode-python-envs`. It copies from `~/.vscode` or `~/.cursor` extension folders, prefers the same extension and version, and requires a valid Microsoft Authenticode signature on Windows. Tested in `tests/helpers.test.cjs`. Chat commands live in `chatcore.CHAT_COMMANDS`, which is shared by the `/` palette in `chat.js` and `regalia.chatCommands`.

`package.ps1` runs upstream's `vscode-win32-x64-min`, updater-resource, and per-user Inno Setup tasks. It generates the standalone `Regalia Code.exe` distribution and copies the installer plus SHA-256 checksum to `dist/`. Installer publisher metadata is included in the guarded overlay. Packaged-host tests run with development mode unset and verify the bundled extension path.

The build overlay also fixes an observed upstream local-packaging omission: the built-in Copilot SDK is materialized after npm installation and must be copied explicitly with its license before the release runtime shim is prepared. `tests/package.test.cjs` checks this file, the bundled Regalia extensions, runtime, and release checksums.

### Integration milestones (2026-11-18) — components and build order

Pure modules are unit-tested in `tests/setup.test.cjs` and `tests/helpers.test.cjs`. `tests/bridge.test.cjs` runs setup, checks, evidence, hooks and MCP against the real Flask fixture. Editor wiring is tested in a real host by `tests/host-integration.cjs`, and server rules by `dashboard/tests/test_quest_setup.py`.

**Revised during the build:** the planned Python `regalia_mcp.py` and a separate `hook.cjs` were merged into one dependency-free Node script, `bridge.cjs` (`hook <mode>` / `mcp`), which Set Up Project copies into `.regalia/`. *Why:* it works with the frozen desktop dashboard, and projects need neither Python nor the `mcp` package. The terminal profile passes quest context with `--append-system-prompt-file`, because the Windows `claude.CMD` shim truncates multi-line arguments.

**Server (`dashboard/`)**
- `stacks.py`: `list_stacks(root)`, `load_stack(root, id)`. It reads `templates/stacks/<id>/stack.json` (`name`, `description`, `checks`, `install`, `extensions`) plus the text files under `files/`, with size and count caps. Routes: `GET /api/stacks`, `GET /api/stacks/<id>`. Templates: `python`, `cpp` (MinGW static flags), `node`, `none`.
- `quests.py`:
  - `_clean_setup(raw, n_stages, stack_ids)` validates the plan's `setup` block, `{stack, checks:[{id,name,cmd,pass,timeout}], stages:[{checks,open}], files:[{path,purpose}]}`. Paths must be relative and stay out of `.git/.regalia/.claude/.vscode`. A command is a one-line string or `{win32, default}`. `apply_plan` stores it as `q["setup"]`.
  - New `act` actions: `set_setup`, and `note` (append to outputs, no XP).
  - `finish` accepts `evidence` `{summary, passed, exit, commit, dirty, log, checks}`. The log must be a quest resource. It sets `stage.verified` to True or False; a stage finished without evidence leaves `verified` unset.
- `app.py`: the forge prompt gains the `setup` block and the stack list, and the forge worker passes the stack ids. `.log`/`.txt` uploads already pass `ALLOWED_ATTACH_EXTS`.
- `templates/index.html`: an "Unverified" note with a log link, and an "Open in Regalia Code" link (`regalia-code://regalia.regalia/open?quest=<id>`).
- `desktop.py`: lets exactly `regalia-code://` links through to the OS, alongside `http(s)`.

**Editor (`overlay/extensions/regalia/`)**
- `package.json`: `configurationDefaults` sets `files.autoSave: afterDelay` (M1). The `secondarySidebar` container `regalia-chat` holds the `regalia.chat` webview. Also: the `regalia.dispatches` view, the `terminal.profiles` entry `regalia.claude`, and new commands.
- `checks.js` (pure): `parseChecks(text)` for `.regalia/checks.json` (`{version:1, checks, default, stages:[{index,title,checks,open}]}`), `resolveStage(cfg, index, title)` returning `{checks, open, stale}`, `commandFor(cmd, platform)`, `confine(root, rel)`, `hashText`.
- `runner.js`: `runCommand({cmd,cwd,timeout,onData})` returns `{exit, ms, timedOut, output}` with a 64 KB tail. Also `matchesPass`, `runChecks`, `gitState(cwd)` returning `{commit, dirty}`, and `summarize(results, git)` (≤240 chars).
- `setup.js` (pure plus a guarded writer):
  - `planSetup({quest, stack, policy})` returns `{files:[{path,content,purpose}], install, checks}`.
  - Generated files: stub files (comment header plus TODOs from checkpoints, no code), `CLAUDE.md` and `AGENTS.md` (goal, stages, macro/micro headings, policy, MCP), `.claude/settings.json` (hooks), `.mcp.json`, `.regalia/checks.json`, and the hook script.
  - `applySetup(folder, files, chosen)` writes only new files, confined to the folder.
- `bridge.cjs`: standalone, copied into `.regalia/`. It finds the dashboard from the marker, or the same vault on a new port through the instance registry, and calls only public, gated routes.
  - `hook session-start`: prints the current stage and checkpoints, never recall answers.
  - `hook stop`: posts a `note` with the git diff stat, deduplicated.
  - `hook post-tool`: touches `.regalia/.nudge`.
  - `mcp`: a stdio MCP server with `current_quest`, `tick_checkpoint`, `add_note`, `vault_search` and `read_vault_note`. The vault tools also work in projects without a quest.

  Hooks always exit 0. Claude Code asks once, on the first interactive `claude` run, before it uses the project's `.mcp.json` server; a project file cannot pre-approve it.
- `chat.js`: a webview view provider with Quest and General modes. Pure helpers live in `chatcore.js`: `editorContext({file, selection, diagnostics, diff})` with caps, and `pollRun(client, id)`. Quest mode posts to `/api/quests/<qid>/chat` with hint buttons. General mode uses `/api/chat/stream` and persists to `/api/chats/<cid>` with a `folder` field.
- `patch.js` (pure): `parseUnifiedDiff`, `applyFilePatch` for dispatch review.
- `dispatches.js`: a tree of dispatches with Launch, Review (native `vscode.diff` against a virtual document), Apply and Discard, plus state-change notifications.
- `uri.js` (pure): `parseRegaliaUri` for `/open?quest=` and `/chat?quest=`.
- `extension.js` wiring:
  - **Verify and Finish** runs checks, then uploads the log and finishes. Failing checks lead to Ask Chat or Finish unverified.
  - **Start Stage** opens the stage's files.
  - **New Quest** waits for the plan, then offers Open Project. **Open Project** (revised 2026-11-21) always opens the quest's own dashboard-managed folder, `quests/<arc>/NN-<quest>` or `quests/<course>/<quest>`, created through `POST /api/quests/<qid>/project`. It never shows the create/link choice, and it ignores folders remembered from the old flow. On first open it adds the agent files without a preview, then asks only whether to run install commands and `git init`. Linking an outside folder is the separate **Regalia: Link Existing Folder** command, which keeps the full Set Up Project preview.
  - **Regalia: New Project** uses a stack template without a quest.
  - The URI handler, the terminal profile (`claude --append-system-prompt-file <quest context>`, used only when no `SessionStart` hook supplies context) and the `.nudge` watcher.
  - `chat.js` and `dispatches.js` are required inside `activate`, so the `Controller` stays loadable by the VM-based connection tests.

**Order:** M1 → stacks and setup cleaning (server) → checks/runner/setup modules → evidence (server and editor) → New Quest flow → chat → MCP and hooks → URI, dispatches, terminal profile, New Project → host test and docs.

The pinned Inno Setup 6.4.1 compiler fails when source paths exceed its path limit in this checkout. `REGALIA_INNO_SETUP` selects the verified project-local Inno Setup 7.1.1 compiler, which handles extended-length paths. The packaged application itself is unchanged by this compiler override.

## Current state

The title bar defaults to custom window controls on Windows/Linux: theme-aware SVG line icons for minimize, maximize/restore, and close. The guarded overlay appends `window-controls.css` to the titlebar stylesheet, makes the controls accessible buttons, and sets the core default early enough for window creation. `tests/window-controls-ui.cjs` verifies a normal packaged launch (without extension-development flags), actual Home content, all three SVG glyphs, and native minimize/maximize/restore/close behavior through Electron's BrowserWindow API. Home also rechecks late empty editors after tab/focus events, while respecting user startup preferences and deliberate dismissal. The SDK postinstall overlay skips rewriting an already-correct export to avoid an observed Windows metadata file-lock failure. The full Windows application and installer have been rebuilt and their checksums verified. The editor regression suite passes 43 tests, plus the packaged artifact and native window checks.

The seven integration milestones (2026-11-18) are implemented and verified:
- `tests/host-integration.cjs` passes 15 checks in the packaged Regalia Code 1.146 host, using the bundled extension against the real Flask routes with deterministic model workers. The checks cover:
  - auto-save in a fresh profile;
  - command registration;
  - Set Up Project from a forged quest plan, with git init and the first commit;
  - Start Stage opening files;
  - Verify and Finish with passing (verified) and failing (unverified) checks, a log upload and a terminal tab;
  - quest chat with editor context and hints;
  - the chat's place in the secondary side bar (it hides and shows with that bar);
  - general chat saved per folder;
  - Ask About Selection and Ask About This Error;
  - `regalia-code://` links;
  - the Claude terminal profile;
  - dispatch review in the native diff editor (read-only);
  - dispatch Launch and Discard approvals and their notifications;
  - Regalia: New Project. An approved install command ran, an unticked one did not, and git init ran.
- `tests/bridge.test.cjs` covers the hooks and MCP server end to end.
- **Live Claude Code (Haiku) check:** run in a freshly set-up project with its own `.mcp.json` passed through `--mcp-config`. The `regalia` server showed as `connected` with all five tools. The project's SessionStart hook injected the stage. Claude called `current_quest` and `add_note`, and the note reached the dashboard with source `claude-code`. Interactively, `claude mcp list` shows the server as pending until the one-time approval.
- The dashboard suite passes 468 tests (3 skipped), including 14 new in `test_quest_setup.py`. The browser check shows the "Unverified" note with its log link and the "Open in Regalia Code" pill.
- Open VSX has `Anthropic.claude-code`, so stacks recommend it.

Regalia Home is implemented and included in the unpacked Windows app and refreshed per-user installer. Its 27 targeted component, dashboard, artifact, and headless browser checks pass; screenshots are in `.build/home-dark.png`, `.build/home-light.png`, and `.build/home-narrow.png`. A fresh packaged-editor profile verifies automatic Home startup, native recent-folder history, one reusable Home tab, and quest/arc opening. Recent projects and pins work without a running dashboard. The gold code-crown assets are in `overlay/resources/`, with a reproducible generator in `tools/generate-icons.py`; the Windows executable and refreshed installer include the new icon. The delivered installer matches its SHA-256 sidecar and compiler output.

Dashboard discovery is implemented in `discovery.js`. Browser and desktop dashboards publish per-user instance records through `dashboard/dashboard_instances.py`; `/api/editor/instance` verifies the process and stable vault identity. The editor automatically selects an unambiguous local dashboard, offers a picker for multiple vaults, and follows the selected vault across port changes. New quest markers carry an optional dashboard identity while remaining compatible with version 1. Older Windows dashboard executables have a listening-port discovery fallback. Manually configured remote dashboards do not switch to local instances.

Overlay and extensions implemented. Discovery is covered by component/controller tests and the real Flask fixture; the dashboard trust suite passed 454 tests (3 skipped) at the discovery milestone. The full source and Windows package builds succeed. The packaged Regalia Code host runs with development mode disabled and verifies its product name, bundled extension path, dashboard identity, discovery module, default theme, activation, commands, sidebar refresh, text editing, and both themes. Source-host tests passed before the discovery update. The unpacked Windows app and refreshed installer include dashboard discovery and Regalia Home. The per-user installer compiles successfully with Inno Setup 7.1.1; its delivered copy and SHA-256 sidecar match the compiler output. It is an unsigned local build. Home visual verification covers dark, light, and narrow layouts.

## Active deliverable(s)

Windows x64 packaging complete. Run `dist/Regalia-Code-Setup-1.146.0-x64.exe` to install, or launch `VSCode-win32-x64/Regalia Code.exe` while retaining the surrounding app files. The installer is approximately 310 MiB. Rebuild with `package.ps1`; source launch remains available with `dev.ps1`.

## Open questions

No scope decisions pending. The first implementation uses the dashboard's configured default planner and one linked quest per project folder.

Integration follow-ups, none of them blocking:
- Claude Code asks once for each project before it starts its `.mcp.json` server. This is by design and can't be pre-approved from the project.
- Check evidence is self-attested: the editor runs the checks and the dashboard trusts the reported result.
- The forge proposes the `setup` block only when its model includes one. Quests forged before 2026-11-18 have no setup, so Set Up Project falls back to the stack's default check.

## Key people / resources

[[dashboard/_context_dashboard.md]] and [[projects/regalia-code/README.md]].

## Next deadline

None.
