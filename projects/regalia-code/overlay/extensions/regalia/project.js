'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');
const crypto = require('node:crypto');
const { dashboardUrl, entityId } = require('./api');

function validateMarker(marker) {
	if (!marker || marker.version !== 1) {
		throw new Error('Unsupported .regalia/quest.json format.');
	}
	if (marker.dashboardId !== undefined && !/^[a-f0-9]{24}$/.test(marker.dashboardId)) {
		throw new Error('Invalid dashboard identity in .regalia/quest.json.');
	}
	return {
		version: 1, questId: entityId(marker.questId, 'q'),
		...(marker.arcId ? { arcId: entityId(marker.arcId, 'a') } : {}),
		dashboardUrl: dashboardUrl(marker.dashboardUrl),
		...(marker.dashboardId ? { dashboardId: marker.dashboardId } : {})
	};
}

async function markerPath(folder, create = false) {
	const root = await fs.realpath(folder);
	const directory = path.join(root, '.regalia');
	if (create) {
		await fs.mkdir(directory, { recursive: true });
	}
	const realDirectory = await fs.realpath(directory);
	if (path.dirname(realDirectory) !== root) {
		throw new Error('The .regalia directory must be inside the project folder.');
	}
	const target = path.join(realDirectory, 'quest.json');
	try {
		const stat = await fs.lstat(target);
		if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 8192) {
			throw new Error('Quest marker must be a small regular JSON file.');
		}
	} catch (error) {
		if (error.code !== 'ENOENT') { throw error; }
	}
	return target;
}

async function readMarker(folder) {
	try {
		return validateMarker(JSON.parse(await fs.readFile(await markerPath(folder), 'utf8')));
	} catch (error) {
		if (error.code === 'ENOENT') { return null; }
		throw error;
	}
}

async function writeMarker(folder, data) {
	const marker = validateMarker(data);
	const target = await markerPath(folder, true);
	const temporary = `${target}.${crypto.randomUUID()}.tmp`;
	try {
		await fs.writeFile(temporary, `${JSON.stringify(marker, null, 2)}\n`, { flag: 'wx' });
		await fs.rename(temporary, target);
	} finally {
		await fs.rm(temporary, { force: true });
	}
	return marker;
}

function projectPath(vaultRoot, relativePath) {
	if (typeof vaultRoot !== 'string' || !path.isAbsolute(vaultRoot) || typeof relativePath !== 'string' || !relativePath) {
		throw new Error('The dashboard must return a local vault path and project path.');
	}
	const root = path.resolve(vaultRoot);
	const target = path.resolve(root, relativePath);
	const relative = path.relative(root, target);
	if (!relative || relative.startsWith(`..${path.sep}`) || relative === '..' || path.isAbsolute(relative)) {
		throw new Error('Project path escapes the vault.');
	}
	return target;
}

module.exports = { readMarker, writeMarker, validateMarker, projectPath };
