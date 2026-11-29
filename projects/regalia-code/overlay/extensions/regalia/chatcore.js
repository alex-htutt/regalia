'use strict';

// Pure helpers behind the Regalia chat panel: what editor context a turn
// carries, and following a dashboard chat run to its reply.

const LIMITS = { selection: 4000, diagnostics: 20, diff: 6000, file: 200 };

function fence(text, language = '') {
	const ticks = /```/.test(text) ? '````' : '```';
	return `${ticks}${language}\n${text}\n${ticks}`;
}

/**
 * The editor context block appended to a message, or '' when nothing was
 * shared. Every part is opt-in and capped so a turn stays small.
 */
function editorContext({ file = '', language = '', selection = '', diagnostics = [], diff = '' } = {}) {
	const parts = [];
	if (file) { parts.push(`File: ${String(file).slice(0, LIMITS.file)}`); }
	if (selection && selection.trim()) {
		const text = selection.length > LIMITS.selection ? `${selection.slice(0, LIMITS.selection)}\n… (selection truncated)` : selection;
		parts.push(`Selected code:\n${fence(text, language)}`);
	}
	if (diagnostics.length) {
		const rows = diagnostics.slice(0, LIMITS.diagnostics).map(d => `- line ${d.line}: [${d.severity}] ${String(d.message).replace(/\s+/g, ' ').slice(0, 300)}`);
		if (diagnostics.length > LIMITS.diagnostics) { rows.push(`- … ${diagnostics.length - LIMITS.diagnostics} more`); }
		parts.push(`Problems in this file:\n${rows.join('\n')}`);
	}
	if (diff && diff.trim()) {
		const text = diff.length > LIMITS.diff ? `${diff.slice(0, LIMITS.diff)}\n… (diff truncated)` : diff;
		parts.push(`Uncommitted changes:\n${fence(text, 'diff')}`);
	}
	return parts.length ? `\n\n---\nEditor context (shared from Regalia Code):\n${parts.join('\n\n')}` : '';
}

const sleepFor = ms => new Promise(resolve => setTimeout(resolve, ms));

/** Poll /api/chat/stream/<id> until the run is done; reports new steps as they arrive. */
async function pollRun(client, runId, { onStep = () => {}, interval = 700, timeout = 10 * 60 * 1000, sleep = sleepFor, isCancelled = () => false } = {}) {
	const started = Date.now();
	let since = 0;
	for (;;) {
		const run = await client.chatRun(runId, since);
		for (const step of run.steps || []) { onStep(step); }
		since = Number(run.total) || since;
		if (run.status !== 'running') {
			if (run.status === 'error') { throw new Error(run.error || 'The chat run failed.'); }
			return { reply: run.reply || '', model: run.model || '' };
		}
		if (isCancelled()) { throw new Error('Stopped waiting for the reply.'); }
		if (Date.now() - started > timeout) { throw new Error('The reply is taking too long. It will still appear in the dashboard.'); }
		await sleep(interval);
	}
}

/** A one-line label for a progress step. */
function stepLabel(step) {
	if (!step || typeof step !== 'object') { return ''; }
	if (step.type === 'tool') { return `Using ${step.tool || 'a tool'}…`; }
	if (step.type === 'status' || step.type === 'think') { return String(step.text || '').split('\n')[0].slice(0, 120); }
	return '';
}

/**
 * Chat commands, shared by the in-chat `/` palette and the editor's
 * "Regalia: Chat Commands…" quick pick. `prompt` commands fill the composer
 * (and switch on the context they need); `action` commands run at once.
 * `when` limits a command to quest mode, learn stages, or general mode.
 */
