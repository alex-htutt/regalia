'use strict';

function questNodes(quests) {
	return quests.filter(quest => quest.status !== 'archived').map(quest => ({
		kind: 'quest', id: quest.id, questId: quest.id, label: quest.title,
		description: quest.status === 'active' ? `${quest.progress.cleared}/${quest.progress.stages} stages · ${quest.xp} XP` : quest.status,
		tooltip: quest.error || quest.current || quest.title,
		icon: { active: 'circle-outline', complete: 'pass', forging: 'sync~spin', error: 'warning' }[quest.status] || 'circle-outline',
		expandable: quest.status === 'active' || quest.status === 'complete'
	}));
}

function stageNodes(quest) {
	return (quest.stages || []).map((stage, index) => ({
		kind: stage.cleared ? 'clearedStage' : 'stage', id: `${quest.id}/stage/${index}`, questId: quest.id, stage: index,
		label: stage.title, description: stage.cleared ? 'verified' : `${stage.kind || 'do'} · ${stage.target_min || 20} min`,
		tooltip: [stage.starter, stage.done_when].filter(Boolean).join('\n'),
		icon: stage.cleared ? 'pass' : index === quest.active_stage ? 'play-circle' : 'circle-outline',
		expandable: Boolean((stage.checkpoints || []).length), current: index === quest.active_stage
	}));
}

function checkpointNodes(quest, index) {
	const stage = quest.stages[index];
	return (stage.checkpoints || []).map(checkpoint => ({
		kind: stage.cleared ? 'clearedCheckpoint' : 'checkpoint', id: `${quest.id}/${index}/${checkpoint.id}`,
		questId: quest.id, stage: index, checkpoint: checkpoint.id,
		label: checkpoint.text, tooltip: checkpoint.text, done: Boolean(checkpoint.done), expandable: false
	}));
}

function arcNodes(arcs) {
	return arcs.filter(arc => arc.status !== 'archived').map(arc => ({
		kind: 'arc', id: arc.id, arcId: arc.id, label: arc.title,
		description: arc.job?.error ? 'error' : arc.job ? `${arc.job.kind}…` : `${arc.done}/${arc.concepts} · ${arc.phase}`,
		tooltip: arc.job?.error || arc.title, icon: arc.job?.error ? 'warning' : arc.job ? 'sync~spin' : 'type-hierarchy', expandable: true
	}));
}

function conceptNodes(arc) {
	return (arc.concepts || []).map(concept => ({
		kind: 'concept', id: `${arc.id}/${concept.id}`, arcId: arc.id,
		label: concept.title, description: concept.status, tooltip: concept.outcome || concept.title,
		icon: { known: 'pass', done: 'pass', active: 'play-circle', ready: 'circle-outline', locked: 'lock' }[concept.status] || 'circle-outline',
		expandable: false
	}));
}

function currentProgress(quest) {
	const stage = (quest.stages || [])[quest.active_stage || 0];
	if (quest.status !== 'active' || !stage) {
		return { text: quest.title, tooltip: quest.status };
	}
	const checked = (stage.checkpoints || []).filter(checkpoint => checkpoint.done).length;
	return {
		text: `${stage.title} · ${checked}/${(stage.checkpoints || []).length}`,
		tooltip: `${quest.title}\n${stage.starter || stage.done_when || ''}`
	};
}

/** A quest whose plan has code in it (mirrors quest_projects.wants_project). */
function hasCode(quest) {
	const setup = quest?.setup || {};
	return Boolean((setup.stack && setup.stack !== 'none') || setup.files?.length || setup.checks?.length);
}

module.exports = { questNodes, stageNodes, checkpointNodes, arcNodes, conceptNodes, currentProgress, hasCode };
