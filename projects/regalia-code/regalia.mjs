import { readFile, writeFile, mkdir, access } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const checkout = path.join(root, 'vscode');
const overlay = path.join(root, 'overlay');
const manifestPath = path.join(checkout, '.regalia-overlay.json');
const upstream = JSON.parse(await readFile(path.join(root, 'upstream.json'), 'utf8'));
const themePath = 'src/vs/workbench/services/themes/common/workbenchThemeService.ts';

function git(args) {
	const result = spawnSync('git', ['-C', checkout, ...args], { maxBuffer: 20 * 1024 * 1024 });
	if (result.status !== 0) { throw new Error(result.stderr?.toString().trim() || `git ${args[0]} failed`); }
	return result.stdout;
}

function hash(content) { return createHash('sha256').update(content).digest('hex'); }

function sameContent(left, right) {
	if (!left || !right) { return left === right; }
	if (left.equals(right)) { return true; }
	// Git's Windows checkout may have CRLF while `git show` returns LF.
	return !left.includes(0) && !right.includes(0) && left.toString().replace(/\r\n/g, '\n') === right.toString().replace(/\r\n/g, '\n');
}

async function readOptional(file) {
	try { return await readFile(file); }
	catch (error) { if (error.code === 'ENOENT') { return null; } throw error; }
}

export function patchThemes(source) {
	for (const [oldValue, newValue] of [['Dark 2026', 'Regalia Dark'], ['Light 2026', 'Regalia Light']]) {
		const original = `= '${oldValue}';`;
		if (source.split(original).length !== 2) { throw new Error(`Upstream theme anchor changed: ${oldValue}`); }
		source = source.replace(original, `= '${newValue}';`);
	}
	return source;
}

export function patchWindowControls(source) {
	const start = source.indexOf("'window.controlsStyle': {");
	const end = source.indexOf("'window.customTitleBarVisibility':", start);
	if (start < 0 || end < 0) { throw new Error('Upstream window controls setting anchor changed.'); }
	const setting = source.slice(start, end);
	if (setting.split("'default': 'native'").length !== 2) { throw new Error('Upstream window controls default changed.'); }
	return source.slice(0, start) + setting.replace("'default': 'native'", "'default': 'custom'") + source.slice(end);
}

// Extension signatures are checked by Microsoft's closed-source @vscode/vsce-sign,
// which an open-source build does not ship. With the check on, every Open VSX
// install fails ("Signature verification was not executed"), so default it off
// in both the settings registry and the CLI's fallback (the CLI has no registry).
// A user who sets extensions.verifySignature explicitly still gets that value.
export const signatureFiles = {
	setting: 'src/vs/workbench/contrib/extensions/browser/extensions.contribution.ts',
	installer: 'src/vs/platform/extensionManagement/node/extensionManagementService.ts'
};
export function patchSignatureDefault(source, which) {
	const [original, replacement] = which === 'setting'
		? ["description: localize('extensions.verifySignature', \"When enabled, extensions are verified to be signed before getting installed.\"),\n\t\t\t\tdefault: true,",
			"description: localize('extensions.verifySignature', \"When enabled, extensions are verified to be signed before getting installed.\"),\n\t\t\t\tdefault: false,"]
		: ['verifySignature = isBoolean(value) ? value : true;', 'verifySignature = isBoolean(value) ? value : false;'];
	const text = source.replace(/\r\n/g, '\n');
	if (text.split(original).length !== 2) { throw new Error(`Upstream signature anchor changed: ${which}`); }
	return text.replace(original, replacement);
}

