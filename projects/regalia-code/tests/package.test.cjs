const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const distribution = path.join(__dirname, '../VSCode-win32-x64');
const application = path.join(distribution, 'resources/app');

test('Windows distribution contains its runtime, extensions and matching release files', {
	skip: !fs.existsSync(path.join(application, 'product.json')) && 'Build the Windows package first'
}, () => {
	const product = JSON.parse(fs.readFileSync(path.join(application, 'product.json'), 'utf8'));
	// Open VSX copies of Microsoft's extensions need their proposed APIs allowed (Jupyter's kernel picker uses notebookKernelSource).
	assert.ok(product.extensionEnabledApiProposals?.['ms-toolsai.jupyter']?.includes('notebookKernelSource'), 'Jupyter may use its kernel-source API');
	assert.ok(product.extensionEnabledApiProposals?.['ms-python.python']?.includes('terminalShellEnv'), 'Python may use its terminal API');
	const manifest = JSON.parse(fs.readFileSync(path.join(application, 'package.json'), 'utf8'));
	const pin = JSON.parse(fs.readFileSync(path.join(__dirname, '../upstream.json'), 'utf8'));
	const themes = JSON.parse(fs.readFileSync(path.join(application, 'extensions/regalia-theme/package.json'), 'utf8'));
	const extension = JSON.parse(fs.readFileSync(path.join(application, 'extensions/regalia/package.json'), 'utf8'));
	const source = path.join(__dirname, '../overlay/extensions/regalia');
	// The build minifies package.json, so its manifest is compared as data.
	assert.deepEqual(extension, JSON.parse(fs.readFileSync(path.join(source, 'package.json'), 'utf8')), 'Bundled extension is current: package.json');
	for (const file of ['api.js', 'discovery.js', 'extension.js', 'project.js', 'home.js', 'recent-projects.js', 'media/home-client.js', 'media/home.css', 'media/regalia.svg',
		'checks.js', 'runner.js', 'setup.js', 'bridge.cjs', 'chat.js', 'chatcore.js', 'dispatches.js', 'patch.js', 'uri.js', 'pet.js']) {
		assert.equal(fs.readFileSync(path.join(application, 'extensions/regalia', file), 'utf8'), fs.readFileSync(path.join(source, file), 'utf8'), `Bundled extension is current: ${file}`);
	}
	assert.deepEqual({
		name: product.nameShort,
		version: product.version,
		commit: product.commit,
		executable: fs.existsSync(path.join(distribution, 'Regalia Code.exe')),
		main: fs.existsSync(path.join(application, manifest.main)),
		runtime: fs.existsSync(path.join(application, 'node_modules.asar')),
		questEntry: fs.existsSync(path.join(application, 'extensions/regalia', extension.main)),
		themes: themes.contributes.themes.map(theme => ({ id: theme.id, exists: fs.existsSync(path.join(application, 'extensions/regalia-theme', theme.path)) })),
		copilotSdk: fs.existsSync(path.join(application, 'extensions/copilot/node_modules/@github/copilot/sdk/index.js'))
	}, {
		name: 'Regalia Code', version: pin.version, commit: pin.commit,
		executable: true, main: true, runtime: true, questEntry: true,
		themes: [{ id: 'Regalia Dark', exists: true }, { id: 'Regalia Light', exists: true }], copilotSdk: true
	});
	for (const [relative, expected] of Object.entries(product.checksums)) {
		const actual = crypto.createHash('sha256').update(fs.readFileSync(path.join(application, 'out', relative))).digest('base64').replace(/=+$/, '');
		assert.equal(actual, expected, `Release checksum: ${relative}`);
	}
});
