'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');

const BIND_HOST = '127.0.0.1';
const PORT = parseInt(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || process.env.PORT || '8095', 10);
const BUS_DIR =
  process.env.AGENT_BUS_DIR ||
  process.env.FILEBUS_DIR ||
  path.join(process.cwd(), '.filebus');
const UI_HTML_PATH = path.join(__dirname, 'ui.html');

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

    const senderMatch = block.match(/^-\s+\*\*(?:发送方|From)\*\*\s*[:：]\s*(.+)$/m);
    if (senderMatch) sender = senderMatch[1].trim();

    const toMatch = block.match(/^-\s+\*\*(?:接收方|To)\*\*\s*[:：]\s*(.+)$/m);
    if (toMatch) recipient = toMatch[1].trim();

    const actionMatch = block.match(/^-\s+\*\*(?:需对方动作|Action)\*\*\s*[:：]\s*(.+)$/m);
    if (actionMatch) action = actionMatch[1].trim();

    const bodyLines = block
      .split(/\r?\n/)
      .filter((ln) => !/^-\s+\*\*(?:发送方|From|接收方|To|需对方动作|Action)\*\*\s*[:：]/.test(ln.trim()))
      .map((ln) => ln.replace(/^-\s+\*\*(?:内容|Body)\*\*\s*[:：]\s*/, ''))
      .join('\n')
      .trim();

    messages.push({
      id: `${filename}#${i + 1}`,
      timestamp: cur.timestamp,
      title: cur.title,
      type: 'MESSAGE',
      ref: '',
      status: cur.status,
      stage: 'WORK',
      requiresHuman: false,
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
  return {
    busDir: BUS_DIR,
    exists: true,
    files,
    updatedAt: new Date().toISOString(),
    messages: resolved,
  };
}

const server = http.createServer((req, res) => {
  const urlPath = (req.url || '/').split('?')[0];

  if (urlPath === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify({ ok: true, busDir: BUS_DIR, port: PORT }));
    return;
  }

  if (urlPath === '/api/messages') {
    const payload = loadAllMessages();
    res.writeHead(200, {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
    });
    res.end(JSON.stringify(payload));
    return;
  }

  if (urlPath === '/' || urlPath === '/ui.html') {
    try {
      const html = fs.readFileSync(UI_HTML_PATH, 'utf-8');
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
      });
      res.end(html);
    } catch (err) {
      res.writeHead(500, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Failed to read ui.html: ' + err.message);
    }
    return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
  res.end('Not Found');
});

server.listen(PORT, BIND_HOST, () => {
  console.log(`[agent-bus-chat] listening on http://${BIND_HOST}:${PORT} (bus=${BUS_DIR})`);
});

process.once('SIGINT', () => server.close(() => process.exit(0)));
process.once('SIGTERM', () => server.close(() => process.exit(0)));
