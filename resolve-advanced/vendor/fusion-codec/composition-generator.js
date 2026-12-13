/**
 * Fusion Composition Generator — Programmatic .comp File Creation
 *
 * Generates DaVinci Resolve Fusion composition files (.comp) from
 * a declarative node specification. Analogous to drx-generator for
 * the Color page — this is the composition engine.
 *
 * The .comp format is plaintext Lua-like syntax that Resolve's Fusion page
 * can import via TimelineItem.ImportFusionComp(path).
 *
 * @module fusion-codec/composition-generator
 */

const RESOLVE_VERSION = '19.1';

// ─── Caller-text rules ───────────────────────────────────────────────────
//
// A .comp is a Lua table Fusion evaluates on import, so everything a caller
// supplies is emitted as data: strings escaped, numbers checked, names plain
// identifiers. Tools and inputs that run code or write files are refused; the
// table matches src/utils/fusion_input_policy.py on the live server, which
// checks the file again when it is imported.

const DENIED_TOOL_TYPES = Object.freeze(['Saver', 'uSaver', 'RunCommand', 'ExporterFBX']);
const EXPRESSION_TOOL_TYPES = new Set(['custom', 'customtool', 'customvertex3d', 'pcustom', 'pcustomforce', 'expression']);
// Case-sensitive: "Description" contains "script" and is harmless.
const CODE_NAME_RE = /Script|Execute|(?:^|_)(?:script|execute)/;
const IDENTIFIER_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
// A plain tool ID, an installed Fuse (Fuse.<name>), or an OFX plugin (ofx.<id>.<id>...).
const TOOL_TYPE_RE = /^(?:[A-Za-z_][A-Za-z0-9_]*|Fuse\.[A-Za-z_][A-Za-z0-9_]*|ofx(?:\.[A-Za-z_][A-Za-z0-9_]*)+)$/;

function identifier(value, what) {
  if (typeof value !== 'string' || !IDENTIFIER_RE.test(value)) {
    throw new Error(`${what} must be a Fusion identifier ([A-Za-z_][A-Za-z0-9_]*), got ${JSON.stringify(value)}`);
  }
  return value;
}

function luaNumber(value, what) {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new Error(`${what} must be a finite number, got ${JSON.stringify(value)}`);
  }
  return String(value);
}

function luaString(value) {
  let out = '"';
  for (const ch of String(value)) {
    const code = ch.codePointAt(0);
    if (ch === '\\') out += '\\\\';
    else if (ch === '"') out += '\\"';
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else if (code < 0x20 || code === 0x7f) out += `\\${String(code).padStart(3, '0')}`;
    else out += ch;
  }
  return `${out}"`;
}

function checkToolType(type) {
  if (typeof type !== 'string' || !TOOL_TYPE_RE.test(type)) {
    throw new Error(`node type must be a Fusion identifier, Fuse.<name> or ofx.<id>, got ${JSON.stringify(type)}`);
  }
  const lowered = type.toLowerCase();
  if (DENIED_TOOL_TYPES.some((t) => t.toLowerCase() === lowered)) {
    throw new Error(`node type ${JSON.stringify(type)} is refused: it writes files or runs commands`);
  }
  return type;
}

// The tool name Fusion would give: "Blur1", and "Wave1" for Fuse.Wave.
function defaultName(node) {
  return node.name || `${String(node.type).split('.').pop()}1`;
}

function checkInputName(name) {
  identifier(name, 'input name');
  if (CODE_NAME_RE.test(name)) {
    throw new Error(`input ${JSON.stringify(name)} holds Lua that Fusion runs, so it is refused`);
  }
  return name;
}

// "Tool.Output" (or a bare "Tool") → [tool, output]; both must be identifiers.
function sourceRef(ref, defaultOutput, what) {
  const [tool, output = defaultOutput, ...rest] = String(ref).split('.');
  if (rest.length) throw new Error(`${what} must be Tool or Tool.Output, got ${JSON.stringify(ref)}`);
  return [identifier(tool, `${what} tool`), identifier(output, `${what} output`)];
}

// ─── Serialization Helpers ───────────────────────────────────────────────

/**
 * Serialize a JavaScript value to Fusion script syntax
 */
