/**
 * runner→apply CONTRACT — turn a resolve-mode stage plan `{mode:'resolve', stage, config}` into the
 * calls that carry it out, and say honestly which of them can be made as written.
 *
 * The runner EMITS this; it never calls it. Node cannot drive Resolve: applying lives in the Python
 * live server, and some steps live in this advanced server against a closed project.
 *
 * Every emitted action carries:
 *
 *   action      "tool.action" as the server that owns it names it, or null when no such action exists
 *   server      'live' (the Python server), 'advanced' (this one), or null
 *   executable  true only when `args` can be sent to that action exactly as emitted
 *   args        when executable: nothing but keys the handler reads. Otherwise {}.
 *   reason      when not executable: what is missing, in one sentence
 *   context     what the plan knows that is not an argument (path maps, artifact sources, QC specs)
 *   intent      for a null action: what the stage wanted done
 *
 * This file used to promise a 1:1 mapping "with NO glue" and carried the note "VERIFY against the
 * live server's real action names/args before finalizing". It was never verified. Of eleven
 * mappings three named an action that exists, and all three passed arguments the handler ignores:
 * `media_pool.import_timeline` got `xml`/`pathMaps` where it reads `path`/`options`, and
 * `render.add_job` got the deliverables and their QC specs and queued whatever render settings
 * happened to be current. An agent following it either failed the conform or rendered with the
 * wrong settings while holding a contract that said it was right.
 *
 * So the names below are checked. `tests/test_runner_apply_contract.py` reads CONTRACT_ACTIONS,
 * finds each action in the server that owns it, and for every executable form checks that each
 * argument key is one the handler reads. A step with no real equivalent is not given a plausible
 * name: it is `action: null` with a reason.
 */
import { deliverableSpecsFromAuthored } from './deliverable-spec-bridge.mjs';

const advisory = (action, server, reason, context = {}, intent) => ({
  action,
  server,
  executable: false,
  args: {},
  reason,
  ...(intent ? { intent } : {}),
  context,
});

const executable = (action, server, args, context) => ({
  action,
  server,
  executable: true,
  args,
  ...(context ? { context } : {}),
});

const DRX_REASON =
  'One call per clip. `path` is each clip\'s DRX from the leveling stage, which does not exist until that stage has run, and must be under the system temp directory unless `require_temp_path` is false.';

/** A timeline file on disk, if the config names one. Inline XML content is not a path. */
function timelinePath(c) {
  const candidate = c?.path ?? c?.timeline_path ?? c?.timelinePath ?? c?.xml ?? null;
  if (typeof candidate !== 'string') return null;
  const trimmed = candidate.trim();
  // Not checked for existence: this module does no I/O, and the file has to exist where the live
  // server runs, which need not be here. A wrong path fails there with the path in the error.
  return trimmed && !trimmed.startsWith('<') ? trimmed : null;
}

/** The authored groups: `grade.groups` is either the list itself or a block holding it. */
const authoredGroups = (c) => (Array.isArray(c) ? c : c?.taxonomy ?? c?.groups ?? null);

function groupNames(c) {
  const groups = authoredGroups(c);
  if (!Array.isArray(groups)) return [];
  const names = groups
    .map((g) => (typeof g === 'string' ? g : g && typeof g === 'object' ? g.name : null))
    .filter((name) => typeof name === 'string' && name.trim())
    .map((name) => name.trim());
  // Once each: a second add_color_group for a name that now exists fails.
  return [...new Set(names)];
}

