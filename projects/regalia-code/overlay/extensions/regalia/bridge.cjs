#!/usr/bin/env node
'use strict';

// Regalia bridge for Claude Code (copied into a project as .regalia/bridge.cjs).
//
//   node .regalia/bridge.cjs hook session-start   print the quest's current stage (added as context)
//   node .regalia/bridge.cjs hook stop            record the session's diff stat as a quest note
//   node .regalia/bridge.cjs hook post-tool       touch .regalia/.nudge so Regalia Code refreshes now
//   node .regalia/bridge.cjs mcp                  stdio MCP server: current_quest, tick_checkpoint,
//                                                 add_note, vault_search, read_vault_note
//
// Self-contained (Node 18+, no dependencies). Every call goes through the
// dashboard's public HTTP routes, so the server's XP rules, recall redaction and
// learning gates apply exactly as they do in the editor. Hooks never fail the
// session: any error exits 0 silently.

const fs = require('node:fs');
const fsp = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');

const QUEST_ID = /^q_[0-9a-f]{32}$/;

function projectRoot(start = process.env.CLAUDE_PROJECT_DIR || process.cwd()) {
	let dir = path.resolve(start);
	for (let i = 0; i < 8; i++) {
		if (fs.existsSync(path.join(dir, '.regalia', 'quest.json'))) { return dir; }
		const parent = path.dirname(dir);
		if (parent === dir) { break; }
		dir = parent;
	}
	return null;
}

function readMarker(root) {
	const file = path.join(root, '.regalia', 'quest.json');
	const stat = fs.lstatSync(file);
	if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 8192) { throw new Error('Bad quest marker.'); }
	const marker = JSON.parse(fs.readFileSync(file, 'utf8'));
	if (marker?.version !== 1 || !QUEST_ID.test(marker.questId)) { throw new Error('Unsupported quest marker.'); }
	const url = new URL(marker.dashboardUrl);
	if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) { throw new Error('Bad dashboard URL.'); }
	return { ...marker, dashboardUrl: url.href.replace(/\/+$/, '') };
}

function registryDirectory() {
	if (process.env.REGALIA_INSTANCE_DIR) { return process.env.REGALIA_INSTANCE_DIR; }
	if (process.platform === 'win32') { return path.join(process.env.APPDATA || path.join(os.homedir(), 'AppData/Roaming'), 'Regalia/instances'); }
	if (process.platform === 'darwin') { return path.join(os.homedir(), 'Library/Application Support/Regalia/instances'); }
	return path.join(process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local/share'), 'regalia/instances');
}

async function request(base, route, data, timeout = 8000) {
	const response = await fetch(`${base}${route}`, {
		method: data === undefined ? 'GET' : 'POST',
		headers: { Accept: 'application/json', ...(data === undefined ? {} : { 'Content-Type': 'application/json' }) },
		body: data === undefined ? undefined : JSON.stringify(data),
		redirect: 'error',
		signal: AbortSignal.timeout(timeout)
	});
	const type = response.headers.get('content-type') || '';
	if (!type.includes('application/json')) {
		if (!response.ok) { throw new Error(`Dashboard returned HTTP ${response.status}.`); }
		return { text: (await response.text()).slice(0, 60000) };
	}
	const body = await response.json();
	if (!response.ok || body.error) { throw new Error(String(body.error || `HTTP ${response.status}`).slice(0, 400)); }
	return body;
}

const isLocal = value => { try { const u = new URL(value); return u.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname); } catch { return false; } };

/** The dashboard that owns this quest: the marker's address, or the same vault on a new port. */
async function connect(marker) {
	const matches = info => info?.app === 'regalia' && (!marker.dashboardId || info.dashboard_id === marker.dashboardId);
	try { if (matches(await request(marker.dashboardUrl, '/api/editor/instance', undefined, 2500))) { return marker.dashboardUrl; } } catch { /* moved or down */ }
	if (!marker.dashboardId || !isLocal(marker.dashboardUrl)) { throw new Error('Regalia dashboard is not reachable. Start it, then retry.'); }
	const dir = registryDirectory();
	let names = [];
	try { names = fs.readdirSync(dir).filter(name => /^[a-f0-9]{32}\.json$/.test(name)); } catch { /* none */ }
	const records = names.map(name => { try { return JSON.parse(fs.readFileSync(path.join(dir, name), 'utf8')); } catch { return null; } })
		.filter(r => r?.app === 'regalia' && r.dashboard_id === marker.dashboardId && isLocal(r.url))
		.sort((a, b) => Number(b.started) - Number(a.started));
	for (const record of records.slice(0, 10)) {
		const url = new URL(record.url).href.replace(/\/+$/, '');
		try { if (matches(await request(url, '/api/editor/instance', undefined, 2500))) { return url; } } catch { /* stale record */ }
	}
	throw new Error('Regalia dashboard for this vault is not running. Start it, then retry.');
}

