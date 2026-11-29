'use strict';

function dashboardUrl(value) {
	let url;
	try {
		url = new URL(value);
	} catch {
		throw new Error('Enter an http or https dashboard URL.');
	}
	if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
		throw new Error('Use an http or https URL without credentials, query, or fragment.');
	}
	return url.href.replace(/\/+$/, '');
}

function entityId(value, prefix) {
	if (typeof value !== 'string' || !new RegExp(`^${prefix}_[0-9a-f]{32}$`).test(value)) {
		throw new Error(`Invalid ${prefix === 'q' ? 'quest' : 'arc'} id.`);
	}
	return value;
}

class DashboardClient {
	constructor(url, fetcher = fetch, timeout = 12000) {
		this.url = dashboardUrl(url);
		this.fetcher = fetcher;
		this.timeout = timeout;
	}

	async request(path, data, method) {
		const form = typeof FormData !== 'undefined' && data instanceof FormData;
		try {
			const response = await this.fetcher(`${this.url}${path}`, {
				method: method || (data === undefined ? 'GET' : 'POST'),
				headers: { Accept: 'application/json', ...(data === undefined || form ? {} : { 'Content-Type': 'application/json' }) },
				body: data === undefined ? undefined : form ? data : JSON.stringify(data),
				redirect: 'error',
				signal: AbortSignal.timeout(this.timeout)
			});
			const contentType = response.headers.get('content-type') || '';
			if (!contentType.includes('application/json')) {
				throw new Error(`Dashboard returned HTTP ${response.status} without JSON. Check its address.`);
			}
			const result = await response.json();
			if (!response.ok || result.error) {
				throw new Error(String(result.error || `Dashboard returned HTTP ${response.status}.`).slice(0, 500));
			}
			return result;
		} catch (error) {
			if (error.name === 'TimeoutError' || error.name === 'AbortError') {
				throw new Error('Dashboard timed out. Check that Regalia is running.');
			}
			if (error instanceof TypeError) {
				throw new Error(`Cannot reach Regalia at ${this.url}. Start the dashboard or use Connect Dashboard.`);
			}
			throw error;
		}
	}

	quests() { return this.request('/api/quests'); }
	instance() { return this.request('/api/editor/instance'); }
	arcs() { return this.request('/api/arcs'); }
	settings() { return this.request('/api/settings'); }
	routerStatus() { return this.request('/api/router/status'); }
	revision() { return this.request('/api/vault-revision'); }
	quest(id) { return this.request(`/api/quests/${entityId(id, 'q')}`); }
	arc(id) { return this.request(`/api/arcs/${entityId(id, 'a')}`); }
	questAction(id, action, data = {}) { return this.request(`/api/quests/${entityId(id, 'q')}/act`, { ...data, action }); }
	arcAction(id, action, data = {}) { return this.request(`/api/arcs/${entityId(id, 'a')}/act`, { ...data, action }); }
	createQuest(data) { return this.request('/api/quests', data); }
	createArc(data) { return this.request('/api/arcs', data); }
	createProject(data) { return this.request('/api/project', data); }
	/** Create or restore the quest's folder under quests/ (grouped by arc); idempotent. */
	questProject(id) { return this.request(`/api/quests/${entityId(id, 'q')}/project`, {}); }
	stacks() { return this.request('/api/stacks'); }
	stack(id) {
		if (!/^[a-z0-9][a-z0-9-]{0,31}$/.test(String(id))) { throw new Error('Invalid stack id.'); }
		return this.request(`/api/stacks/${id}`);
	}
	uploadQuestFile(id, name, text, type = 'text/plain') {
		const form = new FormData();
		form.append('files', new Blob([text], { type }), name);
		return this.request(`/api/quests/${entityId(id, 'q')}/files`, form);
	}
	questChat(id, data) { return this.request(`/api/quests/${entityId(id, 'q')}/chat`, data); }
	chatStream(data) { return this.request('/api/chat/stream', data); }
	chatRun(runId, since = 0) {
		if (!/^[a-f0-9]{12}$/.test(String(runId))) { throw new Error('Invalid chat run id.'); }
		return this.request(`/api/chat/stream/${runId}?since=${Number(since) || 0}`);
	}
	chats() { return this.request('/api/chats'); }
	createChat() { return this.request('/api/chats', {}); }
	chat(cid) { return this.request(`/api/chats/${chatId(cid)}`); }
	saveChat(cid, data) { return this.request(`/api/chats/${chatId(cid)}`, data, 'PUT'); }
	dispatches() { return this.request('/api/dispatches'); }
	dispatch(id) { return this.request(`/api/dispatches/${dispatchId(id)}`); }
	dispatchAction(id, action) {
		if (!['launch', 'resume', 'cancel', 'apply', 'discard'].includes(action)) { throw new Error('Unknown dispatch action.'); }
		return this.request(`/api/dispatches/${dispatchId(id)}/${action}`, {});
	}
}

function chatId(value) {
	if (typeof value !== 'string' || !/^c_[0-9a-f]{32}$/.test(value)) { throw new Error('Invalid chat id.'); }
	return value;
}

function dispatchId(value) {
	if (typeof value !== 'string' || !/^d_[0-9a-f]{32}$/.test(value)) { throw new Error('Invalid dispatch id.'); }
	return value;
}

module.exports = { DashboardClient, dashboardUrl, entityId };