// stage → (config) → the actions that carry it out, in order.
export const APPLY_CONTRACT = {
  ingest: (c) => [
    advisory(
      null,
      null,
      'Neither server copies camera cards. Offload them with a dedicated tool; nothing here writes source media.',
      { cards: c?.cards ?? null, checksum: c?.checksum ?? 'mhl' },
      'copy',
    ),
    advisory(
      'media.ingest_verify',
      'advanced',
      'Verifies a copy that has already been made: it seals a hash manifest of the source and checks the copy against it. It needs the source and destination folders, which the plan does not carry.',
      { cards: c?.cards ?? null, checksum: c?.checksum ?? 'mhl' },
    ),
  ],

  conform: (c) => {
    const pathMaps = c?.path_maps ?? c?.pathMaps ?? null;
    const context = {
      pathMaps,
      note: 'import_timeline does not remap media paths. If the clips come in offline, relink them after the import using pathMaps.',
    };
    const path = timelinePath(c);
    if (!path) {
      return [
        advisory(
          'media_pool.import_timeline',
          'live',
          'Needs `path`: a timeline file on disk (XML, AAF, EDL, OTIO, DRT). The plan carries no file path; inline XML must be written to a file first.',
          context,
        ),
      ];
    }
    return [executable('media_pool.import_timeline', 'live', { path, options: { importSourceClips: true } }, context)];
  },

  offline_ref: (c) => [
    advisory(
      'offline_ref.set',
      'advanced',
      'Runs on the advanced server against a closed project, and its arguments name that project and its timeline, which the plan does not carry.',
      { picref: c?.picref ?? c?.reference ?? null, timeline: c?.timeline ?? null },
    ),
  ],

  color_groups: (c) => {
    const names = groupNames(c);
    const create = names.length
      ? names.map((name) => executable('project_settings.add_color_group', 'live', { name }))
      : [
          advisory(
            'project_settings.add_color_group',
            'live',
            'Needs `name`, one call per group. The plan lists no group names.',
            { groups: authoredGroups(c) },
          ),
        ];
    return [
      ...create,
      advisory(
        'timeline_item_color.assign_color_group',
        'live',
        'One call per timeline item, and the items have to be found in the open timeline first. The plan maps source cameras to groups; it does not name items.',
        { sourceCameraToGroup: c?.source_map ?? c?.assign ?? null },
      ),
    ];
  },

  grade: (c) => [
    advisory(
      'timeline_item_color.safe_apply_drx',
      'live',
      DRX_REASON,
      { gradeMode: c?.gradeMode ?? c?.mode ?? 'group', perClipDrx: 'ARTIFACT:leveling/grade stage drxPath[]' },
    ),
  ],

  leveling: () => [
    // Leveling is deterministic in Node (it produces the drx artifacts); its APPLY is the grade stage.
    advisory(
      'timeline_item_color.safe_apply_drx',
      'live',
      DRX_REASON,
      { gradeMode: 'clip', perClipDrx: 'ARTIFACT:leveling stage grades[].drxPath' },
    ),
  ],

  audio_sync: (c) => [
    advisory(
      'media_pool.auto_sync_audio',
      'live',
      'Needs `clip_ids`: the media pool clips to sync, found in the open project. The plan names a method, not clips.',
      { method: c?.sync ?? 'waveform' },
    ),
    advisory(
      null,
      null,
      'No live action routes Fairlight buses. The advanced fairlight tool edits bus layouts in a closed project (expand_buses, import_template).',
      { busMap: c?.bus_map ?? c?.busMap ?? null },
      'route_buses',
    ),
    advisory(
      'deliverable.loudness_qc',
      'advanced',
      'Loudness is measured on the rendered file, not applied to the timeline, so there is nothing to run until the file exists. It needs that file\'s path.',
      { target: c?.loudness ?? c?.target ?? null },
    ),
  ],

  qc: () => [
    advisory(
      null,
      'advanced',
      'Nothing to apply live: qc is deterministic on the advanced server (gamut_legal, deliverable_qc, verify_grade).',
      {},
      'qc',
    ),
  ],

  deliver: (c) => {
    const deliverables = c?.deliverables ?? (Array.isArray(c) ? c : null);
    const projected = deliverableSpecsFromAuthored(deliverables ?? []);
    const reason =
      'An authored deliverable is not a render argument. Pick a named target (render action "list_delivery_targets") and pass it as `target`, with TargetDir and CustomName in `settings`. TargetDir must exist, and must be under the system temp directory unless `require_temp_target` is false. Then check the file with deliverable_qc against context.qc.spec.';
    if (!projected.length) {
      return [advisory('render.prepare_delivery_job', 'live', reason, { deliverable: null, qc: null })];
    }
    return projected.map((p, index) =>
      advisory('render.prepare_delivery_job', 'live', reason, {
        deliverable: Array.isArray(deliverables) ? deliverables[index] ?? null : null,
        // The QC spec that will later verify this render travels with the step that produces it,
        // so the render and its check come from one authored definition. Loudness is separate:
        // it is not a deliverable_qc field (see deliverable-spec-bridge.mjs).
        qc: { id: p.id, spec: p.spec, loudnessTarget: p.loudnessTarget },
        ...(p.unmapped && p.unmapped.length ? { unmapped: p.unmapped } : {}),
      }),
    );
  },
};

