'use strict';

// The Regalia chat panel (secondary side bar). Quest mode talks to the quest
// guide (/api/quests/<id>/chat), whose hint ladder is enforced server-side;
// General mode is an ordinary Regalia chat kept per project folder. The
// webview only renders: every request goes through the extension host.

const vscode = require('vscode');
const crypto = require('node:crypto');
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const { editorContext, pollRun, stepLabel, CHAT_COMMANDS, commandAvailable, parseSlash, splitContext, renderMarkdown, CHAT_TIERS } = require('./chatcore');
const executeFile = promisify(execFile);

const SEVERITY = ['error', 'warning', 'info', 'hint'];

class ChatPanel {
	constructor(controller, context) {
		this.controller = controller;
		this.context = context;
		this.view = null;
		this.mode = context.workspaceState.get('regalia.chatMode', 'quest');
		this.questId = null;
		this.busy = false;
		this.steps = [];
		this.error = '';
		this.draft = '';
		this.share = { selection: true, problems: true, diff: false };
		this.draftSeq = 0;
		// Live counts on the context chips (selected lines, problems in the file).
		let timer;
		const changed = () => { clearTimeout(timer); timer = setTimeout(() => this.postContext(), 150); };
		context.subscriptions.push(
			vscode.window.onDidChangeTextEditorSelection(changed),
			vscode.window.onDidChangeActiveTextEditor(changed),
			vscode.languages.onDidChangeDiagnostics(changed),
			{ dispose: () => clearTimeout(timer) }
		);
	}

	/** What the context chips can include right now. */
	editorCounts() {
		const editor = vscode.window.activeTextEditor;
		if (!editor) { return { file: '', selectionLines: 0, problems: 0 }; }
		const { selection } = editor;
		const selectionLines = selection.isEmpty ? 0 : selection.end.line - selection.start.line + (selection.end.character > 0 || selection.end.line === selection.start.line ? 1 : 0);
		const problems = vscode.languages.getDiagnostics(editor.document.uri).filter(d => d.severity <= vscode.DiagnosticSeverity.Warning).length;
		return { file: vscode.workspace.asRelativePath(editor.document.uri, false), selectionLines, problems };
	}

	postContext() {
		if (this.view?.visible) { this.view.webview.postMessage({ type: 'context', ctx: this.editorCounts() }); }
	}

	resolveWebviewView(view) {
		this.view = view;
		view.webview.options = { enableScripts: true, localResourceRoots: [] };
		view.webview.html = this.html(view.webview);
		view.webview.onDidReceiveMessage(message => this.controller.run(() => this.receive(message)));
		view.onDidChangeVisibility(() => { if (view.visible) { this.render(); } });
	}

	async receive(message) {
		if (message.type === 'ready') { return this.render(); }
		if (message.type === 'mode') {
			this.mode = message.mode === 'general' ? 'general' : 'quest';
			this.error = '';
			await this.context.workspaceState.update('regalia.chatMode', this.mode);
			return this.render();
		}
		if (message.type === 'share') { this.share = { ...this.share, [message.key]: Boolean(message.value) }; return; }
		if (message.type === 'pickQuest') {
			const quest = await this.controller.pickQuest();
			if (quest) { this.questId = quest.id; this.mode = 'quest'; }
			return this.render();
		}
		if (message.type === 'newChat') {
			await this.context.workspaceState.update(this.chatKey(), undefined);
			return this.render();
		}
		if (message.type === 'send') { return this.send(String(message.text || ''), message.hint); }
		if (message.type === 'command') { return this.runCommand(String(message.id || ''), String(message.rest || '')); }
		if (message.type === 'open') {
			// Links in replies open in the system browser; nothing else is followed.
			const url = String(message.url || '');
			if (/^(https?:|mailto:)/i.test(url)) { await vscode.env.openExternal(vscode.Uri.parse(url)); }
			return;
		}
		if (message.type === 'copy') { return vscode.env.clipboard.writeText(String(message.text || '')); }
		if (message.type === 'tier') { return this.setTier(String(message.tier || '')); }
	}

	/** Run a chat command (from the `/` palette, a typed `/command`, or the editor's quick pick). */
	async runCommand(id, rest = '') {
		const command = CHAT_COMMANDS.find(c => c.id === id);
		if (!command) { throw new Error(`Unknown chat command /${id}.`); }
		if (command.kind === 'prompt') { return this.prefill(rest ? `${command.text}
${rest}` : command.text, command.share); }
		switch (id) {
			case 'hint': return this.send(rest, 'next');
			case 'attempt':
				if (!rest) { return this.prefill('/attempt '); }
				return this.send(rest, 'attempt');
			case 'checks': return vscode.commands.executeCommand('regalia.runChecks');
			case 'quest': case 'general': return this.receive({ type: 'mode', mode: id });
			case 'pick': return this.receive({ type: 'pickQuest' });
			case 'new': return this.receive({ type: 'newChat' });
			case 'dashboard': return vscode.commands.executeCommand('regalia.openDashboard');
			case 'tier': return this.tierPicker();
		}
	}

