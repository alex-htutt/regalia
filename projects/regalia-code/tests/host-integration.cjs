// Integration milestones in a real editor host. Run by --extensionTestsPath
// with the overlay extensions as --extensionDevelopmentPath, in a disposable
// profile. Exercises: auto-save default, secondary-sidebar chat (quest +
// general, editor context, hint ladder), Set Up Project, stage files, check
// runs with evidence, the dashboard link handler, the Claude terminal profile
// and the dispatch view, against the real Flask routes (deterministic models).
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const vscode = require('vscode');
const { DashboardClient } = require('../overlay/extensions/regalia/api');
const { writeMarker } = require('../overlay/extensions/regalia/project');

async function waitFor(predicate, what = 'Editor state') {
	for (let attempt = 0; attempt < 150; attempt++) {
		if (await predicate()) { return; }
		await new Promise(resolve => setTimeout(resolve, 100));
	}
	throw new Error(`${what} did not settle.`);
}

exports.run = async () => {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-code-integration-'));
	const python = process.env.REGALIA_TEST_PYTHON || (process.platform === 'win32' ? 'py' : 'python3');
	const server = spawn(python, [...(python === 'py' ? ['-3'] : []), path.join(__dirname, 'dashboard_fixture.py'), scratch], { stdio: ['ignore', 'pipe', 'pipe'] });
	let stderr = '';
	server.stderr.on('data', chunk => { stderr += chunk; });
	const exited = once(server, 'exit');
	const report = path.join(__dirname, '../.build/host-integration-results.json');
	const checks = [];
	const pass = name => checks.push(name);
	try {
		const lines = readline.createInterface({ input: server.stdout });
		const { url } = await Promise.race([
			once(lines, 'line').then(([line]) => JSON.parse(line)),
			exited.then(() => { throw new Error(stderr); })
		]);
		const client = new DashboardClient(url);
		await vscode.workspace.getConfiguration('regalia').update('dashboardUrl', url, vscode.ConfigurationTarget.Global);
		const extension = vscode.extensions.getExtension('regalia.regalia');
		const api = await extension.activate();
		const { controller } = api;
		assert.ok(controller, 'the extension exposes its controller to tests');

		// M1: stale-buffer defaults.
		assert.equal(vscode.workspace.getConfiguration('files').get('autoSave'), 'afterDelay');
		pass('auto-save default');

		const commands = await vscode.commands.getCommands(true);
		for (const name of ['runChecks', 'setupProject', 'newProject', 'openClaude', 'openChat', 'askSelection', 'askError', 'launchDispatch', 'reviewDispatch', 'applyDispatch', 'discardDispatch', 'refreshDispatches']) {
			assert.ok(commands.includes(`regalia.${name}`), `${name} is registered`);
		}
		pass('integration commands');

		// Prompts the flows below would show are answered here.
		const ui = api.vscode.window;
		const answers = {
			input: options => options?.value ?? '', warning: () => undefined, info: () => undefined,
			pick: items => items[0], pickMany: items => items.filter(item => item.picked)
		};
		const shown = { picks: [], infos: [], warnings: [], opened: [] };
		const runCommand = api.vscode.commands.executeCommand;
		try {
			ui.showQuickPick = async (items, options) => {
				const list = await items;
				shown.picks.push({ title: options?.title, items: list });
				return options?.canPickMany ? answers.pickMany(list, options) : answers.pick(list, options);
			};
			ui.showInputBox = async options => answers.input(options);
			ui.showWarningMessage = async (...args) => { shown.warnings.push(args); return answers.warning(...args); };
			ui.showInformationMessage = async (...args) => { shown.infos.push(args); return answers.info(...args); };
			// Opening a folder would reload this window and end the test: record it instead.
			api.vscode.commands.executeCommand = (id, ...args) => id === 'vscode.openFolder' ? Promise.resolve(shown.opened.push(args[0])) : runCommand(id, ...args);
		} catch (error) { throw new Error(`Cannot stub the extension's prompts: ${error.message}`); }
		// The setup's first commit is made under a test identity, never the user's.
		Object.assign(process.env, {
			GIT_AUTHOR_NAME: 'Regalia Test', GIT_AUTHOR_EMAIL: 'test@example.invalid', GIT_COMMITTER_NAME: 'Regalia Test', GIT_COMMITTER_EMAIL: 'test@example.invalid',
			GIT_CONFIG_COUNT: '1', GIT_CONFIG_KEY_0: 'commit.gpgsign', GIT_CONFIG_VALUE_0: 'false'
		});
		const git = (cwd, ...args) => require('node:child_process').execFileSync('git', args, { cwd, encoding: 'utf8' }).trim();

		// M2: a forged quest carries setup; Set Up Project writes it.
		const quest = await client.createQuest({ assignment: 'Build a parser' });
		assert.equal(quest.setup.stack, 'node');
		const folder = path.join(scratch, 'projects', 'parser');
		await fs.mkdir(folder, { recursive: true });
		await writeMarker(folder, { version: 1, questId: quest.id, dashboardUrl: url, dashboardId: (await client.instance()).dashboard_id });
		await controller.refresh();
		assert.equal(await controller.setupProject(await controller.quest(quest.id), folder), true);
		for (const file of ['.regalia/checks.json', '.regalia/bridge.cjs', 'CLAUDE.md', 'AGENTS.md', '.mcp.json', '.claude/settings.json', 'package.json', 'parser.test.js', '.vscode/settings.json']) {
			await fs.access(path.join(folder, file));
		}
		assert.match(await fs.readFile(path.join(folder, 'parser.test.js'), 'utf8'), /TODO: Parse input/);
		const questPreview = shown.picks.at(-1).items.map(item => item.label);
		assert.ok(questPreview.includes('$(git-commit) git init + first commit'), 'git init is offered for a folder outside git');
		assert.equal(git(folder, 'log', '--format=%s'), 'chore: set up project from Regalia');
		assert.equal(git(folder, 'status', '--porcelain', '--', 'CLAUDE.md', '.mcp.json'), '', 'setup files are in the first commit');
		pass('set up project from quest plan, with git init');

		// M3: stage start opens files; finish runs checks and records evidence.
		controller.questFolder = async id => id === quest.id ? folder : null;   // no folder is opened in this host
		await controller.stageAction({ questId: quest.id, stage: 0 }, 'start');
		await waitFor(() => vscode.window.visibleTextEditors.some(e => e.document.uri.fsPath.toLowerCase() === path.join(folder, 'parser.test.js').toLowerCase()), 'Stage file');
		pass('start stage opens its files');
		await fs.writeFile(path.join(folder, 'parser.test.js'), "const test = require('node:test');\ntest('parses one line', () => {});\n");
		answers.warning = (message, _options, ...buttons) => buttons.includes('Run Checks') ? 'Run Checks' : undefined;
		const recall = quest.stages[0].recall[0];
		await client.questAction(quest.id, 'recall_attempt', { stage: 0, recall: recall.id, text: 'A typed unit' });
		await controller.refresh();
		await controller.stageAction({ questId: quest.id, stage: 0 }, 'finish');
		const finished = await client.quest(quest.id);
		assert.equal(finished.stages[0].cleared, true, 'stage finished');
		assert.equal(finished.stages[0].verified, true, 'passing checks verify the stage');
		assert.match(finished.stages[0].proof, /Parser test: pass/);
		assert.ok(finished.resources.some(r => r.id === finished.stages[0].evidence.log), 'check log uploaded');
		assert.ok(vscode.window.terminals.some(t => t.name.startsWith('Regalia checks')), 'checks ran in a terminal tab');
		pass('verify and finish with check evidence');

		const second = await client.createQuest({ assignment: 'Build a parser again' });
		controller.questFolder = async id => id === second.id ? folder : null;
		await fs.writeFile(path.join(folder, 'parser.test.js'), "const test = require('node:test');\ntest('fails', () => { throw new Error('no'); });\n");
		await client.questAction(second.id, 'recall_attempt', { stage: 0, recall: second.stages[0].recall[0].id, text: 'A classified piece of input' });
		await controller.refresh();
		answers.warning = (message, _options, ...buttons) => buttons.includes('Run Checks') ? 'Run Checks' : buttons.includes('Finish as Unverified') ? 'Finish as Unverified' : undefined;
		await controller.stageAction({ questId: second.id, stage: 0 }, 'finish');
		assert.equal((await client.quest(second.id)).stages[0].verified, false, 'failing checks finish unverified');
		pass('failing checks finish unverified');

		// M4: quest chat in the secondary side bar, with editor context and the hint ladder.
		await vscode.commands.executeCommand('regalia.chat.focus');
		await waitFor(() => controller.chat.view, 'Chat webview');
		const doc = await vscode.workspace.openTextDocument({ language: 'javascript', content: 'function parse(line) {\n  return line.split(" ");\n}\n' });
		const editor = await vscode.window.showTextDocument(doc);
		editor.selection = new vscode.Selection(0, 0, 2, 1);
		const third = await client.createQuest({ assignment: 'A third parser' });
		controller.chat.mode = 'quest';
		controller.chat.questId = third.id;
		await controller.chat.send('How do I handle quoted words?');
		let chatLog = (await client.quest(third.id)).chat;
		assert.match(chatLog.at(-2).content, /How do I handle quoted words\?[\s\S]*Editor context[\s\S]*return line\.split/);
		assert.equal(chatLog.at(-1).content, 'Fixture guide: How do I handle quoted words?');
		await controller.chat.send('', 'next');
		chatLog = (await client.quest(third.id)).chat;
		assert.match(chatLog.at(-2).content, /^Give me the next hint\./);
		const state = await controller.chat.state();
		assert.equal(state.title, third.title);
		assert.equal(state.learn, true);
		pass('quest chat with editor context and hints');

		// The chat lives in the secondary side bar: closing that bar hides it, focusing the bar shows it.
		const contributes = extension.packageJSON.contributes;
		assert.ok(contributes.viewsContainers.secondarySidebar.some(c => c.id === 'regalia-chat'));
		assert.ok(contributes.views['regalia-chat'].some(v => v.id === 'regalia.chat' && v.type === 'webview'));
		assert.equal(controller.chat.view.visible, true);
		await vscode.commands.executeCommand('workbench.action.closeAuxiliaryBar');
		await waitFor(() => controller.chat.view.visible === false, 'Chat hidden with the secondary side bar');
		await vscode.commands.executeCommand('workbench.action.focusAuxiliaryBar');
		await waitFor(() => controller.chat.view.visible === true, 'Chat shown in the secondary side bar');
		pass('chat placed in the secondary side bar');

		// M5: general chat, saved per folder and visible in the dashboard.
		controller.chat.mode = 'general';
		controller.chat.share.selection = false;
		await controller.chat.send('Summarise my week');
		const listed = (await client.chats()).chats;
		const general = await client.chat(listed[0].id);
		assert.deepEqual(general.messages.map(m => m.role), ['user', 'assistant']);
		assert.equal(general.messages[1].content, 'Fixture guide: Summarise my week');
		pass('general chat persisted per folder');

		// Tier picker: the general chat's tier syncs to the dashboard; quest mode keeps its own choice.
		const tierState = await controller.chat.state();
		assert.deepEqual(tierState.tiers.map(t => t.id), ['fast', 'smart', 'openai', 'gemini', 'vertex', 'chatgpt', 'google', 'claude']);
		assert.equal(tierState.tier, general.tier);
		await controller.chat.receive({ type: 'tier', tier: 'chatgpt' });
		assert.deepEqual([(await client.chat(listed[0].id)).tier, (await controller.chat.state()).tier], ['chatgpt', 'chatgpt']);
		answers.pick = items => items.find(item => item.id === 'claude');
		await controller.chat.runCommand('tier');
		assert.equal(shown.picks.at(-1).title, 'Regalia General Chat Tier');
		assert.equal((await client.chat(listed[0].id)).tier, 'claude');
		await assert.rejects(controller.chat.setTier('bogus'), /Unknown tier/);
		controller.chat.mode = 'quest';
		const questDefault = await controller.chat.currentTier();
		await controller.chat.setTier('chatgpt');
		assert.equal(await controller.chat.currentTier(), 'chatgpt');
		await controller.chat.context.workspaceState.update('regalia.chatTier.quest', undefined);
		assert.equal(await controller.chat.currentTier(), questDefault);
		controller.chat.mode = 'general';
		await controller.chat.setTier(general.tier);
		pass('chat tier picker');

		// Ask About Selection / Ask About This Error, through the real commands.
		const lastUser = async () => (await client.chat(listed[0].id)).messages.filter(m => m.role === 'user').at(-1).content;
		const asked = await vscode.window.showTextDocument(doc);
		asked.selection = new vscode.Selection(0, 0, 2, 1);
		await vscode.commands.executeCommand('regalia.askSelection');
		assert.match(controller.chat.draft, /^Explain what this code does/);
		assert.equal(controller.chat.share.selection, true);
		await controller.chat.send(controller.chat.draft);
		assert.match(await lastUser(), /Explain what this code does[\s\S]*return line\.split/);
		const problems = vscode.languages.createDiagnosticCollection('regalia-integration');
		problems.set(doc.uri, [new vscode.Diagnostic(new vscode.Range(1, 2, 1, 8), "Property 'split' may not exist on 'line'", vscode.DiagnosticSeverity.Error)]);
		asked.selection = new vscode.Selection(1, 4, 1, 4);
		await vscode.commands.executeCommand('regalia.askError');
		assert.equal(controller.chat.draft, "Help me understand this error (line 2): Property 'split' may not exist on 'line'");
		await controller.chat.send(controller.chat.draft);
		assert.match(await lastUser(), /Help me understand this error \(line 2\)[\s\S]*line 2: \[error\] Property 'split' may not exist/);
		problems.dispose();
		pass('ask about selection and error');

		// Chat commands: the `/` palette's commands, typed or from the editor's quick pick.
		assert.ok((await vscode.commands.getCommands(true)).includes('regalia.chatCommands'));
		asked.selection = new vscode.Selection(0, 0, 1, 4);
		assert.deepEqual(controller.chat.editorCounts(), { file: 'Untitled-1', selectionLines: 2, problems: 0 });
		const generalState = await controller.chat.state();
		assert.ok(generalState.commands.some(c => c.id === 'review') && !generalState.commands.some(c => c.id === 'hint'), 'general mode offers no hint ladder');
		controller.chat.share.diff = false;
		await controller.chat.send('/review');
		assert.match(controller.chat.draft, /^Review my uncommitted changes/);
		assert.equal(controller.chat.share.diff, true, 'a /review turns on the diff');
		answers.pick = items => items.find(item => item.description === '/explain');
		await vscode.commands.executeCommand('regalia.chatCommands');
		assert.equal(shown.picks.at(-1).title, 'Regalia Chat Commands');
		assert.match(controller.chat.draft, /^Explain what this code does/);
		await controller.chat.runCommand('quest');
		assert.equal(controller.chat.mode, 'quest');
		controller.chat.questId = third.id;
		assert.ok((await controller.chat.state()).commands.some(c => c.id === 'hint'), 'learn stages offer the hint ladder');
		const before = (await client.quest(third.id)).chat.length;
		await controller.chat.send('/hint');
		assert.match((await client.quest(third.id)).chat.at(before).content, /^Give me the next hint\./, '/hint climbs the ladder');
		await controller.chat.runCommand('general');
		await controller.chat.receive({ type: 'copy', text: 'copied from a code block' });
		assert.equal(await vscode.env.clipboard.readText(), 'copied from a code block');
		const html = controller.chat.html({});
		assert.ok(html.includes('function renderMarkdown(') && html.includes('Shift+Enter for a new line'), 'the panel ships the formatter and Enter-to-send');
		pass('chat commands: slash, palette and quick pick');

		// Startup: pet placement runs and reports (no Python extensions in this test profile).
		assert.deepEqual(await controller.placePet(), { installed: [], missing: [] });
		pass('pet placement at startup');

		// M7: dashboard links, Claude terminal profile, dispatch view.
		await controller.handleUri(vscode.Uri.parse(`regalia-code://regalia.regalia/chat?quest=${quest.id}`));
		assert.equal(controller.chat.questId, quest.id);
		assert.equal(controller.chat.mode, 'quest');
		await assert.rejects(controller.handleUri(vscode.Uri.parse('regalia-code://regalia.regalia/delete?quest=x')), /not recognised/);
		pass('regalia-code:// link handler');
		controller.current = { questId: quest.id };
		const profile = await controller.claudeProfile();
		assert.equal(profile.name, 'Claude (Regalia)');
		assert.match(profile.shellArgs.join(' '), /claude/);
		pass('claude terminal profile');
		const items = await controller.dispatches.getChildren();
		const staged = items.find(item => item.goal === 'Tidy the notes');
		assert.equal(staged.state, 'awaiting_apply');
		assert.equal(controller.dispatches.getTreeItem(staged).contextValue, 'dispatch-awaiting_apply');
		await controller.dispatches.review(staged);
		await waitFor(() => vscode.window.tabGroups.activeTabGroup.activeTab?.input instanceof vscode.TabInputTextDiff, 'Diff editor');
		const diff = vscode.window.tabGroups.activeTabGroup.activeTab.input;
		assert.equal(diff.original.fsPath.toLowerCase(), path.join(scratch, 'notes.md').toLowerCase());
		const lf = text => text.replace(/\r\n/g, '\n');   // the fixture writes the note with the platform's line endings
		assert.equal(lf((await vscode.workspace.openTextDocument(diff.modified)).getText()), '# Notes\nnew line\n');
		assert.equal(lf(await fs.readFile(path.join(scratch, 'notes.md'), 'utf8')), '# Notes\nold line\n', 'review never writes');
		pass('dispatch review in the native diff editor');

		// Dispatch approvals: Launch shows the plan and does nothing unless approved;
		// Discard asks first; the state change raises a notification.
		const ready = items.find(item => item.goal === 'Summarise the notes');
		answers.info = () => undefined;
		await controller.dispatches.launch(ready);
		const launchPrompt = shown.infos.find(args => args[0] === 'Launch "Summarise the notes"?');
		assert.equal(launchPrompt[1].modal, true);
		assert.match(launchPrompt[1].detail, /1\. Reader — Read notes\.md and list its headings/);
		assert.equal((await client.dispatch(ready.id)).state, 'ready', 'a declined launch starts nothing');
		answers.warning = () => undefined;
		await controller.dispatches.apply(staged, 'discard');
		assert.equal((await client.dispatch(staged.id)).state, 'awaiting_apply', 'a declined discard changes nothing');
		answers.warning = (message, options, ...buttons) => buttons.includes('Discard') ? 'Discard' : undefined;
		await controller.dispatches.apply(staged, 'discard');
		assert.equal((await client.dispatch(staged.id)).state, 'completed');
		assert.ok(shown.infos.some(args => args[0] === 'Regalia dispatch "Tidy the notes" completed.'), 'state change notified');
		pass('dispatch launch and discard approvals with notifications');

		// Regalia: New Project — template pick, previewed install commands (one unticked), git init, open.
		answers.input = options => options?.title === 'New Project' ? 'Integration Demo' : options?.value ?? '';
		answers.pick = items => items.find(item => item.id === 'fixture') || items[0];
		answers.pickMany = items => items.filter(item => item.picked && !/skipped marker/.test(item.label));
		await controller.newProject();
		assert.equal(shown.opened.length, 1, 'the new project folder is opened');
		const created = shown.opened[0].fsPath;
		const preview = shown.picks.at(-1);
		assert.match(preview.title, /^Set Up Project · /);
		assert.deepEqual(preview.items.filter(item => item.command).map(item => item.label), ['$(terminal) Write install marker', '$(terminal) Write skipped marker']);
		assert.equal(await fs.readFile(path.join(created, 'installed.txt'), 'utf8'), 'ok', 'the approved install command ran');
		await assert.rejects(fs.access(path.join(created, 'skipped.txt')), 'the unticked install command did not run');
		for (const file of ['README.md', 'CLAUDE.md', '.mcp.json', '.regalia/checks.json', '.regalia/bridge.cjs']) { await fs.access(path.join(created, file)); }
		assert.equal(git(created, 'log', '--format=%s'), 'chore: set up project from Regalia');
		assert.ok(vscode.window.terminals.some(t => t.name === 'Regalia setup'), 'setup commands ran in a terminal tab');
		pass('new project with approved install commands and git init');

		await fs.mkdir(path.dirname(report), { recursive: true });
		await fs.writeFile(report, JSON.stringify({ passed: true, editor: vscode.version, app: vscode.env.appName, extensionPath: extension.extensionPath, checks }, null, 2));
	} catch (error) {
		await fs.mkdir(path.dirname(report), { recursive: true });
		await fs.writeFile(report, JSON.stringify({ passed: false, checks, error: error.stack }, null, 2));
		throw error;
	} finally {
		server.kill();
		await exited;
		await fs.rm(scratch, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => {});
	}
};
