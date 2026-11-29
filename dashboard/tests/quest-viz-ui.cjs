// Run with node --test tests/quest-viz-ui.cjs (requires the editor checkout's Playwright and Edge).
// Guide figures (```viz → static/vizkit.js): they render in the quest guide,
// redraw on input, size their frame, show a fixable error, and stay sandboxed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const readline = require('node:readline');
const { chromium } = require('../../projects/regalia-code/vscode/node_modules/playwright-core');

test('guide figures render, redraw, report errors and stay sandboxed', { timeout: 90000 }, async t => {
	const scratch = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-viz-ui-'));
	await fs.mkdir(path.join(scratch, 'vault'), { recursive: true });
	await fs.writeFile(path.join(scratch, 'vault', 'Home.md'), '# Home\n');
	const serverCode = String.raw`
import os, sys, json
from pathlib import Path
os.environ['REGALIA_UPDATE_CHECK'] = '0'
scratch = Path(sys.argv[1])
os.environ['REGALIA_VAULT'] = str(scratch / 'vault')
os.environ['REGALIA_INSTANCE_DIR'] = str(scratch / 'instances')
import paths
paths.data_dir = lambda: scratch / 'state'
paths.data_dir().mkdir()
import app, config, quests
quests.QUESTS_DIR = scratch / 'state' / '.quests'
config.update({'onboarded': True, 'landing_enabled': False,
               'personalization': {'show_jobs': False, 'show_news': False}})
q = quests.create_quest('Practice derivatives', title='Viz check')
quests.apply_plan(q['id'], {'stages': [{'title': 'S1', 'minutes': 20, 'kind': 'do', 'checkpoints': ['c1']}]})
good = '''// title: Slope of x squared
const P = plane({x: [-3, 3], y: [-1, 6]});
P.fn(x => x * x, {label: '$y = x^2$'});
const a = slider('$a$', -2, 2, 1, 0.5);
draw(() => P.point([a(), a() * a()], {label: 'P'}));
readout(() => 'slope ' + fmt(2 * a()) + ' </script><b>not markup</b>');'''
reply, figs = app._quest_split_viz('Move a.\n` + '```' + String.raw`viz\n' + good + '\n` + '```' + String.raw`\n` + '```' + String.raw`viz\n// title: Broken\nplane().vectr([1, 1]);\n` + '```' + String.raw`')
quests.append_chat(q['id'], {'role': 'user', 'content': 'Visualize the slope.'})
quests.append_chat(q['id'], {'role': 'assistant', 'content': reply, 'model': 'test', 'viz': figs})
from werkzeug.serving import make_server
server = make_server('127.0.0.1', 0, app.app, threaded=True)
print(json.dumps({'url': 'http://127.0.0.1:' + str(server.server_port), 'qid': q['id']}), flush=True)
server.serve_forever()
`;
	const python = process.platform === 'win32' ? 'py' : 'python3';
	const server = spawn(python, [...(python === 'py' ? ['-3'] : []), '-u', '-c', serverCode, scratch],
		{ cwd: path.resolve(__dirname, '..'), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
	let errors = '';
	server.stderr.on('data', chunk => { errors += chunk; });
	const exited = once(server, 'exit');
	let browser;
	t.after(async () => {
		await browser?.close();
		server.kill(); await exited;
		const target = path.resolve(scratch), temporary = path.resolve(os.tmpdir()) + path.sep;
		assert.ok(target.startsWith(temporary) && path.basename(target).startsWith('regalia-viz-ui-'));
		await fs.rm(target, { recursive: true, force: true });
	});
	const lines = readline.createInterface({ input: server.stdout });
	const first = await Promise.race([once(lines, 'line').then(([line]) => line), exited.then(() => { throw new Error(errors); })]);
	const { url, qid } = JSON.parse(first);
	browser = await chromium.launch({ channel: 'msedge', headless: true });
	const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
	// Runs in the figure frames too, where storage is off by design.
	await page.addInitScript(() => { try { sessionStorage.setItem('regalia-booted', '1'); } catch (e) { /* sandboxed frame */ } });
	page.setDefaultTimeout(15000);
	const pageErrors = [];
	page.on('pageerror', error => pageErrors.push(error.message));
	await page.route('**/*', route => route.request().url().startsWith(url) ? route.continue() : route.abort());
	await page.goto(url);
	await page.evaluate(id => { setView('quests'); qxSelect(id); }, qid);
	const frames = page.locator('iframe.qx-viz-frame');
	await frames.nth(1).waitFor();
	assert.equal(await frames.count(), 2);
	assert.equal(await frames.first().getAttribute('sandbox'), 'allow-scripts');

	const good = await (await frames.first().elementHandle()).contentFrame();
	const readout = () => good.locator('.viz-readout').textContent();
	await good.locator('.viz-readout').waitFor();
	assert.match(await readout(), /slope 2 <\/script><b>not markup<\/b>/, 'a </script> in figure code stays text');
	await good.locator('input[type=range]').fill('-1.5');
	await page.waitForFunction(() => true);
	assert.match(await readout(), /slope −3 /, 'moving a slider redraws');
	await page.waitForFunction(() => parseInt(document.querySelector('iframe.qx-viz-frame').style.height) !== 360);
	const h = parseInt(await frames.first().evaluate(f => f.style.height));
	assert.ok(h > 150 && h < 500, `the frame is sized to its figure (${h}px)`);
	assert.equal(await good.locator('svg path').count() > 0, true);

	// Sandboxed: no access to the page, and the CSP blocks network requests.
	assert.equal(await good.evaluate(() => { try { return parent.document ? 'reached' : 'none'; } catch (e) { return 'blocked'; } }), 'blocked');
	assert.equal(await good.evaluate(() => fetch('/api/quests').then(() => 'fetched', () => 'blocked')), 'blocked');

	const err = page.locator('.qx-viz-err').nth(1);
	await err.getByRole('button', { name: 'Ask the guide to fix it' }).waitFor();
	assert.match(await err.textContent(), /vectr is not a function/);
	assert.equal(await page.locator('.qx-viz-err').first().isHidden(), true);
	assert.ok(await page.getByRole('button', { name: 'Visualize it', exact: true }).isVisible());

	await page.setViewportSize({ width: 390, height: 844 });
	await page.waitForTimeout(300);
	assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no horizontal overflow at phone width');
	// Playwright reports frame errors too; the broken figure's is expected.
	assert.deepEqual(pageErrors.filter(m => !/vectr is not a function/.test(m)), []);
});