	/** Which tiers the dashboard can answer on now (cached briefly: the fast tier probes Ollama). */
	async tierStatus(refresh = false) {
		if (refresh || !this.tierCache || Date.now() - this.tierCache.at > 30000) {
			const status = await this.controller.client.routerStatus().catch(() => ({}));
			this.tierCache = { at: Date.now(), status };
		}
		return CHAT_TIERS.map(t => ({ ...t, available: Boolean(this.tierCache.status?.[t.id]?.available) }));
	}

	/**
	 * The tier this mode answers on. General: the saved chat's own tier (it may
	 * have been changed in the dashboard), else this folder's choice. Quest:
	 * this folder's choice. Either way, the dashboard's default otherwise.
	 */
	async currentTier(chat) {
		if (this.mode === 'general' && CHAT_TIERS.some(t => t.id === chat?.tier)) { return chat.tier; }
		const chosen = this.context.workspaceState.get(`regalia.chatTier.${this.mode}`);
		if (CHAT_TIERS.some(t => t.id === chosen)) { return chosen; }
		const settings = await this.controller.client.settings().catch(() => null);
		return settings?.settings?.default_tier || 'fast';
	}

	async setTier(tier) {
		if (!CHAT_TIERS.some(t => t.id === tier)) { throw new Error(`Unknown tier '${tier}'.`); }
		await this.context.workspaceState.update(`regalia.chatTier.${this.mode}`, tier);
		if (this.mode === 'general') {
			// Keep the dashboard's copy of this chat on the same tier; a model id belongs to its old tier.
			const chat = await this.loadGeneral(false);
			if (chat && chat.tier !== tier) { await this.controller.client.saveChat(chat.id, { ...chat, tier, model: '' }); }
		}
		this.error = '';
		return this.render();
	}

	async tierPicker() {
		const current = await this.currentTier(this.mode === 'general' ? await this.loadGeneral(false) : null);
		const tiers = await this.tierStatus(true);
		const choice = await vscode.window.showQuickPick(tiers.map(t => ({
			label: `${t.id === current ? '$(check) ' : ''}${t.label}`, description: t.available ? '' : 'not set up', id: t.id
		})), { title: `Regalia ${this.mode === 'quest' ? 'Quest' : 'General'} Chat Tier`, placeHolder: 'Model tier for this chat' });
		if (choice) { await this.setTier(choice.id); }
	}

	/** "Regalia: Chat Commands…" — the same commands as the `/` palette, in a quick pick. */
	async commandPicker() {
		const { commands } = await this.state();
		const choice = await vscode.window.showQuickPick(commands.map(c => ({ label: c.title, description: `/${c.id}`, detail: c.detail, id: c.id })),
			{ title: 'Regalia Chat Commands', placeHolder: this.mode === 'quest' ? 'Quest chat' : 'General chat', matchOnDescription: true, matchOnDetail: true });
		if (choice) { await this.runCommand(choice.id); }
	}

	/** The quest this panel talks about: an explicit pick, else the linked folder's quest. */
	currentQuestId() { return this.questId || this.controller.current?.questId || null; }

	chatKey() {
		const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '(no folder)';
		return `regalia.chat:${this.controller.identity?.dashboard_id || this.controller.client.url}:${folder}`;
	}

	async gatherContext() {
		const editor = vscode.window.activeTextEditor;
		const folder = vscode.workspace.workspaceFolders?.[0];
		const parts = {};
		if (editor) {
			parts.file = vscode.workspace.asRelativePath(editor.document.uri, false);
			parts.language = editor.document.languageId;
			if (this.share.selection && !editor.selection.isEmpty) { parts.selection = editor.document.getText(editor.selection); }
			if (this.share.problems) {
				parts.diagnostics = vscode.languages.getDiagnostics(editor.document.uri)
					.filter(d => d.severity <= vscode.DiagnosticSeverity.Warning)
					.map(d => ({ line: d.range.start.line + 1, severity: SEVERITY[d.severity] || 'info', message: d.message }));
			}
		}
		if (this.share.diff && folder?.uri.scheme === 'file') {
			try {
				const { stdout } = await executeFile('git', ['diff', '--no-color', 'HEAD'], { cwd: folder.uri.fsPath, windowsHide: true, maxBuffer: 4 * 1024 * 1024, timeout: 5000 });
				parts.diff = stdout;
			} catch { /* not a git repository */ }
		}
		return editorContext(parts);
	}

