'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const BIND_HOST = '127.0.0.1';
const PORT = parseInt(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || process.env.PORT || '8095', 10);
const BUS_DIR =
  process.env.AGENT_BUS_DIR ||
  process.env.FILEBUS_DIR ||
  path.join(process.cwd(), '.filebus');
const UI_HTML_PATH = path.join(__dirname, 'ui.html');

const DATA_DIR = path.join(__dirname, '.state');
const WAKEUP_CONFIG_PATH = path.join(DATA_DIR, 'wakeup-config.json');
const DISPATCHED_PATH = path.join(DATA_DIR, 'dispatched.json');
const LS_ENV_PATH = path.join(DATA_DIR, 'ls-env.json');

const DEFAULT_WAKEUP_CONFIG = {
  enabled: false,
  pollIntervalMs: 2500,
  maxHops: 5,
  stopOnStages: ['GOAL_REACHED', 'VERIFY'],
  defaultModel: 'flash',
  routes: [],
};

function ensureDataDir() {
  if (!fs.existsSync(DATA_DIR)) {
    fs.mkdirSync(DATA_DIR, { recursive: true });
  }
}

function readJsonSafe(filePath, fallback) {
  try {
    if (!fs.existsSync(filePath)) return fallback;
    const raw = fs.readFileSync(filePath, 'utf-8');
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : fallback;
  } catch {
    return fallback;
  }
}

function writeJsonAtomic(filePath, obj) {
  ensureDataDir();
  const tmp = `${filePath}.tmp.${process.pid}`;
  fs.writeFileSync(tmp, JSON.stringify(obj, null, 2) + '\n', 'utf-8');
  fs.renameSync(tmp, filePath);
}

function loadWakeupConfig() {
  const saved = readJsonSafe(WAKEUP_CONFIG_PATH, {});
  return {
    enabled: Boolean(saved.enabled),
    pollIntervalMs: Math.max(1000, Number(saved.pollIntervalMs) || 2500),
    maxHops: Math.max(1, Number(saved.maxHops) || 5),
    stopOnStages: Array.isArray(saved.stopOnStages)
      ? saved.stopOnStages.map((s) => String(s).toUpperCase())
      : ['GOAL_REACHED', 'VERIFY'],
    defaultModel: typeof saved.defaultModel === 'string' && saved.defaultModel ? saved.defaultModel : 'flash',
    routes: Array.isArray(saved.routes) ? saved.routes : [],
  };
}

function saveWakeupConfig(next) {
  const current = loadWakeupConfig();
  const merged = {
    enabled: typeof next.enabled === 'boolean' ? next.enabled : current.enabled,
    pollIntervalMs:
      next.pollIntervalMs !== undefined
        ? Math.max(1000, Number(next.pollIntervalMs) || 2500)
        : current.pollIntervalMs,
    maxHops: next.maxHops !== undefined ? Math.max(1, Number(next.maxHops) || 5) : current.maxHops,
    stopOnStages: Array.isArray(next.stopOnStages)
      ? next.stopOnStages.map((s) => String(s).toUpperCase())
      : current.stopOnStages,
    defaultModel:
      typeof next.defaultModel === 'string' && next.defaultModel.trim()
        ? next.defaultModel.trim()
        : current.defaultModel,
    routes: Array.isArray(next.routes) ? next.routes : current.routes,
  };
  writeJsonAtomic(WAKEUP_CONFIG_PATH, merged);
  return merged;
}

function loadDispatchState() {
  const saved = readJsonSafe(DISPATCHED_PATH, {});
  return {
    dispatched: saved.dispatched && typeof saved.dispatched === 'object' ? saved.dispatched : {},
    threadCounts: saved.threadCounts && typeof saved.threadCounts === 'object' ? saved.threadCounts : {},
  };
}

function saveDispatchState(state) {
  writeJsonAtomic(DISPATCHED_PATH, state);
}

function getLsEnv() {
  const fileEnv = readJsonSafe(LS_ENV_PATH, {});
  const address = (process.env.ANTIGRAVITY_LS_ADDRESS || fileEnv.address || '').trim();
  const csrfToken = (process.env.ANTIGRAVITY_CSRF_TOKEN || fileEnv.csrfToken || '').trim();
  const projectId = (process.env.ANTIGRAVITY_PROJECT_ID || fileEnv.projectId || '').trim();
  return { address, csrfToken, projectId, configured: Boolean(address && csrfToken) };
}