function serializeValue(value, indent = 0) {
  if (value === null || value === undefined) return 'nil';
  if (typeof value === 'boolean') return value ? '1' : '0';
  if (typeof value === 'number') return luaNumber(value, 'value');
  if (typeof value === 'string') return luaString(value);

  // Point/XY table: { x: 0.5, y: 0.5 } → { 0.5, 0.5 }
  if (typeof value === 'object' && 'x' in value && 'y' in value && Object.keys(value).length === 2) {
    return `{ ${luaNumber(value.x, 'x')}, ${luaNumber(value.y, 'y')} }`;
  }

  // RGB table: { r: 1, g: 0.5, b: 0 } → { 1, 0.5, 0 }
  if (typeof value === 'object' && 'r' in value && 'g' in value && 'b' in value) {
    return `{ ${luaNumber(value.r, 'r')}, ${luaNumber(value.g, 'g')}, ${luaNumber(value.b, 'b')} }`;
  }

  // Generic array
  if (Array.isArray(value)) {
    const items = value.map(v => serializeValue(v, indent + 1));
    return `{ ${items.join(', ')} }`;
  }

  // Generic object → Lua table
  if (typeof value === 'object') {
    const pad = '\t'.repeat(indent + 1);
    const entries = Object.entries(value).map(
      ([k, v]) => `${pad}${identifier(k, 'table key')} = ${serializeValue(v, indent + 1)}`
    );
    return `{\n${entries.join(',\n')}\n${'\t'.repeat(indent)}}`;
  }

  throw new Error(`cannot write a ${typeof value} into a Fusion composition`);
}

/**
 * Serialize a single input value with optional Input wrapper
 */
function serializeInput(name, value, indent) {
  const pad = '\t'.repeat(indent);
  checkInputName(name);

  // Connection reference: "ToolName.Output" → special syntax. Only when both
  // halves are identifiers; other text with a dot ("Mr. Smith") is a value.
  if (typeof value === 'string' && /^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$/.test(value)) {
    const [tool, output] = value.split('.');
    return `${pad}${name} = Input { SourceOp = ${luaString(tool)}, Source = ${luaString(output)} },`;
  }

  // Keyframed value: { keyframes: [{time, value}, ...] }
  if (typeof value === 'object' && value !== null && value.keyframes) {
    const kfEntries = value.keyframes.map(kf =>
      `\t\t\t\t[${luaNumber(kf.time, 'keyframe time')}] = ${serializeValue(kf.value)}`
    ).join(',\n');
    return `${pad}${name} = Input {\n${pad}\tSourceOp = "Path1",\n${pad}\tSource = "Value",\n${pad}\tKeyFrames = {\n${kfEntries}\n${pad}\t}\n${pad}},`;
  }

  // Simple value
  return `${pad}${name} = Input { Value = ${serializeValue(value, indent)} },`;
}

// ─── Node Serialization ─────────────────────────────────────────────────

/**
 * Generate the Fusion script text for a single tool/node
 */
function serializeNode(node) {
  checkToolType(node.type);
  const name = identifier(defaultName(node), 'node name');
  const lines = [];

  if (EXPRESSION_TOOL_TYPES.has(String(node.type).toLowerCase())
      && Object.values(node.inputs || {}).some((v) => typeof v === 'string')) {
    throw new Error(`${node.type} evaluates its text inputs as expressions; set them with the live `
      + "server's fusion_comp bulk_set_expressions, which checks them");
  }

  lines.push(`\t${node.type} {`);
  lines.push(`\t\tCtrlWZoom = false,`);
  if (node.viewX !== undefined && node.viewY !== undefined) {
    lines.push(`\t\tViewInfo = OperatorInfo { Pos = { ${luaNumber(node.viewX, 'viewX')}, ${luaNumber(node.viewY, 'viewY')} } },`);
  }
  lines.push(`\t\tInputs = {`);

  // Emit inputs
  if (node.inputs) {
    for (const [inputName, inputValue] of Object.entries(node.inputs)) {
      lines.push(serializeInput(inputName, inputValue, 3));
    }
  }

  // Emit connections as inputs
  if (node.connections) {
    for (const [inputName, ref] of Object.entries(node.connections)) {
      const [srcTool, srcOutput] = sourceRef(ref, 'Output', 'connection');
      lines.push(`\t\t\t${checkInputName(inputName)} = Input {`);
      lines.push(`\t\t\t\tSourceOp = ${luaString(srcTool)},`);
      lines.push(`\t\t\t\tSource = ${luaString(srcOutput)},`);
      lines.push(`\t\t\t},`);
    }
  }

  // Effect mask connection
  if (node.effectMask) {
    const [srcTool, srcOutput] = sourceRef(node.effectMask, 'Mask', 'effectMask');
    lines.push(`\t\t\tEffectMask = Input {`);
    lines.push(`\t\t\t\tSourceOp = ${luaString(srcTool)},`);
    lines.push(`\t\t\t\tSource = ${luaString(srcOutput)},`);
    lines.push(`\t\t\t},`);
  }

  lines.push(`\t\t},`);

  // Custom name via UserControls/NameSet
  if (node.name && node.name !== `${node.type}1`) {
    lines.push(`\t\tName = ${luaString(node.name)},`);
  }

  lines.push(`\t},`);

  return { name, script: lines.join('\n') };
}

