const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { parseChecks, resolveStage, commandFor, confine, relativePath, checksFromSetup, hashText } = require('../overlay/extensions/regalia/checks');
const { runCommand, runChecks, summarize, evidence, logText, TAIL_BYTES } = require('../overlay/extensions/regalia/runner');
const { planSetup, applySetup, markExisting, stubContent, policySection, DEFAULT_POLICY } = require('../overlay/extensions/regalia/setup');

const node = JSON.stringify(process.execPath);

test('checks.json is validated: unknown ids, traversal and tool folders never survive', () => {
	const config = parseChecks(JSON.stringify({
		version: 1,
		checks: [
			{ id: 'tests', name: 'Tests', cmd: 'npm test', timeout: 99999 },
			{ id: 'tests', cmd: 'duplicate' },
			{ id: 'multi', cmd: 'a\nb' },
			{ id: 'plat', cmd: { win32: 'dir', default: 'ls' }, pass: '(' }
		],
		default: ['tests', 'ghost'],
		stages: [{ index: 0, title: 'Write the tokenizer', checks: ['plat', 'ghost'], open: ['src/a.py', '../x', '.git/config', 'C:/abs', 'src/a.py'] }, { index: 99 }]
	}));
	assert.deepEqual(config.checks.map(c => c.id), ['tests', 'plat']);
	assert.equal(config.checks[0].timeout, 900);
	assert.equal(config.checks[1].pass, '');
	assert.deepEqual(config.default, ['tests']);
	assert.deepEqual(config.stages, [{ index: 0, title: 'Write the tokenizer', checks: ['plat'], open: ['src/a.py'] }]);
	assert.throws(() => parseChecks('{"version":2}'), /Unsupported/);
	assert.throws(() => parseChecks('not json'), /not valid JSON/);
	assert.equal(commandFor({ win32: 'dir', default: 'ls' }, 'win32'), 'dir');
	assert.equal(commandFor({ win32: 'dir', default: 'ls' }, 'linux'), 'ls');
	assert.equal(hashText('a'), hashText('a'));
	assert.notEqual(hashText('a'), hashText('b'));
});

test('stage resolution flags a re-planned stage instead of running the wrong checks', () => {
	const config = parseChecks(JSON.stringify({
		version: 1, checks: [{ id: 'unit', cmd: 'u' }, { id: 'lint', cmd: 'l' }], default: ['unit'],
		stages: [{ index: 0, title: 'Write the tokenizer', checks: ['lint'], open: ['src/tok.py'] }]
	}));
	assert.deepEqual(resolveStage(config, 0, 'write  the TOKENIZER').checks.map(c => c.id), ['lint']);
	const replanned = resolveStage(config, 0, 'Design the grammar');
	assert.equal(replanned.stale, true);
	assert.deepEqual(replanned.checks.map(c => c.id), ['unit']);
	assert.deepEqual(replanned.open, []);
	assert.deepEqual(resolveStage(config, 3, 'Anything').checks.map(c => c.id), ['unit']);
});

test('paths are confined to the project', () => {
	const root = path.resolve('project-root');
	assert.equal(confine(root, 'src/a.py'), path.join(root, 'src', 'a.py'));
	for (const bad of ['../a', '/etc/passwd', 'C:\\Windows', 'src/../../a', '.regalia/quest.json', '']) {
		assert.throws(() => confine(root, bad));
	}
	assert.equal(relativePath('src\\win.py'), 'src/win.py');
});