function callConversationService(method, body) {
  const env = getLsEnv();
  if (!env.configured) {
    return Promise.reject(
      new Error('ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not configured')
    );
  }
  const [host, portStr] = env.address.split(':');
  const port = parseInt(portStr || '80', 10);
  const payload = JSON.stringify(body || {});

  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        hostname: host,
        port,
        path: `/product.v1.ConversationService/${method}`,
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Connect-Protocol-Version': '1',
          'x-antigravity-csrf-token': env.csrfToken,
          'Content-Length': Buffer.byteLength(payload),
        },
        timeout: 8000,
      },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf-8');
          if (res.statusCode >= 200 && res.statusCode < 300) {
            try {
              resolve(JSON.parse(text || '{}'));
            } catch {
              resolve({});
            }
          } else {
            reject(new Error(`HTTP ${res.statusCode}: ${text.slice(0, 240)}`));
          }
        });
      }
    );
    req.on('error', reject);
    req.on('timeout', () => {
      req.destroy(new Error('ConversationService request timed out'));
    });
    req.write(payload);
    req.end();
  });
}

function inferRecipient(filename) {
  const lower = filename.toLowerCase();
  if (lower.startsWith('to_muse')) return 'Muse';
  if (lower.startsWith('to_agy')) return 'Antigravity';
  if (lower.startsWith('to_workbuddy')) return 'WorkBuddy';
  const m = lower.match(/^to_([a-z0-9_-]+)\.md$/);
  return m ? m[1] : 'All';
}

function inferSender(filename) {
  const lower = filename.toLowerCase();
  if (lower.startsWith('to_muse')) return 'Antigravity';
  if (lower.startsWith('to_agy')) return 'Muse';
  const m = lower.match(/^outbox_([a-z0-9_-]+)\.md$/);
  return m ? m[1] : 'Agent';
}

