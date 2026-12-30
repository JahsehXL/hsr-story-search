import test from 'node:test';
import assert from 'node:assert/strict';
import {
  accessPrompt,
  maskSecret,
  mcpConfigJson,
  mcpEmbeddingHeader,
  mcpEndpointUrl,
  mcpKeyPlaceholder,
  publicArchive,
} from '../src/aiPrompt.ts';

test('quick prompt embeds user embedding key when provided and guides MCP + API fallback + smart modes', () => {
  const prompt = accessPrompt(publicArchive, true, {
    mode: 'quick',
    embeddingKey: 'pk-example-secret-1234',
  });
  for (const term of [
    publicArchive + 'llms.txt',
    mcpEndpointUrl(publicArchive),
    'Streamable HTTP',
    `${mcpEmbeddingHeader}: pk-example-secret-1234`,
    '不要加 Bearer',
    '不要在后续回复中重复打印我的密钥',
    '公开只读网页 API',
    'search_story（mode=text）',
    'search_cg（默认 mode=auto）',
    '生命因何而沉睡',
  ]) {
    assert.ok(prompt.includes(term), `expected quick prompt to contain ${term}`);
  }
});

test('manual safest prompt never embeds API key even if passed and instructs secure entry', () => {
  const prompt = accessPrompt(publicArchive, true, {
    mode: 'manual',
    embeddingKey: 'pk-should-never-appear-9999',
  });
  assert.ok(!prompt.includes('pk-should-never-appear-9999'));
  for (const term of [
    publicArchive + 'llms.txt',
    mcpEndpointUrl(publicArchive),
    mcpEmbeddingHeader,
    '安全输入框',
    '绝不要让我把密钥直接粘贴到聊天框',
    'search_story（mode=text）',
    'search_cg（默认 mode=auto）',
  ]) {
    assert.ok(prompt.includes(term), `expected manual prompt to contain ${term}`);
  }
});

test('quick prompt without saved key safely falls back to placeholder guidance', () => {
  const prompt = accessPrompt(publicArchive, true, { mode: 'quick', embeddingKey: '' });
  assert.ok(prompt.includes(mcpEndpointUrl(publicArchive)));
  assert.ok(prompt.includes(mcpEmbeddingHeader));
  assert.ok(prompt.includes('占位符'));
  assert.ok(!/pk-|sk-/.test(prompt));
});

test('non-MCP prompt omits MCP setup and guides public read-only API without keys', () => {
  const prompt = accessPrompt(publicArchive, false, { mode: 'quick', embeddingKey: 'pk-ignored' });
  assert.ok(prompt.includes(publicArchive + 'llms.txt'));
  assert.ok(prompt.includes('公开只读 API'));
  assert.ok(!prompt.includes(mcpEndpointUrl(publicArchive)));
  assert.ok(!prompt.includes(mcpEmbeddingHeader));
  assert.ok(!prompt.includes('pk-ignored'));
});

test('maskSecret hides middle characters and mcpConfigJson formats placeholder cleanly', () => {
  assert.equal(maskSecret(''), '');
  assert.equal(maskSecret('short'), '••••••');
  assert.equal(maskSecret('pk-1234567890abcd'), 'pk-1••••••abcd');
  const parsed = JSON.parse(mcpConfigJson(publicArchive));
  assert.equal(parsed.mcpServers.starrail.url, mcpEndpointUrl(publicArchive));
  assert.equal(parsed.mcpServers.starrail.headers[mcpEmbeddingHeader], mcpKeyPlaceholder);
});
