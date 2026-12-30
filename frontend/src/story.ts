import type { DialogueLine, MissionResponse } from './types.ts';

export interface ChoiceSet {
  id: string;
  options: DialogueLine[];
  round?: number;
  exhausted?: boolean;
  isMessage?: boolean;
}

export type StorySegment = { kind: 'dialogue'; lines: DialogueLine[] } | { kind: 'choice'; choice: ChoiceSet };

/** Bound each mounted dialogue block without splitting a set of player answers. */
export function storyBlocks(segments: StorySegment[]): StorySegment[] {
  const blocks: StorySegment[] = [];
  for (const segment of segments) {
    if (segment.kind === 'choice') {
      blocks.push(segment);
      continue;
    }
    for (let start = 0; start < segment.lines.length; start += 16) {
      blocks.push({ kind: 'dialogue', lines: segment.lines.slice(start, start + 16) });
    }
  }
  return blocks;
}

export interface StoryGroup {
  key: string;
  instanceKey?: string;
  script: string;
  branch: string;
  node: string;
  sequence: number;
  lines: DialogueLine[];
  segments: StorySegment[];
  altSlot?: string;
  altTag?: string;
  altKind?: 'cond' | 'rand';
  crossScriptFrom?: string;
}

export interface StoryModel {
  groups: StoryGroup[];
  byKey: Map<string, StoryGroup>;
  byLine: Map<string, StoryGroup>;
  byBranch: Map<string, StoryGroup[]>;
  parents: Map<string, { group: StoryGroup; choice: ChoiceSet; option: DialogueLine }[]>;
  continuations: Map<string, string[]>;
  altGroups: Map<string, StoryGroup[]>;
  crossScripts: Map<string, string[]>;
  crossScriptTargets: Set<string>;
  exhausted: Map<string, string[]>;
  loopReturns: Map<string, string[]>;
  loopHubs: Set<string>;
}