function parseFileBusBlocks(raw, filename) {
  const messages = [];
  const blockRe = /<!--\s*FILEBUS:MSG:START\s*-->([\s\S]*?)<!--\s*FILEBUS:MSG:END\s*-->/g;
  let match;
  while ((match = blockRe.exec(raw)) !== null) {
    const lines = match[1].replace(/\r/g, '').trim().split('\n');
    if (!lines.length) continue;

    let headerIdx = -1;
    let id = '';
    let title = '';
    for (let i = 0; i < lines.length; i++) {
      const hm = lines[i].trim().match(/^##\s+\[([A-Za-z0-9_-]+)\]\s*(.*)$/);
      if (hm) {
        headerIdx = i;
        id = hm[1].trim();
        title = hm[2].trim();
        break;
      }
    }
    if (headerIdx < 0) continue;

    const meta = {};
    let bodyStart = lines.length;
    for (let i = headerIdx + 1; i < lines.length; i++) {
      const ln = lines[i].trim();
      const mm = ln.match(/^-\s+\*\*([A-Za-z-]+)\*\*\s*[:：]\s*(.*)$/);
      if (mm) {
        const val = mm[2].trim().replace(/^`(.*)`$/, '$1');
        meta[mm[1].toLowerCase()] = val;
      } else if (ln === '') {
        bodyStart = i + 1;
        break;
      } else {
        bodyStart = i;
        break;
      }
    }

    const body = lines.slice(bodyStart).join('\n').trim();
    messages.push({
      id: id || `${filename}#${messages.length + 1}`,
      timestamp: meta.timestamp || '',
      title,
      type: (meta.type || 'MESSAGE').toUpperCase(),
      ref: meta.ref || '',
      thread: meta.thread || id || '',
      hop: Math.max(0, parseInt(meta.hop || '0', 10) || 0),
      status: (meta.status || 'OPEN').toUpperCase(),
      stage: (meta.stage || 'WORK').toUpperCase(),
      requiresHuman: (meta['requires-human'] || 'false').toLowerCase() === 'true',
      sender: meta.from || inferSender(filename),
      recipient: meta.to || inferRecipient(filename),
      body,
      action: meta['action-required'] || '',
      sourceFile: filename,
    });
  }
  return messages;
}

function parseLightweightBlocks(raw, filename) {
  const messages = [];
  const headerRe = /^###\s+\[([^\]]+)\]\s+(.+?)(?:\s*\|\s*(?:状态|Status)\s*[:：]\s*([A-Z_]+))?\s*$/gm;
  const matches = [];
  let m;
  while ((m = headerRe.exec(raw)) !== null) {
    matches.push({
      index: m.index,
      end: headerRe.lastIndex,
      timestamp: m[1].trim(),
      title: m[2].trim(),
      status: (m[3] || 'OPEN').trim().toUpperCase(),
    });
  }

  for (let i = 0; i < matches.length; i++) {
    const cur = matches[i];
    const nextStart = i + 1 < matches.length ? matches[i + 1].index : raw.length;
    let block = raw.slice(cur.end, nextStart).trim();
    block = block.replace(/\n---\s*$/, '').trim();

    let sender = inferSender(filename);
    let recipient = inferRecipient(filename);
    let action = '';
    let stage = 'WORK';
    let requiresHuman = false;
    let hop = 0;
    let thread = '';

    const senderMatch = block.match(/^-\s+\*\*(?:发送方|From)\*\*\s*[:：]\s*(.+)$/m);
    if (senderMatch) sender = senderMatch[1].trim();

    const toMatch = block.match(/^-\s+\*\*(?:接收方|To)\*\*\s*[:：]\s*(.+)$/m);
    if (toMatch) recipient = toMatch[1].trim();

    const actionMatch = block.match(/^-\s+\*\*(?:需对方动作|Action)\*\*\s*[:：]\s*(.+)$/m);
    if (actionMatch) action = actionMatch[1].trim();

    const stageMatch = block.match(/^-\s+\*\*(?:阶段|Stage)\*\*\s*[:：]\s*`?([A-Z_]+)`?$/m);
    if (stageMatch) stage = stageMatch[1].trim().toUpperCase();

    const humanMatch = block.match(/^-\s+\*\*(?:人工审批|Requires-Human)\*\*\s*[:：]\s*`?(true|false)`?$/im);
    if (humanMatch) requiresHuman = humanMatch[1].toLowerCase() === 'true';

    const hopMatch = block.match(/^-\s+\*\*(?:跳数|Hop)\*\*\s*[:：]\s*`?(\d+)`?$/m);
    if (hopMatch) hop = Math.max(0, parseInt(hopMatch[1], 10) || 0);

    const threadMatch = block.match(/^-\s+\*\*(?:线程|Thread)\*\*\s*[:：]\s*`?([^`\s]+)`?$/m);
    if (threadMatch) thread = threadMatch[1].trim();

    const bodyLines = block
      .split(/\r?\n/)
      .filter(
        (ln) =>
          !/^-\s+\*\*(?:发送方|From|接收方|To|需对方动作|Action|阶段|Stage|人工审批|Requires-Human|跳数|Hop|线程|Thread)\*\*\s*[:：]/.test(
            ln.trim()
          )
      )
      .map((ln) => ln.replace(/^-\s+\*\*(?:内容|Body)\*\*\s*[:：]\s*/, ''))
      .join('\n')
      .trim();

    const stableHash = crypto
      .createHash('sha1')
      .update(`${filename}|${cur.timestamp}|${cur.title}`)
      .digest('hex')
      .slice(0, 10);

    messages.push({
      id: `${filename}#${stableHash}`,
      timestamp: cur.timestamp,
      title: cur.title,
      type: 'MESSAGE',
      ref: '',
      thread: thread || `${filename}#${stableHash}`,
      hop,
      status: cur.status,
      stage,
      requiresHuman,
      sender,
      recipient,
      body: bodyLines || block,
      action,
      sourceFile: filename,
    });
  }
  return messages;
}

function parseMarkdownBusFile(filePath) {
  const filename = path.basename(filePath);
  let raw = '';
  try {
    raw = fs.readFileSync(filePath, 'utf-8');
  } catch {
    return [];
  }
  if (raw.includes('FILEBUS:MSG:START')) {
    return parseFileBusBlocks(raw, filename);
  }
  return parseLightweightBlocks(raw, filename);
}

function applyStatusEvents(records) {
  const byId = new Map();
  const statusEvents = [];
  for (const r of records) {
    if (r.type === 'STATUS' && r.ref) {
      statusEvents.push(r);
    } else {
      byId.set(r.id, r);
    }
  }
  for (const ev of statusEvents) {
    const target = byId.get(ev.ref);
    if (target) {
      target.status = ev.status;
    }
  }
  return Array.from(byId.values());
}

