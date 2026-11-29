'use strict';

// Set Up Project: turns a quest (or a bare stack choice) into the files an
// AI-native project starts with. planSetup() is pure and returns everything
// the preview lists; applySetup() writes only what the user kept, never
// overwriting an existing file and never leaving the project folder.

const fs = require('node:fs/promises');
const path = require('node:path');
const { checksFromSetup, relativePath, commandFor } = require('./checks');

const COMMENT = {
	'#': ['.py', '.sh', '.rb', '.r', '.toml', '.yaml', '.yml', '.ps1', '.jl', '.pl'],
	'//': ['.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.js', '.cjs', '.mjs', '.ts', '.tsx', '.jsx', '.java', '.go', '.rs', '.cs', '.kt', '.swift', '.dart', '.scala'],
	'--': ['.sql', '.hs', '.lua'],
	'%': ['.m', '.tex']
};
const DEFAULT_POLICY = 'This is coursework. Unless the course policy says otherwise, keep AI help to studying and concepts — explanations, original practice problems, worked examples of *different* problems — and do not write answers or solution code that would be submitted for graded work.';

function commentPrefix(file) {
	const ext = path.extname(file).toLowerCase();
	for (const [prefix, exts] of Object.entries(COMMENT)) { if (exts.includes(ext)) { return prefix; } }
	return null;
}

/** A stub with a purpose and TODOs only — never code. */
function stubContent(file, purpose, todos) {
	const ext = path.extname(file).toLowerCase();
	const lines = [purpose ? `${file}: ${purpose}` : file, '', ...todos.map(t => `TODO: ${t}`)];
	if (ext === '.md') { return `# ${path.basename(file)}\n\n${purpose || ''}\n\n${todos.map(t => `- [ ] ${t}`).join('\n')}\n`; }
	if (ext === '.html' || ext === '.xml' || ext === '.svg') { return `<!--\n${lines.join('\n')}\n-->\n`; }
	if (ext === '.css') { return `/*\n${lines.join('\n')}\n*/\n`; }
	if (ext === '.json') { return '{}\n'; }
	const prefix = commentPrefix(file);
	return prefix ? `${lines.map(line => line ? `${prefix} ${line}` : prefix).join('\n')}\n` : `${lines.join('\n')}\n`;
}

