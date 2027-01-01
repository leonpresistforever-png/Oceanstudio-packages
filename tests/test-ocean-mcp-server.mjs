import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createMcpServer } from '../packages/ocean-mcp-server/server.mjs';

test('ocean-mcp-server supports auth, tools/list, batch exec, Flare baking, and Library', async () => {
  const libDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ocean-mcp-lib-'));
  process.env.OCEAN_LIBRARY_DIR = libDir;
  const token = 'test-bearer-secret-token-123';
  const server = createMcpServer({
    host: '127.0.0.1',
    port: 0,
    token,
    batchApproved: true,
    viewportBridge: '',
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const base = `http://127.0.0.1:${port}`;
  const headers = {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${token}`,
  };

  try {
    // Health endpoint open; /mcp rejects unauthenticated calls
    const health = await (await fetch(`${base}/health`)).json();
    assert.equal(health.ok, true);
    assert.equal(health.batchApproved, true);

    const unauth = await fetch(`${base}/mcp`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' }),
    });
    assert.equal(unauth.status, 401);

    // Initialize + tools/list
    const init = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize' }),
    })).json();
    assert.equal(init.result.protocolVersion, '2025-03-26');

    const toolsResp = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list' }),
    })).json();
    const names = toolsResp.result.tools.map((t) => t.name);
    for (const reqTool of [
      'ocean_capabilities', 'ocean_exec', 'ocean_exec_batch',
      'ocean_library_save', 'ocean_library_list',
      'ocean_flare_bake_texture', 'ocean_flare_bake_mesh',
      'ocean_viewport_render', 'ocean_viewport_screenshot',
    ]) {
      assert.ok(names.includes(reqTool), `Missing tool: ${reqTool}`);
    }

    // Batch exec runs multiple commands in one call
    const batch = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 3,
        method: 'tools/call',
        params: { name: 'ocean_exec_batch', arguments: { commands: ['echo one', 'echo two'] } },
      }),
    })).json();
    const batchData = JSON.parse(batch.result.content[0].text);
    assert.equal(batchData.count, 2);
    assert.equal(batchData.failed, false);

    // Flare bake texture saves to Library and returns inline PNG image content
    const tex = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 4,
        method: 'tools/call',
        params: { name: 'ocean_flare_bake_texture', arguments: { type: 'orb', size: 64 } },
      }),
    })).json();
    assert.equal(tex.result.content[1].type, 'image');
    assert.equal(tex.result.content[1].mimeType, 'image/png');

    // Flare bake mesh creates valid GLB in Library
    const mesh = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 5,
        method: 'tools/call',
        params: { name: 'ocean_flare_bake_mesh', arguments: { shape: 'slash', format: 'glb', segments: 12 } },
      }),
    })).json();
    const meshData = JSON.parse(mesh.result.content[0].text);
    assert.equal(meshData.format, 'glb');
    assert.ok(meshData.libraryAsset.id.startsWith('asset-'));

    // Library list shows both saved assets
    const lib = await (await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 6,
        method: 'tools/call',
        params: { name: 'ocean_library_list', arguments: {} },
      }),
    })).json();
    assert.equal(JSON.parse(lib.result.content[0].text).count, 2);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(libDir, { recursive: true, force: true });
  }
});
