/**
 * DRX Merger - append nodes to an existing grade without touching it
 *
 * The existing graph is never regenerated. The decompressed grade Body is edited on the
 * wire: the new node messages are added, one serial connection per new node is added, and
 * the output marker is moved to the last new node. Every other byte of the Body (OFX,
 * qualifiers, windows, curves, keyframes, masks, LUT references, parallel and layer
 * branches) and the rest of the .drx are carried over as they were.
 *
 * Before 5.14.47 this module rebuilt every node from its decoded primary params, which
 * dropped everything the generator does not write back and rewired any graph into a single
 * serial chain (#429).
 *
 * Wire layout (see node-layout.js for the topology notes). Root F1 is the graph container:
 *   F7  node        { F1 id, F2 index, F4 x, F5 y, F6 label, ... }
 *   F8  connection  { F1 from id, F3 to id, F5/F6 ports (64 = RGB), F7 link id }
 *   F10 output mark { F1, F2, F3 { F1 link id, F2, F3, F4 id of the node feeding the output } }
 * Connections and the F9/F10 markers draw their link ids from one shared sequence.
 *
 * @module drx/drx-merger
 */

const fs = require('node:fs');
const { decodeProtobuf, encodeProtobuf } = require('../drp-format/protobuf-wire');
const { decodeBody } = require('./grade-body-wire');
const { createNode, createConnection, compressBody } = require('./drx-generator');

const GRAPH = 1;
const NODE = 7;
const CONNECTION = 8;
const INPUT_MARKER = 9;
const OUTPUT_MARKER = 10;
const NODE_SPACING = 270;

// XML elements the caller may override through `metadata`.
const METADATA_TAGS = {
  label: 'Label',
  width: 'Width',
  height: 'Height',
  sourceTimeline: 'SrcHint',
  sourceTC: 'SrcTC',
  recordTC: 'RecTC',
};

const varint = (fields, n) => {
  const f = fields.find((x) => x.field === n && x.wire === 0);
  return f ? Number(f.value) : undefined;
};
const message = (fields, n) => fields.find((x) => x.field === n && x.wire === 2);
const maxOf = (values) => values.reduce((m, v) => (v !== undefined && v > m ? v : m), 0);
const escapeXml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

/**
 * Append nodes in series after the node that feeds the output.
 *
 * @param {Buffer} raw - decompressed grade Body
 * @param {Array} newNodes - { label?, params?, enabled?, xPos?, yPos? }
 * @param {Object} [options] - { clipVersionId, resolveVersion } passed to the node encoder
 * @returns {Buffer} - decompressed grade Body with the nodes appended
 */
