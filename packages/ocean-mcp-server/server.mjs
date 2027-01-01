#!/usr/bin/env node
/**
 * Ocean MCP Server (Streamable HTTP, JSON-RPC 2.0, MCP protocol 2025-03-26)
 *
 * Exposes Ocean Terminal, batch execution, filesystem, Asset Library, Ocean Flare
 * procedural 2D/3D VFX baking, and live 2D/3D Viewport + screenshot hooks to
 * external AI providers (Gemini, ChatGPT, Claude, etc.) over loopback HTTP or a
 * one-tap Cloudflare HTTPS tunnel (cloudflared).
 *
 * Zero external npm dependencies (Node.js 20+ built-ins only).
 */
import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';

const PROTOCOL_VERSION = '2025-03-26';
const DEFAULT_PORT = 8787;
const DEFAULT_HOST = '127.0.0.1';
const OCEAN_PREFIX = process.env.PREFIX || '/data/data/studio.ocean.app/files/usr';
const WORK_HOME = process.env.HOME || os.homedir();
const LIBRARY_DIR = process.env.OCEAN_LIBRARY_DIR || path.join(WORK_HOME, 'library');

function parseArgs(argv) {
  const opts = {
    host: DEFAULT_HOST,
    port: Number(process.env.OCEAN_MCP_PORT || DEFAULT_PORT),
    token: process.env.OCEAN_MCP_TOKEN || '',
    tunnel: 'none',
    tunnelToken: process.env.CLOUDFLARE_TUNNEL_TOKEN || '',
    batchApproved: process.env.OCEAN_MCP_BATCH_APPROVED !== 'false',
    viewportBridge: process.env.OCEAN_VIEWPORT_BRIDGE || '',
    printTools: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--port') opts.port = Number(argv[++i]);
    else if (a === '--token') opts.token = argv[++i];
    else if (a === '--tunnel') opts.tunnel = argv[++i];
    else if (a === '--tunnel-token') opts.tunnelToken = argv[++i];
    else if (a === '--library-dir') process.env.OCEAN_LIBRARY_DIR = argv[++i];
    else if (a === '--viewport-bridge') opts.viewportBridge = argv[++i];
    else if (a === '--no-batch') opts.batchApproved = false;
    else if (a === '--batch-approved') opts.batchApproved = true;
    else if (a === '--print-tools') opts.printTools = true;
  }
  if (!opts.token) {
    opts.token = crypto.randomBytes(24).toString('base64url');
  }
  return opts;
}

