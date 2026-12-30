import { useState } from 'react';
import {
  accessPrompt,
  maskSecret,
  mcpConfigJson,
  mcpEmbeddingHeader,
  mcpEndpointUrl,
  publicArchive,
  siliconflowGuideUrl,
  type AccessPromptMode,
} from './aiPrompt';
import './aiAccess.css';

type AiAccessProps = {
  local: boolean;
  mcp: boolean;
  visitorKey: string;
  customEndpoint?: boolean;
  onSaveKey: (key: string) => void;
  onOpenKeySettings: () => void;
};

export default function AiAccess({
  local,
  mcp,
  visitorKey,
  customEndpoint = false,
  onSaveKey,
  onOpenKeySettings,
}: AiAccessProps) {
  const base = local ? publicArchive : new URL('./', window.location.href).href;
  const preview = !local && ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
  const enabled = local || mcp;
  const endpoint = mcpEndpointUrl(base);

  const [mode, setMode] = useState<AccessPromptMode>('quick');
  const [draftKey, setDraftKey] = useState('');
  const [revealKey, setRevealKey] = useState(false);
  const [message, setMessage] = useState('');

  const trimmedKey = visitorKey.trim();
  const hasQuickKey = enabled && mode === 'quick' && Boolean(trimmedKey);

  const copyPromptText = accessPrompt(base, enabled, {
    mode,
    embeddingKey: hasQuickKey ? trimmedKey : '',
  });
  const displayPromptText = hasQuickKey && !revealKey
    ? accessPrompt(base, enabled, { mode: 'quick', embeddingKey: maskSecret(trimmedKey) })
    : copyPromptText;
  const manualJson = mcpConfigJson(base);

  async function copyText(text: string, ok: string, fail: string, revealOnFail = false) {
    setMessage('');
    try {
      await navigator.clipboard.writeText(text);
      setMessage(ok);
    } catch {
      if (revealOnFail) setRevealKey(true);
      setMessage(fail);
    }
  }

  function handleQuickKeySave(event: React.FormEvent) {
    event.preventDefault();
    const cleaned = draftKey.trim();
    if (!cleaned) return;
    onSaveKey(cleaned);
    setDraftKey('');
    setRevealKey(false);
    setMessage('已保存到当前浏览器，复制提示词时会自动带入。');
  }

  return <div className="ai-body">
    <div className="ai-intro">
      <h3>让 AI 帮你查剧情和找 CG</h3>
      <p>
        {enabled
          ? '复制提示词发给 AI：支持 MCP 会自动配置 MCP 与语义搜索，不支持 MCP 会直接调用公开网页 API。'
          : '复制提示词发给能联网的 AI，即可调用公开只读接口检索。'}
      </p>
    </div>

    {local ? <small className="ai-env-note">本地档案使用公开站地址，接入能力以线上版本为准。</small>
      : preview && <small className="ai-env-note">本机预览 · 当前地址仅本机可用，云端 AI 无法直接访问。</small>}

    {enabled && <div className="ai-mode-tabs" role="tablist" aria-label="AI 接入方式">
      <button
        type="button"
        role="tab"
        aria-selected={mode === 'quick'}
        className={mode === 'quick' ? 'is-active' : ''}
        onClick={() => { setMode('quick'); setMessage(''); }}
      >
        <strong>省事配置</strong>
        <span>推荐 · 直接发给 AI 配好</span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={mode === 'manual'}
        className={mode === 'manual' ? 'is-active' : ''}
        onClick={() => { setMode('manual'); setMessage(''); }}
      >
        <strong>手动填密钥</strong>
        <span>最安全 · 自己填进配置</span>
      </button>
    </div>}

    {enabled && mode === 'quick' && (
      trimmedKey ? <div className="ai-key-box is-ready">
        <div className="ai-key-status">
          <span>✓ 已就绪：本机硅基流动密钥 <code>{maskSecret(trimmedKey)}</code></span>
          <div className="ai-key-actions">
            <button type="button" className="text-button" onClick={() => setRevealKey(v => !v)}>
              {revealKey ? '隐藏明文' : '显示明文'}
            </button>
            <button type="button" className="text-button" onClick={onOpenKeySettings}>更换密钥</button>
          </div>
        </div>
        {customEndpoint && <small className="ai-key-warn">提示：MCP 仅代发硅基流动官方接口，请确认此处为硅基流动密钥。</small>}
      </div> : <form className="ai-key-box" onSubmit={handleQuickKeySave}>
        <div className="ai-key-head">
          <strong>先填硅基流动密钥（配 MCP 顺便开启语义搜索，找 CG 更准）</strong>
          <a href={siliconflowGuideUrl} target="_blank" rel="noreferrer">获取教程 ↗</a>
        </div>
        <div className="ai-key-input-row">
          <input
            type="password"
            value={draftKey}
            onChange={event => setDraftKey(event.target.value)}
            placeholder="粘贴硅基流动 API Key（仅存本机浏览器）"
            aria-label="硅基流动 API Key"
            autoComplete="off"
          />
          <button type="submit" className="secondary" disabled={!draftKey.trim()}>保存并带入</button>
        </div>
        <small>暂不填也可以先复制下方提示词，AI 会先连免密钥关键词模式并告诉你后续在哪填密钥。</small>
      </form>
    )}

    {enabled && mode === 'manual' && <p className="ai-safe-banner">
      <strong>最安全的方式：</strong>下方提示词和模板绝不含真实密钥。先发给 AI 搭好配置，再由你自己在客户端设置或配置文件中填入硅基流动密钥。
    </p>}

    <textarea readOnly aria-label="AI 接入提示词" value={displayPromptText} />

    <div className="ai-actions">
      <button
        type="button"
        className="primary"
        onClick={() => void copyText(
          copyPromptText,
          hasQuickKey
            ? '已复制接入提示词（含本机保存的密钥），请发给你信任的 AI 客户端。'
            : '已复制接入提示词（不含密钥），直接发给 AI 即可。',
          hasQuickKey
            ? '复制失败，已为你展开完整提示词，请手动全选复制。'
            : '复制失败，请手动全选复制上方提示词。',
          hasQuickKey,
        )}
      >
        {hasQuickKey
          ? '复制接入提示词（含语义密钥）'
          : mode === 'manual' && enabled
            ? '复制安全接入提示词（不含密钥）'
            : '复制接入提示词'}
      </button>
    </div>

    {hasQuickKey && <p className="ai-caution-note">
      🔒 安全提醒：复制内容包含你的硅基流动密钥，<strong>仅发给你信任的 AI 客户端</strong>，切勿发到公开群聊或陌生网页；密钥仅存本机，本站不长期保存。想彻底避免密钥进入对话，请切换到「手动填密钥」。
    </p>}

    <strong role="status">{message}</strong>

    {enabled && <details className="ai-manual" open={mode === 'manual'}>
      <summary>手动配置参数与 JSON 模板</summary>
      <div className="ai-manual-body">
        <div className="ai-param-row">
          <div>
            <span>MCP 地址（Streamable HTTP · 认证选无）</span>
            <code>{endpoint}</code>
          </div>
          <button type="button" className="secondary" onClick={() => void copyText(
            endpoint,
            '已复制 MCP 地址。',
            '复制失败，请手动复制 MCP 地址。',
          )}>复制</button>
        </div>
        <div className="ai-param-row">
          <div>
            <span>语义搜索请求头名（值填个人硅基流动 Key，不加 Bearer）</span>
            <code>{mcpEmbeddingHeader}</code>
          </div>
          <button type="button" className="secondary" onClick={() => void copyText(
            mcpEmbeddingHeader,
            '已复制请求头名称 X-HSR-Embedding-Key。',
            '复制失败，请手动复制请求头名称。',
          )}>复制</button>
        </div>
        <div className="ai-json-block">
          <div className="ai-json-head">
            <span>mcpServers 配置模板（不含真实密钥）</span>
            <button type="button" className="secondary" onClick={() => void copyText(
              manualJson,
              '已复制 mcpServers 配置模板。',
              '复制失败，请手动复制模板。',
            )}>复制 JSON</button>
          </div>
          <pre><code>{manualJson}</code></pre>
        </div>
        <div className="ai-links">
          <a href={siliconflowGuideUrl} target="_blank" rel="noreferrer">获取硅基流动密钥教程 ↗</a>
          {!local && mcp && <a href="./mcp-guide" target="_blank" rel="noopener noreferrer">完整 MCP 接入指南 ↗</a>}
        </div>
      </div>
    </details>}
  </div>;
}