function describeQuest(quest) {
	const stages = quest.stages || [];
	const index = Number.isInteger(quest.active_stage) ? quest.active_stage : 0;
	const stage = stages[index];
	const lines = [`Regalia quest: ${quest.title} (${quest.status}, ${quest.xp || 0} XP)`];
	if (quest.summary) { lines.push(`Deliverable: ${quest.summary}`); }
	if (!stage) { lines.push('No stages yet: the plan is still being forged.'); return lines.join('\n'); }
	lines.push(`Current stage ${index + 1}/${stages.length}: ${stage.title} [${stage.kind || 'do'}]${stage.cleared ? ' (cleared)' : ''}`);
	if (stage.done_when) { lines.push(`Done when: ${stage.done_when}`); }
	for (const c of stage.checkpoints || []) { lines.push(`- [${c.done ? 'x' : ' '}] ${c.text} (id ${c.id})`); }
	if (stage.kind === 'learn') {
		lines.push('This is a LEARN stage: the user must be able to do this without help later. Coach and ask for attempts; do not write the solution.');
	}
	const later = stages.slice(index + 1).filter(s => !s.cleared).map(s => s.title);
	if (later.length) { lines.push(`Later stages: ${later.join(' → ')}`); }
	return lines.join('\n');
}

async function loadQuest() {
	const root = projectRoot();
	if (!root) { throw new Error('This folder is not linked to a Regalia quest (.regalia/quest.json).'); }
	const marker = readMarker(root);
	const url = await connect(marker);
	return { root, marker, url, quest: await request(url, `/api/quests/${marker.questId}`) };
}

function gitText(root, args) {
	try { return execFileSync('git', args, { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true, timeout: 5000 }).trim(); }
	catch { return ''; }
}

function sessionSummary(root) {
	const stat = gitText(root, ['diff', '--shortstat', 'HEAD']) || gitText(root, ['diff', '--shortstat']);
	const changed = gitText(root, ['status', '--porcelain']).split(/\r?\n/).filter(Boolean)
		.map(line => line.slice(3).trim()).filter(file => !file.startsWith('.regalia/'));
	if (!changed.length) { return ''; }
	const files = changed.slice(0, 6).join(', ') + (changed.length > 6 ? `, +${changed.length - 6} more` : '');
	return `Claude Code session: ${stat || `${changed.length} files changed`} (${files})`.slice(0, 300);
}

async function readStdin() {
	if (process.stdin.isTTY) { return ''; }
	let text = '';
	for await (const chunk of process.stdin) { text += chunk; if (text.length > 1e6) { break; } }
	return text;
}

async function hook(mode) {
	if (mode === 'post-tool') {
		const root = projectRoot();
		if (root) { await fsp.writeFile(path.join(root, '.regalia', '.nudge'), String(Date.now())); }
		return;
	}
	if (mode === 'session-start') {
		const { quest } = await loadQuest();
		process.stdout.write(`${describeQuest(quest)}\nUse the regalia MCP tools for live quest state; checkpoints and stage finishes stay the user's call unless they ask.\n`);
		return;
	}
	if (mode === 'stop') {
		const input = await readStdin();
		try { if (JSON.parse(input || '{}').stop_hook_active) { return; } } catch { /* not JSON */ }
		const root = projectRoot();
		if (!root) { return; }
		const summary = sessionSummary(root);
		if (!summary) { return; }
		const seen = path.join(root, '.regalia', '.last-stop');
		const digest = crypto.createHash('sha256').update(summary).digest('hex');
		try { if (fs.readFileSync(seen, 'utf8').trim() === digest) { return; } } catch { /* first stop */ }
		const marker = readMarker(root);
		const url = await connect(marker);
		await request(url, `/api/quests/${marker.questId}/act`, { action: 'note', text: summary, source: 'claude-code' });
		fs.writeFileSync(seen, digest);
	}
}

// ── MCP (stdio, newline-delimited JSON-RPC 2.0) ───────────────────────────────

const TOOLS = [
	{ name: 'current_quest', description: "The linked Regalia quest: current stage, its checkpoints (with ids), done-when criterion and later stages.", inputSchema: { type: 'object', properties: {} } },
	{ name: 'tick_checkpoint', description: "Mark a checkpoint of the current stage done (or not done). Only when the user asks or has clearly completed it. Use ids from current_quest.", inputSchema: { type: 'object', properties: { checkpoint_id: { type: 'string' }, done: { type: 'boolean', default: true } }, required: ['checkpoint_id'] } },
	{ name: 'add_note', description: 'Record a short note on the quest (a decision, a fix, a result). No XP.', inputSchema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] } },
	{ name: 'vault_search', description: "Find notes in the user's Regalia vault by name or path (course notes, lecture notes, project context).", inputSchema: { type: 'object', properties: { query: { type: 'string' } }, required: ['query'] } },
	{ name: 'read_vault_note', description: 'Read a vault file by the relative path vault_search returned.', inputSchema: { type: 'object', properties: { path: { type: 'string' } }, required: ['path'] } }
];

