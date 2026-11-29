'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const { DashboardClient, dashboardUrl } = require('./api');
const executeFile = promisify(execFile);

function registryDirectory() {
	if (process.env.REGALIA_INSTANCE_DIR) { return process.env.REGALIA_INSTANCE_DIR; }
	if (process.platform === 'win32') { return path.join(process.env.APPDATA || path.join(os.homedir(), 'AppData/Roaming'), 'Regalia/instances'); }
	if (process.platform === 'darwin') { return path.join(os.homedir(), 'Library/Application Support/Regalia/instances'); }
	return path.join(process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local/share'), 'regalia/instances');
}

function localAddress(value) {
	try {
		const url = new URL(dashboardUrl(value));
		return ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) && url.protocol === 'http:';
	} catch { return false; }
}

async function probe(url, expected, fetcher = fetch) {
	const client = new DashboardClient(url, fetcher, 1500);
	try {
		const info = await client.instance();
		if (info.app !== 'regalia' || info.protocol !== 1 || !/^[a-f0-9]{24}$/.test(info.dashboard_id) ||
			typeof info.vault_root !== 'string' || !/^[a-f0-9]{32}$/.test(info.instance_id) ||
			(expected?.instance_id && expected.instance_id !== info.instance_id)) { return null; }
		return { ...info, url: client.url, started: expected?.started || 0 };
	} catch {
		if (expected?.instance_id) { return null; }
		try {
			const [settings, quests] = await Promise.all([client.settings(), client.quests()]);
			if (typeof settings.vault_root !== 'string' || !Array.isArray(quests.quests)) { return null; }
			return { app: 'regalia', url: client.url, vault_root: settings.vault_root, legacy: true, started: 0 };
		} catch { return null; }
	}
}

async function legacyWindowsAddresses() {
	if (process.platform !== 'win32') { return []; }
	try {
		const [tasks, network] = await Promise.all([
			executeFile('tasklist.exe', ['/FI', 'IMAGENAME eq Regalia.exe', '/FO', 'CSV', '/NH'], { windowsHide: true, timeout: 3000 }),
			executeFile('netstat.exe', ['-ano', '-p', 'tcp'], { windowsHide: true, timeout: 3000 })
		]);
		const pids = new Set([...tasks.stdout.matchAll(/^"Regalia\.exe","(\d+)"/gmi)].map(match => match[1]));
		return network.stdout.split(/\r?\n/).flatMap(line => {
			const fields = line.trim().split(/\s+/);
			const address = fields[1]?.match(/^(?:127\.0\.0\.1|0\.0\.0\.0):(\d+)$/);
			return address && fields[3] === 'LISTENING' && pids.has(fields[4]) ? [`http://127.0.0.1:${address[1]}`] : [];
		});
	} catch { return []; }
}

async function discover({ configured = 'http://127.0.0.1:5000', directory = registryDirectory(), fetcher = fetch, legacy = true } = {}) {
	const candidates = new Map();
	try {
		const records = await Promise.all((await fs.readdir(directory)).filter(name => /^[a-f0-9]{32}\.json$/.test(name)).map(async name => {
			try { return { name, stat: await fs.lstat(path.join(directory, name)) }; }
			catch { return null; }
		}));
		for (const { name, stat } of records.filter(Boolean).sort((a, b) => b.stat.mtimeMs - a.stat.mtimeMs).slice(0, 30)) {
			try {
				const file = path.join(directory, name);
				if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 8192) { continue; }
				const record = JSON.parse(await fs.readFile(file, 'utf8'));
				if (record?.app === 'regalia' && record.protocol === 1 && /^[a-f0-9]{32}$/.test(record.instance_id) && localAddress(record.url)) {
					const url = dashboardUrl(record.url);
					if (!candidates.has(url) || Number(record.started) > Number(candidates.get(url).started)) { candidates.set(url, record); }
				}
			} catch { /* A dashboard can close during discovery. */ }
		}
	} catch { /* No dashboard has advertised an address yet. */ }
	for (const url of [configured, 'http://127.0.0.1:5000', ...(legacy ? await legacyWindowsAddresses() : [])]) {
		if (localAddress(url) && !candidates.has(dashboardUrl(url))) { candidates.set(dashboardUrl(url), null); }
	}
	const found = await Promise.all([...candidates].map(([url, record]) => probe(url, record, fetcher)));
	return found.filter(Boolean).sort((left, right) => right.started - left.started);
}

function sameDashboard(left, right) {
	if (!left || !right) { return false; }
	if (left.dashboard_id && right.dashboard_id) { return left.dashboard_id === right.dashboard_id; }
	// Older dashboards advertise only their vault path. Normalize Windows paths
	// without changing the case sensitivity of POSIX paths.
	const root = value => typeof value === 'string' && (/^(?:[a-z]:[\\/]|\\\\)/i.test(value) ? value.replace(/\\/g, '/').toLowerCase() : value);
	return Boolean(left.vault_root && root(left.vault_root) === root(right.vault_root));
}

function selectDashboard(found, configured, previous) {
	const matches = previous ? found.filter(info => sameDashboard(info, previous)) : found;
	return matches.find(info => info.url === configured) || (matches.length === 1 ? matches[0] : undefined);
}

module.exports = { discover, probe, localAddress, registryDirectory, sameDashboard, selectDashboard };
