'use strict';

(() => {
	const vscode = acquireVsCodeApi();
	let state;
	const $ = id => document.getElementById(id);
	const text = (tag, value, className) => {
		const node = document.createElement(tag);
		node.textContent = value || '';
		if (className) { node.className = className; }
		return node;
	};
	const button = (label, action, id, className = 'quiet') => {
		const node = text('button', label, className);
		node.type = 'button';
		node.dataset.action = action;
		if (id) { node.dataset.id = id; }
		return node;
	};
	const empty = (target, message) => { target.append(text('p', message, 'empty')); };

	function projects(id, values) {
		const target = $(id);
		target.replaceChildren();
		const pinned = new Set(state.pinned.map(project => project.id));
		for (const project of values) {
			const row = text('div', '', 'project-row');
			const open = button('', 'openProject', project.id, 'project-open');
			open.title = `Open ${project.name}\n${project.uri}`;
			const icon = text('span', project.kind === 'workspace' ? 'W' : '/', 'project-icon');
			icon.setAttribute('aria-hidden', 'true');
			const info = text('span', '', 'project-info');
			info.append(text('span', project.name, 'project-name'));
			// Display a readable path; all values enter the DOM as text.
			let location = project.uri;
			try { location = decodeURIComponent(new URL(project.uri).pathname).replace(/^\/([a-z]:\/)/i, '$1'); } catch { /* Keep the original URI. */ }
			info.append(text('span', location, 'project-path'));
			open.append(icon, info);
			const isPinned = pinned.has(project.id);
			const pin = button(isPinned ? 'Unpin' : 'Pin', isPinned ? 'unpin' : 'pin', project.id);
			pin.title = `${isPinned ? 'Unpin' : 'Pin'} ${project.name}`;
			pin.setAttribute('aria-label', pin.title);
			pin.setAttribute('aria-pressed', String(isPinned));
			row.append(open, pin);
			if (id === 'recent') {
				const remove = button('×', 'remove', project.id, 'quiet remove');
				remove.title = `Remove ${project.name} from recent projects`;
				remove.setAttribute('aria-label', remove.title);
				row.append(remove);
			}
			target.append(row);
		}
		if (!values.length) { empty(target, id === 'pinned' ? 'Keep your go-to projects here. Pin one from Recents or choose a folder.' : 'Projects you open in Regalia Code will appear here. Open a folder to get started.'); }
	}

	function learning(kind, items) {
		const target = $(kind);
		target.replaceChildren();
		for (const item of items.slice(0, 4)) {
			const row = text('div', '', 'learning-row');
			const open = button('', kind === 'quests' ? 'openQuest' : 'openArc', item.id, 'learning-open');
			open.append(text('span', item.title, 'project-name'), text('span', item.detail, 'detail'));
			open.title = `Open ${item.title}`;
			const action = button(kind === 'quests' ? 'Open Project' : 'Actions', kind === 'quests' ? 'questProject' : 'arcActions', item.id);
			action.setAttribute('aria-label', `${action.textContent}: ${item.title}`);
			row.append(open, action);
			target.append(row);
		}
		if (!items.length) {
			empty(target, state.loading ? 'Loading…' : !state.connected ? 'Connect your dashboard to see your ' + kind + '.' : kind === 'quests' ? 'No quests yet. Start with something you want to build.' : 'No learning arcs yet. Start with something you want to understand.');
		}
	}

	function render() {
		const focus = document.activeElement;
		const restore = focus?.dataset.action ? { action: focus.dataset.action, id: focus.dataset.id } : undefined;
		projects('pinned', state.pinned);
		const pinned = new Set(state.pinned.map(project => project.id));
		projects('recent', state.recent.filter(project => !pinned.has(project.id)).slice(0, 6));
		learning('quests', state.quests);
		learning('arcs', state.arcs);
		$('connection').textContent = state.loading ? 'Connecting to Regalia…' : state.connected ? 'Dashboard connected' : 'Dashboard offline · Projects are still available';
		$('connection').title = state.reason || '';
		$('startup').checked = state.startup;
		$('pin-current').hidden = !state.current;
		if (restore) {
			const inverse = { pin: 'unpin', unpin: 'pin' }[restore.action];
			const replacement = [...document.querySelectorAll('button[data-action]')].find(node => node.dataset.id === restore.id && (node.dataset.action === restore.action || node.dataset.action === inverse));
			if (replacement && document.activeElement !== focus) { replacement.focus({ preventScroll: true }); }
		}
	}

	window.addEventListener('message', event => {
		if (event.data.type === 'state') { state = event.data; render(); }
		if (event.data.type === 'error') { $('error').textContent = event.data.message; $('error').hidden = false; }
	});
	document.addEventListener('click', event => {
		const target = event.target.closest('button[data-action]');
		if (!target) { return; }
		$('error').hidden = true;
		vscode.postMessage({ action: target.dataset.action, id: target.dataset.id, connection: state?.connection });
	});
	$('startup').addEventListener('change', event => vscode.postMessage({ action: 'startup', value: event.target.checked }));
	vscode.postMessage({ action: 'ready' });
})();