/** Any running local dashboard (newest first): vault tools work in projects without a quest. */
async function anyDashboard() {
	const root = projectRoot();
	if (root) { return connect(readMarker(root)); }
	const dir = registryDirectory();
	let records = [];
	try {
		records = fs.readdirSync(dir).filter(name => /^[a-f0-9]{32}\.json$/.test(name))
			.map(name => { try { return JSON.parse(fs.readFileSync(path.join(dir, name), 'utf8')); } catch { return null; } })
			.filter(r => r?.app === 'regalia' && isLocal(r.url)).sort((a, b) => Number(b.started) - Number(a.started));
	} catch { /* no registry */ }
	for (const record of records.slice(0, 10)) {
		const url = new URL(record.url).href.replace(/\/+$/, '');
		try { if ((await request(url, '/api/editor/instance', undefined, 2500)).app === 'regalia') { return url; } } catch { /* stale */ }
	}
	throw new Error('No running Regalia dashboard found. Start it, then retry.');
}

async function callTool(name, args = {}) {
	if (name === 'vault_search' || name === 'read_vault_note') { return vaultTool(name, args, await anyDashboard()); }
	const { marker, url, quest } = await loadQuest();
	if (name === 'current_quest') { return describeQuest(quest); }
	if (name === 'tick_checkpoint') {
		const stage = Number.isInteger(quest.active_stage) ? quest.active_stage : 0;
		const result = await request(url, `/api/quests/${marker.questId}/act`, { action: 'check', stage, checkpoint: String(args.checkpoint_id || ''), done: args.done !== false });
		return `Checkpoint updated.\n\n${describeQuest(result.quest)}`;
	}
	if (name === 'add_note') {
		await request(url, `/api/quests/${marker.questId}/act`, { action: 'note', text: String(args.text || ''), source: 'claude-code' });
		return 'Note recorded on the quest.';
	}
	throw new Error(`Unknown tool ${name}`);
}

async function vaultTool(name, args, url) {
	if (name === 'vault_search') {
		const found = await request(url, `/api/vault-search?q=${encodeURIComponent(String(args.query || ''))}`);
		const byId = new Map((found.nodes || []).map(n => [n.id, n]));
		const hits = (found.matches || []).map(id => byId.get(id)).filter(Boolean).map(n => `${n.kind === 'folder' ? '[folder] ' : ''}${n.path}`);
		return hits.length ? `${hits.join('\n')}${found.total > hits.length ? `\n(+${found.total - hits.length} more)` : ''}` : 'No matches.';
	}
	const result = await request(url, `/api/vault-preview?path=${encodeURIComponent(String(args.path || ''))}`);
	return result.text ?? JSON.stringify(result);
}

function mcp() {
	const send = message => process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', ...message })}\n`);
	let buffer = '';
	const inflight = new Set();
	process.stdin.setEncoding('utf8');
	process.stdin.on('data', chunk => {
		buffer += chunk;
		let newline;
		while ((newline = buffer.indexOf('\n')) >= 0) {
			const line = buffer.slice(0, newline).trim();
			buffer = buffer.slice(newline + 1);
			if (line) {
				const job = handle(line).catch(error => process.stderr.write(`${error.stack}\n`));
				inflight.add(job);
				job.finally(() => inflight.delete(job));
			}
		}
	});
	// The client closes stdin to stop the server. Answer what is in flight, then
	// exit: idle keep-alive sockets to the dashboard would otherwise hold it open.
	process.stdin.on('end', () => { Promise.allSettled([...inflight]).then(() => process.exit(0)); });
	async function handle(line) {
		let message;
		try { message = JSON.parse(line); } catch { send({ id: null, error: { code: -32700, message: 'Parse error' } }); return; }
		const { id, method, params } = message;
		if (id === undefined) { return; }   // notifications (initialized, cancelled)
		if (method === 'initialize') {
			send({ id, result: { protocolVersion: params?.protocolVersion || '2025-06-18', capabilities: { tools: {} }, serverInfo: { name: 'regalia', version: '0.2.0' } } });
		} else if (method === 'ping') {
			send({ id, result: {} });
		} else if (method === 'tools/list') {
			send({ id, result: { tools: TOOLS } });
		} else if (method === 'tools/call') {
			try { send({ id, result: { content: [{ type: 'text', text: String(await callTool(params?.name, params?.arguments)) }] } }); }
			catch (error) { send({ id, result: { content: [{ type: 'text', text: error.message }], isError: true } }); }
		} else {
			send({ id, error: { code: -32601, message: `Method not found: ${method}` } });
		}
	}
}

if (require.main === module) {
	const [mode, sub] = process.argv.slice(2);
	if (mode === 'mcp') { mcp(); }
	else if (mode === 'hook') { hook(sub).catch(() => {}).finally(() => { process.exitCode = 0; }); }
	else { process.stderr.write('usage: bridge.cjs mcp | hook <session-start|stop|post-tool>\n'); process.exitCode = 2; }
}

module.exports = { projectRoot, readMarker, describeQuest, sessionSummary, connect, callTool, TOOLS };