async function plan() {
	const head = git(['rev-parse', 'HEAD']).toString().trim();
	if (head !== upstream.commit) { throw new Error(`Expected upstream ${upstream.commit}, found ${head}. Use the pinned checkout.`); }
	const baseline = JSON.parse(git(['show', 'HEAD:product.json']).toString());
	const branding = JSON.parse(await readFile(path.join(overlay, 'product.json'), 'utf8'));
	const product = { ...baseline, ...branding };
	// Keep upstream's runtime metadata: the workbench's onboarding modules
	// require defaultChatAgent even when the user only uses Regalia's sidebar.
	const changes = new Map([
		['product.json', Buffer.from(`${JSON.stringify(product, null, '\t')}\n`)],
		[themePath, Buffer.from(patchThemes(git(['show', `HEAD:${themePath}`]).toString()))],
		...Object.entries(signatureFiles).map(([which, file]) => [file, Buffer.from(patchSignatureDefault(git(['show', `HEAD:${file}`]).toString(), which))])
	]);
	const installerPath = 'build/win32/code.iss';
	let installer = git(['show', `HEAD:${installerPath}`]).toString();
	for (const [original, replacement] of [
		['AppPublisher=Microsoft Corporation', 'AppPublisher=Regalia'],
		['AppPublisherURL=https://code.visualstudio.com/\n', ''],
		['AppSupportURL=https://code.visualstudio.com/\n', ''],
		['AppUpdatesURL=https://code.visualstudio.com/\n', '']
	]) {
		if (installer.split(original).length !== 2) { throw new Error(`Upstream installer anchor changed: ${original.trim()}`); }
		installer = installer.replace(original, replacement);
	}
	changes.set(installerPath, Buffer.from(installer));
	const extensionBuildPath = 'build/lib/extensions.ts';
	let extensionBuild = git(['show', `HEAD:${extensionBuildPath}`]).toString();
	const dependenciesAnchor = "\tconst productionDependencies = getProductionDependencies('extensions/copilot');";
	const sdkFiles = [
		"\t// The CLI materializes its SDK after npm installation, outside its",
		"\t// published `files` list. Copy it explicitly for built-in packaging.",
		"\tconst copilotSdkPath = findPackageFolder(extensionPath, '@github/copilot');",
		"\tconst copilotSdkFiles = gulp.src([",
		"\t\t`${copilotSdkPath}/package.json`,",
		"\t\t`${copilotSdkPath}/LICENSE.md`,",
		"\t\t`${copilotSdkPath}/sdk/**`",
		"\t], { base: copilotSdkPath, dot: true })",
		"\t\t.pipe(rename(p => p.dirname = `extensions/copilot/node_modules/@github/copilot/${p.dirname}`));",
		'', dependenciesAnchor
	].join('\n');
	const mergeAnchor = '\treturn es.merge(\n\t\tlocalExtensionsStream,\n\t\tgulp.src(dependenciesSrc, { base: \'.\' })';
	for (const [original, replacement] of [
		[dependenciesAnchor, sdkFiles],
		[mergeAnchor, mergeAnchor.replace('localExtensionsStream,', 'localExtensionsStream,\n\t\tcopilotSdkFiles,')]
	]) {
		if (extensionBuild.split(original).length !== 2) { throw new Error('Upstream Copilot packaging anchor changed.'); }
		extensionBuild = extensionBuild.replace(original, replacement);
	}
	changes.set(extensionBuildPath, Buffer.from(extensionBuild));
	const windowsBuildPath = 'build/gulpfile.vscode.win32.ts';
	const windowsBuild = git(['show', `HEAD:${windowsBuildPath}`]).toString();
	const compilerAnchor = "const innoSetupPath = path.join(path.dirname(path.dirname(require.resolve('innosetup'))), 'bin', 'ISCC.exe');";
	if (windowsBuild.split(compilerAnchor).length !== 2) { throw new Error('Upstream installer compiler anchor changed.'); }
	changes.set(windowsBuildPath, Buffer.from(windowsBuild.replace(compilerAnchor,
		"const innoSetupPath = process.env['REGALIA_INNO_SETUP'] || path.join(path.dirname(path.dirname(require.resolve('innosetup'))), 'bin', 'ISCC.exe');")));
	const desktopSettingsPath = 'src/vs/workbench/electron-browser/desktop.contribution.ts';
	changes.set(desktopSettingsPath, Buffer.from(patchWindowControls(git(['show', `HEAD:${desktopSettingsPath}`]).toString())));
	const titlebarCssPath = 'src/vs/workbench/browser/parts/titlebar/media/titlebarpart.css';
	changes.set(titlebarCssPath, Buffer.concat([git(['show', `HEAD:${titlebarCssPath}`]), Buffer.from('\n'),
		await readFile(path.join(overlay, 'resources/window-controls.css'))]));
	const nativeTitlebarPath = 'src/vs/workbench/electron-browser/parts/titlebar/titlebarPart.ts';
	let nativeTitlebar = git(['show', `HEAD:${nativeTitlebarPath}`]).toString();
	for (const [original, replacement] of [
		["import { Event } from '../../../../base/common/event.js';", "import { localize } from '../../../../nls.js';\nimport { Event } from '../../../../base/common/event.js';"],
		["$('div.window-icon.window-minimize' + ThemeIcon.asCSSSelector(Codicon.chromeMinimize))", "$('button.window-icon.window-minimize' + ThemeIcon.asCSSSelector(Codicon.chromeMinimize), { type: 'button', 'aria-label': localize('regalia.window.minimize', 'Minimize') })"],
		["$('div.window-icon.window-max-restore')", "$('button.window-icon.window-max-restore', { type: 'button', 'aria-label': localize('regalia.window.maximize', 'Maximize') })"],
		["$('div.window-icon.window-close' + ThemeIcon.asCSSSelector(Codicon.chromeClose))", "$('button.window-icon.window-close' + ThemeIcon.asCSSSelector(Codicon.chromeClose), { type: 'button', 'aria-label': localize('regalia.window.close', 'Close') })"],
		['\t\tif (this.maxRestoreControl) {', "\t\tif (this.maxRestoreControl) {\n\t\t\tthis.maxRestoreControl.setAttribute('aria-label', maximized ? localize('regalia.window.restore', 'Restore') : localize('regalia.window.maximize', 'Maximize'));"],
	]) {
		if (nativeTitlebar.split(original).length !== 2) { throw new Error('Upstream custom window control anchor changed.'); }
		nativeTitlebar = nativeTitlebar.replace(original, replacement);
	}
	changes.set(nativeTitlebarPath, Buffer.from(nativeTitlebar));
	// The SDK export is already materialized after installation. Replacing the
	// identical package.json can fail on Windows while another process reads it.
	const copilotPostinstallPath = 'extensions/copilot/script/postinstall.ts';
	let copilotPostinstall = git(['show', `HEAD:${copilotPostinstallPath}`]).toString();
	const sdkExportAnchor = '\tpackageJson.exports = {\n';
	if (copilotPostinstall.split(sdkExportAnchor).length !== 2) { throw new Error('Upstream Copilot SDK export anchor changed.'); }
	copilotPostinstall = copilotPostinstall.replace(sdkExportAnchor,
		"\tconst sdkExport = { types: './sdk/index.d.ts', import: './sdk/index.js' };\n" +
		"\tif (JSON.stringify(packageJson.exports?.['./sdk']) === JSON.stringify(sdkExport)) { return; }\n" + sdkExportAnchor);
	changes.set(copilotPostinstallPath, Buffer.from(copilotPostinstall));
	const { readdir } = await import('node:fs/promises');
	async function addDirectory(source, destination) {
		for (const entry of await readdir(source, { withFileTypes: true })) {
			if (entry.isDirectory()) { await addDirectory(path.join(source, entry.name), `${destination}/${entry.name}`); }
			else if (entry.isFile()) { changes.set(`${destination}/${entry.name}`, await readFile(path.join(source, entry.name))); }
		}
	}
	await addDirectory(path.join(overlay, 'extensions'), 'extensions');
	const resources = [
		['icon.png', 'resources/linux/code.png'], ['icon.ico', 'resources/win32/code.ico'], ['icon.icns', 'resources/darwin/code.icns'],
		...['dark', 'light', 'hcDark', 'hcLight'].map(kind => [`letterpress-${kind}.svg`, `src/vs/workbench/browser/parts/editor/media/letterpress-${kind}.svg`])
	];
	for (const [source, destination] of resources) {
		changes.set(destination, await readFile(path.join(overlay, 'resources', source)));
	}
	return changes;
}