function timingSafeBearer(authHeader, expectedToken) {
  if (!authHeader || !authHeader.startsWith('Bearer ')) return false;
  const presented = authHeader.slice(7).trim();
  const a = Buffer.from(presented, 'utf8');
  const b = Buffer.from(expectedToken, 'utf8');
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

function resolveLibraryDir() {
  const dir = process.env.OCEAN_LIBRARY_DIR || LIBRARY_DIR;
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

function readLibraryIndex() {
  const idxPath = path.join(resolveLibraryDir(), 'index.json');
  if (!fs.existsSync(idxPath)) return [];
  try {
    const parsed = JSON.parse(fs.readFileSync(idxPath, 'utf8'));
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function writeLibraryIndex(entries) {
  const idxPath = path.join(resolveLibraryDir(), 'index.json');
  const tmp = `${idxPath}.tmp`;
  fs.writeFileSync(tmp, `${JSON.stringify(entries, null, 2)}\n`, 'utf8');
  fs.renameSync(tmp, idxPath);
}

function categorizeAsset(filename) {
  const ext = path.extname(filename).toLowerCase();
  if (['.png', '.jpg', '.jpeg', '.webp', '.avif'].includes(ext)) return '2d-texture';
  if (['.obj', '.glb', '.gltf', '.stl', '.fbx'].includes(ext)) return '3d-mesh';
  if (['.luau', '.lua'].includes(ext)) return 'vfx-script';
  if (['.mp4', '.webm', '.gif'].includes(ext)) return 'media';
  return 'other';
}

function saveToLibrary(srcPath, { name, category, tags = [] } = {}) {
  const resolved = path.resolve(WORK_HOME, srcPath);
  if (!fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) {
    throw new Error(`Asset file not found: ${resolved}`);
  }
  const libDir = resolveLibraryDir();
  const bytes = fs.readFileSync(resolved);
  const sha256 = crypto.createHash('sha256').update(bytes).digest('hex');
  const id = `asset-${Date.now()}-${sha256.slice(0, 8)}`;
  const ext = path.extname(resolved).toLowerCase() || '.bin';
  const safeBase = (name || path.basename(resolved, ext)).replace(/[^A-Za-z0-9._-]+/g, '_');
  const storedName = `${id}_${safeBase}${ext}`;
  const storedPath = path.join(libDir, storedName);
  fs.writeFileSync(storedPath, bytes);
  const record = {
    id,
    name: name || path.basename(resolved),
    category: category || categorizeAsset(resolved),
    filename: storedName,
    path: storedPath,
    sourcePath: resolved,
    size: bytes.length,
    sha256,
    tags: Array.isArray(tags) ? tags : [],
    createdAt: new Date().toISOString(),
  };
  const index = readLibraryIndex();
  index.unshift(record);
  writeLibraryIndex(index);
  return record;
}

function runCommand(cmd, { cwd = WORK_HOME, timeoutSec = 60, env = {} } = {}) {
  const timeoutMs = Math.max(1, Math.min(600, Number(timeoutSec) || 60)) * 1000;
  const shell = fs.existsSync(`${OCEAN_PREFIX}/bin/bash`)
    ? `${OCEAN_PREFIX}/bin/bash`
    : fs.existsSync('/bin/bash')
      ? '/bin/bash'
      : '/bin/sh';
  const mergedEnv = {
    ...process.env,
    PREFIX: OCEAN_PREFIX,
    HOME: WORK_HOME,
    PATH: `${OCEAN_PREFIX}/bin:${process.env.PATH || ''}`,
    ...env,
  };
  const started = Date.now();
  const result = spawnSync(shell, ['-lc', cmd], {
    cwd: fs.existsSync(cwd) ? cwd : WORK_HOME,
    env: mergedEnv,
    timeout: timeoutMs,
    maxBuffer: 8 * 1024 * 1024,
    encoding: 'utf8',
  });
  return {
    command: cmd,
    exitCode: result.status ?? (result.signal ? 128 : 1),
    signal: result.signal || null,
    stdout: result.stdout || '',
    stderr: result.stderr || (result.error ? String(result.error.message) : ''),
    durationMs: Date.now() - started,
  };
}

function findFlareScript() {
  const candidates = [
    path.join(OCEAN_PREFIX, 'share/ocean-flare/flare_engine.py'),
    path.resolve(path.dirname(new URL(import.meta.url).pathname), '../ocean-flare/flare_engine.py'),
  ];
  return candidates.find((p) => fs.existsSync(p)) || null;
}

function runFlare(args) {
  const script = findFlareScript();
  if (!script) {
    throw new Error('ocean-flare engine not found. Install ocean-flare package first.');
  }
  const py = fs.existsSync(`${OCEAN_PREFIX}/bin/python3`)
    ? `${OCEAN_PREFIX}/bin/python3`
    : 'python3';
  const res = spawnSync(py, [script, ...args], {
    encoding: 'utf8',
    timeout: 120000,
    maxBuffer: 8 * 1024 * 1024,
  });
  if (res.status !== 0) {
    throw new Error((res.stderr || res.stdout || `ocean-flare exited ${res.status}`).trim());
  }
  return JSON.parse(res.stdout);
}

function safePath(targetPath) {
  if (!targetPath) throw new Error('path is required');
  return path.resolve(WORK_HOME, targetPath);
}

function toolDefinitions() {
  return [
    {
      name: 'ocean_capabilities',
      description: 'Return real installed Ocean Terminal tools, versions, CPU/arch, memory, prefix, Library path, and Ocean Flare 2D/3D capabilities.',
      inputSchema: { type: 'object', properties: {} },
    },
    {
      name: 'ocean_approval_status',
      description: 'Check current batch/session approval policy so clients know whether multi-command batches run under a single approval.',
      inputSchema: { type: 'object', properties: {} },
    },
    {
      name: 'ocean_exec',
      description: 'Execute a shell command inside Ocean Terminal with full PREFIX/HOME toolchain access.',
      inputSchema: {
        type: 'object',
        required: ['command'],
        properties: {
          command: { type: 'string', description: 'Shell command to execute.' },
          cwd: { type: 'string', description: 'Working directory (defaults to HOME).' },
          timeoutSec: { type: 'number', description: 'Timeout in seconds (1-600).' },
          env: { type: 'object', description: 'Extra environment variables.' },
        },
      },
    },
    {
      name: 'ocean_exec_batch',
      description: 'Execute multiple shell commands sequentially under ONE approval grant to avoid repetitive per-command prompts.',
      inputSchema: {
        type: 'object',
        required: ['commands'],
        properties: {
          commands: { type: 'array', items: { type: 'string' }, description: 'Ordered list of shell commands.' },
          cwd: { type: 'string' },
          stopOnError: { type: 'boolean', default: true },
          timeoutSec: { type: 'number', default: 120 },
        },
      },
    },
    {
      name: 'ocean_file_list',
      description: 'List files and directories inside a workspace path.',
      inputSchema: { type: 'object', properties: { path: { type: 'string' } } },
    },
    {
      name: 'ocean_file_read',
      description: 'Read a UTF-8 text file (or base64 when binary=true) from the workspace.',
      inputSchema: {
        type: 'object',
        required: ['path'],
        properties: {
          path: { type: 'string' },
          binary: { type: 'boolean', default: false },
        },
      },
    },
    {
      name: 'ocean_file_write',
      description: 'Write UTF-8 text or base64 binary content to a workspace path.',
      inputSchema: {
        type: 'object',
        required: ['path', 'content'],
        properties: {
          path: { type: 'string' },
          content: { type: 'string' },
          base64: { type: 'boolean', default: false },
        },
      },
    },
    {
      name: 'ocean_library_save',
      description: 'Save any generated terminal file (PNG, JPG, OBJ, GLB, GLTF, STL, FBX, Luau, JSON, MP4) into the persistent Ocean Asset Library.',
      inputSchema: {
        type: 'object',
        required: ['path'],
        properties: {
          path: { type: 'string' },
          name: { type: 'string' },
          category: { type: 'string', enum: ['2d-texture', '3d-mesh', 'vfx-script', 'media', 'other'] },
          tags: { type: 'array', items: { type: 'string' } },
        },
      },
    },
    {
      name: 'ocean_library_list',
      description: 'List assets saved in the Ocean Asset Library, optionally filtered by category.',
      inputSchema: {
        type: 'object',
        properties: { category: { type: 'string' } },
      },
    },
    {
      name: 'ocean_library_get',
      description: 'Retrieve metadata (and optional base64 payload or PNG image preview) for a Library asset by id.',
      inputSchema: {
        type: 'object',
        required: ['id'],
        properties: {
          id: { type: 'string' },
          includeData: { type: 'boolean', default: false },
        },
      },
    },
    {
      name: 'ocean_flare_bake_texture',
      description: 'Procedurally bake a transparent RGBA PNG Roblox VFX decal or 4x4 flipbook (zero external dependencies) and optionally save to Library.',
      inputSchema: {
        type: 'object',
        required: ['type'],
        properties: {
          type: { type: 'string', enum: ['shockwave', 'slash', 'orb', 'ring', 'fire', 'smoke', 'lightning', 'flipbook4x4'] },
          size: { type: 'number', default: 512 },
          color: { type: 'string', default: '#8B5CF6' },
          core: { type: 'string', default: '#FFFFFF' },
          seed: { type: 'number', default: 1 },
          out: { type: 'string' },
          saveToLibrary: { type: 'boolean', default: true },
        },
      },
    },
    {
      name: 'ocean_flare_bake_mesh',
      description: 'Procedurally bake a 3D VFX mesh (.glb or .obj) with normals and UVs (zero external dependencies) and optionally save to Library.',
      inputSchema: {
        type: 'object',
        required: ['shape'],
        properties: {
          shape: { type: 'string', enum: ['slash', 'tornado', 'dome', 'lightning', 'spiral', 'ring', 'crystal', 'beam'] },
          format: { type: 'string', enum: ['glb', 'obj'], default: 'glb' },
          twist: { type: 'number', default: 45 },
          segments: { type: 'number', default: 48 },
          color: { type: 'string', default: '#8B5CF6' },
          out: { type: 'string' },
          saveToLibrary: { type: 'boolean', default: true },
        },
      },
    },
    {
      name: 'ocean_flare_alpha',
      description: 'Convert a black-background PNG into a transparent RGBA PNG for Roblox ParticleEmitter/Beam VFX.',
      inputSchema: {
        type: 'object',
        required: ['input', 'output'],
        properties: {
          input: { type: 'string' },
          output: { type: 'string' },
          threshold: { type: 'number', default: 0.04 },
          boost: { type: 'number', default: 1.25 },
        },
      },
    },
    {
      name: 'ocean_flare_luau',
      description: 'Generate a ready-to-paste Roblox Studio Luau VFX assembly script (Attachment, ParticleEmitter, MeshPart, TweenService).',
      inputSchema: {
        type: 'object',
        required: ['name'],
        properties: {
          name: { type: 'string' },
          textureId: { type: 'string', default: 'rbxassetid://0' },
          meshId: { type: 'string', default: 'rbxassetid://0' },
          color: { type: 'string', default: '#8B5CF6' },
          flipbook: { type: 'boolean', default: false },
          out: { type: 'string' },
          saveToLibrary: { type: 'boolean', default: true },
        },
      },
    },
    {
      name: 'ocean_viewport_render',
      description: 'Open and render a 2D image/flipbook or 3D OBJ/GLB/GLTF mesh inside the live Ocean Viewport.',
      inputSchema: {
        type: 'object',
        required: ['path'],
        properties: {
          path: { type: 'string', description: 'Filesystem path or Library asset id.' },
          yaw: { type: 'number', default: -35 },
          pitch: { type: 'number', default: 25 },
          zoom: { type: 'number', default: 3.5 },
          wireframe: { type: 'boolean', default: false },
          flipbook4x4: { type: 'boolean', default: false },
        },
      },
    },
    {
      name: 'ocean_viewport_screenshot',
      description: 'Capture a live PNG screenshot of the currently rendered 2D or 3D Ocean Viewport so the AI can visually inspect its work.',
      inputSchema: { type: 'object', properties: {} },
    },
  ];
}

async function callViewportBridge(bridgeUrl, endpoint, payload) {
  if (!bridgeUrl) {
    return {
      ok: false,
      error: 'No live Android viewport bridge attached. Start Ocean MCP Server from the Ocean Studio app to enable live 2D/3D viewport rendering and screenshots.',
    };
  }
  const resp = await fetch(`${bridgeUrl.replace(/\/$/, '')}${endpoint}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
  const text = await resp.text();
  return JSON.parse(text);
}

function textResult(obj, isError = false) {
  return {
    content: [{ type: 'text', text: typeof obj === 'string' ? obj : JSON.stringify(obj, null, 2) }],
    ...(isError ? { isError: true } : {}),
  };
}

async function handleToolCall(name, args = {}, opts) {
  if (name === 'ocean_capabilities') {
    const flare = findFlareScript() ? runFlare(['capabilities']) : null;
    return textResult({
      server: 'ocean-mcp-server',
      protocolVersion: PROTOCOL_VERSION,
      platform: os.platform(),
      arch: os.arch(),
      cpus: os.cpus().length,
      totalMemMb: Math.round(os.totalmem() / (1024 * 1024)),
      prefix: OCEAN_PREFIX,
      home: WORK_HOME,
      libraryDir: resolveLibraryDir(),
      viewportConnected: Boolean(opts.viewportBridge),
      batchApproved: opts.batchApproved,
      flare,
    });
  }

  if (name === 'ocean_approval_status') {
    return textResult({
      mode: opts.batchApproved ? 'batch-approved' : 'per-command',
      batchAllowed: opts.batchApproved,
      note: opts.batchApproved
        ? 'Prefer ocean_exec_batch to execute multi-step workflows under a single approval.'
        : 'User disabled batch mode; call ocean_exec per command.',
    });
  }

  if (name === 'ocean_exec') {
    const res = runCommand(args.command, { cwd: args.cwd, timeoutSec: args.timeoutSec, env: args.env });
    return textResult(res, res.exitCode !== 0);
  }

  if (name === 'ocean_exec_batch') {
    if (!opts.batchApproved) {
      return textResult({ error: 'Batch execution is disabled by user approval policy.' }, true);
    }
    const commands = Array.isArray(args.commands) ? args.commands : [];
    const stopOnError = args.stopOnError !== false;
    const results = [];
    for (const cmd of commands) {
      const r = runCommand(cmd, { cwd: args.cwd, timeoutSec: args.timeoutSec || 120 });
      results.push(r);
      if (stopOnError && r.exitCode !== 0) break;
    }
    const failed = results.some((r) => r.exitCode !== 0);
    return textResult({ count: results.length, failed, results }, failed);
  }

  if (name === 'ocean_file_list') {
    const target = safePath(args.path || '.');
    const items = fs.readdirSync(target, { withFileTypes: true }).map((d) => ({
      name: d.name,
      type: d.isDirectory() ? 'dir' : d.isSymbolicLink() ? 'symlink' : 'file',
    }));
    return textResult({ path: target, entries: items });
  }

  if (name === 'ocean_file_read') {
    const target = safePath(args.path);
    const buf = fs.readFileSync(target);
    return textResult({
      path: target,
      size: buf.length,
      encoding: args.binary ? 'base64' : 'utf8',
      content: args.binary ? buf.toString('base64') : buf.toString('utf8'),
    });
  }

  if (name === 'ocean_file_write') {
    const target = safePath(args.path);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    const data = args.base64 ? Buffer.from(args.content, 'base64') : Buffer.from(args.content, 'utf8');
    fs.writeFileSync(target, data);
    return textResult({ path: target, bytesWritten: data.length });
  }

  if (name === 'ocean_library_save') {
    return textResult(saveToLibrary(args.path, args));
  }

  if (name === 'ocean_library_list') {
    const list = readLibraryIndex();
    const filtered = args.category ? list.filter((i) => i.category === args.category) : list;
    return textResult({ count: filtered.length, items: filtered });
  }

  if (name === 'ocean_library_get') {
    const found = readLibraryIndex().find((i) => i.id === args.id);
    if (!found) return textResult({ error: `Asset not found: ${args.id}` }, true);
    const payload = { ...found };
    const content = [{ type: 'text', text: JSON.stringify(payload, null, 2) }];
    if (args.includeData && fs.existsSync(found.path)) {
      const buf = fs.readFileSync(found.path);
      if (found.path.toLowerCase().endsWith('.png')) {
        content.push({ type: 'image', data: buf.toString('base64'), mimeType: 'image/png' });
      } else {
        payload.base64 = buf.toString('base64');
        content[0].text = JSON.stringify(payload, null, 2);
      }
    }
    return { content };
  }

  if (name === 'ocean_flare_bake_texture') {
    const out = args.out
      ? safePath(args.out)
      : path.join(resolveLibraryDir(), `flare_${args.type}_${Date.now()}.png`);
    const result = runFlare([
      'texture',
      '--type', args.type,
      '--size', String(args.size || 512),
      '--color', args.color || '#8B5CF6',
      '--core', args.core || '#FFFFFF',
      '--seed', String(args.seed ?? 1),
      '--out', out,
    ]);
    const saved = args.saveToLibrary !== false ? saveToLibrary(out, { name: path.basename(out), category: '2d-texture', tags: ['flare', args.type] }) : null;
    const pngBase64 = fs.readFileSync(out).toString('base64');
    return {
      content: [
        { type: 'text', text: JSON.stringify({ ...result, libraryAsset: saved }, null, 2) },
        { type: 'image', data: pngBase64, mimeType: 'image/png' },
      ],
    };
  }

  if (name === 'ocean_flare_bake_mesh') {
    const fmt = args.format || 'glb';
    const out = args.out
      ? safePath(args.out)
      : path.join(resolveLibraryDir(), `flare_${args.shape}_${Date.now()}.${fmt}`);
    const result = runFlare([
      'mesh',
      '--shape', args.shape,
      '--format', fmt,
      '--twist', String(args.twist ?? 45),
      '--segments', String(args.segments ?? 48),
      '--color', args.color || '#8B5CF6',
      '--out', out,
    ]);
    const saved = args.saveToLibrary !== false ? saveToLibrary(out, { name: path.basename(out), category: '3d-mesh', tags: ['flare', args.shape, fmt] }) : null;
    return textResult({ ...result, libraryAsset: saved });
  }

  if (name === 'ocean_flare_alpha') {
    const res = runFlare([
      'alpha',
      '--in', safePath(args.input),
      '--out', safePath(args.output),
      '--threshold', String(args.threshold ?? 0.04),
      '--boost', String(args.boost ?? 1.25),
    ]);
    return textResult(res);
  }

  if (name === 'ocean_flare_luau') {
    const out = args.out
      ? safePath(args.out)
      : path.join(resolveLibraryDir(), `${args.name.replace(/[^A-Za-z0-9_-]+/g, '_')}.luau`);
    const cli = [
      'luau',
      '--name', args.name,
      '--texture-id', args.textureId || 'rbxassetid://0',
      '--mesh-id', args.meshId || 'rbxassetid://0',
      '--color', args.color || '#8B5CF6',
      '--out', out,
    ];
    if (args.flipbook) cli.push('--flipbook');
    const res = runFlare(cli);
    const saved = args.saveToLibrary !== false ? saveToLibrary(out, { name: path.basename(out), category: 'vfx-script', tags: ['flare', 'luau'] }) : null;
    return textResult({ ...res, libraryAsset: saved });
  }

  if (name === 'ocean_viewport_render') {
    let targetPath = args.path;
    const byId = readLibraryIndex().find((i) => i.id === targetPath);
    if (byId) targetPath = byId.path;
    const res = await callViewportBridge(opts.viewportBridge, '/viewport/render', {
      ...args,
      path: targetPath,
    });
    return textResult(res, !res.ok);
  }

  if (name === 'ocean_viewport_screenshot') {
    const res = await callViewportBridge(opts.viewportBridge, '/viewport/screenshot', {});
    if (res.ok && res.pngBase64) {
      return {
        content: [
          { type: 'text', text: JSON.stringify({ ok: true, width: res.width, height: res.height }) },
          { type: 'image', data: res.pngBase64, mimeType: 'image/png' },
        ],
      };
    }
    return textResult(res, true);
  }

  return textResult({ error: `Unknown tool: ${name}` }, true);
}

async function handleJsonRpc(msg, opts) {
  if (!msg || typeof msg !== 'object') {
    return { jsonrpc: '2.0', id: null, error: { code: -32600, message: 'Invalid Request' } };
  }
  const { id = null, method, params = {} } = msg;
  if (method === 'notifications/initialized' || method === 'initialized') {
    return null;
  }
  try {
    if (method === 'initialize') {
      return {
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion: PROTOCOL_VERSION,
          capabilities: { tools: { listChanged: false }, resources: {}, prompts: {} },
          serverInfo: { name: 'ocean-mcp-server', version: '1.0.0-1+ocean1' },
        },
      };
    }
    if (method === 'ping') return { jsonrpc: '2.0', id, result: {} };
    if (method === 'tools/list') return { jsonrpc: '2.0', id, result: { tools: toolDefinitions() } };
    if (method === 'tools/call') {
      const result = await handleToolCall(params.name, params.arguments || {}, opts);
      return { jsonrpc: '2.0', id, result };
    }
    if (method === 'resources/list') {
      const resources = readLibraryIndex().map((a) => ({
        uri: `ocean://library/${a.id}`,
        name: a.name,
        mimeType: a.category === '2d-texture' ? 'image/png' : a.category === '3d-mesh' ? 'model/gltf-binary' : 'application/octet-stream',
      }));
      return { jsonrpc: '2.0', id, result: { resources } };
    }
    if (method === 'prompts/list') {
      return {
        jsonrpc: '2.0',
        id,
        result: {
          prompts: [
            {
              name: 'ocean_vfx_workflow',
              description: 'Guide external AI to inspect Ocean capabilities, bake 2D/3D VFX assets in batch, save to Library, and inspect live Viewport screenshots.',
            },
          ],
        },
      };
    }
    return { jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${method}` } };
  } catch (err) {
    return { jsonrpc: '2.0', id, error: { code: -32000, message: err instanceof Error ? err.message : String(err) } };
  }
}

export function createMcpServer(opts) {
  return http.createServer(async (req, res) => {
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Access-Control-Allow-Headers', 'Authorization, Content-Type, Mcp-Session-Id');
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS');
    if (req.method === 'OPTIONS') {
      res.writeHead(204);
      res.end();
      return;
    }

    const url = new URL(req.url || '/', `http://${opts.host}:${opts.port}`);
    if (req.method === 'GET' && url.pathname === '/health') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, service: 'ocean-mcp-server', protocolVersion: PROTOCOL_VERSION, batchApproved: opts.batchApproved, toolCount: toolDefinitions().length }));
      return;
    }

    if (!timingSafeBearer(req.headers.authorization, opts.token)) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'Unauthorized: provide Authorization: Bearer <token>' }));
      return;
    }

    if (url.pathname !== '/mcp') {
      res.writeHead(404, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'Not found; POST JSON-RPC 2.0 requests to /mcp' }));
      return;
    }

    if (req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, endpoint: '/mcp', tools: toolDefinitions().map((t) => t.name) }));
      return;
    }

    if (req.method === 'DELETE') {
      res.writeHead(204);
      res.end();
      return;
    }

    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const bodyText = Buffer.concat(chunks).toString('utf8');
    let parsed;
    try {
      parsed = JSON.parse(bodyText);
    } catch {
      res.writeHead(400, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } }));
      return;
    }

    if (Array.isArray(parsed)) {
      const replies = [];
      for (const item of parsed) {
        const out = await handleJsonRpc(item, opts);
        if (out !== null) replies.push(out);
      }
      res.writeHead(replies.length ? 200 : 202, { 'Content-Type': 'application/json' });
      res.end(replies.length ? JSON.stringify(replies) : '');
      return;
    }

    const reply = await handleJsonRpc(parsed, opts);
    if (reply === null) {
      res.writeHead(202);
      res.end();
      return;
    }
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(reply));
  });
}

