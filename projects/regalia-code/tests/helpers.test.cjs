const test = require('node:test');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { parseUnifiedDiff, applyFilePatch } = require('../overlay/extensions/regalia/patch');
const { parseRegaliaUri } = require('../overlay/extensions/regalia/uri');
const { editorContext, pollRun, stepLabel, LIMITS } = require('../overlay/extensions/regalia/chatcore');

const qid = `q_${'c'.repeat(32)}`;

test('dashboard links accept only known actions and real quest ids', () => {
	assert.deepEqual(parseRegaliaUri({ path: '/open', query: `quest=${qid}` }), { action: 'open', questId: qid });
	assert.deepEqual(parseRegaliaUri({ path: '/chat/', query: `quest=${qid}&x=1` }), { action: 'chat', questId: qid });
	for (const uri of [{ path: '/delete', query: `quest=${qid}` }, { path: '/open', query: 'quest=../settings' }, { path: '/open', query: '' }, null]) {
		assert.equal(parseRegaliaUri(uri), null);
	}
});

test('editor context is opt-in, fenced and capped', () => {
	assert.equal(editorContext({}), '');
	const block = editorContext({ file: 'src/tok.py', language: 'python', selection: 'def f():\n    pass', diagnostics: [{ line: 3, severity: 'error', message: 'undefined\nname' }] });
	assert.match(block, /File: src\/tok\.py/);
	assert.match(block, /```python\ndef f\(\):\n {4}pass\n```/);
	assert.match(block, /- line 3: \[error\] undefined name/);
	const big = editorContext({ selection: 'x'.repeat(LIMITS.selection + 50), diagnostics: Array.from({ length: 30 }, (_, i) => ({ line: i, severity: 'warning', message: 'w' })), diff: '+a\n'.repeat(5000) });
	assert.match(big, /selection truncated/);
	assert.match(big, /… 10 more/);
	assert.match(big, /diff truncated/);
	assert.match(editorContext({ selection: 'a ``` b' }), /````\na ``` b\n````/);
});

test('chat runs are followed to their reply, with errors surfaced', async () => {
	const pages = [
		{ status: 'running', steps: [{ type: 'status', text: 'Thinking' }], total: 1 },
		{ status: 'running', steps: [{ type: 'tool', tool: 'search_vault' }], total: 2 },
		{ status: 'done', steps: [], total: 2, reply: 'Try a smaller case first.' }
	];
	const seen = [];
	const sinces = [];
	const client = { chatRun: async (id, since) => { sinces.push(since); return pages.shift(); } };
	const result = await pollRun(client, 'abcdefabcdef', { onStep: step => seen.push(stepLabel(step)), sleep: async () => {} });
	assert.equal(result.reply, 'Try a smaller case first.');
	assert.deepEqual(seen, ['Thinking', 'Using search_vault…']);
	assert.deepEqual(sinces, [0, 1, 2]);
	await assert.rejects(pollRun({ chatRun: async () => ({ status: 'error', error: 'Model offline' }) }, 'abcdefabcdef'), /Model offline/);
});

test('dispatch patches reproduce git\'s own result, including additions and deletions', async t => {
	const repo = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-patch-'));
	t.after(() => fs.rm(repo, { recursive: true, force: true }));
	const git = (...args) => execFileSync('git', ['-c', 'user.name=T', '-c', 'user.email=t@example.invalid', '-c', 'core.autocrlf=false', ...args], { cwd: repo, encoding: 'utf8' });
	git('init', '-q');
	const before = {
		'a.txt': Array.from({ length: 30 }, (_, i) => `line ${i + 1}`).join('\n') + '\n',
		'gone.txt': 'remove me\n',
		'tail.txt': 'no newline'
	};
	for (const [file, text] of Object.entries(before)) { await fs.writeFile(path.join(repo, file), text); }
	git('add', '-A');
	git('commit', '-qm', 'base');
	const after = {
		'a.txt': before['a.txt'].replace('line 2\n', 'line two\n').replace('line 20\n', 'line 20\ninserted\n').replace('line 29\n', ''),
		'tail.txt': 'no newline\nnow two lines\n',
		'new/file.txt': 'brand new\n'
	};
	await fs.mkdir(path.join(repo, 'new'));
	for (const [file, text] of Object.entries(after)) { await fs.writeFile(path.join(repo, file), text); }
	await fs.rm(path.join(repo, 'gone.txt'));
	git('add', '-N', '--', '.');
	const patch = git('diff', '--binary', 'HEAD');
	const files = parseUnifiedDiff(patch);
	assert.deepEqual(files.map(f => f.path).sort(), ['a.txt', 'gone.txt', 'new/file.txt', 'tail.txt']);
	for (const file of files) {
		const result = applyFilePatch(before[file.path] || '', file);
		assert.equal(result, file.isDelete ? '' : after[file.path], file.path);
	}
	assert.equal(files.find(f => f.path === 'gone.txt').isDelete, true);
	assert.equal(files.find(f => f.path === 'new/file.txt').isNew, true);
	assert.throws(() => applyFilePatch('different\ncontent\n', files.find(f => f.path === 'a.txt')), /does not (match|fit)/);
	assert.equal(applyFilePatch('x\r\nline\r\n', parseUnifiedDiff('diff --git a/w b/w\n--- a/w\n+++ b/w\n@@ -1,2 +1,2 @@\n x\n-line\n+LINE\n')[0]), 'x\r\nLINE\r\n');
});

test('pet is copied into Open VSX Python extensions from another editor, verified first', async () => {
	const { ensurePet, findSources, parseFolder, petPath } = require('../overlay/extensions/regalia/pet');
	const fsp = require('node:fs/promises');
	const os = require('node:os');
	const pathm = require('node:path');
	const root = await fsp.mkdtemp(pathm.join(os.tmpdir(), 'regalia-pet-'));
	try {
		assert.deepEqual(parseFolder('ms-python.vscode-python-envs-1.44.0-win32-x64'), { id: 'ms-python.vscode-python-envs', version: [1, 44, 0] });
		const vscodeDir = pathm.join(root, 'vscode');
		const put = async (folder, body) => { const f = petPath(pathm.join(vscodeDir, folder), 'pet.bin'); await fsp.mkdir(pathm.dirname(f), { recursive: true }); await fsp.writeFile(f, body); };
		await put('ms-python.vscode-python-envs-1.42.0-win32-x64', 'old');
		await put('ms-python.vscode-python-envs-1.44.0-win32-x64', 'match');
		await put('ms-python.python-2026.10.0-win32-x64', 'python');
		const sources = await findSources([vscodeDir, pathm.join(root, 'absent')], { id: 'ms-python.vscode-python-envs', version: [1, 44, 0] }, 'pet.bin');
		assert.deepEqual(sources.map(s => pathm.basename(pathm.dirname(pathm.dirname(pathm.dirname(s.file))))), ['ms-python.vscode-python-envs-1.44.0-win32-x64', 'ms-python.vscode-python-envs-1.42.0-win32-x64', 'ms-python.python-2026.10.0-win32-x64']);
		const ours = pathm.join(root, 'regalia');
		const envs = pathm.join(ours, 'ms-python.vscode-python-envs-1.44.0-universal');
		const python = pathm.join(ours, 'ms-python.python-2026.4.0-universal');
		const done = pathm.join(ours, 'ms-python.debugpy-2026.6.0-win32-x64');
		for (const d of [envs, python, done]) { await fsp.mkdir(d, { recursive: true }); }
		const exts = [{ id: 'ms-python.vscode-python-envs', extensionPath: envs }, { id: 'ms-python.python', extensionPath: python }, { id: 'ms-python.debugpy', extensionPath: done }];
		const rejected = await ensurePet(exts, { roots: [vscodeDir], verify: async () => false, binary: 'pet.bin' });
		assert.deepEqual(rejected, { installed: [], missing: ['ms-python.vscode-python-envs', 'ms-python.python'] }, 'an unverified binary is never copied');
		const result = await ensurePet(exts, { roots: [vscodeDir], verify: async () => true, binary: 'pet.bin' });
		assert.deepEqual(result.installed.map(i => i.id), ['ms-python.vscode-python-envs', 'ms-python.python']);
		assert.equal(await fsp.readFile(petPath(envs, 'pet.bin'), 'utf8'), 'match', 'the same version is preferred');
		assert.equal(await fsp.readFile(petPath(python, 'pet.bin'), 'utf8'), 'python', 'the same extension is preferred');
		assert.deepEqual(await ensurePet(exts, { roots: [vscodeDir], verify: async () => true, binary: 'pet.bin' }), { installed: [], missing: [] }, 'a present pet is left alone');
	} finally { await fsp.rm(root, { recursive: true, force: true }); }
});

test('chat commands: availability, filtering and slash parsing', () => {
	const { filterCommands, parseSlash, CHAT_COMMANDS } = require('../overlay/extensions/regalia/chatcore');
	const ids = list => list.map(c => c.id);
	assert.ok(!ids(filterCommands('', { mode: 'general' })).includes('hint'), 'hints only on learn stages');
	assert.ok(ids(filterCommands('', { mode: 'quest', learn: true })).includes('hint'));
	assert.ok(!ids(filterCommands('', { mode: 'quest' })).includes('new'), 'New chat is a general-mode command');
	assert.deepEqual(ids(filterCommands('/re', { mode: 'general' })), ['review']);
	assert.deepEqual(ids(filterCommands('pro', { mode: 'general' })), ['fix'], 'title words match too');
	assert.deepEqual(parseSlash('/attempt I split on spaces'), { id: 'attempt', rest: 'I split on spaces' });
	assert.deepEqual(parseSlash('  /hint '), { id: 'hint', rest: '' });
	assert.equal(parseSlash('/unknown thing'), null);
	assert.equal(parseSlash('use /explain later'), null, 'only a leading command counts');
	assert.ok(CHAT_COMMANDS.every(c => c.kind === 'action' || (c.text && c.share)), 'prompt commands carry text and context');
});

test('chat formatting: markdown is rendered, escaped and safe', () => {
	const { renderMarkdown: md, splitContext, editorContext } = require('../overlay/extensions/regalia/chatcore');
	assert.equal(md('## Plan\n**bold**, *it*, snake_case_name, ~~old~~, `a<b>`'),
		'<h2>Plan</h2><p><strong>bold</strong>, <em>it</em>, snake_case_name, <del>old</del>, <code>a&lt;b&gt;</code></p>');
	assert.equal(md('<img src=x onerror=alert(1)>'), '<p>&lt;img src=x onerror=alert(1)&gt;</p>', 'no raw HTML');
	assert.match(md('```py\nif a < b:\n    pass\n```'), /<span>py<\/span><button class="copy"[^>]*>Copy<\/button><\/div><pre><code>if a &lt; b:\n {4}pass<\/code><\/pre>/);
	assert.match(md('```js\nlet x = 1;'), /<code>let x = 1;<\/code>/, 'an unclosed fence runs to the end');
	assert.equal(md('1. a\n2. b\n   - c\n\n- [ ] d\n- [x] e'),
		'<ol><li>a</li><li>b<ul><li>c</li></ul></li></ol><ul><li class="task-item"><span class="task" aria-label="To do">☐</span> d</li><li class="task-item"><span class="task done" aria-label="Done">☑</span> e</li></ul>');
	assert.match(md('| a | b |\n|---|--:|\n| 1 | 2 |'), /<th>a<\/th><th class="al-right">b<\/th>.*<td class="al-right">2<\/td>/, 'tables align with classes (the CSP blocks inline styles)');
	assert.match(md('[docs](https://x.dev/a_b) and https://y.dev/p.'), /<a href="https:\/\/x.dev\/a_b" data-href="https:\/\/x.dev\/a_b"[^>]*>docs<\/a> and <a href="https:\/\/y.dev\/p"/);
	assert.ok(!md('[x](javascript:alert(1))').includes('<a'), 'only http(s) and mailto links');
	assert.equal(md('> quote\n\n---\n\nline one\nline two'), '<blockquote><p>quote</p></blockquote><hr><p>line one<br>line two</p>');
	assert.deepEqual(splitContext('Explain' + editorContext({ file: 'a.py', selection: 'x = 1' })), { text: 'Explain', context: 'File: a.py\n\nSelected code:\n```\nx = 1\n```' });
	assert.deepEqual(splitContext('plain'), { text: 'plain', context: '' });
	assert.doesNotThrow(() => new Function(`${md.toString()}\n${splitContext.toString()}`), 'both run standalone in the webview');
});
