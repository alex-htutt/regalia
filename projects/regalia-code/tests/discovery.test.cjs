const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { discover, probe, localAddress, selectDashboard, sameDashboard } = require('../overlay/extensions/regalia/discovery');

const info = (id, port) => ({ app: 'regalia', protocol: 1, dashboard_id: id.repeat(24), instance_id: id.repeat(32), vault_root: `C:\\Vault-${id}`, url: `http://127.0.0.1:${port}`, started: Number(port) });

test('discovery probes live local records and ignores stale, malformed and remote records', async t => {
	const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-discovery-'));
	t.after(() => fs.rm(directory, { recursive: true, force: true }));
	const first = info('a', 12341);
	const second = info('b', 12342);
	const stale = { ...info('c', 12343), instance_id: 'd'.repeat(32) };
	for (const record of [first, second, stale, { ...info('e', 12344), url: 'http://example.com:12344' }]) {
		await fs.writeFile(path.join(directory, `${record.instance_id}.json`), JSON.stringify(record));
	}
	await fs.writeFile(path.join(directory, `${'f'.repeat(32)}.json`), '{broken');
	const calls = [];
	const fetcher = async url => {
		calls.push(url);
		const live = [first, second, info('c', 12343)].find(record => url === `${record.url}/api/editor/instance`);
		if (!live) { throw new Error('Offline'); }
		return Response.json(live);
	};
	const found = await discover({ directory, configured: first.url, fetcher, legacy: false });
	assert.deepEqual(found.map(record => record.url), [second.url, first.url]);
	assert.equal(calls.filter(url => url === `${first.url}/api/editor/instance`).length, 1);
	assert.ok(!calls.some(url => url.includes('example.com')));
	assert.ok(!calls.some(url => url.startsWith(`${stale.url}/api/settings`)), 'Stale instance cannot fall back to legacy identity');
});

test('legacy dashboards are validated and remote addresses require manual configuration', async () => {
	const fetcher = async url => {
		if (url.endsWith('/api/editor/instance')) { return new Response('Not found', { status: 404 }); }
		return Response.json(url.endsWith('/api/settings') ? { vault_root: 'C:\\Vault' } : { quests: [] });
	};
	assert.equal((await probe('http://127.0.0.1:54321', null, fetcher)).legacy, true);
	assert.equal(await probe('http://127.0.0.1:54321', { instance_id: 'a'.repeat(32) }, fetcher), null);
	for (const url of ['https://example.com', 'http://192.168.1.1', 'http://localhost.evil.test', 'file:///tmp/x']) { assert.equal(localAddress(url), false); }
	for (const url of ['http://localhost:5000', 'http://127.0.0.1:12345', 'http://[::1]:54321']) { assert.equal(localAddress(url), true); }
});

test('selection follows a vault across ports and never guesses between unrelated dashboards', () => {
	const old = info('a', 11111);
	const restarted = { ...old, url: 'http://127.0.0.1:22222', instance_id: 'c'.repeat(32) };
	const other = info('b', 33333);
	assert.equal(selectDashboard([other, restarted], old.url, old), restarted);
	assert.equal(selectDashboard([other], old.url, old), undefined);
	assert.equal(selectDashboard([other, restarted], old.url), undefined);
	assert.equal(selectDashboard([other, restarted], other.url), other);
	assert.equal(selectDashboard([restarted], old.url), restarted);
	assert.equal(sameDashboard(old, { vault_root: 'c:/vault-A' }), true);
	assert.equal(sameDashboard({ vault_root: '/Vault' }, { vault_root: '/vault' }), false);
});

test('recent records are checked before older crash leftovers', async t => {
	const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'regalia-discovery-many-'));
	t.after(() => fs.rm(directory, { recursive: true, force: true }));
	for (let index = 1; index <= 35; index++) {
		const instance_id = index.toString(16).padStart(32, '0');
		const file = path.join(directory, `${instance_id}.json`);
		await fs.writeFile(file, JSON.stringify({ ...info('a', 15000 + index), instance_id }));
		await fs.utimes(file, new Date(0), new Date(0));
	}
	const live = info('f', 16000);
	await fs.writeFile(path.join(directory, `${live.instance_id}.json`), JSON.stringify(live));
	const found = await discover({ directory, legacy: false, fetcher: async url => {
		if (url === `${live.url}/api/editor/instance`) { return Response.json(live); }
		throw new Error('Offline');
	} });
	assert.deepEqual(found.map(record => record.url), [live.url]);
});
