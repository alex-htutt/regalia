const test = require('node:test');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { DashboardClient } = require('../overlay/extensions/regalia/api');
const { writeMarker, readMarker, projectPath } = require('../overlay/extensions/regalia/project');
const { discover } = require('../overlay/extensions/regalia/discovery');

test('real dashboard: create quest, project, progress, recall, arc and next quest', { timeout: 45000 }, async t => {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-dashboard-'));
	const python = process.env.REGALIA_TEST_PYTHON || (process.platform === 'win32' ? 'py' : 'python3');
	const args = [...(python === 'py' ? ['-3'] : []), path.join(__dirname, 'dashboard_fixture.py'), scratch];
	const server = spawn(python, args, { stdio: ['ignore', 'pipe', 'pipe'] });
	let errors = '';
	server.stderr.on('data', chunk => { errors += chunk; });
	const exited = once(server, 'exit');
	t.after(async () => { server.kill(); await exited; await fs.rm(scratch, { recursive: true, force: true }); });
	const lines = readline.createInterface({ input: server.stdout });
	const config = await Promise.race([
		once(lines, 'line').then(([line]) => JSON.parse(line)),
		exited.then(() => { throw new Error(errors || 'Dashboard exited before startup'); }),
		once(server, 'error').then(([error]) => { throw error; })
	]);
	const client = new DashboardClient(config.url);
	const instance = await client.instance();
	assert.equal(instance.app, 'regalia');
	assert.equal(instance.vault_root, scratch);
	const found = await discover({ directory: path.join(scratch, 'instances'), configured: config.url, legacy: false });
	assert.ok(found.some(info => info.url === config.url && info.dashboard_id === instance.dashboard_id));
	const initialRevision = await client.revision();
	const quest = await client.createQuest({ assignment: 'Build a parser' });
	assert.equal(quest.status, 'active');
	assert.equal(quest.stages[0].recall[0].a, '');
	const settings = await client.settings();
	const project = await client.createProject({ name: 'Parser', area: 'projects', topic: quest.title });
	const folder = projectPath(settings.vault_root, project.path);
	await writeMarker(folder, { version: 1, questId: quest.id, dashboardUrl: config.url });
	assert.equal((await readMarker(folder)).questId, quest.id);
	const first = await client.questAction(quest.id, 'resume');
	const repeat = await client.questAction(quest.id, 'resume');
	assert.equal(first.quest.xp, repeat.quest.xp);
	await client.questAction(quest.id, 'start', { stage: 0 });
	await client.questAction(quest.id, 'check', { stage: 0, checkpoint: quest.stages[0].checkpoints[0].id, done: true });
	await assert.rejects(client.questAction(quest.id, 'finish', { stage: 0, proof: 'Parser tests pass' }), /closed-notes/);
	const recall = quest.stages[0].recall[0];
	const attempt = await client.questAction(quest.id, 'recall_attempt', { stage: 0, recall: recall.id, text: 'An input unit with a type' });
	assert.equal(attempt.recall.a, 'A classified input unit.');
	await client.questAction(quest.id, 'recall_grade', { stage: 0, recall: recall.id, grade: 'got' });
	const finished = await client.questAction(quest.id, 'finish', { stage: 0, proof: 'Parser tests pass' });
	assert.equal(finished.quest.status, 'complete');
	const arc = await client.createArc({ goal: 'Learn to build compilers' });
	assert.equal(arc.phase, 'probe');
	const probe = arc.probe[0];
	await client.arcAction(arc.id, 'answer', { probe: probe.id, text: 'Lexing splits text into tokens' });
	await client.arcAction(arc.id, 'grade', { probe: probe.id, grade: 'got' });
	await client.arcAction(arc.id, 'plan');
	assert.equal((await client.arc(arc.id)).phase, 'plan');
	await client.arcAction(arc.id, 'accept');
	await client.arcAction(arc.id, 'next');
	const activeArc = await client.arc(arc.id);
	assert.ok(activeArc.current_quest);
	assert.equal((await client.quest(activeArc.current_quest)).arc, arc.id);
	// Quest projects: a standalone quest files under quests/standalone, an arc
	// quest under its arc's numbered folder, each with a linked skeleton.
	const loose = await client.questProject(quest.id);
	assert.equal(loose.path, 'quests/standalone/build-a-parser');
	assert.equal(loose.created, true);
	const looseFolder = projectPath(loose.vault_root, loose.path);
	assert.equal((await readMarker(looseFolder)).questId, quest.id);
	assert.equal((await readMarker(looseFolder)).dashboardId, instance.dashboard_id);
	for (const file of ['QUEST.md', 'parser.test.js', 'package.json', '.regalia/checks.json']) {
		await fs.access(path.join(looseFolder, file));
	}
	assert.equal((await client.questProject(quest.id)).created, false);
	const arcProject = await client.questProject(activeArc.current_quest);
	assert.equal(arcProject.path, 'quests/learn-to-build-compilers/01-lexing');
	assert.equal((await readMarker(projectPath(arcProject.vault_root, arcProject.path))).arcId, arc.id);
	assert.match(await fs.readFile(path.join(arcProject.vault_root, path.dirname(arcProject.path), 'README.md'), 'utf8'), /\[01-lexing\]\(01-lexing\/QUEST\.md\)/);
	assert.equal((await client.quest(activeArc.current_quest)).project.path, arcProject.path);
	assert.equal((await client.quests()).quests.length, 2);
	assert.equal((await client.arcs()).arcs.length, 1);
	await new Promise(resolve => setTimeout(resolve, 1100));
	assert.notEqual((await client.revision()).quests, initialRevision.quests);
});