const CHAT_COMMANDS = [
	{ id: 'explain', title: 'Explain selection', detail: 'What the selected code does, and anything that looks wrong', kind: 'prompt', text: 'Explain what this code does and anything that looks wrong:', share: { selection: true } },
	{ id: 'fix', title: 'Fix problems', detail: 'Help with the errors and warnings in this file', kind: 'prompt', text: 'Help me understand and fix the problems in this file.', share: { problems: true } },
	{ id: 'review', title: 'Review changes', detail: 'Feedback on your uncommitted git diff', kind: 'prompt', text: 'Review my uncommitted changes: point out bugs and anything unclear.', share: { diff: true } },
	{ id: 'tests', title: 'Suggest tests', detail: 'Cases worth testing for the selected code', kind: 'prompt', text: 'What cases should I test for this code?', share: { selection: true } },
	{ id: 'hint', title: 'Next hint', detail: 'The next rung of the hint ladder', kind: 'action', when: 'learn' },
	{ id: 'attempt', title: 'Send as my attempt', detail: 'Type your attempt after /attempt; unlocks fuller help', kind: 'action', when: 'learn' },
	{ id: 'checks', title: 'Run checks', detail: "Run this stage's checks in a terminal", kind: 'action', when: 'quest' },
	{ id: 'quest', title: 'Quest chat', detail: "Talk to the current quest's guide", kind: 'action' },
	{ id: 'general', title: 'General chat', detail: 'A Regalia chat saved for this folder', kind: 'action' },
	{ id: 'pick', title: 'Choose quest…', detail: 'Talk about a different quest', kind: 'action' },
	{ id: 'new', title: 'New chat', detail: "Start a fresh chat for this folder", kind: 'action', when: 'general' },
	{ id: 'tier', title: 'Choose tier…', detail: 'Pick the model tier this chat answers on', kind: 'action' },
	{ id: 'dashboard', title: 'Open dashboard', detail: 'Open Regalia in the browser', kind: 'action' }
];

/** The dashboard's model tiers (router.TIERS), labelled as in its Settings. */
const CHAT_TIERS = [
	{ id: 'fast', label: 'Fast · local Ollama' },
	{ id: 'smart', label: 'Smart · Anthropic API' },
	{ id: 'openai', label: 'GPT · OpenAI API' },
	{ id: 'gemini', label: 'Gemini · Google API' },
	{ id: 'vertex', label: 'Vertex · GCP project' },
	{ id: 'chatgpt', label: 'ChatGPT · account' },
	{ id: 'google', label: 'Google · account' },
	{ id: 'claude', label: 'Claude · subscription' }
];

function commandAvailable(command, { mode = 'quest', learn = false } = {}) {
	if (command.when === 'learn') { return mode === 'quest' && Boolean(learn); }
	if (command.when === 'quest') { return mode === 'quest'; }
	if (command.when === 'general') { return mode === 'general'; }
	return true;
}

