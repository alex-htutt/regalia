const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { once } = require('node:events');
const { DashboardClient, dashboardUrl } = require('../overlay/extensions/regalia/api');
const { questNodes, stageNodes, checkpointNodes, conceptNodes, currentProgress } = require('../overlay/extensions/regalia/model');
const { readMarker, writeMarker, projectPath } = require('../overlay/extensions/regalia/project');

const qid = `q_${'a'.repeat(32)}`;

test('dashboard addressing rejects executable URLs, credentials and fragments', () => {
	assert.equal(dashboardUrl('http://127.0.0.1:5000/'), 'http://127.0.0.1:5000');
	for (const value of ['file:///etc/passwd', 'javascript:alert(1)', 'http://user:secret@localhost/', 'http://localhost/?secret=1', 'http://localhost/#abc']) {
		assert.throws(() => dashboardUrl(value));
	}
});

test('client sends the server action shape and propagates gating errors', async t => {
	const requests = [];
	const server = http.createServer(async (request, response) => {
		let body = '';
		for await (const chunk of request) { body += chunk; }
		requests.push({ path: request.url, method: request.method, body: JSON.parse(body || '{}') });
		response.writeHead(409, { 'Content-Type': 'application/json' });
		response.end(JSON.stringify({ error: 'Do the closed-notes recall check before clearing this stage.' }));
	});
	server.listen(0, '127.0.0.1');
	await once(server, 'listening');
	t.after(() => new Promise(resolve => server.close(resolve)));
	const client = new DashboardClient(`http://127.0.0.1:${server.address().port}`);
	await assert.rejects(client.questAction(qid, 'finish', { stage: 0, proof: 'Tests pass' }), /closed-notes recall/);
	assert.deepEqual(requests, [{ path: `/api/quests/${qid}/act`, method: 'POST', body: { stage: 0, proof: 'Tests pass', action: 'finish' } }]);
	assert.throws(() => client.quest('../settings'), /Invalid quest id/);
});

test('client handles non-JSON, offline and timeout responses', async () => {
	const nonJson = new DashboardClient('http://localhost:5000', async () => new Response('oops', { status: 503 }));
	await assert.rejects(nonJson.quests(), /without JSON/);
	const offline = new DashboardClient('http://localhost:5000', async () => { throw new TypeError('fetch failed'); });
	await assert.rejects(offline.quests(), /Cannot reach Regalia/);
	const timedOut = new DashboardClient('http://localhost:5000', async () => { throw new DOMException('timeout', 'TimeoutError'); });
	await assert.rejects(timedOut.quests(), /timed out/);
});

test('tree nodes map server state without guessing XP or exposing recall answers', () => {
	const quest = {
		id: qid, title: 'Build a parser', status: 'active', xp: 15, active_stage: 0,
		progress: { cleared: 0, stages: 1 },
		stages: [{ title: 'Parse one line', kind: 'learn', starter: 'Read a token', checkpoints: [{ id: 'c_1', text: 'Parse input', done: true }], recall: [{ q: 'What is a token?', a: 'SECRET' }] }]
	};
	assert.equal(questNodes([quest])[0].description, '0/1 stages · 15 XP');
	assert.equal(stageNodes(quest)[0].current, true);
	assert.equal(checkpointNodes(quest, 0)[0].done, true);
	assert.deepEqual(currentProgress(quest), { text: 'Parse one line · 1/1', tooltip: 'Build a parser\nRead a token' });
	assert.ok(!JSON.stringify(stageNodes(quest)).includes('SECRET'));
	assert.equal(conceptNodes({ id: 'arc', concepts: [{ id: 'lex', title: 'Lexing', status: 'locked' }] })[0].icon, 'lock');
	quest.stages[0].cleared = true;
	assert.equal(checkpointNodes(quest, 0)[0].kind, 'clearedCheckpoint');
	assert.equal(questNodes([{ ...quest, status: 'archived' }]).length, 0);
});