function isAddressedToAgy(msg) {
  const r = String(msg.recipient || '').toLowerCase();
  const s = String(msg.sender || '').toLowerCase();
  if (/^antigravity|^agy/.test(s)) return false;
  return r === 'all' || r === '*' || /\b(antigravity|agy)\b/.test(r);
}

function matchRoute(msg, routes) {
  const haystack = `${msg.title} ${msg.body} ${msg.action} ${msg.thread} ${msg.sender}`.toLowerCase();
  for (const route of routes || []) {
    if (!route || route.enabled === false) continue;
    const kwList = String(route.keywords || '')
      .split(/[,，]/)
      .map((k) => k.trim().toLowerCase())
      .filter(Boolean);
    if (kwList.length === 0) continue;
    if (kwList.some((kw) => haystack.includes(kw))) {
      return route;
    }
  }
  return null;
}

function evaluateWakeDecision(msg, cfg, state, { forceManual = false } = {}) {
  if (!forceManual && !cfg.enabled) {
    return { ok: false, reason: 'WAKEUP_DISABLED' };
  }
  if (!isAddressedToAgy(msg)) {
    return { ok: false, reason: 'NOT_FOR_AGY' };
  }
  if (msg.status !== 'OPEN') {
    return { ok: false, reason: `STATUS_${msg.status}` };
  }
  if (!forceManual && state.dispatched[msg.id]) {
    return { ok: false, reason: 'ALREADY_DISPATCHED' };
  }
  if (msg.requiresHuman && !forceManual) {
    return { ok: false, reason: 'STOPPED_REQUIRES_HUMAN' };
  }
  if (!forceManual && cfg.stopOnStages.includes(String(msg.stage || 'WORK').toUpperCase())) {
    return { ok: false, reason: `STOPPED_${String(msg.stage).toUpperCase()}` };
  }
  const threadId = msg.thread || msg.id;
  const threadCount = Number(state.threadCounts[threadId] || 0);
  if (!forceManual && (msg.hop >= cfg.maxHops || threadCount >= cfg.maxHops)) {
    return { ok: false, reason: 'STOPPED_MAX_HOPS' };
  }
  return { ok: true, reason: 'DISPATCH' };
}

function buildWakePrompt(msg, route) {
  const routeHeader = route
    ? [
        `Matched Route: ${route.name || route.id || 'custom'}`,
        route.targetConversationId
          ? `Bound Context Conversation ID: ${route.targetConversationId}${route.targetTitle ? ` (${route.targetTitle})` : ''}`
          : '',
        route.note ? `Route Note: ${route.note}` : '',
      ]
        .filter(Boolean)
        .join('\n')
    : 'Matched Route: (default)';

  return [
    `[Agent Bus Auto-Wake] New OPEN message from ${msg.sender} -> ${msg.recipient}`,
    `Bus Directory: ${BUS_DIR}`,
    `Source File: ${msg.sourceFile}`,
    `Message ID: ${msg.id}`,
    `Timestamp: ${msg.timestamp}`,
    `Title: ${msg.title}`,
    `Stage: ${msg.stage} | Hop: ${msg.hop}`,
    routeHeader,
    '',
    'Message Body:',
    msg.body || '(empty)',
    msg.action ? `\nRequested Action:\n${msg.action}` : '',
    '',
    'Guardrails:',
    '1. Read the bus directory and handle this OPEN message accurately.',
    '2. If a Bound Context Conversation ID is listed above, inspect its context before acting.',
    '3. Write your reply / result back to the bus using your own exclusive outbox file (never overwrite the sender file).',
    '4. NEVER execute irreversible final actions (e.g. final Submit / publish / delete) without explicit human approval.',
    '5. When done or reaching a verification checkpoint, mark the reply with stage VERIFY or GOAL_REACHED so auto-wake stops cleanly.',
  ]
    .filter((line) => line !== null && line !== undefined)
    .join('\n');
}

let dispatchInFlight = false;