test('runner captures exit codes, pass patterns, timeouts and a bounded tail', async () => {
	const ok = await runCommand({ cmd: `${node} -e "console.log('3 passed')"`, cwd: process.cwd() });
	assert.equal(ok.exit, 0);
	assert.match(ok.output, /3 passed/);
	const failing = await runCommand({ cmd: `${node} -e "process.exit(3)"`, cwd: process.cwd() });
	assert.equal(failing.exit, 3);
	const slow = await runCommand({ cmd: `${node} -e "setTimeout(() => {}, 60000)"`, cwd: process.cwd(), timeout: 1 });
	assert.equal(slow.timedOut, true);
	assert.equal(slow.exit, null);
	assert.ok(slow.ms < 20000, 'timeout kills the process tree promptly');
	const loud = await runCommand({ cmd: `${node} -e "process.stdout.write('x'.repeat(300000))"`, cwd: process.cwd() });
	assert.equal(loud.output.length, TAIL_BYTES);

	const streamed = [];
	const results = await runChecks([
		{ id: 'a', name: 'A', cmd: `${node} -e "console.log('ok 1')"`, pass: 'ok \\d', timeout: 20 },
		{ id: 'b', name: 'B', cmd: `${node} -e "console.log('no match')"`, pass: 'ok \\d', timeout: 20 },
		{ id: 'c', name: 'C', cmd: { win32: `${node} -e "process.exit(1)"`, default: `${node} -e "process.exit(1)"` }, pass: '', timeout: 20 }
	], process.cwd(), { onData: text => streamed.push(text) });
	assert.deepEqual(results.map(r => r.passed), [true, false, false]);
	assert.ok(streamed.join('').includes('[A: passed'));
	const git = { commit: 'abc1234def56', dirty: true };
	assert.equal(summarize(results, git), 'A: pass, B: fail (exit 0), C: fail (exit 1) · abc1234def56+dirty');
	const record = evidence(results, git, 'r_0123456789ab');
	assert.equal(record.passed, false);
	assert.equal(record.log, 'r_0123456789ab');
	assert.deepEqual(record.checks.map(c => c.exit), [0, 0, 1]);
	assert.match(logText(results, git), /=== B — FAIL — exit 0/);
	assert.equal(evidence([], null).passed, false, 'no checks is never verified');
});

const quest = {
	id: `q_${'b'.repeat(32)}`, title: 'Tokenizer', summary: 'A tested tokenizer', course: 'cs101',
	stages: [
		{ title: 'Write the tokenizer', kind: 'learn', done_when: 'tests pass', checkpoints: [{ id: 'c_1', text: 'Split words' }, { id: 'c_2', text: 'Handle quotes' }] },
		{ title: 'Write it up', kind: 'do', checkpoints: [{ id: 'c_3', text: 'Draft README' }] }
	],
	setup: {
		stack: 'python',
		checks: [{ id: 'tok', name: 'Tokenizer tests', cmd: 'python -m pytest tests/test_tok.py -q', timeout: 60 }],
		stages: [{ checks: ['tok'], open: ['src/tok.py'] }, { checks: [], open: ['README.md'] }],
		files: [{ path: 'src/tok.py', purpose: 'the tokenizer' }, { path: 'README.md', purpose: 'write-up' }, { path: '../evil.py', purpose: 'x' }]
	}
};
const stack = {
	files: { '.gitignore': '.venv/\n', '.vscode/settings.json': '{"files.autoSave":"afterDelay"}\n', '.vscode/extensions.json': 'ignored' },
	checks: [{ id: 'tests', name: 'pytest', cmd: { win32: 'py -m pytest -q', default: 'python3 -m pytest -q' }, timeout: 300 }],
	install: [{ name: 'Create .venv', cmd: { win32: 'py -3 -m venv .venv', default: 'python3 -m venv .venv' } }],
	extensions: ['ms-python.python', 'Anthropic.claude-code']
};

