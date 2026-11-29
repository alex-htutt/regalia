'use strict';

const vscode = require('vscode');
const fs = require('node:fs/promises');
const path = require('node:path');
const { randomBytes } = require('node:crypto');
const { RecentProjects, normalizeProject, projectKey } = require('./recent-projects');
const model = require('./model');

class Home {
	constructor(context, controller) {
		this.context = context;
		this.controller = controller;
		this.projects = new RecentProjects(context.globalState);
		this.knownProjects = new Map();
		this.learning = { loading: true, quests: [], arcs: [] };
		this.lastActivity = 0;
		context.subscriptions.push(vscode.window.registerWebviewPanelSerializer('regalia.home', {
			deserializeWebviewPanel: panel => this.attach(panel)
		}));
		context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(() => this.trackCurrent()));
		context.subscriptions.push(vscode.workspace.onDidSaveTextDocument(() => this.trackCurrent(false)));
		context.subscriptions.push(vscode.window.onDidChangeActiveTextEditor(editor => {
			if (editor) { this.dismissed = false; this.trackCurrent(false); }
			else { this.scheduleEmptyHome(); }
		}));
		context.subscriptions.push(vscode.window.tabGroups.onDidChangeTabs(() => this.scheduleEmptyHome()));
		context.subscriptions.push(vscode.window.onDidChangeWindowState(state => { if (state.focused) { this.scheduleEmptyHome(); } }));
		context.subscriptions.push({ dispose: () => { this.stopped = true; clearTimeout(this.emptyTimer); this.panel?.dispose(); } });
	}

	get visible() { return Boolean(this.panel?.visible); }
	get connection() { return `${this.controller.client.url}:${this.controller.identity?.dashboard_id || ''}`; }

	currentProjects() {
		const workspace = vscode.workspace.workspaceFile;
		if (workspace?.scheme === 'file') { return [normalizeProject({ uri: workspace.toString(), kind: 'workspace', name: vscode.workspace.name })].filter(Boolean); }
		return (vscode.workspace.workspaceFolders || []).filter(folder => folder.uri.scheme === 'file')
			.map(folder => normalizeProject({ uri: folder.uri.toString(), name: folder.name, kind: 'folder' })).filter(Boolean);
	}

	async trackCurrent(force = true) {
		if (!force && Date.now() - this.lastActivity < 60000) { return; }
		this.lastActivity = Date.now();
		try {
			const current = this.currentProjects();
			if (current.length) { await this.projects.touch(current); }
			if (this.panel) { await this.send(); }
		} catch (error) { this.error(error); }
	}

	async startup() {
		this.started = true;
		await this.showWhenEmpty();
		await this.trackCurrent();
		this.scheduleEmptyHome();
	}

	scheduleEmptyHome() {
		clearTimeout(this.emptyTimer);
		if (this.stopped || !this.started) { return; }
		// Startup can briefly restore a placeholder editor and then remove it.
		// Recheck after tab events settle instead of leaving an empty workbench.
		this.emptyTimer = setTimeout(() => this.showWhenEmpty().catch(error => this.error(error)), 100);
	}

	async showWhenEmpty() {
		if (this.stopped || this.dismissed || this.panel || this.showing) { return; }
		const workbench = vscode.workspace.getConfiguration('workbench');
		const preference = workbench.inspect?.('startupEditor');
		const defaultStartup = preference && preference.globalValue === undefined && preference.workspaceValue === undefined;
		if (!vscode.workspace.getConfiguration('regalia').get('home.showOnStartup', true)
			|| (workbench.get('startupEditor') !== 'none' && !defaultStartup)
			|| vscode.window.tabGroups.all.some(group => group.tabs.length)) { return; }
		this.showing = true;
		try { await this.show(); } finally { this.showing = false; }
	}

	async show() {
		this.dismissed = false;
		if (this.panel) { this.panel.reveal(); await this.refresh(); return; }
		await this.attach(vscode.window.createWebviewPanel('regalia.home', 'Regalia Home', vscode.ViewColumn.One,
			{ enableScripts: true, retainContextWhenHidden: true }));
	}

	async attach(panel) {
		if (this.panel && this.panel !== panel) { this.panel.dispose(); }
		this.panel = panel;
		const media = vscode.Uri.file(path.join(this.context.extensionPath, 'media'));
		panel.webview.options = { enableScripts: true, localResourceRoots: [media] };
		const asset = name => panel.webview.asWebviewUri(vscode.Uri.joinPath(media, name)).toString();
		const nonce = randomBytes(18).toString('base64');
		const logo = await fs.readFile(path.join(this.context.extensionPath, 'media/regalia.svg'), 'utf8');
		panel.webview.html = `<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
		<meta name="viewport" content="width=device-width, initial-scale=1">
		<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${panel.webview.cspSource}; script-src 'nonce-${nonce}'; img-src ${panel.webview.cspSource};">
		<link rel="stylesheet" href="${asset('home.css')}"><title>Regalia Home</title></head><body>
		<main>
		<header><div class="brand"><span class="brand-mark" aria-hidden="true">${logo}</span><span>Regalia Code <span class="muted">/ Home</span></span></div>
		<button class="quiet" data-action="refresh">Refresh</button></header>
		<div class="intro"><p class="eyebrow">YOUR WORKSPACE</p><h1>Pick up where you left off.</h1><p class="subtitle">Your projects, quests, and learning arcs. One place to begin.</p></div>
		<nav class="start" aria-label="Start a project"><button class="primary" data-action="openFolder">Open Folder…</button><button data-action="openWorkspace">Open Workspace…</button><button id="pin-current" data-action="pinCurrent" hidden>Pin Current Project</button></nav>
		<p id="error" class="error" role="alert" hidden></p>
		<div class="columns"><div>
		<section aria-labelledby="pinned-title"><div class="section-heading"><h2 id="pinned-title">Pinned projects</h2><button class="quiet" data-action="pinFolder">Pin a Project…</button></div><div id="pinned" class="project-list"></div></section>
		<section aria-labelledby="recent-title"><div class="section-heading"><h2 id="recent-title">Recently worked on</h2><button class="quiet" data-action="openRecent">All Recent…</button></div><div id="recent" class="project-list"></div></section>
		</div><div class="learning">
		<div class="connection"><span id="connection" role="status">Connecting to Regalia…</span><button class="quiet" data-action="connect">Connect Dashboard</button></div>
		<section aria-labelledby="quests-title"><div class="section-heading"><h2 id="quests-title">Quests</h2><div><button class="quiet" data-action="browseQuests">View All</button><button class="quiet" data-action="newQuest">+ New Quest</button></div></div><div id="quests"></div></section>
		<section aria-labelledby="arcs-title"><div class="section-heading"><h2 id="arcs-title">Learning arcs</h2><div><button class="quiet" data-action="browseArcs">View All</button><button class="quiet" data-action="newArc">+ New Arc</button></div></div><div id="arcs"></div></section>
		</div></div>
		<footer><label><input id="startup" type="checkbox"> Show Home on startup</label><span>Open anytime with <strong>Regalia: Open Home</strong>.</span></footer>
		</main><script nonce="${nonce}" src="${asset('home-client.js')}"></script></body></html>`;
		const received = panel.webview.onDidReceiveMessage(message => this.handle(message).catch(error => this.error(error)));
		const visibility = panel.onDidChangeViewState(() => { if (panel.visible) { this.refresh().catch(error => this.error(error)); } });
		panel.onDidDispose(() => { received.dispose(); visibility.dispose(); if (this.panel === panel) { this.panel = undefined; this.dismissed = true; } });
		// The client requests its first state once its message listener is ready.
	}

	async nativeRecent() {
		try {
			// Verified against the pinned Code OSS workspaceCommands.ts. Keep a
			// local history as a fallback if a later upstream removes this command.
			const result = await vscode.commands.executeCommand('_workbench.getRecentlyOpened');
			return (result?.workspaces || []).filter(item => !item.remoteAuthority).map(item => {
				const uri = item.folderUri || item.workspace?.configPath;
				if (!uri || uri.scheme !== 'file') { return undefined; }
				return normalizeProject({ uri: vscode.Uri.from(uri).toString(), kind: item.folderUri ? 'folder' : 'workspace', name: item.label });
			}).filter(Boolean);
		} catch { return []; }
	}

	async send() {
		const panel = this.panel;
		if (!panel) { return; }
		const state = this.projects.snapshot(await this.nativeRecent());
		if (panel !== this.panel) { return; }
		this.knownProjects = new Map([...state.recent, ...state.pinned].map(project => [projectKey(project), project]));
		await panel.webview.postMessage({ type: 'state', ...state, ...this.learning,
			pinned: state.pinned.map(project => ({ ...project, id: projectKey(project) })),
			recent: state.recent.map(project => ({ ...project, id: projectKey(project) })), connection: this.learning.connection || this.connection,
			current: this.currentProjects().length > 0,
			startup: vscode.workspace.getConfiguration('regalia').get('home.showOnStartup', true) });
	}

	async refresh() {
		if (!this.panel) { return; }
		if (this.refreshing) { return this.refreshing; }
		this.refreshing = (async () => {
			this.learning = { loading: true, quests: [], arcs: [] };
			await this.send();
			try {
				await this.controller.load();
				this.learning = { loading: false, connected: true, connection: this.connection,
					quests: model.questNodes(this.controller.quests).map(node => ({ id: node.id, title: node.label, detail: node.description })),
					arcs: model.arcNodes(this.controller.arcs).map(node => ({ id: node.id, title: node.label, detail: node.description })) };
			} catch (error) { this.learning = { loading: false, connected: false, quests: [], arcs: [], reason: error.message }; }
			await this.send();
		})().finally(() => { this.refreshing = undefined; });
		return this.refreshing;
	}

	error(error) { this.panel?.webview.postMessage({ type: 'error', message: error.message }); }

	async pinCurrent() {
		const current = this.currentProjects();
		if (!current.length) { throw new Error('Open a project folder first, or use Pin a Project.'); }
		for (const project of current) { await this.projects.setPinned(project, true); }
		await this.send();
	}

	async pinFolder() {
		const selected = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false, canSelectMany: false,
			openLabel: 'Pin Project' });
		if (!selected?.length) { return; }
		const uri = selected[0];
		const stat = await vscode.workspace.fs.stat(uri);
		const project = normalizeProject({ uri: uri.toString(), kind: stat.type & vscode.FileType.Directory ? 'folder' : 'workspace' });
		await this.projects.setPinned(project, true);
		await this.send();
	}

	async openProject(project) {
		const uri = vscode.Uri.parse(project.uri);
		let stat;
		try { stat = await vscode.workspace.fs.stat(uri); }
		catch { throw new Error(`“${project.name}” is unavailable. If it moved, remove its old entry and open or pin the new location.`); }
		const expected = project.kind === 'folder' ? vscode.FileType.Directory : vscode.FileType.File;
		if (!(stat.type & expected)) { throw new Error('This project location is no longer a folder or workspace.'); }
		await this.projects.touch([project]);
		await vscode.commands.executeCommand('vscode.openFolder', uri, { forceNewWindow: false });
	}

	async handle(message) {
		if (!message || typeof message.action !== 'string') { return; }
		if (message.action === 'ready') { return this.refresh(); }
		if (message.action === 'startup' && typeof message.value === 'boolean') {
			return vscode.workspace.getConfiguration('regalia').update('home.showOnStartup', message.value, vscode.ConfigurationTarget.Global);
		}
		if (['openProject', 'pin', 'unpin', 'remove'].includes(message.action)) {
			const project = this.knownProjects.get(message.id);
			if (!project) { throw new Error('This project list changed. Refresh Home and try again.'); }
			if (message.action === 'openProject') { return this.openProject(project); }
			if (message.action === 'remove') { await this.projects.remove(project); }
			else { await this.projects.setPinned(project, message.action === 'pin'); }
			return this.send();
		}
		if (['openQuest', 'questProject', 'openArc', 'arcActions'].includes(message.action)) {
			if (message.connection !== this.connection || message.connection !== this.learning.connection || !this.learning.connected) { throw new Error('The dashboard connection changed. Refresh Home and try again.'); }
			const list = ['openQuest', 'questProject'].includes(message.action) ? this.learning.quests : this.learning.arcs;
			if (!list.some(item => item.id === message.id)) { throw new Error('This quest or arc is no longer listed. Refresh Home.'); }
			if (message.action === 'openQuest') { return this.controller.openQuest({ questId: message.id }); }
			if (message.action === 'questProject') { return this.controller.openProject({ questId: message.id }); }
			if (message.action === 'openArc') { return this.controller.openArc({ arcId: message.id }); }
			return this.controller.arcActions({ arcId: message.id });
		}
		const actions = {
			refresh: async () => { await this.controller.refresh().catch(() => {}); await this.refresh(); },
			openFolder: () => vscode.commands.executeCommand('workbench.action.files.openFolder'),
			openWorkspace: () => vscode.commands.executeCommand('workbench.action.openWorkspace'),
			openRecent: () => vscode.commands.executeCommand('workbench.action.openRecent'),
			pinCurrent: () => this.pinCurrent(), pinFolder: () => this.pinFolder(),
			connect: () => this.controller.connect(),
			browseQuests: () => vscode.commands.executeCommand('regalia.quests.focus'),
			browseArcs: () => vscode.commands.executeCommand('regalia.arcs.focus'),
			newQuest: async () => { await this.controller.ensureConnection(); await this.controller.create('quest'); },
			newArc: async () => { await this.controller.ensureConnection(); await this.controller.create('arc'); }
		};
		if (Object.hasOwn(actions, message.action)) { await actions[message.action](); await this.refresh(); }
	}
}

module.exports = { Home };