/** Commands matching a `/query` (id prefix first, then title words), for the given chat state. */
function filterCommands(query, state = {}) {
	const q = String(query || '').replace(/^\//, '').trim().toLowerCase();
	const available = CHAT_COMMANDS.filter(c => commandAvailable(c, state));
	if (!q) { return available; }
	const byId = available.filter(c => c.id.startsWith(q));
	const byTitle = available.filter(c => !byId.includes(c) && c.title.toLowerCase().split(/\s+/).some(w => w.startsWith(q)));
	return [...byId, ...byTitle];
}

/** Split composer text into a slash command and the rest: "/attempt my answer" → { id: 'attempt', rest: 'my answer' }. */
function parseSlash(text) {
	const match = /^\/([a-z]+)(?:\s+([\s\S]*))?$/.exec(String(text || '').trim());
	if (!match || !CHAT_COMMANDS.some(c => c.id === match[1])) { return null; }
	return { id: match[1], rest: (match[2] || '').trim() };
}

/**
 * A user turn's own words and the editor context appended to it (see
 * editorContext), so the panel can fold the context away. Self-contained:
 * the webview runs this exact source.
 */
function splitContext(content) {
	const text = String(content || '');
	const marker = '\n\n---\nEditor context (shared from Regalia Code):\n';
	const at = text.indexOf(marker);
	return at < 0 ? { text, context: '' } : { text: text.slice(0, at), context: text.slice(at + marker.length) };
}

/**
 * Markdown → HTML for chat replies: headings, emphasis, inline and fenced
 * code (with a language label and Copy button), links, lists (nested, task
 * items), quotes, tables and rules. Every piece of text is escaped first and
 * no raw HTML passes; links are kept only for http(s) and mailto. An
 * unclosed fence (a reply cut off mid-block) runs to the end. Self-contained:
 * the webview runs this exact source, so it may not use anything outside it.
 */
function renderMarkdown(source) {
	const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
	const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)[^`]*$/;
	const HEADING = /^ {0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
	const RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
	const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
	const QUOTE = /^ {0,3}>\s?(.*)$/;
	const TABLE_RULE = /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/;
	const indentOf = line => line.match(/^\s*/)[0].replace(/\t/g, '    ').length;

	function inline(text) {
		return String(text).split(/(`[^`\n]+`)/).map((part, i) => {
			if (i % 2) { return `<code>${esc(part.slice(1, -1))}</code>`; }
			const kept = [];
			const keep = html => `\u0001${kept.push(html) - 1}\u0001`;
			let s = esc(part.replace(/\u0001/g, ''));
			s = s.replace(/\[([^\]\n]+)\]\(((?:https?:\/\/|mailto:)[^\s)]+)\)/g, (_, label, url) => keep(`<a href="${url}" data-href="${url}" title="${url}">${label}</a>`));
			s = s.replace(/(^|[\s(])(https?:\/\/[^\s<]*[^\s<.,:;!?'")\]])/g, (_, lead, url) => lead + keep(`<a href="${url}" data-href="${url}">${url}</a>`));
			s = s.replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, '<strong>$1</strong>').replace(/(^|[^\w])__(?=\S)([\s\S]*?\S)__(?!\w)/g, '$1<strong>$2</strong>');
			s = s.replace(/(^|[^\w*])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![\w*])/g, '$1<em>$2</em>').replace(/(^|[^\w])_(?=[^\s_])([^_\n]*?[^\s_])_(?!\w)/g, '$1<em>$2</em>');
			s = s.replace(/~~(?=\S)([^~\n]*?\S)~~/g, '<del>$1</del>');
			return s.replace(/\u0001(\d+)\u0001/g, (_, n) => kept[Number(n)]);
		}).join('');
	}

	function cells(row) {
		const trimmed = row.trim().replace(/^\|/, '').replace(/\|$/, '');
		return trimmed.split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, '|'));
	}

	function list(lines) {
		const base = indentOf(lines[0]);
		const ordered = /^\d/.test(ITEM.exec(lines[0])[2]);
		const items = [];
		for (const line of lines) {
			const match = ITEM.exec(line);
			if (match && indentOf(line) < base + 2) {
				items.push({ first: match[3], width: match[1].length + match[2].length + 1, rest: [] });
			} else if (items.length) {
				items.at(-1).rest.push(line);
			}
		}
		const body = items.map(item => {
			let first = item.first;
			let task = '';
			const box = /^\[([ xX])\]\s+(.*)$/.exec(first);
			if (box) { task = box[1] === ' ' ? '<span class="task" aria-label="To do">☐</span> ' : '<span class="task done" aria-label="Done">☑</span> '; first = box[2]; }
			const rest = item.rest.map(line => line.replace(new RegExp(`^ {0,${item.width}}`), ''));
			const lead = [first];
			while (rest.length && rest[0].trim() && !ITEM.test(rest[0]) && !FENCE.test(rest[0])) { lead.push(rest.shift().trim()); }
			const more = rest.join('\n').trim() ? renderMarkdown(rest.join('\n')) : '';
			return `<li${box ? ' class="task-item"' : ''}>${task}${lead.map(inline).join('<br>')}${more}</li>`;
		}).join('');
		const start = ordered ? Number.parseInt(ITEM.exec(lines[0])[2], 10) : 1;
		return ordered ? `<ol${start !== 1 ? ` start="${start}"` : ''}>${body}</ol>` : `<ul>${body}</ul>`;
	}

	const lines = String(source || '').replace(/\r\n?/g, '\n').split('\n');
	const out = [];
	let i = 0;
	const startsBlock = (line, next) => FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || ITEM.test(line) || (line.includes('|') && TABLE_RULE.test(next || '') && (next || '').includes('-'));
	while (i < lines.length) {
		const line = lines[i];
		if (!line.trim()) { i++; continue; }
		const fence = FENCE.exec(line);
		if (fence) {
			const body = [];
			i++;
			while (i < lines.length && !(lines[i].trim().startsWith(fence[1][0].repeat(fence[1].length)) && /^\s*([`~])\1*\s*$/.test(lines[i]))) { body.push(lines[i]); i++; }
			i++;
			const lang = fence[2] || 'text';
			out.push(`<div class="code"><div class="code-head"><span>${esc(lang)}</span><button class="copy" type="button" title="Copy code">Copy</button></div><pre><code>${esc(body.join('\n'))}</code></pre></div>`);
			continue;
		}
		const heading = HEADING.exec(line);
		if (heading) { out.push(`<h${heading[1].length}>${inline(heading[2])}</h${heading[1].length}>`); i++; continue; }
		if (RULE.test(line)) { out.push('<hr>'); i++; continue; }
		if (QUOTE.test(line)) {
			const body = [];
			while (i < lines.length && lines[i].trim() && QUOTE.test(lines[i])) { body.push(QUOTE.exec(lines[i])[1]); i++; }
			out.push(`<blockquote>${renderMarkdown(body.join('\n'))}</blockquote>`);
			continue;
		}
		if (line.includes('|') && i + 1 < lines.length && lines[i + 1].includes('-') && TABLE_RULE.test(lines[i + 1])) {
			const head = cells(line);
			const align = cells(lines[i + 1]).map(c => c.endsWith(':') ? (c.startsWith(':') ? 'center' : 'right') : '');
			i += 2;
			const rows = [];
			while (i < lines.length && lines[i].trim() && lines[i].includes('|')) { rows.push(cells(lines[i])); i++; }
			const cell = (tag, text, n) => `<${tag}${align[n] ? ` class="al-${align[n]}"` : ''}>${inline(text)}</${tag}>`;
			out.push(`<div class="table"><table><thead><tr>${head.map((c, n) => cell('th', c, n)).join('')}</tr></thead><tbody>${rows.map(r => `<tr>${head.map((_, n) => cell('td', r[n] || '', n)).join('')}</tr>`).join('')}</tbody></table></div>`);
			continue;
		}
		if (ITEM.test(line)) {
			const block = [];
			const base = indentOf(line);
			const kind = l => /^\d/.test(ITEM.exec(l)[2]);
			const ordered = kind(line);
			while (i < lines.length) {
				const current = lines[i];
				if (!current.trim()) {
					const next = lines.slice(i + 1).find(l => l.trim());
					if (next !== undefined && (indentOf(next) > base || (ITEM.test(next) && indentOf(next) >= base))) { block.push(current); i++; continue; }
					break;
				}
				if (block.length && indentOf(current) <= base && !ITEM.test(current) && (!block.at(-1).trim() || startsBlock(current, lines[i + 1]))) { break; }
				if (ITEM.test(current) && (indentOf(current) < base || (indentOf(current) < base + 2 && kind(current) !== ordered))) { break; }
				block.push(current);
				i++;
			}
			out.push(list(block));
			continue;
		}
		const para = [];
		while (i < lines.length && lines[i].trim() && (!para.length || !startsBlock(lines[i], lines[i + 1]))) { para.push(lines[i].trim()); i++; }
		out.push(`<p>${para.map(inline).join('<br>')}</p>`);
	}
	return out.join('');
}

module.exports = { editorContext, pollRun, stepLabel, LIMITS, CHAT_COMMANDS, commandAvailable, filterCommands, parseSlash, splitContext, renderMarkdown, CHAT_TIERS };