	async send(text, hint) {
		if (this.busy) { return; }
		const slash = hint ? null : parseSlash(text);
		if (slash) { return this.runCommand(slash.id, slash.rest); }
		const attempt = hint === 'attempt';
		if (!text.trim() && hint !== 'next') { return; }
		this.busy = true;
		this.steps = [];
		this.error = '';
		this.draft = '';
		await this.render();
		try {
			const message = (text.trim() || 'Give me the next hint.') + await this.gatherContext();
			if (this.mode === 'quest') { await this.sendQuest(message, attempt ? 'attempt' : hint === 'next' ? 'next' : undefined); }
			else { await this.sendGeneral(message); }
		} catch (error) {
			this.error = error.message;
			this.draft = text;
			this.draftSeq++;
		} finally {
			this.busy = false;
			this.steps = [];
			await this.render();
		}
	}

	async sendQuest(message, hint) {
		const questId = this.currentQuestId();
		if (!questId) { throw new Error('Open a quest project or choose a quest first.'); }
		const client = this.controller.client;
		const started = await client.questChat(questId, { message, tier: await this.currentTier(), ...(hint ? { hint } : {}) });
		this.controller.questCache.delete(questId);   // the user's turn is already stored
		await this.render();
		await pollRun(client, started.run_id, { onStep: step => this.step(step), isCancelled: () => !this.view });
		this.controller.questCache.delete(questId);
	}

	async sendGeneral(message) {
		const client = this.controller.client;
		let chat = await this.loadGeneral(true);
		const tier = await this.currentTier(chat);
		if (chat.tier !== tier) { chat = { ...chat, tier, model: '' }; }
		const history = (chat.messages || []).filter(m => m.role === 'user' || m.role === 'assistant').map(m => ({ role: m.role, content: String(m.content || '') }));
		history.push({ role: 'user', content: message });
		chat = { ...chat, messages: [...(chat.messages || []), { role: 'user', content: message }] };
		await client.saveChat(chat.id, chat);
		this.pending = chat;
		await this.render();
		const started = await client.chatStream({ messages: history.slice(-40), tier: chat.tier, model: chat.model || undefined, edit: false });
		const result = await pollRun(client, started.run_id, { onStep: step => this.step(step), isCancelled: () => !this.view });
		chat.messages.push({ role: 'assistant', content: result.reply, model: result.model });
		await client.saveChat(chat.id, chat);
		this.pending = null;
	}

	async loadGeneral(create = false) {
		const client = this.controller.client;
		const saved = this.context.workspaceState.get(this.chatKey());
		if (saved) {
			try { return await client.chat(saved); } catch { /* deleted in the dashboard */ }
		}
		if (!create) { return null; }
		const chat = await client.createChat();
		const folder = vscode.workspace.workspaceFolders?.[0];
		const named = { ...chat, folder: folder?.uri.fsPath || '', title: folder ? `Code · ${folder.name}` : chat.title };
		const chosen = this.context.workspaceState.get('regalia.chatTier.general');
		if (CHAT_TIERS.some(t => t.id === chosen)) { named.tier = chosen; named.model = ''; }
		await client.saveChat(chat.id, named);
		await this.context.workspaceState.update(this.chatKey(), chat.id);
		return named;
	}

	step(step) {
		const label = stepLabel(step);
		if (!label || !this.view) { return; }
		this.steps = [...this.steps.slice(-3), label];
		this.view.webview.postMessage({ type: 'steps', steps: this.steps });
	}

	async state() {
		const state = await this.baseState();
		const commands = CHAT_COMMANDS.filter(c => commandAvailable(c, { mode: state.mode, learn: state.learn }))
			.map(({ id, title, detail, kind, text, share }) => ({ id, title, detail, kind, text, share }));
		let tier = '';
		let tiers = CHAT_TIERS.map(t => ({ ...t, available: false }));
		try {
			tiers = await this.tierStatus();
			tier = await this.currentTier(this.mode === 'general' ? this.pending || await this.loadGeneral(false) : null);
		} catch { /* dashboard offline: the base state already carries the error */ }
		return { ...state, commands, ctx: this.editorCounts(), tier, tiers };
	}