// ─── Composition Generator ──────────────────────────────────────────────

/**
 * Generate a complete Fusion .comp file from a node specification.
 *
 * @param {Object} spec - Composition specification
 * @param {Array} spec.nodes - Array of node definitions
 * @param {Array} [spec.keyframes] - Optional keyframe definitions
 * @param {Object} [spec.metadata] - Optional metadata
 * @param {Object} [options] - Generation options
 * @param {string} [options.label] - Composition label
 * @param {number} [options.width=1920] - Composition width
 * @param {number} [options.height=1080] - Composition height
 * @param {number} [options.fps=24] - Frame rate
 * @param {number} [options.startFrame=0] - Start frame
 * @param {number} [options.endFrame=100] - End frame
 * @returns {string} The .comp file content as a string
 */
function generateComp(spec, options = {}) {
  const {
    label = 'Composition',
    width = 1920,
    height = 1080,
    fps = 24,
    startFrame = 0,
    endFrame = 100,
  } = options;

  const nodes = spec.nodes || [];
  if (nodes.length === 0) {
    throw new Error('At least one node is required');
  }

  // Auto-assign view positions if not specified
  let viewX = 0;
  for (const node of nodes) {
    if (node.viewX === undefined) {
      node.viewX = viewX;
      node.viewY = node.viewY || 0;
      viewX += 110; // horizontal spacing
    }
  }

  // Build the tool name → node map for validation
  const nodeNames = new Set(nodes.map(defaultName));

  // Serialize all nodes
  const serializedNodes = nodes.map(n => serializeNode(n));

  // Build the composition script
  const lines = [];

  lines.push(`{`);
  lines.push(`\tTools = ordered() {`);

  for (const { name, script } of serializedNodes) {
    lines.push(`\t-- ${name}`);
    lines.push(script);
    lines.push('');
  }

  lines.push(`\t},`);

  // Active tool (last node before MediaOut, or last node)
  const lastNonOutput = nodes.filter(n => n.type !== 'MediaOut').pop();
  if (lastNonOutput) {
    lines.push(`\tActiveTool = ${luaString(defaultName(lastNonOutput))},`);
  }

  lines.push(`}`);

  return lines.join('\n');
}

/**
 * Generate a .comp from a named template with parameters.
 *
 * @param {string} templateName - Template identifier
 * @param {Object} params - Template-specific parameters
 * @param {Object} [options] - Generation options (width, height, fps, etc.)
 * @returns {{ compContent: string, label: string, nodeCount: number, breakdown: Object }}
 */
function generateFromTemplate(templateName, params = {}, options = {}) {
  const template = loadTemplate(templateName);
  if (!template) {
    throw new Error(
      `${JSON.stringify(String(templateName))} is not a built-in template. Available: ${Object.keys(BUILT_IN_TEMPLATES).join(', ')}.`,
    );
  }

  const spec = template.generate(params);
  const label = params.label || template.label || templateName;
  const compContent = generateComp(spec, { ...options, label });

  return {
    compContent,
    label,
    nodeCount: spec.nodes.length,
    breakdown: {
      template: templateName,
      description: template.description,
      nodes: spec.nodes.map(n => ({ name: n.name, type: n.type })),
      parameters: params,
    },
  };
}

