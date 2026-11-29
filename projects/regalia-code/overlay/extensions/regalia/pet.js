'use strict';

// Open VSX only carries the "universal" builds of Microsoft's Python
// extensions, which leave out pet (Python Environment Tools, MIT), the native
// locator they spawn to find interpreters. Without it environment discovery
// fails and the notebook kernel picker is empty. At startup Regalia Code copies
// pet into any installed Python extension that lacks it, from a platform build
// of the same extensions already installed for VS Code or Cursor.

const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { execFile } = require('node:child_process');

const NEEDS_PET = ['ms-python.python', 'ms-python.vscode-python-envs'];
const BINARY = process.platform === 'win32' ? 'pet.exe' : 'pet';

function petPath(extensionPath, binary = BINARY) {
	return path.join(extensionPath, 'python-env-tools', 'bin', binary);
}

async function exists(file) { try { await fs.access(file); return true; } catch { return false; } }

/** "ms-python.vscode-python-envs-1.44.0-win32-x64" → { id, version: [1,44,0] }, or null. */
function parseFolder(name) {
	const match = /^([a-z0-9-]+\.[a-z0-9-]+)-(\d+)\.(\d+)\.(\d+)(?:-.+)?$/i.exec(name);
	return match ? { id: match[1].toLowerCase(), version: match.slice(2, 5).map(Number) } : null;
}

function compareVersions(a, b) {
	for (let i = 0; i < 3; i++) { if (a[i] !== b[i]) { return a[i] - b[i]; } }
	return 0;
}

/**
 * pet binaries in other editors' extension folders, best first: a copy from
 * the same extension and version, then the same extension, then any, newest
 * first within each group.
 */
async function findSources(roots, want = { id: '', version: [0, 0, 0] }, binary = BINARY) {
	const found = [];
	for (const root of roots) {
		let names = [];
		try { names = await fs.readdir(root); } catch { continue; }
		for (const name of names) {
			const info = parseFolder(name);
			if (!info || !NEEDS_PET.includes(info.id)) { continue; }
			const file = petPath(path.join(root, name), binary);
			if (await exists(file)) { found.push({ ...info, file }); }
		}
	}
	const rank = s => (s.id === want.id ? 2 : 0) + (s.id === want.id && compareVersions(s.version, want.version) === 0 ? 1 : 0);
	return found.sort((a, b) => rank(b) - rank(a) || compareVersions(b.version, a.version));
}

/** Windows: true only for a valid Microsoft Authenticode signature. Elsewhere there is no equivalent check. */
function signedByMicrosoft(file) {
	if (process.platform !== 'win32') { return Promise.resolve(true); }
	const script = `$s = Get-AuthenticodeSignature -LiteralPath '${file.replace(/'/g, "''")}'; if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match 'O=Microsoft Corporation') { 'ok' }`;
	return new Promise(resolve => execFile('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], { windowsHide: true, timeout: 20000 },
		(error, stdout) => resolve(!error && String(stdout).trim() === 'ok')));
}

/**
 * Put pet in place for every installed extension in `extensions` (objects with
 * `id` and `extensionPath`) that lacks it. Returns { installed, missing }.
 */
async function ensurePet(extensions, { roots = defaultRoots(), verify = signedByMicrosoft, binary = BINARY } = {}) {
	const installed = [];
	const missing = [];
	for (const extension of extensions) {
		if (!NEEDS_PET.includes(String(extension.id).toLowerCase())) { continue; }
		const target = petPath(extension.extensionPath, binary);
		if (await exists(target)) { continue; }
		const want = parseFolder(path.basename(extension.extensionPath)) || { id: extension.id.toLowerCase(), version: [0, 0, 0] };
		let placed = false;
		for (const source of await findSources(roots, want, binary)) {
			if (!(await verify(source.file))) { continue; }
			await fs.mkdir(path.dirname(target), { recursive: true });
			await fs.copyFile(source.file, target);
			if (process.platform !== 'win32') { await fs.chmod(target, 0o755); }
			const notices = path.join(path.dirname(path.dirname(source.file)), 'ThirdPartyNotices.txt');
			await fs.copyFile(notices, path.join(path.dirname(path.dirname(target)), 'ThirdPartyNotices.txt')).catch(() => {});
			installed.push({ id: extension.id, from: source.file });
			placed = true;
			break;
		}
		if (!placed) { missing.push(extension.id); }
	}
	return { installed, missing };
}

function defaultRoots() {
	return ['.vscode', '.cursor', '.vscode-insiders', '.windsurf'].map(dir => path.join(os.homedir(), dir, 'extensions'));
}

module.exports = { ensurePet, findSources, parseFolder, petPath, signedByMicrosoft, NEEDS_PET, BINARY };
