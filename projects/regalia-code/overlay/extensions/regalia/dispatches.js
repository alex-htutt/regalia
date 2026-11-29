'use strict';

// Dashboard dispatches (multi-agent runs) inside the editor: approve a ready
// plan, review staged changes in the native diff editor, apply or discard
// them, and hear when a run needs you. The dashboard keeps its own gates:
// launch needs a reviewed plan, apply needs staged changes.

const vscode = require('vscode');
const fs = require('node:fs/promises');
const path = require('node:path');
const { parseUnifiedDiff, applyFilePatch } = require('./patch');

const SHOWN = new Set(['clarifying', 'planning', 'ready', 'running', 'awaiting_apply', 'failed', 'interrupted']);
const ICON = { clarifying: 'comment-discussion', planning: 'loading~spin', ready: 'checklist', running: 'sync~spin', awaiting_apply: 'diff', failed: 'error', interrupted: 'debug-pause' };
const LABEL = { clarifying: 'needs answers', planning: 'planning', ready: 'plan ready', running: 'running', awaiting_apply: 'changes to review', failed: 'failed', interrupted: 'interrupted' };
const SCHEME = 'regalia-dispatch';

class DispatchTree {
	constructor(controller) {
		this.controller = controller;
		this.items = [];
		this.states = new Map();
		this.changed = new vscode.EventEmitter();
		this.onDidChangeTreeData = this.changed.event;
		this.contents = new Map();
		this.docChanged = new vscode.EventEmitter();
	}

	dispose() { this.changed.dispose(); this.docChanged.dispose(); }

	// Virtual documents for the right-hand side of a diff.
	provideTextDocumentContent(uri) { return this.contents.get(uri.toString()) ?? ''; }
	get onDidChange() { return this.docChanged.event; }

	getTreeItem(item) {
		if (item.kind === 'message') {
			const node = new vscode.TreeItem(item.label);
			node.iconPath = new vscode.ThemeIcon('info');
			return node;
		}
		const node = new vscode.TreeItem(item.goal || 'Dispatch', vscode.TreeItemCollapsibleState.None);
		node.id = item.id;
		node.description = LABEL[item.state] || item.state;
		node.tooltip = `${item.goal}\n${LABEL[item.state] || item.state}${item.scope ? `\nScope: ${item.scope}` : ''}`;
		node.iconPath = new vscode.ThemeIcon(ICON[item.state] || 'circle-outline');
		node.contextValue = `dispatch-${item.state}`;
		if (item.state === 'awaiting_apply') { node.command = { command: 'regalia.reviewDispatch', title: 'Review Changes', arguments: [item] }; }
		return node;
	}

	async getChildren() {
		try {
			await this.refreshList(false);
			return this.items.length ? this.items : [{ kind: 'message', label: 'No active dispatches' }];
		} catch (error) {
			return [{ kind: 'message', label: error.message.slice(0, 120) }];
		}
	}

	async refreshList(notify = true) {
		const { dispatches } = await this.controller.client.dispatches();
		const list = (dispatches || []).filter(d => SHOWN.has(d.state));
		if (notify) {
			for (const d of dispatches || []) {
				const before = this.states.get(d.id);
				if (before && before !== d.state && ['awaiting_apply', 'completed', 'failed', 'ready'].includes(d.state)) {
					const text = d.state === 'awaiting_apply' ? 'has changes to review' : d.state === 'ready' ? 'has a plan ready to approve' : d.state;
					vscode.window.showInformationMessage(`Regalia dispatch "${(d.goal || '').slice(0, 60)}" ${text}.`, ...(d.state === 'awaiting_apply' ? ['Review'] : []))
						.then(choice => { if (choice === 'Review') { vscode.commands.executeCommand('regalia.reviewDispatch', d); } });
				}
			}
		}
		this.states = new Map((dispatches || []).map(d => [d.id, d.state]));
		const changed = JSON.stringify(list.map(d => [d.id, d.state])) !== JSON.stringify(this.items.map(d => [d.id, d.state]));
		this.items = list;
		return changed;
	}