/**
 * 2: each action carries server/executable/args/reason/context, and `args` holds only what the
 * handler reads. A stored plan with no `version` is from before that: its action names and
 * arguments were never checked against a server and should not be executed.
 */
export const CONTRACT_VERSION = 2;

/**
 * Every action the contract can name, for the test that checks them against the real servers.
 * `argKeys` are the keys an executable form of that action emits; an action that is only ever
 * advisory has none. Keep this in step with APPLY_CONTRACT: the Node test fails when an emitted
 * action or argument key is missing from here.
 */
export const CONTRACT_ACTIONS = [
  { stage: 'ingest', action: 'media.ingest_verify', server: 'advanced', argKeys: [] },
  { stage: 'audio_sync', action: 'deliverable.loudness_qc', server: 'advanced', argKeys: [] },
  { stage: 'conform', action: 'media_pool.import_timeline', server: 'live', argKeys: ['path', 'options'] },
  { stage: 'offline_ref', action: 'offline_ref.set', server: 'advanced', argKeys: [] },
  { stage: 'color_groups', action: 'project_settings.add_color_group', server: 'live', argKeys: ['name'] },
  { stage: 'color_groups', action: 'timeline_item_color.assign_color_group', server: 'live', argKeys: [] },
  { stage: 'grade', action: 'timeline_item_color.safe_apply_drx', server: 'live', argKeys: [] },
  { stage: 'leveling', action: 'timeline_item_color.safe_apply_drx', server: 'live', argKeys: [] },
  { stage: 'audio_sync', action: 'media_pool.auto_sync_audio', server: 'live', argKeys: [] },
  { stage: 'deliver', action: 'render.prepare_delivery_job', server: 'live', argKeys: [] },
];

/**
 * Turn a runner resolve-stage plan into its apply contract.
 * @param {{stage:string, config?:object}} plan
 * @returns {{version:number, stage:string, executable:boolean, actions:Array<object>, qc?:Array<object>, unmapped?:string[], unknownStage?:true}}
 *   `executable` is true only when every action is. For `deliver`, `qc` and `unmapped` (always a
 *   list of strings) gather the per-deliverable QC specs and unmapped fields in one place.
 */
export function toApplyContract(plan) {
  const build = APPLY_CONTRACT[plan.stage];
  if (!build) {
    return {
      version: CONTRACT_VERSION,
      stage: plan.stage,
      executable: false,
      unknownStage: true,
      actions: [advisory(null, null, `No apply contract for stage "${plan.stage}".`, {}, plan.stage)],
    };
  }
  const actions = build(plan.config || {});
  const contract = {
    version: CONTRACT_VERSION,
    stage: plan.stage,
    executable: actions.length > 0 && actions.every((a) => a.executable),
    actions,
  };
  if (plan.stage === 'deliver') {
    contract.qc = actions.map((a) => a.context?.qc).filter(Boolean);
    const unmapped = actions.flatMap((a) =>
      (a.context?.unmapped || []).map((u) => (a.context?.qc?.id ? `${a.context.qc.id}: ${u}` : u)),
    );
    if (unmapped.length) contract.unmapped = unmapped;
  }
  return contract;
}