/** The AI / academic-integrity section of a course context note, if any. */
function policySection(markdown) {
	const text = String(markdown || '');
	const heading = /^(#{2,4})\s+.*\b(AI|integrity|academic|policy)\b.*$/gim;
	const match = heading.exec(text);
	if (!match) {
		const line = text.split(/\r?\n/).find(l => /\b(AI policy|academic integrity|use of AI)\b/i.test(l));
		return line ? line.trim().slice(0, 600) : '';
	}
	const level = match[1].length;
	const rest = text.slice(match.index + match[0].length);
	const end = rest.search(new RegExp(`^#{1,${level}}\\s`, 'm'));
	return (end < 0 ? rest : rest.slice(0, end)).trim().slice(0, 1500);
}

function agentGuide(quest, setup, checks, policy) {
	const stages = quest?.stages || [];
	const runLine = checks.checks.length
		? checks.checks.map(c => `- \`${commandFor(c.cmd)}\` — ${c.name}`).join('\n')
		: '- No automated checks yet. Add them to `.regalia/checks.json`.';
	const stageLines = stages.map((s, i) => `${i + 1}. **${s.title}** (${s.kind || 'do'})${s.done_when ? ` — done when: ${s.done_when}` : ''}`).join('\n');
	const learn = stages.some(s => s.kind === 'learn');
	return [
		`# ${quest?.title || 'Project'}`,
		'',
		quest?.summary || '',
		'',
		'This project is linked to a Regalia quest (`.regalia/quest.json`). The current stage and its checkpoints are injected at session start; ask the `regalia` MCP server (`current_quest`) for the live state.',
		'',
		'## Macro plan',
		'',
		quest ? 'Goal and milestones are the quest stages:' : 'Goal, scope, milestones and constraints — what is being built and why.',
		'',
		stageLines || '- (fill in)',
		'',
		'## Micro plan',
		'',
		'Components (modules, files, functions, data shapes, interfaces) and build order. Revise this section when the build changes; keep the macro plan stable.',
		'',
		...(setup?.files?.length ? setup.files.map(f => `- \`${f.path}\` — ${f.purpose || ''}`) : ['- (fill in)']),
		'',
		'## Verify',
		'',
		runLine,
		'',
		'Regalia Code runs these with **Run Checks** and attaches the log when a stage is finished. A stage finished with failing checks is recorded as unverified.',
		'',
		'## Working rules',
		'',
		'- Stay scoped to the current stage; make the smallest change that satisfies it.',
		'- Pair every change with a way to verify it (one of the checks above, or a stated observation).',
		'- Never invent APIs, results or citations; say when unsure.',
		'- Do not tick checkpoints or finish stages on the user\'s behalf unless they ask; XP and learning gates belong to the dashboard.',
		...(learn ? ['- **Learn stages** are for the user to be able to do this later without help: coach, ask for an attempt, give hints — do not write the solution for them.'] : []),
		...(policy ? ['', '## Course AI policy', '', policy] : []),
		''
	].join('\n');
}

function claudeSettings() {
	const hook = mode => ({ type: 'command', command: `node "$CLAUDE_PROJECT_DIR/.regalia/bridge.cjs" hook ${mode}`, timeout: 15 });
	return {
		hooks: {
			SessionStart: [{ hooks: [hook('session-start')] }],
			Stop: [{ hooks: [hook('stop')] }],
			PostToolUse: [{ matcher: 'mcp__regalia__.*', hooks: [hook('post-tool')] }]
		}
		// No enabledMcpjsonServers: Claude Code ignores self-approval from a
		// project file and asks once, on the first interactive `claude` run.
	};
}

function mcpConfig() {
	return { mcpServers: { regalia: { type: 'stdio', command: 'node', args: ['.regalia/bridge.cjs', 'mcp'] } } };
}

/**
 * Everything Set Up Project would create. `stack` is a loaded template
 * ({files, checks, install, extensions}) or null; `quest` may be null for a
 * plain project. Returns { files: [{path, content, kind}], install: [{name, cmd}], checks }.
 */
function planSetup({ quest = null, stack = null, policy = '', bridge = '', platform = process.platform }) {
	const setup = quest?.setup || null;
	const checks = checksFromSetup(setup, quest?.stages || [], stack?.checks || []);
	const files = [];
	const add = (file, content, kind) => { if (!files.some(f => f.path === file)) { files.push({ path: file, content, kind }); } };
	for (const [file, content] of Object.entries(stack?.files || {})) {
		if (file !== '.vscode/extensions.json') { add(file, content, 'template'); }
	}
	if (stack?.extensions?.length) {
		add('.vscode/extensions.json', `${JSON.stringify({ recommendations: stack.extensions }, null, 2)}\n`, 'template');
	}
	if (checks.checks.length) { add('.regalia/checks.json', `${JSON.stringify(checks, null, 2)}\n`, 'checks'); }
	for (const item of setup?.files || []) {
		const file = relativePath(item.path);
		if (!file) { continue; }
		const todos = (quest?.stages || []).flatMap((stage, index) =>
			(setup.stages?.[index]?.open || []).includes(file) ? (stage.checkpoints || []).map(c => c.text || c) : []);
		add(file, stubContent(file, item.purpose, todos.slice(0, 8)), 'stub');
	}
	const guide = agentGuide(quest, setup, checks, quest?.course ? (policy || DEFAULT_POLICY) : policy);
	add('CLAUDE.md', guide, 'agent');
	add('AGENTS.md', guide, 'agent');
	add('.claude/settings.json', `${JSON.stringify(claudeSettings(), null, 2)}\n`, 'agent');
	add('.mcp.json', `${JSON.stringify(mcpConfig(), null, 2)}\n`, 'agent');
	if (bridge) { add('.regalia/bridge.cjs', bridge, 'agent'); }
	const install = (stack?.install || []).map(item => ({ name: item.name, cmd: commandFor(item.cmd, platform) }));
	return { files, install, checks };
}

/** Resolve a generated path inside root (tool folders allowed, escapes not). */
function setupTarget(root, file) {
	const value = String(file || '').replace(/\\/g, '/');
	const parts = value.split('/');
	if (!value || value.startsWith('/') || /^[A-Za-z]:/.test(value) || parts.some(p => !p || p === '.' || p === '..')) {
		throw new Error(`Unsafe setup path: ${file}`);
	}
	const target = path.resolve(root, ...parts);
	const rel = path.relative(path.resolve(root), target);
	if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) { throw new Error(`Setup path escapes the project: ${file}`); }
	return target;
}

async function exists(file) { try { await fs.lstat(file); return true; } catch { return false; } }

/** Mark which planned files already exist (the preview shows them as kept). */
async function markExisting(root, files) {
	return Promise.all(files.map(async f => ({ ...f, exists: await exists(setupTarget(root, f.path)) })));
}

/** Write the chosen files. Existing files are never overwritten. */
async function applySetup(root, files, chosen = files.map(f => f.path)) {
	const realRoot = await fs.realpath(root);
	const written = [];
	const skipped = [];
	for (const file of files) {
		if (!chosen.includes(file.path)) { continue; }
		const target = setupTarget(realRoot, file.path);
		await fs.mkdir(path.dirname(target), { recursive: true });
		const realParent = await fs.realpath(path.dirname(target));
		const rel = path.relative(realRoot, realParent);
		if (rel.startsWith('..') || path.isAbsolute(rel)) { throw new Error(`Setup folder escapes the project: ${file.path}`); }
		try {
			await fs.writeFile(target, file.content, { flag: 'wx' });
			written.push(file.path);
		} catch (error) {
			if (error.code !== 'EEXIST') { throw error; }
			skipped.push(file.path);
		}
	}
	return { written, skipped };
}

module.exports = { planSetup, applySetup, markExisting, stubContent, policySection, agentGuide, claudeSettings, mcpConfig, setupTarget, DEFAULT_POLICY };
