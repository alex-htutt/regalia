'use strict';

// Quest-linked run configuration: .regalia/checks.json. Pure functions; the
// runner and the editor wiring live elsewhere.
//
// { "version": 1,
//   "checks":  [{ "id", "name", "cmd": "…" | { "win32", "default" }, "pass": "regex", "timeout": s }],
//   "default": ["check ids for stages without a row"],
//   "stages":  [{ "index": 0, "title": "stage title when written", "checks": [ids], "open": [paths] }] }

const path = require('node:path');
const crypto = require('node:crypto');

const ID = /^[a-z0-9][a-z0-9-]{0,31}$/;
const MAX_CHECKS = 6;
const MAX_OPEN = 6;
const MAX_BYTES = 32 * 1024;
const RESERVED = new Set(['.git', '.regalia', '.claude', '.vscode', 'node_modules', '.venv']);

function cleanCommand(raw) {
	if (typeof raw === 'string') {
		const cmd = raw.trim();
		return cmd && cmd.length <= 300 && !/[\r\n]/.test(cmd) ? cmd : null;
	}
	if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
		const out = {};
		for (const key of ['win32', 'default']) {
			if (raw[key] === undefined) { continue; }
			const cmd = cleanCommand(raw[key]);
			if (!cmd) { return null; }
			out[key] = cmd;
		}
		return out.default ? out : null;
	}
	return null;
}

function cleanCheck(raw) {
	if (!raw || typeof raw !== 'object') { return null; }
	const id = String(raw.id || '').trim().toLowerCase();
	const cmd = cleanCommand(raw.cmd);
	if (!ID.test(id) || !cmd) { return null; }
	let pass = typeof raw.pass === 'string' ? raw.pass.slice(0, 200) : '';
	try { new RegExp(pass); } catch { pass = ''; }
	const timeout = Math.max(5, Math.min(Number.parseInt(raw.timeout, 10) || 120, 900));
	return { id, name: String(raw.name || id).replace(/\s+/g, ' ').trim().slice(0, 60) || id, cmd, pass, timeout };
}

/** A relative project path, or '' when it escapes or names a tool folder. */
function relativePath(raw) {
	const value = String(raw || '').trim().replace(/\\/g, '/');
	if (!value || value.length > 120 || value.startsWith('/') || /^[A-Za-z]:/.test(value)) { return ''; }
	const parts = value.replace(/\/+$/, '').split('/');
	if (parts.some(part => !part || part === '.' || part === '..' || RESERVED.has(part.toLowerCase()) || !/^[A-Za-z0-9_][A-Za-z0-9._-]*$/.test(part))) { return ''; }
	return parts.join('/');
}

/** The absolute path for a relative one, guaranteed to stay inside root. */
function confine(root, relative) {
	const clean = relativePath(relative);
	if (!clean) { throw new Error(`Unsafe project path: ${relative}`); }
	const base = path.resolve(root);
	const target = path.resolve(base, clean);
	const rel = path.relative(base, target);
	if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) { throw new Error(`Path escapes the project: ${relative}`); }
	return target;
}

function parseChecks(text) {
	if (typeof text !== 'string' || text.length > MAX_BYTES) { throw new Error('checks.json must be a small JSON file.'); }
	let raw;
	try { raw = JSON.parse(text); } catch { throw new Error('checks.json is not valid JSON.'); }
	if (!raw || raw.version !== 1) { throw new Error('Unsupported .regalia/checks.json format.'); }
	const checks = [];
	for (const item of Array.isArray(raw.checks) ? raw.checks : []) {
		const check = cleanCheck(item);
		if (check && !checks.some(c => c.id === check.id)) { checks.push(check); }
		if (checks.length >= MAX_CHECKS) { break; }
	}
	const known = new Set(checks.map(c => c.id));
	const ids = list => [...new Set((Array.isArray(list) ? list : []).filter(id => known.has(id)))].slice(0, MAX_CHECKS);
	const stages = (Array.isArray(raw.stages) ? raw.stages : []).slice(0, 8).flatMap(row => {
		const index = Number.parseInt(row?.index, 10);
		if (!Number.isInteger(index) || index < 0 || index > 7) { return []; }
		return [{
			index, title: String(row.title || '').slice(0, 160), checks: ids(row.checks),
			open: [...new Set((Array.isArray(row.open) ? row.open : []).map(relativePath).filter(Boolean))].slice(0, MAX_OPEN)
		}];
	});
	return { version: 1, checks, default: ids(raw.default), stages };
}

const normalTitle = title => String(title || '').toLowerCase().replace(/\s+/g, ' ').trim();

/**
 * What to run and open for one stage. A row written for a different stage
 * title (the quest was re-planned) is reported stale and not used.
 */
function resolveStage(config, index, title) {
	const row = config.stages.find(item => item.index === index);
	const stale = Boolean(row && row.title && normalTitle(row.title) !== normalTitle(title));
	const usable = row && !stale ? row : null;
	const ids = usable && usable.checks.length ? usable.checks : config.default;
	return {
		checks: ids.map(id => config.checks.find(c => c.id === id)).filter(Boolean),
		open: usable ? usable.open : [],
		stale
	};
}

function commandFor(cmd, platform = process.platform) {
	if (typeof cmd === 'string') { return cmd; }
	return (platform === 'win32' && cmd.win32) || cmd.default;
}

const hashText = text => crypto.createHash('sha256').update(String(text)).digest('hex');

/** Build checks.json from a quest's server-side setup block and its stages. */
function checksFromSetup(setup, stages, stackChecks = []) {
	const checks = [];
	for (const item of [...(setup?.checks || []), ...stackChecks]) {
		const check = cleanCheck(item);
		if (check && !checks.some(c => c.id === check.id)) { checks.push(check); }
	}
	const limited = checks.slice(0, MAX_CHECKS);
	const known = new Set(limited.map(c => c.id));
	const stackDefault = stackChecks.map(c => c.id).filter(id => known.has(id)).slice(0, 1);
	return {
		version: 1,
		checks: limited,
		default: stackDefault.length ? stackDefault : limited.slice(0, 1).map(c => c.id),
		stages: (stages || []).slice(0, 8).map((stage, index) => ({
			index, title: String(stage.title || ''),
			checks: (setup?.stages?.[index]?.checks || []).filter(id => known.has(id)),
			open: (setup?.stages?.[index]?.open || []).map(relativePath).filter(Boolean)
		}))
	};
}

module.exports = { parseChecks, resolveStage, commandFor, confine, relativePath, hashText, cleanCheck, cleanCommand, checksFromSetup };
