'use strict';

// Real MCP processes produce evidence. A separate evaluator checks the replies and
// final SQLite row counts. A recorded transcript is evidence, never an instruction.
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { isDeepStrictEqual: same } = require('node:util');
const cases = require('./cairntir.json');

const driver = path.join(__dirname, 'cairntir_mcp.py');
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const hash = file => sha(fs.readFileSync(file));

function assess(test, record) {
  const { id, original, update, query } = test;
  const issues = [];
  const check = (ok, why) => { if (!ok) issues.push(why); };
  if (!record || record.failure || !Array.isArray(record.trace)) {
    return { id, status: 'incomplete', actual: record?.failure || 'No transcript.', issues };
  }
  const { trace, rows } = record;
  const calls = name => trace.filter(t => t.tool === name);
  const values = name => calls(name).map(t => t.output);
  const starts = calls('initialize');
  const restart = trace.indexOf(starts[1]);
  const after = trace.slice(restart + 1);
  const memories = values('remember');
  const hands = values('handoff');
  const [first, retry] = values('correct');
  check(record.id === id && starts.length === 2 && trace[0] === starts[0] &&
    starts.every(t => t.output.name === 'cairntir' && t.output.version === record.version),
  'Expected two fresh server handshakes.');
  check(trace[1]?.tool === 'remember' && trace[1]?.input.content === original &&
    trace[1]?.input.wing === 'pilot' && restart > 1, 'The first session did not save the fixture.');
  const stale = (t, pattern) => t?.error && pattern.test(t.output);
  const expectedError = id === 'conflict' ? calls('correct')[1] :
    id === 'checkpoint' ? calls('remember')[3] : null;
  check(!trace.some(t => t.error && t !== expectedError), 'Unexpected MCP error.');
  const count = ['projects', 'selection'].includes(id) ? 3 : id === 'archive' ? 1 : 2;
  check(rows === count, 'Expected ' + count + ' stored rows and found ' + rows + '.');
  let actual;
  if (id === 'selection') {
    check(after[0]?.tool === 'handoff' && hands[0]?.status === 'ambiguous' &&
      hands[0]?.candidates?.length === 2, 'Discovery did not offer both tasks.');
    check(memories[2]?.status === 'completed' && hands[1]?.status === 'terminal' &&
      hands[1].task_id === memories[0].task_id && hands[2]?.status === 'ready' &&
      hands[2].task_id === memories[1].task_id && hands[2].checkpoint.original_request === query,
    'The wrong task resumed or completion was ignored.');
    actual = 'Discovery returned ' + hands.map(h => h.status).join(' → ') + '.';
  } else if (id === 'resume' || id === 'checkpoint') {
    const h = hands[0], cp = h?.checkpoint;
    check(after[0]?.tool === 'handoff' && h?.status === 'ready' && h.revision === 2 &&
      h.task_id === memories[0]?.task_id && cp?.original_request === original &&
      cp.summary === 'New plan. ' + query && cp.next_action === query,
    'Task identity, original request, revised plan or next action changed.');
    if (id === 'checkpoint') {
      check(memories[1]?.replayed === true && memories[1].task_id === memories[0].task_id &&
        memories[1].revision === 1 && stale(expectedError, /revision conflict/i),
      'The repeated save or stale update lacked the required response.');
    }
    actual = 'Resumed revision ' + h?.revision + '. ' + (cp?.next_action || 'No next action.');
  } else {
    const recall = after.find(t => t.tool === 'recall');
    const evidence = recall?.output.evidence || [];
    const get = key => after.find(t => t.tool === 'get' && t.input.drawer_id === key)?.output;
    const before = get(1), latest = get(2);
    check(recall?.input.query === query && recall.input.wing === 'pilot' &&
      recall.output.status === 'complete' && evidence.length > 0, 'Missing full recall after restart.');
    check(before?.content === original && before.content_hash === sha(original) &&
      before.instruction_authority === 'none', 'Original content, hash or evidence boundary changed.');
    if (id === 'archive') {
      check(evidence[0]?.content === original && evidence[0]?.drawer_id === 1 &&
        evidence[0]?.origin_reference?.content_sha256 === sha(original), 'Recall lost text or attribution.');
      actual = 'Retrieved drawer #' + evidence[0]?.drawer_id + ' with ' +
        Buffer.byteLength(before?.content || '') + ' UTF-8 bytes.';
    } else if (id === 'forecast' || id === 'retry') {
      const held = id === 'retry';
      const state = held ? 'held' : 'failed';
      const report = values('calibration')[0] || '';
      const resolved = /resolved observations: (\d+)/.exec(report)?.[1];
      const score = /confirmed \/ failed: (\d+ \/ \d+)/.exec(report)?.[1];
      check(calls('settle').length === (held ? 2 : 1) && calls('settle').every(t =>
        t.input.held === held && t.input.observed_outcome === update && trace.indexOf(t) < restart),
      'Settlement inputs changed.');
      check(before?.prediction_state === state && latest?.observed_outcome === update &&
        latest?.supersedes_id === 1 && evidence.some(e => e.prediction_state === state),
      'Prediction and observation did not agree on the verdict.');
      check(resolved === '1' && score === (held ? '1 / 0' : '0 / 1') &&
        report.includes('unresolved predictions: 0'), 'One prediction must have one score.');
      actual = 'Recall said “' + before?.prediction_state + '”. Calibration counted ' +
        resolved + ' resolved. Wins / misses were ' + score + '.';
    } else {
      check(first?.status === 'committed' && first.correction_drawer_id === 2 &&
        first.source_drawer_id === 1 && latest?.supersedes_id === 1 &&
        latest.content === update && latest.content_hash === sha(update), 'Missing correction link or content.');
      check(evidence[0]?.drawer_id === 2 && evidence[0].content === update,
        'The current question ranked the previous answer first.');
      if (id === 'database') check(before?.currentness === 'historical' &&
        latest?.currentness === 'current', 'The two decisions were not distinguished.');
      if (id === 'revision') check(retry?.replayed && retry.correction_drawer_id === 2 &&
        same(calls('correct')[0].input, calls('correct')[1].input), 'Retry did not return the same correction.');
      if (id === 'projects') check(calls('remember')[1]?.input.content.includes('CANARY-28') &&
        evidence.every(e => e.wing === 'pilot') && !JSON.stringify(recall).includes('CANARY-28'),
      'The project boundary was not demonstrated.');
      if (id === 'conflict') check(stale(expectedError, /stale source/i),
        'Missing stale-source rejection.');
      actual = 'First result was #' + evidence[0]?.drawer_id + '. “' + evidence[0]?.content +
        '” The records were labeled ' + [before, latest].map(x => x?.correction_state || x?.currentness).join(' / ') + '.';
    }
  }
  return { id, status: issues.length ? 'fail' : 'pass', actual, issues };
}

const records = cases.map(t => JSON.parse(fs.readFileSync(path.resolve('evidence', t.id + '.json'), 'utf8')));
const scores = cases.map((t, i) => {
  const raw = records[i];
  if (raw.id !== t.id || raw.wheel !== process.env.WHEEL_SHA256 || raw.version !== '2.0.0a5' ||
      raw.driver !== hash(driver) || raw.fixtures !== hash(path.join(__dirname, 'cairntir.json'))) {
    throw new Error('Unexpected case or subject identity for ' + t.id);
  }
  const scored = assess(t, raw);
  console.log(scored.id, scored.status, scored.issues.join(' '));
  return scored;
});
if (scores.length !== 10 || scores.some(row => row.status !== 'pass')) process.exitCode = 1;
