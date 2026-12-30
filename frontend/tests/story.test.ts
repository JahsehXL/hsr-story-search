import test from 'node:test';
import assert from 'node:assert/strict';
import { buildStoryModel, resolveFullMissionStory, sceneStatusLabel, shareStoryAnchor, shouldShowTrailingExtraDivider, storyBlocks } from '../src/story.ts';
import type { DialogueLine } from '../src/types.ts';

function line(id: string, sequence: number, branch: string, values: Partial<DialogueLine> = {}): DialogueLine {
  return { id, mission_id: '1', script: 'script-a', sequence, position: 0, sentence_id: id, speaker: '角色', text: id, kind: 'dialogue', branch, trigger: '', ...values };
}

function fixture() {
  return [
    line('intro', 0, 'start'),
    line('answer-a', 0, 'start', { kind: 'option', trigger: 'a' }),
    line('answer-b', 0, 'start', { kind: 'option', trigger: 'b' }),
    line('follow-a', 1, 'a'),
    line('follow-b', 2, 'b'),
    line('unrelated', 3, 'else'),
  ];
}

test('storyBlocks splits long passages and keeps resolved hits addressable', () => {
  const lines = Array.from({ length: 1000 }, (_, index) => line(`long-${index}`, 0, 'start'));
  const options = [line('choice-a', 0, 'start', { kind: 'option' }), line('choice-b', 0, 'start', { kind: 'option' })];
  const blocks = storyBlocks([{ kind: 'dialogue', lines }, { kind: 'choice', choice: { id: 'choice-a', options } }]);
  assert.equal(blocks.length, 64);
  assert.ok(blocks.every(block => block.kind === 'choice' || block.lines.length <= 16));
  assert.deepEqual(blocks.flatMap(block => block.kind === 'dialogue' ? block.lines : block.choice.options), [...lines, ...options]);
  assert.equal(blocks.at(-1)?.kind, 'choice');

  const resolved = resolveFullMissionStory(buildStoryModel(fixture()), 'follow-b');
  const rendered = resolved.groups.flatMap(group => storyBlocks(group.segments))
    .flatMap(block => block.kind === 'dialogue' ? block.lines : block.choice.options);
  assert.equal(rendered.some(item => item.id === 'follow-b'), true);
  assert.equal(rendered.some(item => item.id === 'follow-a'), false);
  assert.deepEqual(storyBlocks([]), []);
});

test('sharing follows the selected answer when a branch change hides the original hit', () => {
  const model = buildStoryModel(fixture());
  function anchor(hit: string, choices = {}) {
    const { groups, selections } = resolveFullMissionStory(model, hit, choices);
    return shareStoryAnchor(groups.flatMap(group => group.lines), selections, hit)?.id;
  }
  assert.equal(anchor('answer-a'), 'answer-a');
  assert.equal(anchor('answer-a', { 'answer-a': 'answer-b' }), 'answer-b');
  assert.equal(anchor('follow-b'), 'follow-b');
  assert.equal(anchor('follow-b', { 'answer-a': 'answer-a' }), 'answer-a');
  assert.equal(shareStoryAnchor([line('first', 0, '')], {}, 'missing')?.id, 'first');
  assert.equal(shareStoryAnchor([], {}, 'missing'), undefined);
});

test('shared destinations appear once and a missing target keeps its answer visible', () => {
  const model = buildStoryModel([
    line('a', 0, '', { kind: 'option', trigger: 'shared' }),
    line('b', 0, '', { kind: 'option', trigger: 'shared' }),
    line('c', 0, '', { kind: 'option', trigger: 'unloaded', position: 100 }),
    line('reply', 1, 'shared'),
  ]);
  const resolved = resolveFullMissionStory(model, 'c', { a: 'b' });
  assert.deepEqual(resolved.selections, { a: 'b', c: 'c' });
  assert.deepEqual(resolved.groups.map(group => group.sequence), [0, 1]);
  assert.equal(resolved.groups[0].segments.length, 2);
});