const altBranchPattern = /^(.+#alt:\d+)#((?:cond|rand):\d+(?:#(?:cond|rand):\d+)*)$/;

export function parseAltBranch(branch: string): { prefix: string; tag: string; kind: 'cond' | 'rand' } | null {
  const match = altBranchPattern.exec(branch);
  if (!match) return null;
  const tag = match[2];
  return { prefix: match[1], tag, kind: tag.startsWith('rand:') ? 'rand' : 'cond' };
}

export function altTagMatches(groupTag: string, selectedTag: string): boolean {
  return groupTag === selectedTag || selectedTag.startsWith(`${groupTag}#`);
}

export function formatAltLabel(tag: string): string {
  return tag
    .split('#')
    .map(part => {
      const [kind, num] = part.split(':');
      return `${kind === 'rand' ? '随机' : '条件'} ${num}`;
    })
    .join(' · ');
}

export function shareStoryAnchor(lines: DialogueLine[], selections: Record<string, string>, hitId: string) {
  const selectedAnswers = new Set(Object.values(selections));
  const visibleHit = lines.find(line => line.id === hitId && (!line.kind.includes('option') || selectedAnswers.has(line.id)));
  if (visibleHit) return visibleHit;
  for (let index = lines.length - 1; index >= 0; index--) {
    const line = lines[index];
    if (line.kind.includes('option') && selectedAnswers.has(line.id)) return line;
  }
  return lines.find(line => line.id === hitId) || lines[0];
}

function branchKey(script: string, branch: string) {
  return JSON.stringify([script, branch]);
}

function groupsAtDestination(model: StoryModel, script: string, target: string): StoryGroup[] {
  const key = branchKey(script, target);
  return model.byBranch.get(key) ||
    (model.continuations.get(key) || []).flatMap(node => model.byBranch.get(branchKey(script, node)) || []);
}

export function buildStoryModel(lines: DialogueLine[], edges: MissionResponse['edges'] = []): StoryModel {
  const groups: StoryGroup[] = [];
  const keyCounts = new Map<string, number>();
  for (const line of lines) {
    let group = groups[groups.length - 1];
    if (!group || group.script !== line.script || group.sequence !== line.sequence || group.branch !== line.branch) {
      const baseKey = JSON.stringify([line.script, line.sequence, line.branch]);
      const occurrence = (keyCounts.get(baseKey) || 0) + 1;
      keyCounts.set(baseKey, occurrence);
      const key = occurrence === 1 ? baseKey : JSON.stringify([line.script, line.sequence, line.branch, occurrence]);
      const alt = parseAltBranch(line.branch);
      group = {
        key,
        script: line.script,
        branch: line.branch,
        node: line.branch || `sequence:${line.sequence}`,
        sequence: line.sequence,
        lines: [],
        segments: [],
        ...(alt ? { altSlot: JSON.stringify([line.script, line.sequence, alt.prefix]), altTag: alt.tag, altKind: alt.kind } : {}),
      };
      groups.push(group);
    }
    group.lines.push(line);
    const previous = group.segments[group.segments.length - 1];
    if (line.kind.includes('option')) {
      if (previous?.kind === 'choice' && Math.floor(previous.choice.options[0].position / 100) === Math.floor(line.position / 100)) previous.choice.options.push(line);
      else group.segments.push({ kind: 'choice', choice: { id: line.id, options: [line], ...(line.kind === 'message_option' ? { isMessage: true } : {}) } });
    } else if (previous?.kind === 'dialogue') previous.lines.push(line);
    else group.segments.push({ kind: 'dialogue', lines: [line] });
  }
  const model: StoryModel = {
    groups,
    byKey: new Map(),
    byLine: new Map(),
    byBranch: new Map(),
    parents: new Map(),
    continuations: new Map(),
    altGroups: new Map(),
    crossScripts: new Map(),
    crossScriptTargets: new Set(),
    exhausted: new Map(),
    loopReturns: new Map(),
    loopHubs: new Set(),
  };
  const presentScripts = new Set<string>();
  const rawAltGroups = new Map<string, StoryGroup[]>();
  for (const group of groups) {
    presentScripts.add(group.script);
    model.byKey.set(group.key, group);
    const key = branchKey(group.script, group.node);
    model.byBranch.set(key, [...(model.byBranch.get(key) || []), group]);
    if (group.altSlot) {
      rawAltGroups.set(group.altSlot, [...(rawAltGroups.get(group.altSlot) || []), group]);
    }
    for (const line of group.lines) model.byLine.set(line.id, group);
  }
  for (const [slot, items] of rawAltGroups) {
    const allTags = [...new Set(items.map(item => item.altTag).filter(Boolean) as string[])];
    const leafTags = allTags.filter(tag => !allTags.some(other => other.startsWith(`${tag}#`)));
    if (leafTags.length >= 2) {
      model.altGroups.set(slot, leafTags.map(tag => items.find(item => item.altTag === tag)!));
    }
  }
  const relays = new Map<string, Set<string>>();
  const rawCross = new Map<string, Set<string>>();
  const rawExhausted = new Map<string, Set<string>>();
  const rawLoopReturns = new Map<string, Set<string>>();
  for (const edge of edges) {
    const key = branchKey(edge.script, edge.source);
    if (edge.kind === 'continuation') {
      if (!relays.has(key)) relays.set(key, new Set());
      relays.get(key)!.add(edge.target);
    } else if (edge.kind === 'cross_script') {
      if (presentScripts.has(edge.script) && presentScripts.has(edge.target)) {
        if (!rawCross.has(key)) rawCross.set(key, new Set());
        rawCross.get(key)!.add(edge.target);
        model.crossScriptTargets.add(edge.target);
      }
    } else if (edge.kind === 'exhausted') {
      if (!rawExhausted.has(key)) rawExhausted.set(key, new Set());
      rawExhausted.get(key)!.add(edge.target);
      model.loopHubs.add(key);
    } else if (edge.kind === 'loop_return') {
      if (!rawLoopReturns.has(key)) rawLoopReturns.set(key, new Set());
      rawLoopReturns.get(key)!.add(edge.target);
      model.loopHubs.add(branchKey(edge.script, edge.target));
    }
  }
  const allSources = new Set<string>([...relays.keys(), ...rawCross.keys()]);
  for (const source of allSources) {
    const [script, sourceNode] = JSON.parse(source) as [string, string];
    const pending = [...(relays.get(source) || [])];
    const visited = new Set<string>();
    const destinations = new Set<string>();
    const crossDests = new Set<string>(rawCross.get(source) || []);
    for (const node of pending) {
      if (visited.has(node)) continue;
      visited.add(node);
      const key = branchKey(script, node);
      if (model.byBranch.has(key)) {
        destinations.add(node);
      } else {
        for (const dstScript of rawCross.get(key) || []) crossDests.add(dstScript);
        pending.push(...(relays.get(key) || []));
      }
    }
    if (destinations.size || relays.has(source)) {
      model.continuations.set(source, [...destinations]);
    }
    if (crossDests.size) {
      model.crossScripts.set(source, [...crossDests]);
    } else if (rawCross.has(branchKey(script, sourceNode))) {
      model.crossScripts.set(source, [...rawCross.get(branchKey(script, sourceNode))!]);
    }
  }
  for (const [source, targets] of rawExhausted) {
    const [script] = JSON.parse(source) as [string, string];
    const resolved = [...targets].flatMap(target =>
      model.byBranch.has(branchKey(script, target)) ? [target] : (model.continuations.get(branchKey(script, target)) || [])
    );
    if (resolved.length) model.exhausted.set(source, [...new Set(resolved)]);
  }
  for (const [source, targets] of rawLoopReturns) {
    model.loopReturns.set(source, [...targets]);
  }
  for (const group of groups) {
    for (const segment of group.segments) {
      if (segment.kind !== 'choice') continue;
      for (const option of segment.choice.options) {
        if (!option.trigger) continue;
        const targets = new Set(groupsAtDestination(model, group.script, option.trigger).map(next => next.node));
        for (const node of targets) {
          const target = branchKey(group.script, node);
          model.parents.set(target, [...(model.parents.get(target) || []), { group, choice: segment.choice, option }]);
        }
      }
    }
  }
  return model;
}

export function resolveFullMissionStory(
  model: StoryModel,
  hitLineId = '',
  customSelections: Record<string, string> = {},
  customAltSelections: Record<string, string> = {},
) {
  const reverseContinuations = new Map<string, string[]>();
  const reverseCrossScripts = new Map<string, { script: string; node: string; choice?: ChoiceSet; option?: DialogueLine; group?: StoryGroup }[]>();
  const childTargets = new Set<string>();
  const entryTargets = new Set<string>();
  const neighbors = new Map<string, Set<string>>();

  function connect(source: string, target: string) {
    if (source === target || !model.byBranch.has(source) || !model.byBranch.has(target)) return;
    if (!neighbors.has(source)) neighbors.set(source, new Set());
    if (!neighbors.has(target)) neighbors.set(target, new Set());
    neighbors.get(source)!.add(target);
    neighbors.get(target)!.add(source);
  }

  for (const [targetKey, parentList] of model.parents.entries()) {
    for (const parent of parentList) connect(branchKey(parent.group.script, parent.group.node), targetKey);
    if (parentList.some(p => branchKey(p.group.script, p.group.node) !== targetKey)) {
      childTargets.add(targetKey);
    }
  }
  for (const [sourceKey, targets] of model.continuations.entries()) {
    const [script, sourceNode] = JSON.parse(sourceKey) as [string, string];
    if (!model.byBranch.has(sourceKey)) {
      // A setup node can enter a dialogue loop whose first group has an incoming backlink.
      if (sourceNode.startsWith('sequence:')) {
        for (const target of targets) entryTargets.add(branchKey(script, target));
      }
      continue;
    }
    for (const target of targets) {
      if (target === 'sequence:0') continue;
      const targetKey = branchKey(script, target);
      if (targetKey !== sourceKey) {
        connect(sourceKey, targetKey);
        childTargets.add(targetKey);
        const list = reverseContinuations.get(targetKey) || [];
        if (!list.includes(sourceNode)) reverseContinuations.set(targetKey, [...list, sourceNode]);
      }
    }
  }
  for (const [sourceKey, targets] of model.exhausted.entries()) {
    const [script, sourceNode] = JSON.parse(sourceKey) as [string, string];
    for (const target of targets) {
      const targetKey = branchKey(script, target);
      if (targetKey !== sourceKey) {
        connect(sourceKey, targetKey);
        childTargets.add(targetKey);
        const list = reverseContinuations.get(targetKey) || [];
        if (!list.includes(sourceNode)) reverseContinuations.set(targetKey, [...list, sourceNode]);
      }
    }
  }
  for (const [sourceKey, targets] of model.loopReturns.entries()) {
    const [script] = JSON.parse(sourceKey) as [string, string];
    for (const target of targets) {
      const targetKey = branchKey(script, target);
      connect(sourceKey, targetKey);
      if (targetKey !== sourceKey) childTargets.add(targetKey);
    }
  }
  for (const [sourceKey, dstScripts] of model.crossScripts.entries()) {
    const [script, sourceNode] = JSON.parse(sourceKey) as [string, string];
    if (model.byBranch.has(sourceKey)) {
      for (const dstScript of dstScripts) {
        const list = reverseCrossScripts.get(dstScript) || [];
        list.push({ script, node: sourceNode });
        reverseCrossScripts.set(dstScript, list);
      }
    }
  }
  for (const group of model.groups) {
    for (const segment of group.segments) {
      if (segment.kind !== 'choice') continue;
      for (const option of segment.choice.options) {
        if (!option.trigger) continue;
        for (const dstScript of model.crossScripts.get(branchKey(group.script, option.trigger)) || []) {
          const list = reverseCrossScripts.get(dstScript) || [];
          list.push({ script: group.script, node: group.node, choice: segment.choice, option, group });
          reverseCrossScripts.set(dstScript, list);
        }
      }
    }
  }

  const hitChoices: Record<string, string> = {};
  const hitAltSelections: Record<string, string> = {};
  const hitGroup = hitLineId ? model.byLine.get(hitLineId) : undefined;
  if (hitGroup) {
    for (const segment of hitGroup.segments) {
      if (segment.kind === 'choice' && segment.choice.options.some(opt => opt.id === hitLineId)) {
        hitChoices[segment.choice.id] = hitLineId;
      }
    }
    const visitedBack = new Set<string>([hitGroup.key]);
    const visitedCrossScripts = new Set<string>();
    const queue: StoryGroup[] = [hitGroup];
    while (queue.length) {
      const curr = queue.shift()!;
      if (curr.altSlot && model.altGroups.has(curr.altSlot) && !hitAltSelections[curr.altSlot]) {
        const leaves = model.altGroups.get(curr.altSlot)!;
        const matchedLeaf = leaves.find(leaf => curr.altTag && leaf.altTag && altTagMatches(curr.altTag, leaf.altTag));
        if (matchedLeaf) hitAltSelections[curr.altSlot] = matchedLeaf.key;
      }
      const currKey = branchKey(curr.script, curr.node);
      for (const parent of model.parents.get(currKey) || []) {
        if (!hitChoices[parent.choice.id]) {
          hitChoices[parent.choice.id] = parent.option.id;
        }
        if (!visitedBack.has(parent.group.key)) {
          visitedBack.add(parent.group.key);
          queue.push(parent.group);
        }
      }
      for (const sourceNode of reverseContinuations.get(currKey) || []) {
        for (const srcGroup of model.byBranch.get(branchKey(curr.script, sourceNode)) || []) {
          if (!visitedBack.has(srcGroup.key)) {
            visitedBack.add(srcGroup.key);
            queue.push(srcGroup);
          }
        }
      }
      if (!visitedCrossScripts.has(curr.script)) {
        visitedCrossScripts.add(curr.script);
        for (const origin of reverseCrossScripts.get(curr.script) || []) {
          if (origin.choice && origin.option && origin.group) {
            if (!hitChoices[origin.choice.id]) {
              hitChoices[origin.choice.id] = origin.option.id;
            }
            if (!visitedBack.has(origin.group.key)) {
              visitedBack.add(origin.group.key);
              queue.push(origin.group);
            }
          } else {
            for (const srcGroup of model.byBranch.get(branchKey(origin.script, origin.node)) || []) {
              if (!visitedBack.has(srcGroup.key)) {
                visitedBack.add(srcGroup.key);
                queue.push(srcGroup);
              }
            }
          }
        }
      }
    }
  }

  const defaultSelections: Record<string, string> = {};
  for (const group of model.groups) {
    for (const segment of group.segments) {
      if (segment.kind === 'choice' && segment.choice.options[0]) {
        defaultSelections[segment.choice.id] = segment.choice.options[0].id;
      }
    }
  }
  const defaultAltSelections: Record<string, string> = {};
  for (const [slot, items] of model.altGroups) {
    if (items[0]) defaultAltSelections[slot] = items[0].key;
  }

  const initialSelections: Record<string, string> = { ...defaultSelections, ...hitChoices };
  const selections: Record<string, string> = { ...initialSelections, ...customSelections };
  const initialAltSelections: Record<string, string> = { ...defaultAltSelections, ...hitAltSelections };
  const altSelections: Record<string, string> = { ...initialAltSelections, ...customAltSelections };
  const isAltAllowed = (group: StoryGroup) => {
    if (!group.altSlot || !model.altGroups.has(group.altSlot)) return true;
    const selectedKey = altSelections[group.altSlot];
    const selectedTag = selectedKey ? model.byKey.get(selectedKey)?.altTag || '' : '';
    return Boolean(group.altTag && selectedTag && altTagMatches(group.altTag, selectedTag));
  };

  const rootKeys = new Set(model.groups.filter(group => {
    const key = branchKey(group.script, group.node);
    return group.node === 'sequence:0' || entryTargets.has(key) || !childTargets.has(key);
  }).map(group => group.key));
  const covered = new Set<string>();
  function coverComponent(group: StoryGroup) {
    const pending = [branchKey(group.script, group.node)];
    while (pending.length) {
      const key = pending.pop()!;
      if (covered.has(key)) continue;
      covered.add(key);
      for (const next of neighbors.get(key) || []) pending.push(next);
    }
  }
  for (const group of model.groups) {
    if (rootKeys.has(group.key)) coverComponent(group);
  }
  for (const group of model.groups) {
    // A later, independent loop can lack an entry even when the script has another scene.
    if (!covered.has(branchKey(group.script, group.node))) {
      rootKeys.add(group.key);
      coverComponent(group);
    }
  }
  const scriptRoots = new Map<string, StoryGroup[]>();
  for (const group of model.groups) {
    if (!rootKeys.has(group.key)) continue;
    const list = scriptRoots.get(group.script) || [];
    list.push(group);
    scriptRoots.set(group.script, list);
  }
  const roots = model.groups.filter(group => rootKeys.has(group.key) && !model.crossScriptTargets.has(group.script));

  const groups: StoryGroup[] = [];
  const visited = new Set<string>();
  const usedLoopSentences = new Map<string, Set<string>>();
  const hubVisits = new Map<string, number>();

  function optionReturnsToLoop(script: string, option: DialogueLine): boolean {
    if (!option.trigger) return false;
    const destGroups = groupsAtDestination(model, script, option.trigger);
    return destGroups.some(dest => (model.loopReturns.get(branchKey(script, dest.node)) || []).length > 0);
  }

  function traverseFrom(startItems: { key: string; crossScriptFrom?: string }[]) {
    const pending = [...startItems];
    while (pending.length) {
      const item = pending.shift()!;
      const { key, crossScriptFrom } = item;
      const group = model.byKey.get(key);
      if (!group) continue;
      const groupBranchKey = branchKey(group.script, group.node);
      const isLoopHub = model.loopHubs.has(groupBranchKey);
      const visitCount = (hubVisits.get(key) || 0) + 1;
      if (isLoopHub) {
        if (visitCount > 20) continue;
        hubVisits.set(key, visitCount);
      } else {
        if (visited.has(key)) continue;
        visited.add(key);
      }

      const targets: string[] = [];
      const crossTargets: string[] = [];
      const loopTargets: string[] = [];
      const choices = group.segments.filter(segment => segment.kind === 'choice');

      if (isLoopHub && choices.length > 0) {
        if (!usedLoopSentences.has(group.script)) usedLoopSentences.set(group.script, new Set());
        const usedSet = usedLoopSentences.get(group.script)!;
        const hasExhausted = (model.exhausted.get(groupBranchKey) || []).length > 0;
        let allExhausted = false;
        const renderedSegments: StorySegment[] = [];
        const renderedLines: DialogueLine[] = [];

        for (const segment of group.segments) {
          if (segment.kind !== 'choice') {
            if (visitCount === 1) {
              renderedSegments.push(segment);
              renderedLines.push(...segment.lines);
            }
            continue;
          }
          const available = segment.choice.options.filter(opt => !usedSet.has(opt.sentence_id));
          if (!available.length) {
            allExhausted = true;
            continue;
          }
          const choiceId = visitCount === 1 ? segment.choice.id : `${segment.choice.id}@${visitCount}`;
          const customId = customSelections[choiceId];
          let chosen = customId ? available.find(opt => opt.id === customId) : undefined;
          if (!chosen && visitCount === 1 && hitChoices[segment.choice.id]) {
            chosen = available.find(opt => opt.id === hitChoices[segment.choice.id]);
          }
          if (!chosen && !hasExhausted && (visitCount > 1 || (visitCount === 1 && usedSet.size > 0))) {
            // Once an optional loop answer has been explored, default to advancing the story while keeping other options clickable.
            chosen = available.find(opt => !optionReturnsToLoop(group.script, opt)) || available[0];
          }
          if (!chosen) chosen = available[0];

          usedSet.add(chosen.sentence_id);
          selections[choiceId] = chosen.id;
          if (!(choiceId in initialSelections)) initialSelections[choiceId] = chosen.id;
          renderedSegments.push({
            kind: 'choice',
            choice: {
              ...segment.choice,
              id: choiceId,
              options: available,
              round: visitCount,
              ...(hasExhausted ? { exhausted: true } : {}),
            },
          });
          renderedLines.push(...available);
          if (chosen.trigger) {
            targets.push(chosen.trigger);
            for (const dst of model.crossScripts.get(branchKey(group.script, chosen.trigger)) || []) {
              if (!crossTargets.includes(dst)) crossTargets.push(dst);
            }
          }
        }

        if (allExhausted && renderedSegments.length === 0) {
          for (const exTarget of model.exhausted.get(groupBranchKey) || []) {
            if (!targets.includes(exTarget)) targets.push(exTarget);
          }
        } else {
          const instanceKey = visitCount === 1 ? group.key : `${group.key}@${visitCount}`;
          groups.push({
            ...group,
            instanceKey,
            lines: renderedLines,
            segments: renderedSegments,
            ...(crossScriptFrom ? { crossScriptFrom } : {}),
          });
        }
      } else {
        groups.push(crossScriptFrom ? { ...group, crossScriptFrom } : group);
        for (const segment of choices) {
          if (segment.kind !== 'choice') continue;
          const chosen =
            segment.choice.options.find(opt => opt.id === selections[segment.choice.id]) ||
            segment.choice.options[0];
          if (chosen) {
            if (optionReturnsToLoop(group.script, chosen)) {
              if (!usedLoopSentences.has(group.script)) usedLoopSentences.set(group.script, new Set());
              usedLoopSentences.get(group.script)!.add(chosen.sentence_id);
            }
            if (chosen.trigger) {
              targets.push(chosen.trigger);
              for (const dst of model.crossScripts.get(branchKey(group.script, chosen.trigger)) || []) {
                if (!crossTargets.includes(dst)) crossTargets.push(dst);
              }
            }
          }
        }
      }

      const sameBranchRuns = model.byBranch.get(groupBranchKey) || [group];
      const runs = sameBranchRuns.filter(item => item.sequence === group.sequence);
      const runIndex = runs.length > 1 ? runs.indexOf(group) : 0;
      const continuation = model.continuations.get(groupBranchKey) || [];
      const altPrefix = `${group.node}#alt:`;
      let nextRunKey = '';
      if (runs.length > 1 && runIndex >= 0) {
        const minPos = runIndex === 0 ? -Infinity : runs[runIndex].lines[0]?.position ?? 0;
        const maxPos = runIndex + 1 < runs.length ? runs[runIndex + 1].lines[0]?.position ?? Infinity : Infinity;
        for (const nextTarget of continuation) {
          if (nextTarget.startsWith(altPrefix)) {
            const firstPos = groupsAtDestination(model, group.script, nextTarget).find(item => item.sequence === group.sequence)?.lines[0]?.position ?? 0;
            if (firstPos >= minPos && firstPos < maxPos && !targets.includes(nextTarget)) {
              targets.push(nextTarget);
            }
          } else if (runIndex === runs.length - 1 && (!choices.length || targets.length === 0)) {
            if (!targets.includes(nextTarget)) targets.push(nextTarget);
          }
        }
        if (runIndex + 1 < runs.length) {
          nextRunKey = runs[runIndex + 1].key;
        }
      } else {
        for (const nextTarget of continuation) {
          if (nextTarget.startsWith(altPrefix)) {
            if (!targets.includes(nextTarget)) targets.push(nextTarget);
          } else if (!choices.length || targets.length === 0) {
            if (!targets.includes(nextTarget)) targets.push(nextTarget);
          }
        }
      }
      if (!choices.length || targets.length === 0) {
        for (const dst of model.crossScripts.get(groupBranchKey) || []) {
          if (!crossTargets.includes(dst)) crossTargets.push(dst);
        }
      }
      for (const loopHubNode of model.loopReturns.get(groupBranchKey) || []) {
        if (!loopTargets.includes(loopHubNode)) loopTargets.push(loopHubNode);
      }

      const altNext: { key: string; pos: number }[] = [];
      const otherNext: { key: string; crossScriptFrom?: string }[] = [];
      const seenNext = new Set<string>();
      for (const target of targets) {
        const isAltTarget = target.startsWith(altPrefix);
        for (const nextItem of groupsAtDestination(model, group.script, target)) {
          const nextIsHub = model.loopHubs.has(branchKey(nextItem.script, nextItem.node));
          if ((nextIsHub || !visited.has(nextItem.key)) && !seenNext.has(nextItem.key) && isAltAllowed(nextItem)) {
            seenNext.add(nextItem.key);
            if (isAltTarget && nextItem.sequence === group.sequence) {
              altNext.push({ key: nextItem.key, pos: nextItem.lines[0]?.position ?? 0 });
            } else {
              otherNext.push({ key: nextItem.key });
            }
          }
        }
      }
      for (const loopHubNode of loopTargets) {
        for (const nextItem of groupsAtDestination(model, group.script, loopHubNode)) {
          if (!seenNext.has(nextItem.key) && isAltAllowed(nextItem)) {
            seenNext.add(nextItem.key);
            otherNext.push({ key: nextItem.key });
          }
        }
      }
      for (const dstScript of crossTargets) {
        for (const rootItem of scriptRoots.get(dstScript) || []) {
          if (!visited.has(rootItem.key) && !seenNext.has(rootItem.key) && isAltAllowed(rootItem)) {
            seenNext.add(rootItem.key);
            otherNext.push({ key: rootItem.key, crossScriptFrom: group.script });
          }
        }
      }
      altNext.sort((a, b) => a.pos - b.pos);
      const nextItems: { key: string; crossScriptFrom?: string }[] = [
        ...altNext.map(a => ({ key: a.key })),
        ...otherNext,
      ];
      if (nextRunKey && !visited.has(nextRunKey) && !nextItems.some(n => n.key === nextRunKey) && !pending.some(n => n.key === nextRunKey)) {
        nextItems.push({ key: nextRunKey });
      }
      if (nextItems.length) {
        pending.unshift(...nextItems);
      }
    }
  }

  for (const root of roots) {
    if (!visited.has(root.key) && !hubVisits.has(root.key) && isAltAllowed(root)) {
      traverseFrom([{ key: root.key }]);
    }
  }

  const hitRendered = Boolean(hitGroup && groups.some(g => g.key === hitGroup.key));
  if (hitGroup && !hitRendered && Object.keys(customSelections).length === 0 && Object.keys(customAltSelections).length === 0) {
    traverseFrom([{ key: hitGroup.key }]);
  }

  return { groups, selections, initialSelections, altSelections, initialAltSelections };
}

export function sceneStatusLabel(script: string, explicitLabel?: string): string {
  if (explicitLabel) return explicitLabel;
  if (script.startsWith('Story/BattlePerformance/')) return '战斗对白';
  return '';
}

export function isTrailingExtraScene(script: string, orderedScripts?: ReadonlySet<string>, optionalScripts?: ReadonlySet<string>): boolean {
  return Boolean(optionalScripts?.has(script) || (script.startsWith('Recovered/') && !orderedScripts?.has(script)));
}

export function shouldShowTrailingExtraDivider(
  previousScript: string | undefined,
  currentScript: string,
  orderedScripts?: ReadonlySet<string>,
  optionalScripts?: ReadonlySet<string>,
): boolean {
  const extra = isTrailingExtraScene(currentScript, orderedScripts, optionalScripts);
  return extra && (previousScript ? !isTrailingExtraScene(previousScript, orderedScripts, optionalScripts) : Boolean(optionalScripts?.has(currentScript)));
}

