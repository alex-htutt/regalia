'use strict';

// Runs quest checks locally and turns the results into an evidence record.
// No vscode dependency: the editor streams `onData` into a terminal tab.

const { spawn, execFile } = require('node:child_process');
const { promisify } = require('node:util');
const { commandFor } = require('./checks');
const executeFile = promisify(execFile);

const TAIL_BYTES = 64 * 1024;

function killTree(child) {
	if (!child.pid) { return; }
	if (process.platform === 'win32') {
		execFile('taskkill', ['/pid', String(child.pid), '/T', '/F'], () => {});
	} else {
		try { process.kill(-child.pid, 'SIGKILL'); } catch { try { child.kill('SIGKILL'); } catch { /* gone */ } }
	}
}

/** Run one shell command; resolves (never rejects) with exit, timing and a tail of output. */
function runCommand({ cmd, cwd, timeout = 120, onData = () => {}, env }) {
	return new Promise(resolve => {
		const started = Date.now();
		let output = '';
		let timedOut = false;
		const keep = chunk => {
			const text = chunk.toString();
			onData(text);
			output += text;
			if (output.length > TAIL_BYTES * 2) { output = output.slice(-TAIL_BYTES); }
		};
		// NODE_TEST_CONTEXT turns a nested `node --test` into a reporter for its
		// parent (exit 0 on failure); a check must behave as it does in a terminal.
		const childEnv = { ...(env || process.env) };
		delete childEnv.NODE_TEST_CONTEXT;
		let child;
		try {
			child = spawn(cmd, { cwd, shell: true, env: childEnv, windowsHide: true, detached: process.platform !== 'win32' });
		} catch (error) {
			resolve({ exit: null, ms: 0, timedOut: false, output: String(error.message), error: error.message });
			return;
		}
		const timer = setTimeout(() => { timedOut = true; killTree(child); }, Math.max(1, timeout) * 1000);
		child.stdout.on('data', keep);
		child.stderr.on('data', keep);
		child.on('error', error => keep(`\n${error.message}\n`));
		child.on('close', code => {
			clearTimeout(timer);
			resolve({ exit: timedOut ? null : code, ms: Date.now() - started, timedOut, output: output.slice(-TAIL_BYTES) });
		});
	});
}

function matchesPass(check, result) {
	if (result.timedOut || result.exit !== 0) { return false; }
	if (!check.pass) { return true; }
	try { return new RegExp(check.pass, 'm').test(result.output); } catch { return false; }
}

/** Run checks in order (all of them: a later failure is still worth seeing). */
async function runChecks(checks, cwd, { onData = () => {}, platform = process.platform } = {}) {
	const results = [];
	for (const check of checks) {
		const cmd = commandFor(check.cmd, platform);
		onData(`\r\n$ ${cmd}\r\n`);
		const result = await runCommand({ cmd, cwd, timeout: check.timeout, onData });
		const passed = matchesPass(check, result);
		onData(`\r\n[${check.name}: ${passed ? 'passed' : result.timedOut ? 'timed out' : `failed, exit ${result.exit}`} in ${(result.ms / 1000).toFixed(1)}s]\r\n`);
		results.push({ id: check.id, name: check.name, cmd, ...result, passed });
	}
	return results;
}

async function gitState(cwd) {
	try {
		const { stdout: commit } = await executeFile('git', ['rev-parse', '--short=12', 'HEAD'], { cwd, windowsHide: true });
		const { stdout: status } = await executeFile('git', ['status', '--porcelain'], { cwd, windowsHide: true });
		return { commit: commit.trim(), dirty: Boolean(status.trim()) };
	} catch { return null; }
}

/** One proof line (≤240 chars) for the finish form. */
function summarize(results, git) {
	const parts = results.map(r => `${r.name}: ${r.passed ? 'pass' : r.timedOut ? 'timeout' : `fail (exit ${r.exit})`}`);
	const where = git ? ` · ${git.commit}${git.dirty ? '+dirty' : ''}` : '';
	return `${parts.join(', ') || 'no checks'}${where}`.slice(0, 240);
}

function logText(results, git) {
	const head = [`Regalia check run ${new Date().toISOString()}`, git ? `commit ${git.commit}${git.dirty ? ' (uncommitted changes)' : ''}` : 'not a git repository', ''];
	return head.concat(results.flatMap(r => [
		`=== ${r.name} — ${r.passed ? 'PASS' : 'FAIL'} — exit ${r.exit}${r.timedOut ? ' (timed out)' : ''} — ${r.ms} ms`,
		`$ ${r.cmd}`, r.output, ''
	])).join('\n');
}

function evidence(results, git, logId) {
	return {
		summary: summarize(results, git),
		passed: results.length > 0 && results.every(r => r.passed),
		commit: git?.commit || '', dirty: Boolean(git?.dirty),
		...(logId ? { log: logId } : {}),
		checks: results.map(r => ({ id: r.id, name: r.name, exit: r.exit, passed: r.passed, ms: r.ms, timed_out: r.timedOut }))
	};
}

module.exports = { runCommand, runChecks, matchesPass, gitState, summarize, logText, evidence, TAIL_BYTES };