test('resolveFullMissionStory handles cross-script roots, setup nodes, loops, randomizers, and late questions', () => {
  const multiScript = buildStoryModel([
    line('s1-root', 0, '', { script: 'DS01' }),
    line('s2-root', 0, '', { script: 'Act02' }),
    line('s2-opt1', 0, '', { script: 'Act02', kind: 'option', trigger: 'b1' }),
    line('s2-opt2', 0, '', { script: 'Act02', kind: 'option', trigger: 'b2' }),
    line('s2-b1', 1, 'b1', { script: 'Act02' }),
    line('s2-b2', 2, 'b2', { script: 'Act02' }),
    line('s3-root', 0, '', { script: 'DS03' }),
  ]);
  const full = resolveFullMissionStory(multiScript, 's2-b2');
  assert.deepEqual(full.groups.map(g => g.lines[0].id), ['s1-root', 's2-root', 's2-b2', 's3-root']);
  assert.equal(full.selections['s2-opt1'], 's2-opt2');
  assert.deepEqual(resolveFullMissionStory(multiScript, 's2-b2', { 's2-opt1': 's2-opt1' }).groups.map(g => g.lines[0].id), ['s1-root', 's2-root', 's2-b1', 's3-root']);

  const setupNoLines = buildStoryModel([
    line('intro', 1, 'intro'),
    line('answer-a', 2, 'choice', { kind: 'option', trigger: 'shared' }),
    line('answer-b', 2, 'choice', { kind: 'option', trigger: 'shared' }),
    line('hit', 3, 'shared'),
    line('next-scene', 0, '', { script: 'script-b' }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'intro', kind: 'continuation' },
    { script: 'script-a', source: 'intro', target: 'choice', kind: 'continuation' },
  ]);
  for (const answer of ['answer-a', 'answer-b']) {
    assert.deepEqual(resolveFullMissionStory(setupNoLines, 'hit', { 'answer-a': answer }).groups.map(g => g.lines[0].id), ['intro', 'answer-a', 'hit', 'next-scene']);
  }

  const setupLoop = buildStoryModel([
    line('option-a', 1, 'hub', { kind: 'option', trigger: 'first' }),
    line('option-b', 1, 'hub', { kind: 'option', trigger: 'second' }),
    line('response-a', 2, 'first'),
    line('response-b', 3, 'second'),
    line('next-scene', 0, '', { script: 'script-b' }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'setup', kind: 'continuation' },
    { script: 'script-a', source: 'setup', target: 'hub', kind: 'continuation' },
    { script: 'script-a', source: 'first', target: 'hub', kind: 'continuation' },
    { script: 'script-a', source: 'second', target: 'hub', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(setupLoop, 'option-a').groups.map(g => g.lines[0].id), ['option-a', 'response-a', 'next-scene']);
  assert.deepEqual(resolveFullMissionStory(setupLoop, 'option-a', { 'option-a': 'option-b' }).groups.map(g => g.lines[0].id), ['option-a', 'response-b', 'next-scene']);

  const closedLoop = buildStoryModel([
    line('setup', 0, ''),
    line('option-a', 1, 'hub', { kind: 'option', trigger: 'first' }),
    line('option-b', 1, 'hub', { kind: 'option', trigger: 'second' }),
    line('response-a', 2, 'first'),
    line('response-b', 3, 'second'),
  ], [
    { script: 'script-a', source: 'first', target: 'hub', kind: 'continuation' },
    { script: 'script-a', source: 'second', target: 'hub', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(closedLoop).groups.map(g => g.lines[0].id), ['setup', 'option-a', 'response-a']);
  assert.deepEqual(resolveFullMissionStory(closedLoop, '', { 'option-a': 'option-b' }).groups.map(g => g.lines[0].id), ['setup', 'option-a', 'response-b']);

  const randomizer = buildStoryModel([
    line('intro', 0, ''),
    line('agree', 0, '', { kind: 'option', trigger: 'relay-a' }),
    line('decline', 0, '', { kind: 'option', trigger: 'declined' }),
    line('question', 2, 'question'),
    line('exit', 3, 'declined'),
  ], [
    { script: 'script-a', source: 'relay-a', target: 'relay-b', kind: 'continuation' },
    { script: 'script-a', source: 'relay-b', target: 'relay-a', kind: 'continuation' },
    { script: 'script-a', source: 'relay-b', target: 'question', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(randomizer, 'question').groups.map(g => g.lines[0].id), ['intro', 'question']);
  assert.deepEqual(resolveFullMissionStory(randomizer, 'question', { agree: 'decline' }).groups.map(g => g.lines[0].id), ['intro', 'exit']);

  const lateSetup = buildStoryModel([
    line('correct', 1, 'success'),
    line('retry', 2, 'wrong'),
    line('option-a', 6, 'question', { kind: 'option', trigger: 'success' }),
    line('option-b', 6, 'question', { kind: 'option', trigger: 'wrong' }),
  ], [
    { script: 'script-a', source: 'sequence:5', target: 'question', kind: 'continuation' },
    { script: 'script-a', source: 'wrong', target: 'question', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(lateSetup).groups.map(g => g.lines[0].id), ['option-a', 'correct']);
  assert.deepEqual(resolveFullMissionStory(lateSetup, '', { 'option-a': 'option-b' }).groups.map(g => g.lines[0].id), ['option-a', 'retry']);
});

test('mutually exclusive alt branches, inline alt blocks, nested options, and 100-stride cards', () => {
  const simpleAlt = buildStoryModel([
    line('cond-1', 3, 'seq3#alt:1#cond:1', { position: 10000 }),
    line('cond-2', 3, 'seq3#alt:1#cond:2', { position: 10100 }),
  ], [
    { script: 'script-a', source: 'sequence:3', target: 'seq3#alt:1#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:3', target: 'seq3#alt:1#cond:2', kind: 'continuation' },
  ]);
  const defAlt = resolveFullMissionStory(simpleAlt);
  assert.deepEqual(defAlt.groups.map(group => group.lines[0].id), ['cond-1']);
  assert.equal(simpleAlt.altGroups.size, 1);
  assert.deepEqual(resolveFullMissionStory(simpleAlt, 'cond-2').groups.map(group => group.lines[0].id), ['cond-2']);
  const slot = defAlt.groups[0].altSlot!;
  assert.deepEqual(resolveFullMissionStory(simpleAlt, '', {}, { [slot]: simpleAlt.altGroups.get(slot)![1].key }).groups.map(g => g.lines[0].id), ['cond-2']);

  const interrupted = buildStoryModel([
    line('start', 0, '', { position: 0 }),
    line('before', 1, 'hub', { position: 0 }),
    line('alt-1', 1, 'hub#alt:1#cond:1', { position: 10000 }),
    line('alt-2', 1, 'hub#alt:1#cond:2', { position: 10100 }),
    line('after', 1, 'hub', { position: 20000 }),
    line('next-scene', 2, 'ending', { position: 0 }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'hub', kind: 'continuation' },
    { script: 'script-a', source: 'hub', target: 'hub#alt:1#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'hub', target: 'hub#alt:1#cond:2', kind: 'continuation' },
    { script: 'script-a', source: 'hub', target: 'ending', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(interrupted).groups.map(g => g.lines[0].id), ['start', 'before', 'alt-1', 'after', 'next-scene']);
  assert.deepEqual(resolveFullMissionStory(interrupted, 'alt-2').groups.map(g => g.lines[0].id), ['start', 'before', 'alt-2', 'after', 'next-scene']);

  const nestedOpt = buildStoryModel([
    line('cond-1', 0, 'sequence:0#alt:0#cond:1', { position: 0 }),
    line('alt-opt-1', 0, 'sequence:0#alt:0#cond:2', { position: 100, kind: 'option', trigger: 'reply-a' }),
    line('alt-opt-2', 0, 'sequence:0#alt:0#cond:2', { position: 101, kind: 'option', trigger: 'reply-b' }),
    line('reply-a', 1, 'reply-a', { position: 0 }),
    line('reply-b', 2, 'reply-b', { position: 0 }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:0#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:0#cond:2', kind: 'continuation' },
    { script: 'script-a', source: 'reply-b', target: 'deep-b', kind: 'continuation' },
  ]);
  const hitDeep = resolveFullMissionStory(nestedOpt, 'reply-b');
  assert.deepEqual(hitDeep.groups.map(group => group.lines[0].id), ['alt-opt-1', 'reply-b']);
  assert.equal(hitDeep.selections['alt-opt-1'], 'alt-opt-2');

  const stride = buildStoryModel([
    line('c1-a', 0, 'start', { kind: 'option', position: 10000, trigger: 'a' }),
    line('c1-b', 0, 'start', { kind: 'option', position: 10001, trigger: 'b' }),
    line('c2-a', 0, 'start', { kind: 'option', position: 10100, trigger: 'c' }),
  ]);
  assert.equal(stride.groups[0].segments.length, 2);

  // Nested alt branches where parent AND child both carry lines (e.g.《虎克的礼物》Act201090201)
  const nestedAlt = buildStoryModel([
    line('bid-start', 0, '', { position: 40000 }),
    line('bid-parent-1', 0, 'sequence:0#alt:5#cond:1', { position: 50000 }),
    line('bid-c1-1a', 0, 'sequence:0#alt:5#cond:1#cond:1', { position: 50100 }),
    line('bid-c1-1b', 0, 'sequence:0#alt:5#cond:1#cond:1', { position: 50200 }),
    line('bid-c1-2', 0, 'sequence:0#alt:5#cond:1#cond:2', { position: 50300 }),
    line('bid-c2-1', 0, 'sequence:0#alt:5#cond:2#cond:1', { position: 50400 }),
    line('bid-c2-2', 0, 'sequence:0#alt:5#cond:2#cond:2', { position: 50600 }),
    line('bid-next', 1, '201090201_next', { position: 0 }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:5#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:5#cond:1#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:5#cond:1#cond:2', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:5#cond:2#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:5#cond:2#cond:2', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0#alt:5#cond:1#cond:1', target: '201090201_next', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0#alt:5#cond:1#cond:2', target: '201090201_next', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0#alt:5#cond:2#cond:1', target: '201090201_next', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0#alt:5#cond:2#cond:2', target: '201090201_next', kind: 'continuation' },
  ]);
  const altSlot = nestedAlt.groups.find(g => g.altSlot)!.altSlot!;
  const leaves = nestedAlt.altGroups.get(altSlot)!;
  assert.deepEqual(leaves.map(g => g.altTag), ['cond:1#cond:1', 'cond:1#cond:2', 'cond:2#cond:1', 'cond:2#cond:2']);
  assert.deepEqual(resolveFullMissionStory(nestedAlt, 'bid-c1-1a').groups.map(g => g.lines[0].id), ['bid-start', 'bid-parent-1', 'bid-c1-1a', 'bid-next']);
  assert.deepEqual(resolveFullMissionStory(nestedAlt, 'bid-parent-1').groups.map(g => g.lines[0].id), ['bid-start', 'bid-parent-1', 'bid-c1-1a', 'bid-next']);
  assert.deepEqual(resolveFullMissionStory(nestedAlt, 'bid-c1-2').groups.map(g => g.lines[0].id), ['bid-start', 'bid-parent-1', 'bid-c1-2', 'bid-next']);
  assert.deepEqual(resolveFullMissionStory(nestedAlt, '', {}, { [altSlot]: leaves[2].key }).groups.map(g => g.lines[0].id), ['bid-start', 'bid-c2-1', 'bid-next']);

  // Parent lines both before AND after a nested alt branch remain in chronological position order
  const parentSandwich = buildStoryModel([
    line('root', 0, '', { position: 0 }),
    line('p-before', 0, 'sequence:0#alt:1#cond:1', { position: 100 }),
    line('child-a', 0, 'sequence:0#alt:1#cond:1#cond:1', { position: 200 }),
    line('child-b', 0, 'sequence:0#alt:1#cond:1#cond:2', { position: 300 }),
    line('p-after', 0, 'sequence:0#alt:1#cond:1', { position: 400 }),
    line('other', 0, 'sequence:0#alt:1#cond:2', { position: 500 }),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:1#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:1#cond:1#cond:1', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:1#cond:1#cond:2', kind: 'continuation' },
    { script: 'script-a', source: 'sequence:0', target: 'sequence:0#alt:1#cond:2', kind: 'continuation' },
  ]);
  assert.deepEqual(resolveFullMissionStory(parentSandwich, 'child-a').groups.map(g => g.lines[0].id), ['root', 'p-before', 'child-a', 'p-after']);
});

test('scene labels and trailing extra divider avoid clutter across storyline scripts', () => {
  const ordered = new Set(['Story/Discussion/Mission/1054706/DS105470630.json', 'Recovered/Mission/1054706/1570628.json']);
  assert.equal(sceneStatusLabel('Recovered/Mission/1054706/1570628.json'), '');
  assert.equal(sceneStatusLabel('Recovered/Mission/1054706/1570635.json'), '');
  assert.equal(sceneStatusLabel('Story/BattlePerformance/123/B.json'), '战斗对白');
  assert.equal(sceneStatusLabel('DS.json', '比试中的战斗对白'), '比试中的战斗对白');

  assert.equal(shouldShowTrailingExtraDivider(undefined, 'Recovered/Mission/1054706/1570635.json', ordered), false);
  assert.equal(shouldShowTrailingExtraDivider('DS105470630.json', 'Recovered/Mission/1054706/1570628.json', ordered), false);
  const optional = new Set(['Recovered/Mission/1054706/1570628.json', 'Optional.json']);
  assert.equal(shouldShowTrailingExtraDivider('DS105470642.json', 'Optional.json', ordered, optional), true);
  assert.equal(shouldShowTrailingExtraDivider('Optional.json', 'Recovered/Mission/1054706/1570628.json', ordered, optional), false);
  assert.equal(shouldShowTrailingExtraDivider(undefined, 'Optional.json', ordered, optional), true);
  assert.equal(
    shouldShowTrailingExtraDivider('Recovered/Mission/1054706/1570628.json', 'Recovered/Mission/1054706/1570635.json', ordered),
    true,
  );
  assert.equal(
    shouldShowTrailingExtraDivider('Recovered/Mission/1054706/1570635.json', 'Recovered/Mission/1054706/1570636.json', ordered),
    false,
  );
});

test('cross_script branches switch target scenes, support relay chains, and resolve hit lines backwards', () => {
  // Mutual exclusive cross-script split (e.g. DS105480404 -> Story105480405 / Story105480406 -> DS105480407)
  const splitModel = buildStoryModel([
    line('404-opt-a', 0, '', { script: 'DS404', kind: 'option', trigger: 'branch-a' }),
    line('404-opt-b', 0, '', { script: 'DS404', kind: 'option', trigger: 'branch-b' }),
    line('404-a', 1, 'branch-a', { script: 'DS404' }),
    line('404-b', 2, 'branch-b', { script: 'DS404' }),
    line('405-body', 0, '', { script: 'Story405' }),
    line('406-body', 0, '', { script: 'Story406' }),
    line('407-end', 0, '', { script: 'DS407' }),
  ], [
    { script: 'DS404', source: 'branch-a', target: 'Story405', kind: 'cross_script' },
    { script: 'DS404', source: 'branch-b', target: 'Story406', kind: 'cross_script' },
  ]);
  const defSplit = resolveFullMissionStory(splitModel);
  assert.deepEqual(defSplit.groups.map(g => g.lines[0].id), ['404-opt-a', '404-a', '405-body', '407-end']);
  const hitB = resolveFullMissionStory(splitModel, '406-body');
  assert.equal(hitB.selections['404-opt-a'], '404-opt-b');
  assert.deepEqual(hitB.groups.map(g => g.lines[0].id), ['404-opt-a', '404-b', '406-body', '407-end']);

  // Chained cross-script through empty relay nodes (e.g. DS315 -> DS314 -> DS318 -> DS316)
  const cinemaModel = buildStoryModel([
    line('315-watch', 0, '', { script: 'DS315', kind: 'option', trigger: 'ToFullCG' }),
    line('315-summary', 0, '', { script: 'DS315', kind: 'option', trigger: 'Summary' }),
    line('315-summary-body', 1, 'Summary', { script: 'DS315' }),
    line('314-cont', 0, '', { script: 'DS314', kind: 'option', trigger: 'ALL_END' }),
    line('314-rest', 0, '', { script: 'DS314', kind: 'option', trigger: 'Rest' }),
    line('314-rest-body', 1, 'Rest', { script: 'DS314' }),
    line('318-part2', 0, '', { script: 'DS318' }),
    line('316-after', 0, '', { script: 'DS316' }),
  ], [
    { script: 'DS315', source: 'ToFullCG', target: 'DS314', kind: 'cross_script' },
    { script: 'DS314', source: 'Rest', target: 'ALL_END', kind: 'continuation' },
    { script: 'DS314', source: 'ALL_END', target: 'DS318', kind: 'cross_script' },
  ]);
  const watchPath = resolveFullMissionStory(cinemaModel);
  assert.deepEqual(watchPath.groups.map(g => g.lines[0].id), ['315-watch', '314-cont', '318-part2', '316-after']);
  const restPath = resolveFullMissionStory(cinemaModel, '', { '314-cont': '314-rest' });
  assert.deepEqual(restPath.groups.map(g => g.lines[0].id), ['315-watch', '314-cont', '314-rest-body', '318-part2', '316-after']);
  const summaryPath = resolveFullMissionStory(cinemaModel, '', { '315-watch': '315-summary' });
  assert.deepEqual(summaryPath.groups.map(g => g.lines[0].id), ['315-watch', '315-summary-body', '316-after']);
  const hitPart2 = resolveFullMissionStory(cinemaModel, '318-part2');
  assert.equal(hitPart2.selections['315-watch'], '315-watch');
  assert.deepEqual(hitPart2.groups.map(g => g.lines[0].id), ['315-watch', '314-cont', '318-part2', '316-after']);
});

test('exhausted and loop_return edges expand multi-round questioning without stalling main progression', () => {
  // Exhausted hub (e.g. DS105480310 Kafka 3 questions -> SelectedAll)
  const kafkaModel = buildStoryModel([
    line('intro', 0, ''),
    line('q1', 1, 'hub', { kind: 'option', sentence_id: 's1', trigger: 'a1' }),
    line('q2', 1, 'hub', { kind: 'option', sentence_id: 's2', trigger: 'a2' }),
    line('q3', 1, 'hub', { kind: 'option', sentence_id: 's3', trigger: 'a3' }),
    line('a1', 2, 'a1'),
    line('a2', 3, 'a2'),
    line('a3', 4, 'a3'),
    line('after-all', 5, 'SelectedAll'),
  ], [
    { script: 'script-a', source: 'sequence:0', target: 'hub', kind: 'continuation' },
    { script: 'script-a', source: 'a1', target: 'hub', kind: 'loop_return' },
    { script: 'script-a', source: 'a2', target: 'hub', kind: 'loop_return' },
    { script: 'script-a', source: 'a3', target: 'hub', kind: 'loop_return' },
    { script: 'script-a', source: 'hub', target: 'SelectedAll', kind: 'exhausted' },
  ]);
  const defKafka = resolveFullMissionStory(kafkaModel);
  assert.deepEqual(
    defKafka.groups.map(g => g.segments[0].kind === 'choice' ? `${g.segments[0].choice.id}(${g.segments[0].choice.options.length})` : g.lines[0].id),
    ['intro', 'q1(3)', 'a1', 'q1@2(2)', 'a2', 'q1@3(1)', 'a3', 'after-all'],
  );
  const reorderedKafka = resolveFullMissionStory(kafkaModel, '', { q1: 'q3' });
  assert.deepEqual(
    reorderedKafka.groups.map(g => g.segments[0].kind === 'choice' ? g.segments[0].choice.id : g.lines[0].id),
    ['intro', 'q1', 'a3', 'q1@2', 'a1', 'q1@3', 'a2', 'after-all'],
  );

  // Mixed optional loop_return + advancing option (e.g. DS105480216 Option_268 / DS105480235 Option_39 -> Option_39_1)
  const puzzleModel = buildStoryModel([
    line('o1', 0, 'hub1', { kind: 'option', sentence_id: 's-money', trigger: 'r-money' }),
    line('o2', 0, 'hub1', { kind: 'option', sentence_id: 's-bat', trigger: 'r-bat' }),
    line('r-money', 1, 'r-money'),
    line('r-bat', 2, 'r-bat'),
    line('o1b', 3, 'hub2', { kind: 'option', sentence_id: 's-money', trigger: 'r-money' }),
    line('o2b', 3, 'hub2', { kind: 'option', sentence_id: 's-bat', trigger: 'r-bat' }),
    line('giveup', 3, 'hub2', { kind: 'option', sentence_id: 's-giveup', trigger: 'advance' }),
    line('advance', 4, 'advance'),
  ], [
    { script: 'script-a', source: 'r-money', target: 'hub2', kind: 'loop_return' },
    { script: 'script-a', source: 'r-bat', target: 'hub2', kind: 'loop_return' },
  ]);
  const defPuzzle = resolveFullMissionStory(puzzleModel);
  assert.deepEqual(defPuzzle.groups.map(g => g.node), ['hub1', 'r-money', 'hub2', 'advance']);
  const hub2Choice = defPuzzle.groups[2].segments[0];
  assert.equal(hub2Choice.kind, 'choice');
  assert.deepEqual(hub2Choice.choice.options.map(o => o.sentence_id), ['s-bat', 's-giveup']);
  assert.equal(defPuzzle.selections[hub2Choice.choice.id], 'giveup');
});
