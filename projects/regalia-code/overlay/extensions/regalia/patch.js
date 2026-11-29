'use strict';

// Minimal unified-diff reader for reviewing a dispatch's staged git patch in
// the editor's native diff view. Pure; it never writes files (the dashboard's
// own apply does that, behind its review gate).

function stripPrefix(file) {
	if (!file || file === '/dev/null') { return null; }
	return file.replace(/^"|"$/g, '').replace(/^[ab]\//, '');
}

/** Split a git patch into per-file entries with their hunks. */
function parseUnifiedDiff(text) {
	const files = [];
	let file = null;
	let hunk = null;
	for (const line of String(text || '').split('\n')) {
		if (line.startsWith('diff --git ')) {
			const match = /^diff --git (?:"?a\/(.+?)"?) (?:"?b\/(.+?)"?)$/.exec(line);
			file = { oldPath: match?.[1] || null, newPath: match?.[2] || null, hunks: [], binary: false, isNew: false, isDelete: false };
			files.push(file);
			hunk = null;
			continue;
		}
		if (!file) { continue; }
		if (line.startsWith('new file mode')) { file.isNew = true; continue; }
		if (line.startsWith('deleted file mode')) { file.isDelete = true; continue; }
		if (line.startsWith('Binary files') || line.startsWith('GIT binary patch')) { file.binary = true; continue; }
		if (!hunk && line.startsWith('--- ')) { file.oldPath = stripPrefix(line.slice(4).trim()) ?? file.oldPath; if (line.slice(4).trim() === '/dev/null') { file.isNew = true; } continue; }
		if (!hunk && line.startsWith('+++ ')) { file.newPath = stripPrefix(line.slice(4).trim()) ?? file.newPath; if (line.slice(4).trim() === '/dev/null') { file.isDelete = true; } continue; }
		const header = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line);
		if (header) {
			hunk = { oldStart: Number(header[1]), oldLines: header[2] === undefined ? 1 : Number(header[2]), newStart: Number(header[3]), newLines: header[4] === undefined ? 1 : Number(header[4]), lines: [] };
			file.hunks.push(hunk);
			continue;
		}
		if (hunk && (line.startsWith(' ') || line.startsWith('+') || line.startsWith('-') || line.startsWith('\\'))) {
			hunk.lines.push(line);
		} else if (hunk && line === '') {
			// A trailing blank line closes the patch; a context line is never empty.
			hunk = null;
		}
	}
	return files.map(f => ({ ...f, path: f.isDelete ? f.oldPath : f.newPath }));
}

/** Apply one file's hunks to its old text. Throws when the context does not match. */
function applyFilePatch(oldText, filePatch) {
	if (filePatch.binary) { throw new Error(`${filePatch.path} is binary; review it in the dashboard.`); }
	if (filePatch.isDelete) { return ''; }
	const crlf = /\r\n/.test(oldText || '');
	const source = (oldText || '').replace(/\r\n/g, '\n');
	const hadFinalNewline = source.endsWith('\n');
	const lines = source === '' ? [] : source.replace(/\n$/, '').split('\n');
	const out = [];
	let cursor = 0;
	// "\ No newline at end of file" after a new-side line ('+' or ' ') means the
	// new file ends without one; after a '-' it only describes the old file.
	let newNoEol = false;
	for (const hunk of filePatch.hunks) {
		const start = hunk.oldLines === 0 ? hunk.oldStart : hunk.oldStart - 1;
		if (start < cursor || start > lines.length) { throw new Error(`Patch does not fit ${filePatch.path}.`); }
		out.push(...lines.slice(cursor, start));
		cursor = start;
		let previous = '';
		for (const line of hunk.lines) {
			const mark = line[0];
			const body = line.slice(1);
			if (mark === '\\') {
				if (previous === '+' || previous === ' ') { newNoEol = true; }
				continue;
			}
			if (mark === ' ' || mark === '-') {
				if (lines[cursor] !== body) { throw new Error(`Patch context does not match ${filePatch.path} at line ${cursor + 1}.`); }
				cursor++;
				if (mark === ' ') { out.push(body); }
			} else if (mark === '+') {
				out.push(body);
			}
			previous = mark;
		}
	}
	const reachedEnd = cursor >= lines.length;
	out.push(...lines.slice(cursor));
	const finalNewline = reachedEnd ? !newNoEol : hadFinalNewline;
	const text = out.join('\n') + (out.length && finalNewline ? '\n' : '');
	return crlf ? text.replace(/\n/g, '\r\n') : text;
}

module.exports = { parseUnifiedDiff, applyFilePatch };