/**
 * Convert a composition spec to a sequence of API calls
 * for the OSS MCP fusion_comp tool (live API path).
 *
 * @param {Object} spec - Same spec format as generateComp
 * @returns {Array<Object>} Array of { action, params } objects
 */
function specToApiCalls(spec) {
  const calls = [];
  const nodes = spec.nodes || [];

  // Start undo group
  calls.push({ action: 'start_undo', params: { name: 'Composition' } });

  // Add all tools
  for (const node of nodes) {
    const name = node.name || `${node.type}1`;
    calls.push({
      action: 'add_tool',
      params: {
        tool_type: node.type,
        name,
        x: node.viewX || 0,
        y: node.viewY || 0,
      },
    });
  }

  // Set inputs (parameters)
  for (const node of nodes) {
    const name = node.name || `${node.type}1`;
    if (node.inputs) {
      for (const [inputName, value] of Object.entries(node.inputs)) {
        // Skip connection-like values — those go through connect
        if (typeof value === 'string' && value.includes('.')) continue;
        calls.push({
          action: 'set_input',
          params: { tool_name: name, input_name: inputName, value },
        });
      }
    }
  }

  // Wire connections
  for (const node of nodes) {
    const name = node.name || `${node.type}1`;
    if (node.connections) {
      for (const [inputName, sourceRef] of Object.entries(node.connections)) {
        const [srcTool, srcOutput] = sourceRef.includes('.')
          ? sourceRef.split('.')
          : [sourceRef, 'Output'];
        calls.push({
          action: 'connect',
          params: {
            target_tool: name,
            input_name: inputName,
            source_tool: srcTool,
            output_name: srcOutput,
          },
        });
      }
    }
    if (node.effectMask) {
      const [srcTool] = node.effectMask.includes('.')
        ? node.effectMask.split('.')
        : [node.effectMask];
      calls.push({
        action: 'connect',
        params: {
          target_tool: name,
          input_name: 'EffectMask',
          source_tool: srcTool,
        },
      });
    }
  }

  // Set keyframes
  if (spec.keyframes) {
    for (const kf of spec.keyframes) {
      calls.push({
        action: 'add_keyframe',
        params: {
          tool_name: kf.tool,
          input_name: kf.input,
          time: kf.time,
          value: kf.value,
        },
      });
    }
  }

  // End undo group
  calls.push({ action: 'end_undo', params: { keep: true } });

  return calls;
}

// ─── Template Registry ──────────────────────────────────────────────────

const TEMPLATES = new Map();

// The shipped templates. A name is looked up here and never handed to require()
// as a path: a caller-chosen name would otherwise load any .js file on disk.
const BUILT_IN_TEMPLATES = Object.freeze({
  'lower-third': () => require('./templates/lower-third.js'),
  'title-card': () => require('./templates/title-card.js'),
  'text-overlay': () => require('./templates/text-overlay.js'),
  'vignette': () => require('./templates/vignette.js'),
  'watermark': () => require('./templates/watermark.js'),
  'blur-region': () => require('./templates/blur-region.js'),
  'picture-in-picture': () => require('./templates/picture-in-picture.js'),
  'film-grain': () => require('./templates/film-grain.js'),
  'color-correct': () => require('./templates/color-correct.js'),
});

function registerTemplate(name, template) {
  TEMPLATES.set(name, template);
}

function loadTemplate(name) {
  if (typeof name !== 'string') return null;
  if (!TEMPLATES.has(name)) {
    if (!Object.prototype.hasOwnProperty.call(BUILT_IN_TEMPLATES, name)) return null;
    TEMPLATES.set(name, BUILT_IN_TEMPLATES[name]());
  }
  return TEMPLATES.get(name);
}

function listTemplates() {
  const templates = [];
  for (const name of Object.keys(BUILT_IN_TEMPLATES)) {
    const t = loadTemplate(name);
    if (t) {
      templates.push({
        name,
        label: t.label,
        description: t.description,
        parameters: t.parameters || {},
      });
    }
  }
  return templates;
}

// ─── Exports ────────────────────────────────────────────────────────────

module.exports = {
  DENIED_TOOL_TYPES,
  generateComp,
  generateFromTemplate,
  specToApiCalls,
  serializeValue,
  serializeNode,
  registerTemplate,
  loadTemplate,
  listTemplates,
};