test('project marker round-trip is atomic and invalid links are rejected', async t => {
	const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-marker-'));
	t.after(() => fs.rm(folder, { recursive: true, force: true }));
	assert.equal(await readMarker(folder), null);
	const marker = { version: 1, questId: qid, dashboardUrl: 'http://127.0.0.1:5000' };
	await writeMarker(folder, marker);
	await writeMarker(folder, marker);
	assert.deepEqual(await readMarker(folder), marker);
	const identified = { ...marker, dashboardId: 'a'.repeat(24) };
	await writeMarker(folder, identified);
	assert.deepEqual(await readMarker(folder), identified);
	await assert.rejects(writeMarker(folder, { ...marker, dashboardId: 'wrong' }), /Invalid dashboard identity/);
	assert.deepEqual(await fs.readdir(path.join(folder, '.regalia')), ['quest.json']);
	await assert.rejects(writeMarker(folder, { ...marker, questId: '../../bad' }), /Invalid quest id/);
	assert.throws(() => projectPath(folder, '../escape'), /escapes/);
	assert.equal(projectPath(folder, 'projects/parser'), path.join(folder, 'projects', 'parser'));
	await fs.writeFile(path.join(folder, '.regalia', 'quest.json'), '{broken');
	await assert.rejects(readMarker(folder), SyntaxError);
});

test('marker writes cannot follow a linked .regalia directory outside the project', async t => {
	const root = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-link-'));
	t.after(() => fs.rm(root, { recursive: true, force: true }));
	const project = path.join(root, 'project');
	const elsewhere = path.join(root, 'elsewhere');
	await fs.mkdir(project);
	await fs.mkdir(elsewhere);
	try { await fs.symlink(elsewhere, path.join(project, '.regalia'), process.platform === 'win32' ? 'junction' : 'dir'); }
	catch (error) { if (error.code === 'EPERM') { t.skip('Symlink privilege unavailable'); return; } throw error; }
	await assert.rejects(writeMarker(project, { version: 1, questId: qid, dashboardUrl: 'http://localhost:5000' }), /inside the project/);
	assert.deepEqual(await fs.readdir(elsewhere), []);
});

test('default-theme patch is anchored to the pinned upstream', async () => {
	const { patchThemes } = await import('../regalia.mjs');
	assert.equal(patchThemes("const DARK = 'Dark 2026';\nconst LIGHT = 'Light 2026';"), "const DARK = 'Regalia Dark';\nconst LIGHT = 'Regalia Light';");
	assert.throws(() => patchThemes("const DARK = 'A new upstream theme';"), /anchor changed/);
});

test('custom window controls keep an anchored default and provide four scalable glyphs', async () => {
	const { patchWindowControls } = await import('../regalia.mjs');
	const source = "'window.controlsStyle': { 'default': 'native' }, 'window.customTitleBarVisibility': {}";
	assert.match(patchWindowControls(source), /'default': 'custom'/);
	assert.throws(() => patchWindowControls(source.replace("'native'", "'other'")), /default changed/);
	const css = await fs.readFile(path.join(__dirname, '../overlay/resources/window-controls.css'), 'utf8');
	assert.equal((css.match(/data:image\/svg\+xml/g) || []).length, 4);
	assert.match(css, /focus-visible/);
});

test('signature-check default is off, anchored to the pinned upstream sources', async () => {
	const { patchSignatureDefault, signatureFiles } = await import('../regalia.mjs');
	const { execFileSync } = require('node:child_process');
	const checkout = path.join(__dirname, '../vscode');
	if (!require('node:fs').existsSync(path.join(checkout, '.git'))) { return; }
	const setting = patchSignatureDefault(execFileSync('git', ['-C', checkout, 'show', `HEAD:${signatureFiles.setting}`]).toString(), 'setting');
	assert.match(setting, /\[VerifyExtensionSignatureConfigKey\]: \{\n\t+type: 'boolean',\n\t+description: [^\n]+\n\t+default: false,/);
	const installer = patchSignatureDefault(execFileSync('git', ['-C', checkout, 'show', `HEAD:${signatureFiles.installer}`]).toString(), 'installer');
	assert.match(installer, /verifySignature = isBoolean\(value\) \? value : false;/);
	assert.throws(() => patchSignatureDefault('nothing here', 'installer'), /anchor changed/);
});
