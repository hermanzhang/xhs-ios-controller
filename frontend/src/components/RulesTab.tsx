import React, { useEffect, useRef, useState } from 'react';
import { FlaskConical, Plus, Sparkles, Trash2 } from 'lucide-react';
import { apiFetch } from '../api';
import { useDialogLightDismiss } from '../hooks';
import { AppSettings, DmRule, IntentRule, NoteMapping, PendingNote, SafeWord } from '../types';

interface Props {
  settings: AppSettings;
  onSaveSettings: (patch: Partial<AppSettings>) => Promise<void>;
  notify: (msg: string) => void;
  onCountsChanged: () => void;
}

export const RulesTab: React.FC<Props> = ({ settings, onSaveSettings, notify, onCountsChanged }) => {
  const [subTab, setSubTab] = useState<'intent' | 'mappings' | 'dm' | 'safewords' | 'sandbox'>('intent');
  const [rules, setRules] = useState<IntentRule[]>([]);
  const [mappings, setMappings] = useState<NoteMapping[]>([]);
  const [pendingNotes, setPendingNotes] = useState<PendingNote[]>([]);
  const [dmRules, setDmRules] = useState<DmRule[]>([]);
  const [safeWords, setSafeWords] = useState<SafeWord[]>([]);

  // Forms
  const [newRule, setNewRule] = useState({
    name: '',
    intent_type: 'LINK_REQUEST' as IntentRule['intent_type'],
    keywords: '',
    exclude_keywords: '',
    template: '{call}，同款我放在{guide}啦{ending} {emoji}',
    like_comment: true,
    priority: 25,
  });
  const [newMapping, setNewMapping] = useState({
    note_title_keyword: '',
    item_keywords: '',
    reply_template: '{call}，这件的同款放主页橱窗第1个啦，点开就能看到{ending} {emoji}',
    dm_guide_text: '',
    album_photo_index: '',
  });
  const [newDm, setNewDm] = useState({ name: '', keywords: '', reply_text: '', album_photo_index: '' });
  const [newSafeWord, setNewSafeWord] = useState({ risky_word: '', safe_variants: '', action: 'replace' as 'replace' | 'block' });

  // Pending note resolve dialog
  const [resolvingNote, setResolvingNote] = useState<PendingNote | null>(null);
  const [resolveForm, setResolveForm] = useState({ note_title_keyword: '', item_keywords: '', reply_template: '', dm_guide_text: '' });
  const resolveDialogRef = useRef<HTMLDialogElement>(null);
  useDialogLightDismiss(resolveDialogRef);

  // Spintax & Sandbox
  const [spintaxVarsText, setSpintaxVarsText] = useState(settings.spintax_vars_json || '{}');
  const [previewTpl, setPreviewTpl] = useState('{call}，{这套|这件}同款放在{guide}啦，去看看{ending} {emoji}');
  const [previewSamples, setPreviewSamples] = useState<Array<{ text: string; blocked: boolean; replaced_words: string[] }>>([]);
  const [simNote, setSimNote] = useState('秋日美拉德风衣AI穿搭');
  const [simComment, setSimComment] = useState('姐妹求风衣链接！好好看');
  const [simChannel, setSimChannel] = useState<'comment' | 'dm'>('comment');
  const [simResult, setSimResult] = useState<Record<string, unknown> | null>(null);

  const loadAll = async () => {
    const [r, m, p, d, s] = await Promise.all([
      apiFetch<IntentRule[]>('/api/rules'),
      apiFetch<NoteMapping[]>('/api/note-mappings'),
      apiFetch<PendingNote[]>('/api/pending-notes'),
      apiFetch<DmRule[]>('/api/dm-rules'),
      apiFetch<SafeWord[]>('/api/safe-words'),
    ]);
    setRules(r);
    setMappings(m);
    setPendingNotes(p);
    setDmRules(d);
    setSafeWords(s);
    onCountsChanged();
  };

  useEffect(() => {
    void loadAll();
  }, []);

  useEffect(() => {
    setSpintaxVarsText(settings.spintax_vars_json || '{}');
  }, [settings.spintax_vars_json]);

  useEffect(() => {
    const dialog = resolveDialogRef.current;
    if (!dialog) return;
    if (resolvingNote && !dialog.open) dialog.showModal();
    if (!resolvingNote && dialog.open) dialog.close();
  }, [resolvingNote]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      <section className="card" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: '0.8rem' }}>
        <div>
          <strong>自动回复决策模式</strong>
          <div className="muted">无需大模型 API 即可用“纯本地规则 + Spintax 洗稿”完整运行；填了 API Key 后可开启智能兜底。</div>
        </div>
        <div className="toolbar">
          <select
            aria-label="选择自动回复模式"
            value={settings.reply_engine_mode}
            onChange={(e) => void onSaveSettings({ reply_engine_mode: e.target.value as AppSettings['reply_engine_mode'] })}
            style={{ minBlockSize: '38px', paddingInline: '0.7rem', borderRadius: '9px', border: '1px solid var(--border)', background: 'var(--bg-page)', color: 'var(--text-main)' }}
          >
            <option value="rules_only">纯本地规则 + 洗稿（零API）</option>
            <option value="rules_first_ai_fallback">规则优先，复杂问题走 AI 兜底</option>
            <option value="ai_only">全流程 AI 大模型理解回复</option>
          </select>
        </div>
      </section>

      <section className="card">
        <div className="tablist" role="tablist" aria-label="话术与规则子菜单">
          <button type="button" role="tab" aria-selected={subTab === 'intent'} onClick={() => setSubTab('intent')}>
            意图规则 ({rules.length})
          </button>
          <button type="button" role="tab" aria-selected={subTab === 'mappings'} onClick={() => setSubTab('mappings')}>
            单品链接库 & 待补录 {pendingNotes.length > 0 ? `(${pendingNotes.length} 待处理)` : ''}
          </button>
          <button type="button" role="tab" aria-selected={subTab === 'dm'} onClick={() => setSubTab('dm')}>
            私信关键词接待 ({dmRules.length})
          </button>
          <button type="button" role="tab" aria-selected={subTab === 'safewords'} onClick={() => setSubTab('safewords')}>
            防吞评安全词 ({safeWords.length})
          </button>
          <button type="button" role="tab" aria-selected={subTab === 'sandbox'} onClick={() => setSubTab('sandbox')}>
            洗稿预览 & 沙盒模拟
          </button>
        </div>

        {/* 1. Intent Rules */}
        <div role="tabpanel" hidden={subTab !== 'intent'}>
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="意图规则表">
            <table>
              <thead>
                <tr>
                  <th>优先级</th>
                  <th>规则名称</th>
                  <th>意图类型</th>
                  <th>触发关键词</th>
                  <th>回复模板 (Spintax)</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {rules.map((r) => (
                  <tr key={r.id}>
                    <td data-label="优先级">{r.priority}</td>
                    <td data-label="规则名称">
                      <strong>{r.name}</strong>
                      <div className="muted">{r.like_comment ? '回复前赞评论' : '仅回复'}</div>
                    </td>
                    <td data-label="意图类型">{r.intent_type}</td>
                    <td data-label="触发关键词">{r.keywords}</td>
                    <td data-label="回复模板">{r.template || '（静默跳过）'}</td>
                    <td data-label="操作">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/rules/${r.id}`, { method: 'DELETE' });
                          notify('已删除规则');
                          await loadAll();
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <form
            style={{ marginBlockStart: '1rem' }}
            onSubmit={async (e) => {
              e.preventDefault();
              if (!newRule.name.trim()) return;
              await apiFetch('/api/rules', { method: 'POST', body: JSON.stringify(newRule) });
              setNewRule({ ...newRule, name: '', keywords: '' });
              notify('已添加意图规则');
              await loadAll();
            }}
          >
            <h3 style={{ marginBlockEnd: '0.6rem', fontSize: '0.95rem' }}>新增意图规则</h3>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="rule-name">规则名称</label>
                <input id="rule-name" required value={newRule.name} onChange={(e) => setNewRule({ ...newRule, name: e.target.value })} placeholder="例如：鞋子单品求链" />
              </div>
              <div className="field">
                <label htmlFor="rule-intent">意图分类</label>
                <select id="rule-intent" value={newRule.intent_type} onChange={(e) => setNewRule({ ...newRule, intent_type: e.target.value as IntentRule['intent_type'] })}>
                  <option value="LINK_REQUEST">LINK_REQUEST (求链接/单品)</option>
                  <option value="AI_TOOL_QUERY">AI_TOOL_QUERY (问AI做法/工具)</option>
                  <option value="PRAISE_CHAT">PRAISE_CHAT (夸赞/尺码互动)</option>
                  <option value="IGNORE_RISK">IGNORE_RISK (广告/黑粉跳过)</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="rule-kws">触发关键词 (逗号分隔)</label>
                <input id="rule-kws" value={newRule.keywords} onChange={(e) => setNewRule({ ...newRule, keywords: e.target.value })} placeholder="靴子,鞋子,玛丽珍" />
              </div>
              <div className="field">
                <label htmlFor="rule-prio">优先级 (越小越优先)</label>
                <input id="rule-prio" type="number" value={newRule.priority} onChange={(e) => setNewRule({ ...newRule, priority: Number(e.target.value) })} />
              </div>
            </div>
            <div className="field" style={{ marginBlockStart: '0.7rem' }}>
              <label htmlFor="rule-tpl">回复话术模板 (支持 &#123;call&#125; / &#123;A|B&#125; 随机洗稿)</label>
              <input id="rule-tpl" value={newRule.template} onChange={(e) => setNewRule({ ...newRule, template: e.target.value })} />
            </div>
            <div className="toolbar" style={{ marginBlockStart: '0.75rem' }}>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
                <input type="checkbox" checked={newRule.like_comment} onChange={(e) => setNewRule({ ...newRule, like_comment: e.target.checked })} />
                回复前顺手点赞该评论
              </label>
              <button type="submit" className="btn btn-primary">
                <Plus size={15} /> 添加规则
              </button>
            </div>
          </form>
        </div>

        {/* 2. Note Mappings & Pending Notes */}
        <div role="tabpanel" hidden={subTab !== 'mappings'}>
          {pendingNotes.length > 0 && (
            <div className="card" style={{ marginBlockEnd: '1rem', borderColor: 'var(--warn)' }}>
              <h3 style={{ marginTop: 0, fontSize: '0.96rem', color: 'var(--warn)' }}>
                待完善链接的新发现笔记 ({pendingNotes.length})
              </h3>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(270px, 1fr))', gap: '0.8rem' }}>
                {pendingNotes.map((pn) => (
                  <div key={pn.id} className="card" style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
                    {pn.screenshot_path && (
                      <img src={pn.screenshot_path} alt={pn.note_title} style={{ maxBlockSize: '140px', objectFit: 'contain', borderRadius: '8px', background: '#111' }} />
                    )}
                    <strong>{pn.note_title}</strong>
                    <div className="muted">触发评论：{pn.sample_comment}</div>
                    <div className="toolbar">
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={() => {
                          setResolvingNote(pn);
                          setResolveForm({
                            note_title_keyword: pn.note_title.slice(0, 12),
                            item_keywords: '同款,链接,外套,裤子',
                            reply_template: '{call}，这篇穿搭同款放在主页橱窗第1个啦{ending} {emoji}',
                            dm_guide_text: '',
                          });
                        }}
                      >
                        补充专属链接
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/pending-notes/${pn.id}/ignore`, { method: 'POST' });
                          await loadAll();
                        }}
                      >
                        忽略
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="table-wrapper" tabIndex={0} role="region" aria-label="单品与笔记链接映射库">
            <table>
              <thead>
                <tr>
                  <th>笔记标题关键词</th>
                  <th>单品关键词</th>
                  <th>评论区回复模板</th>
                  <th>命中次数</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {mappings.map((m) => (
                  <tr key={m.id}>
                    <td data-label="笔记关键词"><strong>{m.note_title_keyword || '全局单品'}</strong></td>
                    <td data-label="单品关键词">{m.item_keywords}</td>
                    <td data-label="回复模板">{m.reply_template}</td>
                    <td data-label="命中">{m.hit_count}</td>
                    <td data-label="操作">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/note-mappings/${m.id}`, { method: 'DELETE' });
                          await loadAll();
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <form
            style={{ marginBlockStart: '1rem' }}
            onSubmit={async (e) => {
              e.preventDefault();
              await apiFetch('/api/note-mappings', {
                method: 'POST',
                body: JSON.stringify({
                  ...newMapping,
                  album_photo_index: newMapping.album_photo_index ? Number(newMapping.album_photo_index) : null,
                }),
              });
              setNewMapping({ ...newMapping, note_title_keyword: '', item_keywords: '' });
              notify('已新增单品映射');
              await loadAll();
            }}
          >
            <h3 style={{ marginBlockEnd: '0.6rem', fontSize: '0.95rem' }}>新增笔记 / 单品链接映射</h3>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="mp-note">笔记标题关键词</label>
                <input id="mp-note" value={newMapping.note_title_keyword} onChange={(e) => setNewMapping({ ...newMapping, note_title_keyword: e.target.value })} placeholder="例如：美拉德 / 通勤风衣" />
              </div>
              <div className="field">
                <label htmlFor="mp-item">单品关键词 (逗号分隔)</label>
                <input id="mp-item" value={newMapping.item_keywords} onChange={(e) => setNewMapping({ ...newMapping, item_keywords: e.target.value })} placeholder="风衣,格纹裙,乐福鞋" />
              </div>
              <div className="field">
                <label htmlFor="mp-dm">私信配套引导/口令 (可选)</label>
                <input id="mp-dm" value={newMapping.dm_guide_text} onChange={(e) => setNewMapping({ ...newMapping, dm_guide_text: e.target.value })} placeholder="用户私信时自动回复此文案" />
              </div>
            </div>
            <div className="field" style={{ marginBlockStart: '0.7rem' }}>
              <label htmlFor="mp-reply">评论区回复模板</label>
              <input id="mp-reply" required value={newMapping.reply_template} onChange={(e) => setNewMapping({ ...newMapping, reply_template: e.target.value })} />
            </div>
            <button type="submit" className="btn btn-primary" style={{ marginBlockStart: '0.7rem' }}>
              <Plus size={15} /> 添加映射
            </button>
          </form>
        </div>

        {/* 3. DM Rules */}
        <div role="tabpanel" hidden={subTab !== 'dm'}>
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="私信规则表">
            <table>
              <thead>
                <tr>
                  <th>规则名称</th>
                  <th>触发关键词</th>
                  <th>私信回复内容</th>
                  <th>附带相册图序号</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {dmRules.map((d) => (
                  <tr key={d.id}>
                    <td data-label="规则名称"><strong>{d.name}</strong></td>
                    <td data-label="关键词">{d.keywords}</td>
                    <td data-label="回复内容">{d.reply_text}</td>
                    <td data-label="相册图">{d.album_photo_index ?? '仅文字'}</td>
                    <td data-label="操作">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/dm-rules/${d.id}`, { method: 'DELETE' });
                          await loadAll();
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <form
            style={{ marginBlockStart: '1rem' }}
            onSubmit={async (e) => {
              e.preventDefault();
              await apiFetch('/api/dm-rules', {
                method: 'POST',
                body: JSON.stringify({
                  ...newDm,
                  album_photo_index: newDm.album_photo_index ? Number(newDm.album_photo_index) : null,
                }),
              });
              setNewDm({ name: '', keywords: '', reply_text: '', album_photo_index: '' });
              notify('已添加私信接待规则');
              await loadAll();
            }}
          >
            <div className="form-grid">
              <div className="field">
                <label htmlFor="dm-name">规则名称</label>
                <input id="dm-name" required value={newDm.name} onChange={(e) => setNewDm({ ...newDm, name: e.target.value })} placeholder="例如：私信回复1领穿搭图" />
              </div>
              <div className="field">
                <label htmlFor="dm-kws">关键词</label>
                <input id="dm-kws" required value={newDm.keywords} onChange={(e) => setNewDm({ ...newDm, keywords: e.target.value })} placeholder="链接,同款,1" />
              </div>
              <div className="field">
                <label htmlFor="dm-img">相册第几张图 (可选)</label>
                <input id="dm-img" type="number" min={1} value={newDm.album_photo_index} onChange={(e) => setNewDm({ ...newDm, album_photo_index: e.target.value })} placeholder="留空表示仅发文字" />
              </div>
            </div>
            <div className="field" style={{ marginBlockStart: '0.7rem' }}>
              <label htmlFor="dm-reply">私信回复文案</label>
              <input id="dm-reply" required value={newDm.reply_text} onChange={(e) => setNewDm({ ...newDm, reply_text: e.target.value })} />
            </div>
            <button type="submit" className="btn btn-primary" style={{ marginBlockStart: '0.7rem' }}>
              <Plus size={15} /> 添加私信规则
            </button>
          </form>
        </div>

        {/* 4. Safe Words */}
        <div role="tabpanel" hidden={subTab !== 'safewords'}>
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="防吞评安全词替换表">
            <table>
              <thead>
                <tr>
                  <th>风险词</th>
                  <th>安全替换词池 (竖线分隔随机选)</th>
                  <th>动作</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {safeWords.map((sw) => (
                  <tr key={sw.id}>
                    <td data-label="风险词"><strong>{sw.risky_word}</strong></td>
                    <td data-label="安全替换词">{sw.safe_variants}</td>
                    <td data-label="动作">{sw.action === 'replace' ? '自动替换' : '拦截转人工'}</td>
                    <td data-label="操作">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/safe-words/${sw.id}`, { method: 'DELETE' });
                          await loadAll();
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <form
            style={{ marginBlockStart: '1rem' }}
            onSubmit={async (e) => {
              e.preventDefault();
              await apiFetch('/api/safe-words', { method: 'POST', body: JSON.stringify(newSafeWord) });
              setNewSafeWord({ risky_word: '', safe_variants: '', action: 'replace' });
              notify('已添加安全词策略');
              await loadAll();
            }}
          >
            <div className="form-grid">
              <div className="field">
                <label htmlFor="sw-risky">敏感风险词</label>
                <input id="sw-risky" required value={newSafeWord.risky_word} onChange={(e) => setNewSafeWord({ ...newSafeWord, risky_word: e.target.value })} placeholder="例如：二维码 / 淘宝" />
              </div>
              <div className="field">
                <label htmlFor="sw-safe">安全替代词 (| 分隔)</label>
                <input id="sw-safe" value={newSafeWord.safe_variants} onChange={(e) => setNewSafeWord({ ...newSafeWord, safe_variants: e.target.value })} placeholder="卡片|小🍊|同款页" />
              </div>
              <div className="field">
                <label htmlFor="sw-act">命中后动作</label>
                <select id="sw-act" value={newSafeWord.action} onChange={(e) => setNewSafeWord({ ...newSafeWord, action: e.target.value as 'replace' | 'block' })}>
                  <option value="replace">自动谐音替换后发送</option>
                  <option value="block">硬拦截并转待人工</option>
                </select>
              </div>
            </div>
            <button type="submit" className="btn btn-primary" style={{ marginBlockStart: '0.7rem' }}>
              <Plus size={15} /> 添加安全词
            </button>
          </form>
        </div>

        {/* 5. Spintax Preview & Sandbox */}
        <div role="tabpanel" hidden={subTab !== 'sandbox'}>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: '1rem' }}>
            <div className="card">
              <h3 style={{ marginTop: 0, fontSize: '0.96rem' }}>Spintax 随机洗稿变量池 & 效果预览</h3>
              <div className="field">
                <label htmlFor="spin-vars">全局变量池 JSON (call / emoji / ending / guide)</label>
                <textarea id="spin-vars" value={spintaxVarsText} onChange={(e) => setSpintaxVarsText(e.target.value)} />
              </div>
              <button
                type="button"
                className="btn btn-sm"
                style={{ marginBlockStart: '0.5rem' }}
                onClick={() => void onSaveSettings({ spintax_vars_json: spintaxVarsText })}
              >
                保存变量池
              </button>

              <div className="field" style={{ marginBlockStart: '0.8rem' }}>
                <label htmlFor="spin-tpl">测试模板</label>
                <input id="spin-tpl" value={previewTpl} onChange={(e) => setPreviewTpl(e.target.value)} />
              </div>
              <button
                type="button"
                className="btn btn-primary"
                style={{ marginBlockStart: '0.6rem' }}
                onClick={async () => {
                  const res = await apiFetch<{ samples: Array<{ text: string; blocked: boolean; replaced_words: string[] }> }>(
                    '/api/tools/spintax-preview',
                    { method: 'POST', body: JSON.stringify({ template: previewTpl, count: 5, apply_safe_words: true }) },
                  );
                  setPreviewSamples(res.samples);
                }}
              >
                <Sparkles size={15} /> 一键生成 5 条随机预览
              </button>

              {previewSamples.length > 0 && (
                <ul style={{ marginBlockStart: '0.8rem', paddingInlineStart: '1.2rem' }}>
                  {previewSamples.map((s, idx) => (
                    <li key={idx} style={{ marginBlockEnd: '0.35rem' }}>
                      {s.text}
                      {s.replaced_words.length > 0 && (
                        <span className="muted">（已替换：{s.replaced_words.join(',')}）</span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div className="card">
              <h3 style={{ marginTop: 0, fontSize: '0.96rem' }}>全链路回复策略沙盒测试</h3>
              <div className="field">
                <label htmlFor="sim-ch">模拟互动渠道</label>
                <select id="sim-ch" value={simChannel} onChange={(e) => setSimChannel(e.target.value as 'comment' | 'dm')}>
                  <option value="comment">笔记评论区</option>
                  <option value="dm">私信窗口</option>
                </select>
              </div>
              <div className="field" style={{ marginBlockStart: '0.6rem' }}>
                <label htmlFor="sim-note">模拟笔记标题</label>
                <input id="sim-note" value={simNote} onChange={(e) => setSimNote(e.target.value)} />
              </div>
              <div className="field" style={{ marginBlockStart: '0.6rem' }}>
                <label htmlFor="sim-comment">模拟粉丝留言</label>
                <input id="sim-comment" value={simComment} onChange={(e) => setSimComment(e.target.value)} />
              </div>
              <button
                type="button"
                className="btn btn-primary"
                style={{ marginBlockStart: '0.75rem' }}
                onClick={async () => {
                  const res = await apiFetch<Record<string, unknown>>('/api/tools/simulate-reply', {
                    method: 'POST',
                    body: JSON.stringify({ note_title: simNote, comment_text: simComment, channel: simChannel }),
                  });
                  setSimResult(res);
                }}
              >
                <FlaskConical size={15} /> 模拟匹配回复
              </button>

              {simResult && (
                <div className="info-box" style={{ marginBlockStart: '0.8rem' }}>
                  <div><strong>执行动作：</strong>{String(simResult.action)} （意图：{String(simResult.intent_type)}）</div>
                  <div><strong>命中来源：</strong>{String(simResult.match_source)}</div>
                  <div><strong>生成回复：</strong>{String(simResult.reply_text || '（无/跳过）')}</div>
                  <div className="muted">{String(simResult.reason)}</div>
                </div>
              )}
            </div>
          </div>
        </div>
      </section>

      <dialog ref={resolveDialogRef} {...({ closedby: 'any' } as Record<string, string>)} aria-labelledby="resolve-note-title" onClose={() => setResolvingNote(null)}>
        {resolvingNote && (
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              await apiFetch(`/api/pending-notes/${resolvingNote.id}/resolve`, {
                method: 'POST',
                body: JSON.stringify(resolveForm),
              });
              setResolvingNote(null);
              notify('已补录并转正为笔记映射');
              await loadAll();
            }}
            style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', minInlineSize: 'min(80vw, 480px)' }}
          >
            <h1 id="resolve-note-title" style={{ margin: 0, fontSize: '1.05rem' }}>补录笔记专属单品链接</h1>
            <div className="muted">原笔记：{resolvingNote.note_title}</div>
            <div className="field">
              <label htmlFor="res-kw">笔记标题匹配词</label>
              <input id="res-kw" required value={resolveForm.note_title_keyword} onChange={(e) => setResolveForm({ ...resolveForm, note_title_keyword: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="res-items">单品关键词</label>
              <input id="res-items" value={resolveForm.item_keywords} onChange={(e) => setResolveForm({ ...resolveForm, item_keywords: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="res-tpl">专属回复模板</label>
              <textarea id="res-tpl" required value={resolveForm.reply_template} onChange={(e) => setResolveForm({ ...resolveForm, reply_template: e.target.value })} />
            </div>
            <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
              <button type="button" className="btn" onClick={() => setResolvingNote(null)}>取消</button>
              <button type="submit" className="btn btn-primary">保存并转正</button>
            </div>
          </form>
        )}
      </dialog>
    </div>
  );
};