	async poll() {
		try { if (await this.refreshList(true)) { this.changed.fire(); } } catch { /* dashboard offline: the quest views say so */ }
	}

	async launch(item) {
		const full = await this.controller.client.dispatch(item.id);
		const steps = (full.plan?.workers || full.workers || []).map((w, i) => `${i + 1}. ${w.title || w.id}${w.objective ? ` — ${String(w.objective).slice(0, 140)}` : ''}`).join('\n');
		const ok = await vscode.window.showInformationMessage(`Launch "${full.goal}"?`, { modal: true, detail: steps || 'Review the plan in the dashboard for details.' }, 'Launch');
		if (ok !== 'Launch') { return; }
		await this.controller.client.dispatchAction(item.id, 'launch');
		await this.poll();
	}

	async apply(item, action) {
		const verb = action === 'apply' ? 'Apply' : 'Discard';
		const ok = await vscode.window.showWarningMessage(`${verb} the staged changes of "${item.goal}"?`, { modal: true }, verb);
		if (ok !== verb) { return; }
		await this.controller.client.dispatchAction(item.id, action);
		await this.poll();
	}

	/** Candidate on-disk locations of a patch path (git root is usually the vault). */
	async localFile(rel, scope) {
		const settings = await this.controller.client.settings();
		const root = settings.vault_root;
		for (const base of [root, scope ? path.join(root, scope) : null].filter(Boolean)) {
			const target = path.resolve(base, rel);
			const inside = path.relative(path.resolve(root), target);
			if (inside.startsWith('..') || path.isAbsolute(inside)) { continue; }
			try { return { path: target, text: await fs.readFile(target, 'utf8') }; } catch { /* try the next base */ }
		}
		return { path: null, text: '' };
	}

	async review(item) {
		const full = await this.controller.client.dispatch(item.id);
		const artifacts = [...(full.artifacts || []), ...(full.workers || []).map(w => w.artifact).filter(Boolean)].filter(a => a.has_changes);
		if (!artifacts.length) { throw new Error('This dispatch has no staged changes.'); }
		const entries = [];
		for (const artifact of artifacts) {
			if (artifact.kind !== 'git' || !artifact.preview || artifact.preview.length >= 100000) {
				entries.push({ label: `$(file-text) ${artifact.files?.length || 0} file(s) — summary only`, text: artifact.preview || (artifact.files || []).join('\n') });
				continue;
			}
			for (const file of parseUnifiedDiff(artifact.preview)) {
				entries.push({ label: `$(diff) ${file.path}`, description: file.isNew ? 'new' : file.isDelete ? 'deleted' : '', file });
			}
		}
		const choice = entries.length === 1 ? entries[0] : await vscode.window.showQuickPick(entries, { title: `Review · ${full.goal}`, placeHolder: 'Choose a file to compare' });
		if (!choice) { return; }
		if (!choice.file) {
			const doc = await vscode.workspace.openTextDocument({ content: choice.text, language: 'diff' });
			await vscode.window.showTextDocument(doc, { preview: true });
			return;
		}
		const local = await this.localFile(choice.file.oldPath || choice.file.path, full.scope);
		let after;
		try { after = applyFilePatch(local.text, choice.file); }
		catch (error) {
			const doc = await vscode.workspace.openTextDocument({ content: artifacts.map(a => a.preview).join('\n'), language: 'diff' });
			await vscode.window.showTextDocument(doc, { preview: true });
			throw new Error(`${error.message} Showing the raw patch instead.`);
		}
		const right = vscode.Uri.from({ scheme: SCHEME, path: `/${item.id}/${choice.file.path}` });
		const left = local.path ? vscode.Uri.file(local.path) : vscode.Uri.from({ scheme: SCHEME, path: `/${item.id}/empty/${choice.file.path}` });
		this.contents.set(right.toString(), after);
		if (!local.path) { this.contents.set(left.toString(), ''); }
		this.docChanged.fire(right);
		await vscode.commands.executeCommand('vscode.diff', left, right, `${path.basename(choice.file.path)} (current ↔ dispatch)`, { preview: true });
	}
}

module.exports = { DispatchTree, SCHEME };
