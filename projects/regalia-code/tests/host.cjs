// Run by VS Code's --extensionTestsPath, in a disposable editor profile.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const vscode = require('vscode');
const { DashboardClient } = require('../overlay/extensions/regalia/api');

async function waitFor(predicate) {
	for (let attempt = 0; attempt < 100; attempt++) {
		if (predicate()) { return; }
		await new Promise(resolve => setTimeout(resolve, 100));
	}
	throw new Error('Editor state did not settle.');
}

exports.run = async () => {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-host-'));
	const python = process.env.REGALIA_TEST_PYTHON || (process.platform === 'win32' ? 'py' : 'python3');
	const server = spawn(python, [...(python === 'py' ? ['-3'] : []), path.join(__dirname, 'dashboard_fixture.py'), scratch], { stdio: ['ignore', 'pipe', 'pipe'] });
	let stderr = '';
	server.stderr.on('data', chunk => { stderr += chunk; });
	const exited = once(server, 'exit');
	const packaged = process.env.REGALIA_TEST_PACKAGED === '1';
	const report = path.join(__dirname, packaged ? '../.build/packaged-host-results.json' : '../.build/host-results.json');
	try {
		if (process.env.REGALIA_TEST_SOURCE === '1' || packaged) {
			assert.match(vscode.env.appName, /Regalia Code/);
			assert.equal(vscode.workspace.getConfiguration('workbench').get('colorTheme'), 'Regalia Dark');
		}
		if (packaged) {
			assert.equal(vscode.env.appName, 'Regalia Code');
			assert.ok(!process.env.VSCODE_DEV, 'Packaged tests run without development mode');
		}
		const lines = readline.createInterface({ input: server.stdout });
		const { url } = await Promise.race([
			once(lines, 'line').then(([line]) => JSON.parse(line)),
			exited.then(() => { throw new Error(stderr); }),
			once(server, 'error').then(([error]) => { throw error; })
		]);
		const client = new DashboardClient(url);
		assert.equal((await client.instance()).app, 'regalia');
		await client.createQuest({ assignment: 'Build a parser' });
		await client.createArc({ goal: 'Learn compiler architecture' });
		await vscode.workspace.getConfiguration('regalia').update('dashboardUrl', url, vscode.ConfigurationTarget.Global);
		const extension = vscode.extensions.getExtension('regalia.regalia');
		assert.ok(extension, 'Regalia extension was discovered');
		if (packaged) {
			assert.equal(path.resolve(extension.extensionPath).toLowerCase(), path.resolve(vscode.env.appRoot, 'extensions/regalia').toLowerCase());
		}
		await extension.activate();
		assert.ok(extension.isActive, 'Regalia extension activated');
		if (process.env.REGALIA_TEST_HOME_STARTUP === '1') {
			await waitFor(() => vscode.window.tabGroups.all.flatMap(group => group.tabs).some(tab => tab.input instanceof vscode.TabInputWebview && tab.input.viewType.includes('regalia.home')));
		}
		assert.ok(vscode.extensions.getExtension('regalia.regalia-theme'), 'Both themes are installed');
		const commands = await vscode.commands.getCommands(true);
		for (const name of ['openHome', 'pinProject', 'openQuest', 'openArc', 'refresh', 'openProject', 'startStage', 'finishStage', 'recall', 'arcActions', 'nextQuest']) {
			assert.ok(commands.includes(`regalia.${name}`), `${name} command is registered`);
		}
		await vscode.commands.executeCommand('regalia.refresh');
		assert.equal(vscode.workspace.getConfiguration('regalia').get('dashboardUrl'), url);
		assert.ok(await fs.stat(path.join(extension.extensionPath, 'discovery.js')), 'Discovery is bundled with the extension');
		assert.ok(await fs.stat(path.join(extension.extensionPath, 'media/home-client.js')), 'Home client is bundled with the extension');
		const recentFolder = path.join(scratch, 'parser-project');
		await fs.mkdir(recentFolder);
		await vscode.commands.executeCommand('_workbench.addToRecentlyOpened', { type: 'folder', uri: vscode.Uri.file(recentFolder) });
		const { Home } = require(path.join(extension.extensionPath, 'home.js'));
		assert.ok((await Home.prototype.nativeRecent.call({})).some(item => path.resolve(vscode.Uri.parse(item.uri).fsPath).toLowerCase() === path.resolve(recentFolder).toLowerCase()), 'Home reads real native recent-folder history');
		await vscode.commands.executeCommand('regalia.openHome');
		await vscode.commands.executeCommand('regalia.openHome');
		assert.equal(vscode.window.tabGroups.all.flatMap(group => group.tabs).filter(tab => tab.input instanceof vscode.TabInputWebview && tab.input.viewType.includes('regalia.home')).length, 1, 'Home opens once and reuses its tab');
		const quests = await client.quests();
		const arcs = await client.arcs();
		await vscode.commands.executeCommand('regalia.openQuest', { questId: quests.quests[0].id });
		await vscode.commands.executeCommand('regalia.openArc', { arcId: arcs.arcs[0].id });
		await vscode.commands.executeCommand('regalia.showCurrent');
		const document = await vscode.workspace.openTextDocument({ language: 'plaintext', content: 'Regalia standalone editor smoke check.' });
		const editor = await vscode.window.showTextDocument(document);
		assert.equal(editor.document.getText(), 'Regalia standalone editor smoke check.');
		await vscode.workspace.getConfiguration('workbench').update('colorTheme', 'Regalia Dark', vscode.ConfigurationTarget.Global);
		await waitFor(() => vscode.window.activeColorTheme.kind === vscode.ColorThemeKind.Dark);
		await vscode.workspace.getConfiguration('workbench').update('colorTheme', 'Regalia Light', vscode.ConfigurationTarget.Global);
		await waitFor(() => vscode.window.activeColorTheme.kind === vscode.ColorThemeKind.Light);
		await vscode.workspace.getConfiguration('workbench').update('colorTheme', 'Regalia Dark', vscode.ConfigurationTarget.Global);
		await fs.mkdir(path.dirname(report), { recursive: true });
		await fs.writeFile(report, JSON.stringify({ passed: true, editor: vscode.version, app: vscode.env.appName, sourceBuild: process.env.REGALIA_TEST_SOURCE === '1', packaged, appRoot: vscode.env.appRoot, checks: ['activation', 'commands', 'dashboard identity', 'bundled discovery', 'live dashboard refresh', 'Home webview', 'quest and arc opening', 'sidebar reveal', 'text editing', 'dark theme', 'light theme'] }, null, 2));
	} catch (error) {
		await fs.mkdir(path.dirname(report), { recursive: true });
		await fs.writeFile(report, JSON.stringify({ passed: false, error: error.stack }, null, 2));
		throw error;
	} finally {
		server.kill();
		await exited;
		await fs.rm(scratch, { recursive: true, force: true });
	}
};
