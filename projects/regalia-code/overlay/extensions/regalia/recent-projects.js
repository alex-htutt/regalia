'use strict';

const path = require('node:path');

const STORAGE_KEY = 'homeProjects.v1';

function normalizeProject(value) {
	if (!value || !['folder', 'workspace'].includes(value.kind) || typeof value.uri !== 'string') { return undefined; }
	try {
		const uri = new URL(value.uri);
		if (uri.protocol !== 'file:' || uri.search || uri.hash) { return undefined; }
		if (value.kind === 'workspace' && !uri.pathname.toLowerCase().endsWith('.code-workspace')) { return undefined; }
		uri.pathname = uri.pathname.replace(/\/+$/, '') || '/';
		const name = path.posix.basename(decodeURIComponent(uri.pathname)).replace(/\.code-workspace$/i, '') || uri.hostname || 'Project';
		return { uri: uri.href, kind: value.kind, name: typeof value.name === 'string' && value.name.trim() ? value.name.slice(0, 200) : name };
	} catch { return undefined; }
}

function projectKey(project) {
	return process.platform === 'win32' ? project.uri.toLowerCase() : project.uri;
}

function uniqueProjects(values) {
	const seen = new Set();
	return (Array.isArray(values) ? values : []).map(normalizeProject).filter(project => {
		if (!project || seen.has(projectKey(project))) { return false; }
		seen.add(projectKey(project));
		return true;
	});
}

class RecentProjects {
	constructor(storage) {
		this.storage = storage;
		this.pending = Promise.resolve();
	}

	snapshot(native = []) {
		const saved = this.storage.get(STORAGE_KEY, {});
		const pinned = uniqueProjects(saved.pinned);
		const hidden = new Set(Array.isArray(saved.hidden) ? saved.hidden : []);
		const recent = uniqueProjects([...(saved.recent || []), ...native]).filter(project => !hidden.has(projectKey(project))).slice(0, 20);
		return { pinned, recent };
	}

	mutate(action) {
		const next = this.pending.then(async () => {
			const saved = this.storage.get(STORAGE_KEY, {});
			const state = { ...this.snapshot(), hidden: Array.isArray(saved.hidden) ? saved.hidden : [] };
			action(state);
			await this.storage.update(STORAGE_KEY, state);
		});
		this.pending = next.catch(() => {});
		return next;
	}

	touch(values) {
		const projects = uniqueProjects(values);
		return this.mutate(state => {
			const keys = new Set(projects.map(projectKey));
			state.hidden = state.hidden.filter(key => !keys.has(key));
			state.recent = uniqueProjects([...projects, ...state.recent]).slice(0, 20);
		});
	}

	setPinned(value, pinned) {
		const project = normalizeProject(value);
		if (!project) { return Promise.reject(new Error('Choose a local project folder or workspace.')); }
		return this.mutate(state => {
			state.pinned = state.pinned.filter(item => projectKey(item) !== projectKey(project));
			if (pinned) { state.pinned.push(project); }
		});
	}

	remove(value) {
		return this.mutate(state => {
			state.recent = state.recent.filter(project => projectKey(project) !== projectKey(value));
			state.hidden = [...new Set([...state.hidden, projectKey(value)])].slice(-100);
		});
	}
}

module.exports = { RecentProjects, normalizeProject, projectKey };