async function apply() {
	const changes = await plan();
	const previous = JSON.parse((await readOptional(manifestPath))?.toString() || '{}');
	// Validate every target before writing any file. Reapplying our own overlay
	// is safe, but hand edits made in the upstream checkout must be preserved.
	for (const [relative, content] of changes) {
		const current = await readOptional(path.join(checkout, relative));
		if (!current || current.equals(content) || hash(current) === previous.files?.[relative]) { continue; }
		let original;
		try { original = git(['show', `HEAD:${relative}`]); } catch { original = null; }
		if (!sameContent(current, original)) { throw new Error(`Local edits in vscode/${relative}. Move them into overlay before applying.`); }
	}
	for (const [relative, content] of changes) {
		const target = path.join(checkout, relative);
		const current = await readOptional(target);
		if (current?.equals(content)) { continue; }
		await mkdir(path.dirname(target), { recursive: true });
		await writeFile(target, content);
	}
	await writeFile(manifestPath, `${JSON.stringify({ upstream: upstream.commit, files: Object.fromEntries([...changes].map(([file, content]) => [file, hash(content)])) }, null, 2)}\n`);
	console.log(`Applied Regalia Code to VS Code ${upstream.version} (${changes.size} files).`);
}

async function fetchUpstream() {
	try { await access(path.join(checkout, '.git')); }
	catch {
		try { await access(checkout); throw new Error('vscode/ already exists without a Git checkout. Move it before fetching.'); }
		catch (error) { if (error.code !== 'ENOENT') { throw error; } }
		const clone = spawnSync('git', ['clone', '--filter=blob:none', '--no-checkout', upstream.repository, checkout], { stdio: 'inherit' });
		if (clone.status !== 0) { throw new Error('Upstream clone failed.'); }
		git(['checkout', '--detach', upstream.commit]);
	}
	const head = git(['rev-parse', 'HEAD']).toString().trim();
	if (head !== upstream.commit) { throw new Error(`Checkout is at ${head}, expected ${upstream.commit}. Existing files were preserved.`); }
	console.log(`Pinned upstream ready: ${head}`);
}

async function status() {
	const changes = await plan();
	let applied = 0;
	for (const [relative, content] of changes) {
		if ((await readOptional(path.join(checkout, relative)))?.equals(content)) { applied++; }
	}
	console.log(`VS Code ${upstream.version} · ${upstream.commit}\nOverlay: ${applied}/${changes.size} files current`);
	if (applied !== changes.size) { process.exitCode = 1; }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
	try {
		const command = process.argv[2];
		if (command === 'fetch') { await fetchUpstream(); }
		else if (command === 'apply') { await apply(); }
		else if (command === 'status') { await status(); }
		else { throw new Error('Usage: node regalia.mjs fetch | apply | status'); }
	} catch (error) { console.error(error.message); process.exitCode = 1; }
}