function startCloudflaredTunnel(opts) {
  const bin = fs.existsSync(`${OCEAN_PREFIX}/bin/cloudflared`)
    ? `${OCEAN_PREFIX}/bin/cloudflared`
    : 'cloudflared';
  const cfArgs = opts.tunnel === 'named' && opts.tunnelToken
    ? ['tunnel', '--no-autoupdate', 'run', '--token', opts.tunnelToken]
    : ['tunnel', '--no-autoupdate', '--url', `http://${opts.host}:${opts.port}`];
  const child = spawn(bin, cfArgs, { stdio: ['ignore', 'pipe', 'pipe'] });
  const handleLine = (chunk) => {
    const text = chunk.toString('utf8');
    const match = text.match(/https:\/\/[a-z0-9-]+\.trycloudflare\.com/i);
    if (match) {
      console.log(JSON.stringify({
        event: 'tunnel_ready',
        mcpUrl: `${match[0]}/mcp`,
        bearerToken: opts.token,
        clientConfig: {
          mcpServers: {
            ocean: {
              url: `${match[0]}/mcp`,
              headers: { Authorization: `Bearer ${opts.token}` },
            },
          },
        },
      }));
    }
  };
  child.stdout.on('data', handleLine);
  child.stderr.on('data', handleLine);
  child.on('error', (err) => {
    console.error(`cloudflared launch error: ${err.message}`);
  });
  return child;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.printTools) {
    console.log(JSON.stringify(toolDefinitions(), null, 2));
    process.exit(0);
  }
  const server = createMcpServer(opts);
  let tunnelChild = null;
  server.listen(opts.port, opts.host, () => {
    console.log(JSON.stringify({
      event: 'listening',
      localMcpUrl: `http://${opts.host}:${opts.port}/mcp`,
      bearerToken: opts.token,
      batchApproved: opts.batchApproved,
      toolCount: toolDefinitions().length,
    }));
    if (opts.tunnel === 'quick' || opts.tunnel === 'named') {
      tunnelChild = startCloudflaredTunnel(opts);
    }
  });
  const shutdown = () => {
    if (tunnelChild) tunnelChild.kill('SIGTERM');
    server.close(() => process.exit(0));
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
