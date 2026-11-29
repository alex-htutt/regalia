const test = require('node:test');
const assert = require('node:assert/strict');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { DashboardClient } = require('../overlay/extensions/regalia/api');
const { writeMarker } = require('../overlay/extensions/regalia/project');
const { planSetup, applySetup } = require('../overlay/extensions/regalia/setup');
const { parseChecks, resolveStage } = require('../overlay/extensions/regalia/checks');
const { runChecks, gitState, evidence, logText } = require('../overlay/extensions/regalia/runner');

const bridgeSource = path.join(__dirname, '../overlay/extensions/regalia/bridge.cjs');

async function startDashboard(t) {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-bridge-'));
	const python = process.env.REGALIA_TEST_PYTHON || (process.platform === 'win32' ? 'py' : 'python3');
	const server = spawn(python, [...(python === 'py' ? ['-3'] : []), path.join(__dirname, 'dashboard_fixture.py'), scratch], { stdio: ['ignore', 'pipe', 'pipe'] });
	let errors = '';
	server.stderr.on('data', chunk => { errors += chunk; });
	const exited = once(server, 'exit');
	t.after(async () => { server.kill(); await exited; await fs.rm(scratch, { recursive: true, force: true }); });
	const lines = readline.createInterface({ input: server.stdout });
	const { url } = await Promise.race([
		once(lines, 'line').then(([line]) => JSON.parse(line)),
		exited.then(() => { throw new Error(errors || 'Dashboard exited before startup'); })
	]);
	return { scratch, url };
}

function run(args, { cwd, env, input = '' }) {
	return new Promise((resolve, reject) => {
		const child = spawn(process.execPath, args, { cwd, env: { ...process.env, ...env }, stdio: ['pipe', 'pipe', 'pipe'] });
		let stdout = '';
		let stderr = '';
		child.stdout.on('data', c => { stdout += c; });
		child.stderr.on('data', c => { stderr += c; });
		child.on('error', reject);
		child.on('close', code => resolve({ code, stdout, stderr }));
		child.stdin.end(input);
	});
}

function mcpSession(cwd, env) {
	const child = spawn(process.execPath, ['.regalia/bridge.cjs', 'mcp'], { cwd, env: { ...process.env, ...env }, stdio: ['pipe', 'pipe', 'inherit'] });
	const pending = new Map();
	readline.createInterface({ input: child.stdout }).on('line', line => {
		const message = JSON.parse(line);
		pending.get(message.id)?.(message);
		pending.delete(message.id);
	});
	let next = 1;
	return {
		call(method, params) {
			const id = next++;
			child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`);
			return new Promise(resolve => pending.set(id, resolve));
		},
		notify(method) { child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', method })}\n`); },
		close() {
			const exited = once(child, 'exit');
			child.stdin.end();
			const guard = setTimeout(() => child.kill(), 10000);
			return exited.finally(() => clearTimeout(guard));
		}
	};
}