async function wakeForMessage(msg, { forceManual = false } = {}) {
  const cfg = loadWakeupConfig();
  const state = loadDispatchState();
  const decision = evaluateWakeDecision(msg, cfg, state, { forceManual });
  if (!decision.ok) {
    return { dispatched: false, reason: decision.reason, msgId: msg.id };
  }

  const route = matchRoute(msg, cfg.routes);
  const env = getLsEnv();
  if (!env.configured) {
    return { dispatched: false, reason: 'LS_ENV_MISSING', msgId: msg.id };
  }

  const tagLabel = (route && (route.tag || route.id)) || 'default';
  const body = {
    title: `[Bus·${tagLabel}] ${msg.title}`.slice(0, 120),
    model: (route && route.model) || cfg.defaultModel || 'flash',
    tags: ['agent-bus', String(tagLabel)],
    prompt: [{ text: buildWakePrompt(msg, route) }],
  };
  if (env.projectId) {
    body.projectId = env.projectId;
  }

  const resp = await callConversationService('CreateConversation', body);
  const convId = (resp.conversation && resp.conversation.id) || '';

  const threadId = msg.thread || msg.id;
  state.dispatched[msg.id] = {
    timestamp: new Date().toISOString(),
    conversationId: convId,
    routeName: route ? route.name || route.tag || route.id : 'default',
    targetConversationId: route ? route.targetConversationId || '' : '',
    manual: forceManual,
  };
  state.threadCounts[threadId] = Number(state.threadCounts[threadId] || 0) + 1;
  saveDispatchState(state);

  return {
    dispatched: true,
    reason: 'DISPATCHED',
    msgId: msg.id,
    conversationId: convId,
    routeName: state.dispatched[msg.id].routeName,
  };
}

function loadAllMessages() {
  if (!fs.existsSync(BUS_DIR)) {
    return { busDir: BUS_DIR, exists: false, files: [], messages: [] };
  }
  const files = fs
    .readdirSync(BUS_DIR)
    .filter((f) => f.toLowerCase().endsWith('.md') && !f.toUpperCase().includes('PROTOCOL'))
    .sort();

  const all = [];
  for (const f of files) {
    all.push(...parseMarkdownBusFile(path.join(BUS_DIR, f)));
  }

  const resolved = applyStatusEvents(all);
  resolved.sort((a, b) => a.timestamp.localeCompare(b.timestamp));

  const cfg = loadWakeupConfig();
  const state = loadDispatchState();
  const enriched = resolved.map((m) => {
    const matched = matchRoute(m, cfg.routes);
    const dispatchInfo = state.dispatched[m.id] || null;
    const evalRes = evaluateWakeDecision(m, cfg, state, { forceManual: false });
    return {
      ...m,
      routeName: matched ? matched.name || matched.tag || matched.id : '',
      targetConversationTitle: matched ? matched.targetTitle || '' : '',
      dispatched: dispatchInfo,
      wakeDecision: dispatchInfo ? 'DISPATCHED' : evalRes.reason,
    };
  });

  return {
    busDir: BUS_DIR,
    exists: true,
    files,
    updatedAt: new Date().toISOString(),
    wakeup: {
      enabled: cfg.enabled,
      maxHops: cfg.maxHops,
      stopOnStages: cfg.stopOnStages,
      lsConfigured: getLsEnv().configured,
    },
    messages: enriched,
  };
}

async function runPollCycle() {
  if (dispatchInFlight) return;
  const cfg = loadWakeupConfig();
  if (!cfg.enabled) return;
  if (!getLsEnv().configured) return;

  dispatchInFlight = true;
  try {
    const payload = loadAllMessages();
    const state = loadDispatchState();
    for (const msg of payload.messages) {
      const decision = evaluateWakeDecision(msg, cfg, state, { forceManual: false });
      if (!decision.ok) continue;
      try {
        const res = await wakeForMessage(msg, { forceManual: false });
        if (res.dispatched) {
          console.log(
            `[agent-bus-chat] woke conversation=${res.conversationId} for ${res.msgId} (route=${res.routeName})`
          );
          // Refresh local snapshot so thread counts stay accurate within same cycle
          state.dispatched[msg.id] = { timestamp: new Date().toISOString(), conversationId: res.conversationId };
          const threadId = msg.thread || msg.id;
          state.threadCounts[threadId] = Number(state.threadCounts[threadId] || 0) + 1;
        }
      } catch (err) {
        console.error(`[agent-bus-chat] wake failed for ${msg.id}: ${err.message}`);
      }
    }
  } finally {
    dispatchInFlight = false;
  }
}

function readRequestBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf-8').trim();
      if (!text) return resolve({});
      try {
        resolve(JSON.parse(text));
      } catch (err) {
        reject(new Error('Invalid JSON body'));
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res, status, obj) {
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(JSON.stringify(obj));
}

const server = http.createServer(async (req, res) => {
  const urlPath = (req.url || '/').split('?')[0];

  try {
    if (req.method === 'GET' && urlPath === '/health') {
      const cfg = loadWakeupConfig();
      const env = getLsEnv();
      sendJson(res, 200, {
        ok: true,
        version: '2.0.0',
        busDir: BUS_DIR,
        port: PORT,
        wakeupEnabled: cfg.enabled,
        lsConfigured: env.configured,
      });
      return;
    }

    if (req.method === 'GET' && urlPath === '/api/messages') {
      sendJson(res, 200, loadAllMessages());
      return;
    }

    if (req.method === 'GET' && urlPath === '/api/config') {
      sendJson(res, 200, {
        config: loadWakeupConfig(),
        lsConfigured: getLsEnv().configured,
        busDir: BUS_DIR,
      });
      return;
    }

    if (req.method === 'POST' && urlPath === '/api/config') {
      const body = await readRequestBody(req);
      const updated = saveWakeupConfig(body);
      sendJson(res, 200, { ok: true, config: updated });
      return;
    }

    if (req.method === 'POST' && urlPath === '/api/ls-env') {
      const body = await readRequestBody(req);
      if (!body.address || !body.csrfToken) {
        sendJson(res, 400, { ok: false, error: 'address and csrfToken required' });
        return;
      }
      writeJsonAtomic(LS_ENV_PATH, {
        address: String(body.address).trim(),
        csrfToken: String(body.csrfToken).trim(),
        projectId: String(body.projectId || '').trim(),
        updatedAt: new Date().toISOString(),
      });
      sendJson(res, 200, { ok: true, lsConfigured: true });
      return;
    }

    if (req.method === 'GET' && urlPath === '/api/conversations') {
      const env = getLsEnv();
      if (!env.configured) {
        sendJson(res, 200, { ok: false, configured: false, conversations: [] });
        return;
      }
      const resp = await callConversationService('ListConversations', {
        pageSize: 30,
        includeArchived: false,
      });
      const list = (resp.conversations || []).map((c) => ({
        id: c.id,
        title: (c.annotations && c.annotations.title) || (c.state && c.state.summary) || c.id.slice(0, 8),
        runState: (c.state && c.state.runState) || '',
      }));
      sendJson(res, 200, { ok: true, configured: true, conversations: list });
      return;
    }

    if (req.method === 'POST' && urlPath === '/api/wake') {
      const body = await readRequestBody(req);
      const msgId = String(body.msgId || '').trim();
      if (!msgId) {
        sendJson(res, 400, { ok: false, error: 'msgId required' });
        return;
      }
      const payload = loadAllMessages();
      const target = payload.messages.find((m) => m.id === msgId);
      if (!target) {
        sendJson(res, 404, { ok: false, error: 'Message not found' });
        return;
      }
      const result = await wakeForMessage(target, { forceManual: true });
      sendJson(res, result.dispatched ? 200 : 400, { ok: result.dispatched, ...result });
      return;
    }

    if (req.method === 'GET' && (urlPath === '/' || urlPath === '/ui.html')) {
      const html = fs.readFileSync(UI_HTML_PATH, 'utf-8');
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
      });
      res.end(html);
      return;
    }

    sendJson(res, 404, { error: 'Not Found' });
  } catch (err) {
    sendJson(res, 500, { ok: false, error: err.message });
  }
});

let pollTimer = null;

if (require.main === module) {
  server.listen(PORT, BIND_HOST, () => {
    console.log(`[agent-bus-chat] v2.0.0 listening on http://${BIND_HOST}:${PORT} (bus=${BUS_DIR})`);
    pollTimer = setInterval(runPollCycle, 2500);
  });

  const shutdown = () => {
    if (pollTimer) clearInterval(pollTimer);
    server.close(() => process.exit(0));
  };
  process.once('SIGINT', shutdown);
  process.once('SIGTERM', shutdown);
}

module.exports = {
  parseFileBusBlocks,
  parseLightweightBlocks,
  parseMarkdownBusFile,
  applyStatusEvents,
  matchRoute,
  evaluateWakeDecision,
  buildWakePrompt,
  isAddressedToAgy,
};
