'use strict';

// regalia-code://regalia.regalia/<action>?quest=q_… — links from the dashboard
// ("Open in Regalia Code"). Only these two actions and a well-formed quest id
// are accepted; anything else is ignored rather than guessed at.

const QUEST = /^q_[0-9a-f]{32}$/;
const ACTIONS = new Set(['open', 'chat']);

function parseRegaliaUri(uri) {
	const action = String(uri?.path || '').replace(/^\/+|\/+$/g, '').toLowerCase();
	if (!ACTIONS.has(action)) { return null; }
	const quest = new URLSearchParams(String(uri?.query || '')).get('quest');
	if (!quest || !QUEST.test(quest)) { return null; }
	return { action, questId: quest };
}

module.exports = { parseRegaliaUri };