test('quest setup, checks, evidence, hooks and MCP against the real dashboard', { timeout: 90000 }, async t => {
	const { scratch, url } = await startDashboard(t);
	const client = new DashboardClient(url);
	const instance = await client.instance();
	const env = { REGALIA_INSTANCE_DIR: path.join(scratch, 'instances') };

	// The forge's setup block survives the server's validation.
	const quest = await client.createQuest({ assignment: 'Build a parser' });
	assert.equal(quest.setup.stack, 'node');
	assert.deepEqual(quest.setup.stages[0], { checks: ['parser'], open: ['parser.test.js'] });
	const stack = await client.stack(quest.setup.stack);
	assert.equal(stack.checks[0].cmd, 'node --test');

	// Set Up Project writes the plan into a fresh folder.
	const folder = path.join(scratch, 'projects', 'parser');
	await fs.mkdir(folder, { recursive: true });
	const plan = planSetup({ quest, stack, bridge: await fs.readFile(bridgeSource, 'utf8') });
	const applied = await applySetup(folder, plan.files);
	assert.ok(applied.written.includes('.regalia/bridge.cjs'));
	assert.match(await fs.readFile(path.join(folder, 'parser.test.js'), 'utf8'), /\/\/ TODO: Parse input/);
	await writeMarker(folder, { version: 1, questId: quest.id, dashboardUrl: url, dashboardId: instance.dashboard_id });

	// Checks run locally; the log goes up as a quest file and finish records it.
	const checks = parseChecks(await fs.readFile(path.join(folder, '.regalia', 'checks.json'), 'utf8'));
	const resolved = resolveStage(checks, 0, quest.stages[0].title);
	assert.deepEqual(resolved.checks.map(c => c.id), ['parser']);
	assert.deepEqual(resolved.open, ['parser.test.js']);
	await fs.writeFile(path.join(folder, 'parser.test.js'), "const test = require('node:test');\ntest('parses', () => { throw new Error('not yet'); });\n");
	execFileSync('git', ['init', '-q'], { cwd: folder });
	const results = await runChecks(resolved.checks, folder);
	assert.equal(results[0].passed, false);
	const git = await gitState(folder);
	const log = await client.uploadQuestFile(quest.id, 'checks.log', logText(results, git));
	const record = evidence(results, git, log.resources[0].id);
	const recall = quest.stages[0].recall[0];
	await client.questAction(quest.id, 'recall_attempt', { stage: 0, recall: recall.id, text: 'A typed unit' });
	const finished = await client.questAction(quest.id, 'finish', { stage: 0, proof: record.summary, evidence: record });
	assert.equal(finished.quest.stages[0].verified, false, 'failing checks finish as unverified');
	assert.equal(finished.quest.stages[0].evidence.log, log.resources[0].id);

	// Hooks: session context, deduplicated stop notes, and the refresh nudge.
	const gitArgs = ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false'];
	execFileSync('git', ['add', '-A'], { cwd: folder });
	execFileSync('git', [...gitArgs, 'commit', '-qm', 'setup'], { cwd: folder });
	await fs.appendFile(path.join(folder, 'parser.test.js'), "test('second', () => {});\n");
	const second = await client.createQuest({ assignment: 'Build a parser again' });
	await writeMarker(folder, { version: 1, questId: second.id, dashboardUrl: url, dashboardId: instance.dashboard_id });
	const start = await run(['.regalia/bridge.cjs', 'hook', 'session-start'], { cwd: path.join(folder), env: { ...env, CLAUDE_PROJECT_DIR: folder } });
	assert.equal(start.code, 0);
	assert.match(start.stdout, /Current stage 1\/1: Parse one line \[learn\]/);
	assert.match(start.stdout, /- \[ \] Parse input \(id c_[0-9a-f]{10}\)/);
	assert.match(start.stdout, /LEARN stage/);
	assert.ok(!start.stdout.includes('A classified input unit'), 'recall answers never reach the agent');
	for (let i = 0; i < 2; i++) {
		const stop = await run(['.regalia/bridge.cjs', 'hook', 'stop'], { cwd: folder, env: { ...env, CLAUDE_PROJECT_DIR: folder }, input: '{"stop_hook_active": false}' });
		assert.equal(stop.code, 0);
	}
	const notes = (await client.quest(second.id)).outputs.filter(o => o.source === 'claude-code');
	assert.equal(notes.length, 1, 'an unchanged tree is noted once');
	assert.match(notes[0].text, /^Claude Code session: .*parser\.test\.js/);
	await run(['.regalia/bridge.cjs', 'hook', 'post-tool'], { cwd: folder, env: { CLAUDE_PROJECT_DIR: folder } });
	assert.ok(await fs.stat(path.join(folder, '.regalia', '.nudge')));

	// A dashboard on a new port is found through its instance record.
	await writeMarker(folder, { version: 1, questId: second.id, dashboardUrl: 'http://127.0.0.1:9', dashboardId: instance.dashboard_id });
	const moved = await run(['.regalia/bridge.cjs', 'hook', 'session-start'], { cwd: folder, env: { ...env, CLAUDE_PROJECT_DIR: folder } });
	assert.match(moved.stdout, /Regalia quest: /);
	const unrelated = await run(['.regalia/bridge.cjs', 'hook', 'session-start'], { cwd: folder, env: { REGALIA_INSTANCE_DIR: path.join(scratch, 'empty'), CLAUDE_PROJECT_DIR: folder } });
	assert.equal(unrelated.code, 0, 'hooks never fail a session');
	assert.equal(unrelated.stdout, '');
	await writeMarker(folder, { version: 1, questId: second.id, dashboardUrl: url, dashboardId: instance.dashboard_id });

	// MCP over stdio, through the same gated routes.
	const session = mcpSession(folder, env);
	const init = await session.call('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'test', version: '1' } });
	assert.equal(init.result.serverInfo.name, 'regalia');
	session.notify('notifications/initialized');
	const tools = (await session.call('tools/list', {})).result.tools.map(tool => tool.name);
	assert.deepEqual(tools, ['current_quest', 'tick_checkpoint', 'add_note', 'vault_search', 'read_vault_note']);
	const current = await session.call('tools/call', { name: 'current_quest', arguments: {} });
	assert.match(current.result.content[0].text, /Parse one line/);
	const checkpoint = (await client.quest(second.id)).stages[0].checkpoints[0].id;
	const ticked = await session.call('tools/call', { name: 'tick_checkpoint', arguments: { checkpoint_id: checkpoint } });
	assert.match(ticked.result.content[0].text, /- \[x\] Parse input/);
	assert.equal((await client.quest(second.id)).stages[0].checkpoints[0].done, true);
	const bad = await session.call('tools/call', { name: 'tick_checkpoint', arguments: { checkpoint_id: 'c_0000000000' } });
	assert.equal(bad.result.isError, true);
	await session.call('tools/call', { name: 'add_note', arguments: { text: 'Chose recursive descent' } });
	assert.ok((await client.quest(second.id)).outputs.some(o => o.text === 'Chose recursive descent'));
	await fs.writeFile(path.join(scratch, 'parsing-notes.md'), '---\ndate: 2026-11-18\n---\n# Parsing notes\nUse precedence climbing.\n');
	const search = await session.call('tools/call', { name: 'vault_search', arguments: { query: 'parsing-notes' } });
	assert.match(search.result.content[0].text, /parsing-notes\.md/);
	const read = await session.call('tools/call', { name: 'read_vault_note', arguments: { path: 'parsing-notes.md' } });
	assert.match(read.result.content[0].text, /precedence climbing/);
	const unknown = await session.call('nope/method', {});
	assert.equal(unknown.error.code, -32601);
	const [code] = await session.close();
	assert.equal(code, 0, 'the server exits when its client closes stdin');

	// A plain project (no quest) still reaches the vault, but not quest tools.
	const plain = path.join(scratch, 'plain');
	await fs.mkdir(path.join(plain, '.regalia'), { recursive: true });
	await fs.copyFile(bridgeSource, path.join(plain, '.regalia', 'bridge.cjs'));
	const plainSession = mcpSession(plain, { ...env, CLAUDE_PROJECT_DIR: plain });
	await plainSession.call('initialize', { protocolVersion: '2025-06-18' });
	const plainSearch = await plainSession.call('tools/call', { name: 'vault_search', arguments: { query: 'parsing-notes' } });
	assert.match(plainSearch.result.content[0].text, /parsing-notes\.md/);
	const plainQuest = await plainSession.call('tools/call', { name: 'current_quest', arguments: {} });
	assert.equal(plainQuest.result.isError, true);
	assert.match(plainQuest.result.content[0].text, /not linked/);
	await plainSession.close();
});