function appendNodes(raw, newNodes, { clipVersionId, resolveVersion } = {}) {
  const root = decodeProtobuf(raw);
  if (!encodeProtobuf(root).equals(raw)) throw new Error('drx merge: the grade Body does not round-trip; refusing to edit it');
  const container = message(root, GRAPH);
  if (!container) throw new Error('drx merge: the grade Body has no node graph');
  const graph = decodeProtobuf(container.value);
  if (!encodeProtobuf(graph).equals(container.value)) throw new Error('drx merge: the node graph does not round-trip; refusing to edit it');

  const inGraph = (field) => graph.filter((x) => x.field === field && x.wire === 2);
  const nodes = inGraph(NODE).map((x) => decodeProtobuf(x.value));
  const links = inGraph(CONNECTION).map((x) => decodeProtobuf(x.value));
  const outputs = inGraph(OUTPUT_MARKER);
  if (!nodes.length) throw new Error('drx merge: the grade has no nodes to append to');
  if (outputs.length !== 1) throw new Error(`drx merge: expected one output marker, found ${outputs.length}; refusing to guess which node to append after`);

  const output = decodeProtobuf(outputs[0].value);
  const outputInner = message(output, 3);
  const target = outputInner && decodeProtobuf(outputInner.value);
  const feeds = target && target.find((x) => x.field === 4 && x.wire === 0);
  const last = feeds && nodes.find((n) => varint(n, 1) === Number(feeds.value));
  if (!last) throw new Error('drx merge: no node is connected to the output; connect one before appending');

  let fromId = varint(last, 1);
  let nodeId = maxOf([...nodes.map((n) => varint(n, 1)), ...links.flatMap((l) => [varint(l, 1), varint(l, 3)])]);
  let nodeIndex = maxOf([nodes.length, ...nodes.map((n) => varint(n, 2))]);
  let linkId = maxOf([
    ...links.map((l) => varint(l, 7)),
    ...[...inGraph(INPUT_MARKER), ...outputs].flatMap((m) => {
      const fields = decodeProtobuf(m.value);
      const inner = message(fields, 3);
      return [varint(fields, 1), ...(inner ? [1, 3].map((n) => varint(decodeProtobuf(inner.value), n)) : [])];
    }),
  ]);
  let x = maxOf(nodes.map((n) => varint(n, 4)));
  const y = varint(last, 5) ?? 180;

  const addedNodes = [];
  const addedLinks = [];
  for (const node of newNodes) {
    nodeId += 1;
    nodeIndex += 1;
    linkId += 1;
    x = node.xPos ?? x + NODE_SPACING;
    addedNodes.push(
      ...decodeProtobuf(
        createNode(nodeId, x, node.yPos ?? y, node.params || null, {
          label: node.label || `Adjustment ${nodeIndex}`,
          enabled: node.enabled !== false,
          nodeIndex,
          clipVersionId,
          resolveVersion,
        }),
      ),
    );
    addedLinks.push(...decodeProtobuf(createConnection(fromId, nodeId, linkId)));
    fromId = nodeId;
  }

  feeds.value = BigInt(fromId);
  outputInner.value = encodeProtobuf(target);
  outputs[0].value = encodeProtobuf(output);

  // Keep Resolve's field order: nodes, then connections, then the markers.
  const lastNodeAt = graph.reduce((at, f, i) => (f.field === NODE ? i : at), -1);
  graph.splice(lastNodeAt + 1, 0, ...addedNodes);
  const lastLinkAt = graph.reduce((at, f, i) => (f.field === NODE || f.field === CONNECTION ? i : at), -1);
  graph.splice(lastLinkAt + 1, 0, ...addedLinks);

  container.value = encodeProtobuf(graph);
  return encodeProtobuf(root);
}

function applyMetadata(xml, metadata) {
  let out = xml;
  for (const [key, tag] of Object.entries(METADATA_TAGS)) {
    if (metadata[key] === undefined || metadata[key] === null) continue;
    const re = new RegExp(`<${tag}>[^<]*</${tag}>|<${tag}/>`);
    if (!re.test(out)) throw new Error(`drx merge: this .drx has no <${tag}> element, so metadata.${key} cannot be set`);
    out = out.replace(re, () => `<${tag}>${escapeXml(metadata[key])}</${tag}>`);
  }
  return out;
}

/**
 * Append nodes to .drx content. The clip grade (pClipFullVer) is edited; a track grade in
 * the same file is left alone.
 *
 * @param {string} content - existing .drx XML
 * @param {Array} newNodes - nodes to append, in order
 * @param {Object} [metadata] - label / width / height / sourceTimeline / sourceTC / recordTC overrides
 * @returns {Promise<string>} - .drx XML
 */
async function mergeFromContent(content, newNodes, metadata = {}) {
  const xml = String(content);
  const clipAt = Math.max(0, xml.search(/<pClipFullVer>/));
  const clipEnd = xml.indexOf('</pClipFullVer>', clipAt);
  const body = /<Body>([^<]+)<\/Body>/.exec(xml.slice(clipAt, clipEnd < 0 ? undefined : clipEnd));
  if (!body) throw new Error('drx merge: no clip grade Body found in the .drx');
  const bodyAt = clipAt + body.index;
  const clip = xml.slice(clipAt, bodyAt);
  const version = [...clip.matchAll(/<ListMgt::LmVersion DbId="([^"]+)"/g)].pop();

  const raw = appendNodes(decodeBody(body[1]), newNodes || [], {
    clipVersionId: version && version[1],
    resolveVersion: metadata.resolveVersion,
  });
  const hex = (await compressBody(raw)).toString('hex');
  const merged =
    xml.slice(0, clipAt) +
    clip.replace('<HasCorrection>false</HasCorrection>', '<HasCorrection>true</HasCorrection>') +
    `<Body>${hex}</Body>` +
    xml.slice(bodyAt + body[0].length);
  return applyMetadata(merged, metadata);
}

/** Append nodes to a .drx file; returns the new content and does not write. */
async function quickMerge(drxPath, newNodes, metadata = {}) {
  return mergeFromContent(fs.readFileSync(drxPath, 'utf-8'), newNodes, metadata);
}

module.exports = { appendNodes, mergeFromContent, quickMerge };