	async baseState() {
		const base = { mode: this.mode, busy: this.busy, error: this.error, steps: this.steps, share: this.share, draft: this.draft, draftSeq: this.draftSeq };
		try {
			await this.controller.load();
			if (this.mode === 'quest') {
				const questId = this.currentQuestId();
				if (!questId) { return { ...base, title: 'No quest linked', messages: [], empty: 'Open a quest project, or choose a quest to talk to its guide.' }; }
				const quest = await this.controller.quest(questId);
				const stage = quest.stages?.[quest.active_stage ?? 0];
				return {
					...base, title: quest.title, subtitle: stage ? `Stage ${(quest.active_stage ?? 0) + 1}: ${stage.title}` : '',
					learn: stage?.kind === 'learn', hintLevel: stage?.hint?.level ?? 0,
					messages: (quest.chat || []).slice(-60).map(m => ({ role: m.role, content: m.content }))
				};
			}
			const chat = this.pending || await this.loadGeneral(false);
			return { ...base, title: chat?.title || 'Regalia chat', subtitle: vscode.workspace.workspaceFolders?.[0]?.name || '', messages: (chat?.messages || []).slice(-60).map(m => ({ role: m.role, content: m.content })), empty: 'Ask anything. The chat is saved for this folder and visible in the dashboard.' };
		} catch (error) {
			return { ...base, title: 'Regalia', messages: [], error: error.message };
		}
	}

	async render() {
		if (!this.view) { return; }
		this.view.webview.postMessage({ type: 'state', state: await this.state() });
	}

	/** Pre-fill the composer (Ask Regalia about this selection / error). */
	async prefill(text, share = {}) {
		await vscode.commands.executeCommand('regalia.chat.focus');
		this.share = { ...this.share, ...share };
		this.draft = text;
		this.draftSeq++;
		await this.render();
	}