test('setup plan: template, checks per stage, TODO-only stubs and agent files', () => {
	const plan = planSetup({ quest, stack, policy: '', bridge: '// bridge', platform: 'win32' });
	const byPath = Object.fromEntries(plan.files.map(f => [f.path, f]));
	for (const file of ['.gitignore', '.vscode/settings.json', '.vscode/extensions.json', '.regalia/checks.json', 'src/tok.py', 'README.md', 'CLAUDE.md', 'AGENTS.md', '.claude/settings.json', '.mcp.json', '.regalia/bridge.cjs']) {
		assert.ok(byPath[file], `${file} is planned`);
	}
	assert.ok(!plan.files.some(f => f.path.includes('evil')));
	assert.deepEqual(JSON.parse(byPath['.vscode/extensions.json'].content).recommendations, stack.extensions);
	const checks = parseChecks(byPath['.regalia/checks.json'].content);
	assert.deepEqual(checks.checks.map(c => c.id), ['tok', 'tests']);
	assert.deepEqual(checks.default, ['tests']);
	assert.deepEqual(resolveStage(checks, 0, 'Write the tokenizer').checks.map(c => c.id), ['tok']);
	assert.deepEqual(resolveStage(checks, 1, 'Write it up').checks.map(c => c.id), ['tests']);
	assert.equal(byPath['src/tok.py'].content, '# src/tok.py: the tokenizer\n#\n# TODO: Split words\n# TODO: Handle quotes\n');
	assert.match(byPath['README.md'].content, /- \[ \] Draft README/);
	const guide = byPath['CLAUDE.md'].content;
	assert.match(guide, /## Macro plan/);
	assert.match(guide, /## Micro plan/);
	assert.match(guide, /Learn stages/);
	assert.ok(guide.includes(DEFAULT_POLICY), 'a course quest without a written policy gets the conservative default');
	const settings = JSON.parse(byPath['.claude/settings.json'].content);
	assert.match(settings.hooks.SessionStart[0].hooks[0].command, /bridge\.cjs" hook session-start$/);
	assert.equal(settings.hooks.PostToolUse[0].matcher, 'mcp__regalia__.*');
	assert.deepEqual(JSON.parse(byPath['.mcp.json'].content).mcpServers.regalia.args, ['.regalia/bridge.cjs', 'mcp']);
	assert.deepEqual(plan.install, [{ name: 'Create .venv', cmd: 'py -3 -m venv .venv' }]);
});

test('a plain project still gets agent files; written policies replace the default', () => {
	const plain = planSetup({ quest: null, stack: null });
	assert.deepEqual(plain.files.map(f => f.path).sort(), ['.claude/settings.json', '.mcp.json', 'AGENTS.md', 'CLAUDE.md']);
	assert.ok(!plain.files.find(f => f.path === 'CLAUDE.md').content.includes('Course AI policy'));
	const policy = policySection('# CS101\n\n## Grading\nx\n\n## AI and academic integrity\nAI may explain concepts only.\n\n## Schedule\ny');
	assert.equal(policy, 'AI may explain concepts only.');
	const guide = planSetup({ quest, stack, policy }).files.find(f => f.path === 'CLAUDE.md').content;
	assert.match(guide, /## Course AI policy\n\nAI may explain concepts only\./);
	assert.equal(policySection('No rules here.'), '');
	assert.equal(stubContent('main.cpp', 'entry', ['Read input']), '// main.cpp: entry\n//\n// TODO: Read input\n');
	assert.equal(stubContent('data.json', 'x', ['y']), '{}\n');
});

test('applying setup writes only chosen new files and never leaves the folder', async t => {
	const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-setup-'));
	t.after(() => fs.rm(folder, { recursive: true, force: true }));
	await fs.writeFile(path.join(folder, 'CLAUDE.md'), 'mine');
	const plan = planSetup({ quest, stack, bridge: '// bridge' });
	const marked = await markExisting(folder, plan.files);
	assert.equal(marked.find(f => f.path === 'CLAUDE.md').exists, true);
	const chosen = plan.files.map(f => f.path).filter(p => p !== 'AGENTS.md');
	const result = await applySetup(folder, plan.files, chosen);
	assert.ok(result.skipped.includes('CLAUDE.md'));
	assert.equal(await fs.readFile(path.join(folder, 'CLAUDE.md'), 'utf8'), 'mine');
	await assert.rejects(fs.stat(path.join(folder, 'AGENTS.md')));
	assert.ok(result.written.includes('.regalia/checks.json'));
	assert.match(await fs.readFile(path.join(folder, 'src', 'tok.py'), 'utf8'), /TODO: Split words/);
	await assert.rejects(applySetup(folder, [{ path: '../escape.txt', content: 'x' }]), /Unsafe setup path/);
	await assert.rejects(fs.stat(path.join(folder, '..', 'escape.txt')));
	const again = await applySetup(folder, plan.files, chosen);
	assert.equal(again.written.length, 0, 'a second run changes nothing');
});
