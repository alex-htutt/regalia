# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

**Regalia** — a self-hosted, agentic workspace app (`dashboard/`, Flask) built on an Obsidian knowledge vault, plus the vault skeleton it runs on. The app is the primary project; the vault (Markdown notes + YAML frontmatter) is its data substrate and a working example. Private vault areas (internships, coursework, personal projects) are gitignored — only the skeleton is public. Each project folder has its own `CLAUDE.md` with project-specific details.

## Vault conventions

**Do not create new files unless explicitly asked.** Answer from existing vault content first.

**Linking:** use `[[wikilinks]]`, never relative paths. Each folder has a `_context_<folder>.md` — read the nearest one before working in that folder.

**Vault root stays bare.** Only four files live at the root, each because something loads it from there: `README.md` (GitHub), `CLAUDE.md` / `AGENTS.md` (auto-loaded by Claude Code / Cursor), and `Home.md` (the vault map's graph root; `POST /api/project` appends new project links to it). Every other repo-level doc goes in `docs/` (`USAGE.md`, `README_HOME.md`, `RELEASE.md`), and notes go in their area folder. Never leave a loose `.md` at the root. The dashboard's `IGNORE_FILES` (`dashboard/app.py`) matches by basename, so moving a listed file keeps it out of the task list. *Why:* loose root files accumulated until the root mixed tool entry points, docs and stray notes.

**Folder naming:** vault top-level folder names are lowercase. Preserve existing hyphens and underscores when normalizing case; this convention does not rename folders inside individual projects. New top-level areas must use lowercase names.

**New project folder:** copy `templates/_context_TEMPLATE.md` → rename to `_context_<folder>.md` → add link in `Home.md`. Layout under each project: `code/`, `data/`, `notes/`, `research/`.

**Frontmatter schema** (required on every note):
```yaml
date: YYYY-MM-DD
tags: [area/internship, type/lab]
status: active | complete | archived
topic: ""
deadline: YYYY-MM-DD
related: []
```

**Tag taxonomy:** `area/{internship,projects,schoolwork}` · `type/{daily-log,standup,meeting,project,lab,lecture,problem-set,reference}` · `status/{active,complete,archived}` · `course/<slug>` (schoolwork notes; lowercase slug matching the course folder name, e.g. `course/math1a`, `course/cs101`). Always `category/subcategory` format.

## Planning coding projects (macro + micro)

When planning or scaffolding any coding project, split the plan into two parts:

- **Macro plan** — the conventional high-level plan: goals, horizon, scope/scale, milestones, and constraints. *What* is being built and *why*.
- **Micro plan** — the concrete build plan: the actual code components that will make it up (modules, files, functions/classes, data shapes, interfaces between parts, dependencies, and build order). *How* it gets built.

The micro plan exists so a building agent has a solid, component-level blueprint to work from rather than improvising structure. If problems arise during the build, revise the **micro plan** — adjust components, split or merge them, change interfaces — while keeping the macro plan stable unless the goals themselves change.

## Building complex projects (verifiable components)

Break the work into components that can each be **verified on their own** (a test, a run, an observable result), then build them in dependency order toward the goal. Note which components are hard dependencies and which are independent.

When a component stalls, don't grind on it: if it isn't a blocker for the rest, park it with a note on what's blocking, move to the next independent component, and come back. If it *is* a blocker, say so and surface the decision rather than working around it silently. *Why:* independently verifiable pieces mean progress is always provable and never hostage to one stuck part.

## Working rules (vault-wide)

- **Don't invent; say when unsure.** Never fabricate APIs, function signatures, benchmark numbers, citations, or capabilities. If you don't know, say so and offer to check. *Why:* false confidence is worse than a gap — a wrong API or made-up benchmark costs more to unwind than the honest "I don't know." (Generalized from the `research/` citation rules.)
- **Stay scoped.** Make the smallest change that satisfies the request; don't refactor, add abstractions, or build for hypothetical futures unasked. *Why:* unrequested scope creep is the most common way an agent introduces risk and review burden. Pairs with "don't create new files unless asked."
- **Pair every change with a way to verify it** (a test, a run command, a screenshot, a quoted result). If you can't verify it, say so rather than claiming it works. *Why:* "done" without evidence is just a guess.
- **Commits follow conventional-commit style** matching this repo's history: `type(scope): summary` (e.g. `feat(dashboard): …`, `fix(dashboard): …`, `docs: …`). Only commit when asked. *Why:* the agent should match the existing log automatically, not invent a new format.
- **Check for an applicable skill before changing the vault.** ONLY USE IF TOLD. Before making any change to this vault, check the skills in `.claude/skills/` (each has a `SKILL.md` describing when it applies) and, if one covers the task, invoke it instead of improvising — even if the task looks simple enough to do by hand (e.g. `course-setup` for anything coursework-setup-shaped). *Why:* skills encode this vault's conventions end-to-end; improvising past one produces structure the skill would have gotten right, and drift between skill-made and hand-made files. Do not read every skill in-depth, and use file names to determine if skill may be used or not. Read each candidate skill for verification.
- **No reassurance taglines in prose or UI copy.** Don't tack on clauses like "— no X, no Y", "nothing is Z", "never W", or "every X is Y" to sound trustworthy. State what the thing does; if a guarantee truly matters (e.g. drafts-only mail), say it once, plainly, where the user needs it. Constraints in model prompts and invariant comments in code are fine. *Why:* the stacked negations read as AI filler and had to be scrubbed from the README, docs and UI.
- **Rule files: completeness over brevity.** Keep `CLAUDE.md` / `.mdc` files focused, but there is **no hard line-count cutoff** — don't drop, truncate, or water down a genuinely useful rule just to make a file shorter. If a file grows long, prefer moving *reference* material (changelogs, long examples, history) into a linked note and keep the rules themselves intact. *Why:* a missing rule is more expensive than a long file; brevity is a tiebreaker, not a constraint.

## Cursor rules (auto-loaded by path)

- `.cursor/rules/global.mdc` — always on; vault-wide defaults
- `.cursor/rules/python.mdc` — fires on `**/*.py` (backend-first Python conventions)
- `.cursor/rules/frontend.mdc` — fires on `dashboard/templates/*.html`; the short list from `dashboard/UI_STANDARDS.md`, which Cursor sessions otherwise never see (`dashboard/CLAUDE.md` points at that doc, but only Claude Code auto-loads it)

The area-specific rules (`internship.mdc`, `projects.mdc`, `research.mdc`, and the
`archive-*.mdc` finished-course archives) are the creator's personal workflow and are
**not** part of the default/shipped vault. A de-identified, opt-in copy lives in
`founders-edition/` — see its `README.md` to adopt them.

## Dashboard (`dashboard/`)

A local Flask web app that reads vault frontmatter and surfaces all notes as a task list. Architecture and run instructions live in `dashboard/CLAUDE.md` (loaded automatically when you work in that folder) — read it before changing dashboard code; the full v1–v1.23 version history is in `dashboard/VERSION_HISTORY.md`.