	html(webview) {
		const nonce = crypto.randomBytes(16).toString('base64');
		const icon = {
			selection: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5.5 3H3.5v10h2M10.5 3h2v10h-2M6 8h4"/></svg>',
			problems: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.2 14.3 13.5H1.7z"/><path d="M8 6.5v3.2M8 11.4v.2"/></svg>',
			diff: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 5h4M4.5 3v4M9.5 11h4M12.5 2.5l-9 11"/></svg>'
		};
		const chip = (key, label, tip) => `<button class="chip" id="s-${key}" aria-pressed="false" title="${tip}">${icon[key]}<span>${label}</span><span class="count" id="n-${key}"></span></button>`;
		return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style nonce="${nonce}">
body{padding:0 8px 8px;color:var(--vscode-foreground);font:var(--vscode-font-size) var(--vscode-font-family);display:flex;flex-direction:column;height:100vh;box-sizing:border-box;margin:0}
header{padding:8px 0;border-bottom:1px solid var(--vscode-panel-border)}
.tabs{display:flex;flex-wrap:wrap;gap:4px;align-items:center;margin-bottom:6px}
select{background:var(--vscode-dropdown-background);color:var(--vscode-dropdown-foreground);border:1px solid var(--vscode-dropdown-border,transparent);border-radius:2px;font:inherit;padding:2px 4px;max-width:12.5em;min-width:0;cursor:pointer}
select:focus-visible{outline:1px solid var(--vscode-focusBorder);outline-offset:-1px}
select:disabled{opacity:.5;cursor:default}
button{background:var(--vscode-button-secondaryBackground);color:var(--vscode-button-secondaryForeground);border:0;padding:3px 8px;cursor:pointer;border-radius:2px;font:inherit}
button.on,button.primary{background:var(--vscode-button-background);color:var(--vscode-button-foreground)}
button:disabled{opacity:.5;cursor:default}
button:focus-visible{outline:1px solid var(--vscode-focusBorder);outline-offset:1px}
.title{font-weight:600;overflow-wrap:anywhere}.sub{opacity:.75;font-size:.92em;overflow-wrap:anywhere}
#log{flex:1;overflow-y:auto;padding:10px 0}
.msg{margin:0 0 16px;overflow-wrap:anywhere;line-height:1.55}
.who{font-size:.85em;font-weight:600;color:var(--vscode-descriptionForeground);margin-bottom:3px}
.msg.user{display:flex;flex-direction:column;align-items:flex-end}
.bubble{max-width:88%;box-sizing:border-box;background:color-mix(in srgb,var(--vscode-button-background) 14%,var(--vscode-input-background));border:1px solid color-mix(in srgb,var(--vscode-button-background) 32%,transparent);border-radius:8px 8px 2px 8px;padding:6px 10px}
.msg.note .md{color:var(--vscode-descriptionForeground);font-size:.92em}
.md>:first-child{margin-top:0}.md>:last-child{margin-bottom:0}
.md p{margin:0 0 .65em}
.md h1,.md h2,.md h3,.md h4,.md h5,.md h6{margin:1em 0 .4em;line-height:1.3;font-weight:600}
.md h1{font-size:1.3em}.md h2{font-size:1.18em}.md h3{font-size:1.06em}.md h4,.md h5,.md h6{font-size:1em}
.md ul,.md ol{margin:0 0 .65em;padding-left:1.5em}.md li{margin:.2em 0}.md li>ul,.md li>ol{margin:.2em 0 0}
.md li::marker{color:var(--vscode-descriptionForeground)}
.md li.task-item{list-style:none;margin-left:-1.25em}
.task{color:var(--vscode-descriptionForeground)}.task.done{color:var(--vscode-textLink-foreground)}
.md strong{font-weight:600}
.md a{color:var(--vscode-textLink-foreground);text-decoration:none;cursor:pointer}.md a:hover{text-decoration:underline;color:var(--vscode-textLink-activeForeground,var(--vscode-textLink-foreground))}
.md code{font-family:var(--vscode-editor-font-family);font-size:.92em;background:var(--vscode-textCodeBlock-background);padding:.1em .35em;border-radius:3px}
.code{margin:0 0 .75em;border:1px solid var(--vscode-widget-border,var(--vscode-panel-border));border-radius:5px;overflow:hidden;background:var(--vscode-textCodeBlock-background)}
.code-head{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:2px 4px 2px 10px;font-size:.82em;color:var(--vscode-descriptionForeground);border-bottom:1px solid var(--vscode-widget-border,var(--vscode-panel-border))}
.code-head .copy{background:transparent;color:inherit;padding:1px 7px;border-radius:3px}
.code-head .copy:hover{color:var(--vscode-foreground);background:var(--vscode-toolbar-hoverBackground,rgba(128,128,128,.2))}
.code pre{margin:0;padding:8px 10px;overflow-x:auto;white-space:pre;tab-size:4;line-height:1.45}
.code code{background:none;padding:0;border-radius:0;font-size:var(--vscode-editor-font-size,.92em)}
.md blockquote{margin:0 0 .65em;padding:2px 0 2px 10px;border-left:3px solid var(--vscode-textBlockQuote-border,var(--vscode-panel-border));color:var(--vscode-descriptionForeground)}
.md hr{border:0;border-top:1px solid var(--vscode-panel-border);margin:.9em 0}
.table{overflow-x:auto;margin:0 0 .75em}
.md table{border-collapse:collapse;font-size:.95em}
.md th,.md td{border:1px solid var(--vscode-panel-border);padding:3px 8px;text-align:left;vertical-align:top}
.md th{background:var(--vscode-textCodeBlock-background);font-weight:600}
.md .al-center{text-align:center}.md .al-right{text-align:right}
details.ctx{margin-top:4px;max-width:88%;font-size:.88em;color:var(--vscode-descriptionForeground)}
details.ctx summary{cursor:pointer;text-align:right}
details.ctx summary:hover{color:var(--vscode-foreground)}
details.ctx .md{margin-top:4px;padding:6px 8px;border-left:2px solid var(--vscode-panel-border);color:var(--vscode-foreground);text-align:left}
.empty{opacity:.7;font-style:italic}
.steps{opacity:.8;font-size:.92em;margin:2px 0 4px}
.steps:empty{display:none}
.steps::before{content:'';display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--vscode-textLink-foreground);margin-right:7px;vertical-align:middle;animation:pulse .9s ease-in-out infinite alternate}
@keyframes pulse{from{opacity:.2}to{opacity:1}}
@media (prefers-reduced-motion:reduce){.steps::before{animation:none}}
.error{color:var(--vscode-errorForeground);margin:4px 0}
footer{border-top:1px solid var(--vscode-panel-border);padding-top:6px}
.composer{position:relative}
textarea{width:100%;box-sizing:border-box;min-height:52px;max-height:220px;overflow-y:auto;resize:none;line-height:1.45;background:var(--vscode-input-background);color:var(--vscode-input-foreground);border:1px solid var(--vscode-input-border,transparent);border-radius:2px;font:inherit;padding:4px}
textarea:focus{outline:1px solid var(--vscode-focusBorder);outline-offset:-1px}
.row{display:flex;flex-wrap:wrap;gap:4px;align-items:center;margin-top:6px}
.spacer{flex:1}
.actions{display:flex;flex-wrap:wrap;gap:4px;align-items:center;margin-left:auto}
#hints{display:contents}
#hints[hidden]{display:none}
.chips{display:flex;flex-wrap:wrap;gap:4px}
.chip{display:inline-flex;align-items:center;gap:4px;padding:2px 8px 2px 6px;border-radius:999px;background:transparent;color:var(--vscode-descriptionForeground);border:1px dashed var(--vscode-input-border,var(--vscode-panel-border));font-size:.92em;line-height:1.4}
.chip svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:1.3;stroke-linecap:round;stroke-linejoin:round;flex:none}
.chip .count{opacity:.8;font-variant-numeric:tabular-nums}
.chip .count:empty{display:none}
.chip:hover{color:var(--vscode-foreground);border-color:var(--vscode-focusBorder)}
.chip[aria-pressed="true"]{color:var(--vscode-foreground);border-style:solid;border-color:var(--vscode-button-background);background:color-mix(in srgb,var(--vscode-button-background) 22%,transparent)}
.chip[aria-pressed="true"] svg{stroke:var(--vscode-textLink-foreground)}
.chip[aria-pressed="true"] .count{opacity:1}
#palette{position:absolute;left:0;right:0;bottom:calc(100% + 4px);max-height:240px;overflow-y:auto;z-index:5;background:var(--vscode-quickInput-background,var(--vscode-editorWidget-background));color:var(--vscode-quickInput-foreground,var(--vscode-foreground));border:1px solid var(--vscode-widget-border,var(--vscode-panel-border));border-radius:4px;box-shadow:0 2px 8px var(--vscode-widget-shadow,rgba(0,0,0,.36));padding:2px 0}
.opt{display:flex;gap:8px;align-items:baseline;padding:4px 8px;cursor:pointer}
.opt code{min-width:5.5em;color:var(--vscode-textLink-foreground)}
.opt .t{white-space:nowrap}
.opt .d{opacity:.7;font-size:.9em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.opt.active{background:var(--vscode-quickInputList-focusBackground,var(--vscode-list-activeSelectionBackground));color:var(--vscode-quickInputList-focusForeground,var(--vscode-list-activeSelectionForeground))}
.opt.active code{color:inherit}
.none{padding:4px 8px;opacity:.7}
</style></head><body>
<header><div class="tabs"><button id="m-quest">Quest</button><button id="m-general">General</button><span class="spacer"></span><select id="tier" aria-label="Model tier" title="Model tier for this chat" hidden></select><button id="pick" title="Choose a quest">Quest…</button><button id="new" title="Start a new chat for this folder">New</button></div>
<div class="title" id="title"></div><div class="sub" id="sub"></div></header>
<div id="log" aria-live="polite"></div>
<footer><div class="error" id="error" hidden></div><div class="steps" id="steps"></div>
<div class="composer"><div id="palette" role="listbox" aria-label="Chat commands" hidden></div>
<textarea id="text" rows="2" placeholder="Ask Regalia…  (/ for commands, Shift+Enter for a new line)" aria-autocomplete="list" aria-controls="palette"></textarea></div>
<div class="row"><div class="chips" role="group" aria-label="Context to include">${chip('selection', 'Selection', 'Include the selected code')}${chip('problems', 'Problems', 'Include errors and warnings from this file')}${chip('diff', 'Diff', 'Include your uncommitted git changes')}</div>
<div class="actions"><button id="cmds" title="Chat commands (/)" aria-label="Chat commands">/</button><span id="hints"><button id="h-next" title="Next rung of the hint ladder">Hint</button> <button id="h-attempt" title="Send this as your attempt (unlocks fuller help)">My attempt</button></span> <button class="primary" id="send">Send</button></div></div></footer>
<script nonce="${nonce}">
const vscode = acquireVsCodeApi();
const $ = id => document.getElementById(id);
const KEYS = ['selection','problems','diff'];
let state = null, seenDraft = 0, ctx = null, shownLog = null;
const openContext = new Set();
const pal = { items: [], index: 0 };
function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);}
${renderMarkdown.toString()}
${splitContext.toString()}
function contextLabel(context){
  const parts = [];
  for (const line of context.split('\\n')) {
    if (line.startsWith('File: ')) parts.push(line.slice(6));
    else if (line === 'Selected code:') parts.push('selection');
    else if (line === 'Problems in this file:') parts.push('problems');
    else if (line === 'Uncommitted changes:') parts.push('diff');
  }
  return 'Shared context' + (parts.length ? ' · ' + parts.join(', ') : '');
}
function message(m, i){
  if (m.role === 'user') {
    const part = splitContext(m.content);
    const shared = part.context ? '<details class="ctx" data-i="'+i+'"'+(openContext.has(i)?' open':'')+'><summary>'+esc(contextLabel(part.context))+'</summary><div class="md">'+renderMarkdown(part.context)+'</div></details>' : '';
    return '<div class="msg user"><div class="bubble md">'+(part.text.trim() ? renderMarkdown(part.text) : '<p>(context only)</p>')+'</div>'+shared+'</div>';
  }
  if (m.role === 'assistant') return '<div class="msg assistant"><div class="who">Regalia</div><div class="md">'+renderMarkdown(m.content)+'</div></div>';
  return '<div class="msg note"><div class="md">'+renderMarkdown(m.content)+'</div></div>';
}
function grow(){ const t = $('text'); t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight + 2, 220) + 'px'; }
function setChip(k, on){ $('s-'+k).setAttribute('aria-pressed', on ? 'true' : 'false'); }
function drawCounts(){
  if(!ctx) return;
  $('n-selection').textContent = ctx.selectionLines ? ctx.selectionLines + (ctx.selectionLines === 1 ? ' line' : ' lines') : '';
  $('n-problems').textContent = ctx.file ? String(ctx.problems) : '';
  $('s-selection').title = ctx.selectionLines ? 'Include the ' + ctx.selectionLines + ' selected line(s)' : 'Include the selected code (nothing selected)';
  $('s-problems').title = ctx.file ? 'Include ' + ctx.problems + ' error(s)/warning(s) from ' + ctx.file : 'Include errors and warnings from the active file';
}
function draw(){
  if(!state) return;
  $('m-quest').classList.toggle('on', state.mode==='quest'); $('m-general').classList.toggle('on', state.mode==='general');
  $('pick').hidden = state.mode!=='quest'; $('new').hidden = state.mode!=='general';
  $('hints').hidden = !(state.mode==='quest' && state.learn);
  $('title').textContent = state.title||''; $('sub').textContent = state.subtitle||'';
  // Redraw the log only when it changed, so reading, selection and scroll survive status updates.
  const key = JSON.stringify([state.messages, state.empty]);
  if (key !== shownLog) {
    const log = $('log');
    const grew = !shownLog || state.messages.length !== JSON.parse(shownLog)[0].length;
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
    const top = log.scrollTop;
    if (grew) openContext.clear();
    log.innerHTML = state.messages.length ? state.messages.map(message).join('') : '<div class="empty">'+esc(state.empty||'')+'</div>';
    log.scrollTop = grew || atBottom ? log.scrollHeight : top;
    shownLog = key;
  }
  $('error').hidden = !state.error; $('error').textContent = state.error||'';
  $('steps').textContent = state.busy ? (state.steps.length ? state.steps[state.steps.length-1] : 'Thinking…') : '';
  for (const k of KEYS) setChip(k, Boolean(state.share[k]));
  for (const id of ['send','h-next','h-attempt']) $(id).disabled = state.busy;
  const tiers = state.tiers || [], sel = $('tier'), tierKey = JSON.stringify([tiers, state.tier]);
  if (sel.dataset.key !== tierKey) {
    sel.innerHTML = tiers.map(t => '<option value="'+esc(t.id)+'"'+(t.available || t.id === state.tier ? '' : ' disabled')+'>'+esc(t.label)+(t.available ? '' : ' (not set up)')+'</option>').join('');
    sel.dataset.key = tierKey;
  }
  sel.value = state.tier || ''; sel.hidden = !state.tier; sel.disabled = state.busy;
  if (state.draftSeq !== seenDraft) { seenDraft = state.draftSeq; $('text').value = state.draft || ''; $('text').focus(); const n = $('text').value.length; $('text').setSelectionRange(n, n); grow(); }
  if (state.ctx) { ctx = state.ctx; drawCounts(); }
  updatePalette();
}
function matches(q){
  const list = (state && state.commands) || [];
  if(!q) return list;
  const byId = list.filter(c => c.id.startsWith(q));
  return byId.concat(list.filter(c => !byId.includes(c) && c.title.toLowerCase().split(/\\s+/).some(w => w.startsWith(q))));
}
function updatePalette(){
  const m = /^\\/(\\S*)$/.exec($('text').value);
  const box = $('palette');
  if(!m || !state){ box.hidden = true; pal.items = []; $('text').removeAttribute('aria-activedescendant'); return; }
  pal.items = matches(m[1].toLowerCase());
  pal.index = Math.min(pal.index, Math.max(pal.items.length - 1, 0));
  box.innerHTML = pal.items.length ? pal.items.map((c,i)=>'<div class="opt'+(i===pal.index?' active':'')+'" role="option" id="opt-'+i+'" aria-selected="'+(i===pal.index)+'" data-i="'+i+'"><code>/'+esc(c.id)+'</code><span class="t">'+esc(c.title)+'</span><span class="d">'+esc(c.detail||'')+'</span></div>').join('') : '<div class="none">No matching command</div>';
  box.hidden = false;
  if (pal.items.length) $('text').setAttribute('aria-activedescendant', 'opt-'+pal.index);
  const active = box.querySelector('.opt.active'); if (active) active.scrollIntoView({ block: 'nearest' });
}
function choose(c){
  if(!c) return;
  if (c.kind === 'prompt') {
    $('text').value = c.text + ' ';
    for (const [k, on] of Object.entries(c.share || {})) { setChip(k, on); vscode.postMessage({type:'share', key:k, value:on}); }
  } else if (c.id === 'attempt' || c.id === 'hint') {
    $('text').value = '/' + c.id + ' ';
  } else {
    $('text').value = '';
    vscode.postMessage({type:'command', id:c.id});
  }
  updatePalette(); grow(); $('text').focus();
}
function send(hint){ if (state && state.busy) return; const text=$('text').value; if(!text.trim() && hint!=='next') return; vscode.postMessage({type:'send', text, hint}); $('text').value=''; updatePalette(); grow(); }
$('log').addEventListener('click', e => {
  const link = e.target.closest('a[data-href]');
  if (link) { e.preventDefault(); vscode.postMessage({type:'open', url: link.dataset.href}); return; }
  const copy = e.target.closest('.copy');
  if (copy) {
    vscode.postMessage({type:'copy', text: copy.closest('.code').querySelector('code').textContent});
    copy.textContent = 'Copied'; setTimeout(() => { copy.textContent = 'Copy'; }, 1200);
  }
});
$('log').addEventListener('toggle', e => { const d = e.target; if (d.matches && d.matches('details.ctx')) { const i = Number(d.dataset.i); if (d.open) openContext.add(i); else openContext.delete(i); } }, true);
window.addEventListener('message', e => { const m=e.data; if(m.type==='state'){state=m.state; draw();} if(m.type==='steps'&&state){state.steps=m.steps; state.busy=true; draw();} if(m.type==='context'){ctx=m.ctx; drawCounts();} });
$('m-quest').onclick=()=>vscode.postMessage({type:'mode',mode:'quest'});
$('m-general').onclick=()=>vscode.postMessage({type:'mode',mode:'general'});
$('pick').onclick=()=>vscode.postMessage({type:'pickQuest'});
$('new').onclick=()=>vscode.postMessage({type:'newChat'});
$('tier').onchange=()=>vscode.postMessage({type:'tier', tier: $('tier').value});
$('send').onclick=()=>send();
$('h-next').onclick=()=>send('next');
$('h-attempt').onclick=()=>send('attempt');
$('cmds').onclick=()=>{ if(!$('text').value.startsWith('/')) $('text').value='/'; pal.index=0; updatePalette(); $('text').focus(); };
for (const k of KEYS) $('s-'+k).onclick=()=>{ const on = $('s-'+k).getAttribute('aria-pressed') !== 'true'; setChip(k, on); vscode.postMessage({type:'share',key:k,value:on}); };
$('palette').addEventListener('mousedown', e => { const o = e.target.closest('.opt'); if(o){ e.preventDefault(); choose(pal.items[Number(o.dataset.i)]); } });
$('text').addEventListener('input', () => { pal.index = 0; updatePalette(); grow(); });
$('text').addEventListener('keydown', e => {
  if (e.isComposing || e.keyCode === 229) return; // an IME is composing: Enter confirms the candidate
  if (!$('palette').hidden && pal.items.length) {
    if (e.key==='ArrowDown'){ e.preventDefault(); pal.index=(pal.index+1)%pal.items.length; updatePalette(); return; }
    if (e.key==='ArrowUp'){ e.preventDefault(); pal.index=(pal.index-1+pal.items.length)%pal.items.length; updatePalette(); return; }
    if ((e.key==='Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey) || e.key==='Tab'){ e.preventDefault(); choose(pal.items[pal.index]); return; }
  }
  if (e.key==='Escape' && !$('palette').hidden){ e.preventDefault(); $('text').value=''; updatePalette(); return; }
  // Enter sends; Shift+Enter falls through to the textarea's own newline.
  if (e.key==='Enter' && !e.shiftKey){ e.preventDefault(); send(); }
});
vscode.postMessage({type:'ready'});
</script></body></html>`;
	}
}

module.exports = { ChatPanel };
