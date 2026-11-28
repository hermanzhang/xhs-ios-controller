import React, { useCallback, useEffect, useState } from 'react';
import { AlertTriangle, Compass, Pencil, Play, Plus, Power, RefreshCw, Search, Square, Trash2 } from 'lucide-react';
import { apiFetch } from '../api';
import { BrowseRuleItem, BrowseRuleMode, DailyRhythmStatus, DeviceItem, FreeBrowseSessionItem } from '../types';

interface Props {
  devices: DeviceItem[];
  notify: (msg: string) => void;
  onChanged: () => void;
}

const MODE_LABELS: Record<BrowseRuleMode, string> = {
  search: '模拟搜索关键词',
  discover_category: '指定发现页类型',
  channel: '指定首页频道流',
  mixed: '混合随机轮切',
};

const CATEGORY_PRESETS = ['穿搭', '美妆', '护肤', '日常', '家居', '美食', '旅行', '摄影', '健身'];
const SEARCH_TAB_OPTIONS = ['全部', '图文', '视频', '最新', '最热'];
const CHANNEL_OPTIONS = ['发现', '关注', '附近'];

interface RuleFormState {
  name: string;
  rule_mode: BrowseRuleMode;
  search_keywords: string;
  search_tab: string;
  target_channel: string;
  content_category: string;
  match_keywords: string;
  duration_minutes: number;
  min_stay_sec: number;
  max_stay_sec: number;
  visit_creator_profiles: boolean;
  switch_content_modes: boolean;
  weight: number;
  use_in_auto_rhythm: boolean;
  enabled: boolean;
}

const DEFAULT_FORM: RuleFormState = {
  name: '',
  rule_mode: 'search',
  search_keywords: 'AI穿搭,美拉德风衣',
  search_tab: '图文',
  target_channel: '发现',
  content_category: '穿搭',
  match_keywords: '穿搭,风衣,大衣',
  duration_minutes: 6,
  min_stay_sec: 8,
  max_stay_sec: 20,
  visit_creator_profiles: true,
  switch_content_modes: true,
  weight: 100,
  use_in_auto_rhythm: true,
  enabled: true,
};

export const BrowseRulesTab: React.FC<Props> = ({ devices, notify, onChanged }) => {
  const [rules, setRules] = useState<BrowseRuleItem[]>([]);
  const [sessions, setSessions] = useState<FreeBrowseSessionItem[]>([]);
  const [rhythm, setRhythm] = useState<DailyRhythmStatus | null>(null);
  const [form, setForm] = useState<RuleFormState>(DEFAULT_FORM);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [targetUdid, setTargetUdid] = useState('');
  const [saving, setSaving] = useState(false);
  const [runningRuleId, setRunningRuleId] = useState<number | null>(null);
  const [stoppingBrowse, setStoppingBrowse] = useState(false);

  const loadRules = useCallback(async () => {
    try {
      const list = await apiFetch<BrowseRuleItem[]>('/api/browse-rules');
      setRules(list);
    } catch {
      // Ignore transient poll error
    }
  }, []);

  const loadRuntimeState = useCallback(async () => {
    const [sessRes, rhythmRes] = await Promise.allSettled([
      apiFetch<FreeBrowseSessionItem[]>('/api/browse/status'),
      apiFetch<DailyRhythmStatus>('/api/rhythm/status'),
    ]);
    if (sessRes.status === 'fulfilled') {
      setSessions(sessRes.value);
    }
    if (rhythmRes.status === 'fulfilled') {
      setRhythm(rhythmRes.value);
    }
  }, []);

  useEffect(() => {
    void loadRules();
    void loadRuntimeState();
    const timer = window.setInterval(() => {
      void loadRuntimeState();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [loadRules, loadRuntimeState]);

  const resetForm = () => {
    setForm(DEFAULT_FORM);
    setEditingId(null);
  };

  const handleSaveRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!form.name.trim()) {
      notify('请填写浏览规则名称');
      return;
    }
    if (form.rule_mode === 'search' && !form.search_keywords.trim()) {
      notify('「模拟搜索关键词」模式下请至少填写一个搜索关键词');
      return;
    }
    setSaving(true);
    try {
      const payload = {
        ...form,
        name: form.name.trim(),
        search_keywords: form.search_keywords.trim(),
        content_category: form.content_category.trim() || '穿搭',
        match_keywords: form.match_keywords.trim(),
        duration_minutes: Math.max(1, Number(form.duration_minutes) || 6),
        min_stay_sec: Math.max(1, Number(form.min_stay_sec) || 8),
        max_stay_sec: Math.max(2, Number(form.max_stay_sec) || 20),
        weight: Math.max(1, Number(form.weight) || 100),
      };
      if (editingId !== null) {
        await apiFetch(`/api/browse-rules/${editingId}`, {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
        notify(`已更新浏览规则「${payload.name}」`);
      } else {
        await apiFetch('/api/browse-rules', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        notify(`已创建浏览规则「${payload.name}」`);
      }
      resetForm();
      await loadRules();
      onChanged();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '保存浏览规则失败');
    } finally {
      setSaving(false);
    }
  };

  const toggleRuleField = async (rule: BrowseRuleItem, field: 'enabled' | 'use_in_auto_rhythm') => {
    const next = { ...rule, [field]: !rule[field] };
    await apiFetch(`/api/browse-rules/${rule.id}`, {
      method: 'PATCH',
      body: JSON.stringify({
        name: next.name,
        rule_mode: next.rule_mode,
        search_keywords: next.search_keywords,
        search_tab: next.search_tab,
        target_channel: next.target_channel,
        content_category: next.content_category,
        match_keywords: next.match_keywords,
        duration_minutes: next.duration_minutes,
        min_stay_sec: next.min_stay_sec,
        max_stay_sec: next.max_stay_sec,
        visit_creator_profiles: next.visit_creator_profiles,
        switch_content_modes: next.switch_content_modes,
        weight: next.weight,
        use_in_auto_rhythm: next.use_in_auto_rhythm,
        enabled: next.enabled,
      }),
    });
    await loadRules();
  };

  const runRuleNow = async (rule: BrowseRuleItem) => {
    setRunningRuleId(rule.id);
    try {
      const res = await apiFetch<{ message: string }>(`/api/browse-rules/${rule.id}/run`, {
        method: 'POST',
        body: JSON.stringify({
          udids: targetUdid ? [targetUdid] : [],
          auto_resume_worker: !(rhythm?.daily_rhythm_enabled && rhythm?.in_curfew),
        }),
      });
      notify(res.message);
      await Promise.all([loadRules(), loadRuntimeState()]);
      onChanged();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '执行浏览规则失败');
    } finally {
      setRunningRuleId(null);
    }
  };

  const stopBrowseNow = async () => {
    setStoppingBrowse(true);
    try {
      const res = await apiFetch<{ message: string }>('/api/browse/stop', {
        method: 'POST',
        body: JSON.stringify({ udids: targetUdid ? [targetUdid] : [] }),
      });
      notify(res.message);
      await loadRuntimeState();
      onChanged();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '停止模拟浏览失败');
    } finally {
      setStoppingBrowse(false);
    }
  };

  const startEdit = (rule: BrowseRuleItem) => {
    setEditingId(rule.id);
    setForm({
      name: rule.name,
      rule_mode: rule.rule_mode,
      search_keywords: rule.search_keywords,
      search_tab: rule.search_tab,
      target_channel: rule.target_channel,
      content_category: rule.content_category,
      match_keywords: rule.match_keywords,
      duration_minutes: rule.duration_minutes,
      min_stay_sec: rule.min_stay_sec,
      max_stay_sec: rule.max_stay_sec,
      visit_creator_profiles: rule.visit_creator_profiles,
      switch_content_modes: rule.switch_content_modes,
      weight: rule.weight,
      use_in_auto_rhythm: rule.use_in_auto_rhythm,
      enabled: rule.enabled,
    });
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      <section className="card">
        <div className="toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.65rem' }}>
          <div>
            <h2 style={{ margin: 0, fontSize: '1.02rem', display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
              <Compass size={18} color="var(--accent)" /> 模拟真人浏览点击 · 规则引擎（{rules.length}）
            </h2>
            <div className="muted" style={{ marginTop: '0.2rem' }}>
              支持设定「模拟搜索关键词 + 子标签筛选（图文/视频/最新/最热）」、「指定发现页垂直类型（穿搭/美妆/家居等）」或「指定关注/附近频道」；既可随时一键执行，也会按权重加入每日拟人作息自动调度池。
            </div>
          </div>
          <div className="toolbar">
            <select
              aria-label="选择执行规则的目标设备"
              value={targetUdid}
              onChange={(e) => setTargetUdid(e.target.value)}
              style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
            >
              <option value="">全部在线 WDA 就绪设备</option>
              {devices.map((d) => (
                <option key={d.udid} value={d.udid}>{d.alias || d.name}</option>
              ))}
            </select>
            <button type="button" className="btn btn-sm" onClick={() => void Promise.all([loadRules(), loadRuntimeState()])}>
              <RefreshCw size={14} /> 刷新
            </button>
            {sessions.some((s) => s.running) && (
              <button
                type="button"
                className="btn btn-sm"
                style={{ borderColor: 'var(--danger, #e11d48)', color: 'var(--danger, #e11d48)' }}
                disabled={stoppingBrowse}
                onClick={() => void stopBrowseNow()}
              >
                <Square size={13} /> {stoppingBrowse ? '停止中' : '停止浏览'}
              </button>
            )}
          </div>
        </div>

        {rhythm?.daily_rhythm_enabled && rhythm.in_curfew && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: '0.5rem',
              padding: '0.55rem 0.75rem',
              borderRadius: '8px',
              background: 'rgba(245, 158, 11, 0.12)',
              border: '1px solid rgba(245, 158, 11, 0.35)',
              fontSize: '0.84rem',
              marginBlockEnd: '0.65rem',
            }}
          >
            <AlertTriangle size={16} color="#d97706" style={{ flexShrink: 0 }} />
            <span>
              当前处于每日作息宵禁 / 周末延后唤醒时段（<strong>{rhythm.curfew_start}~{rhythm.effective_curfew_end || rhythm.curfew_end}</strong>）：自动后台巡航已休眠。在此页面手动点击「立即执行」会临时放行运行，不受自动宵禁打断。
            </span>
          </div>
        )}

        {sessions.length > 0 && (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: '0.35rem',
              padding: '0.55rem 0.75rem',
              borderRadius: '8px',
              background: 'var(--bg-page)',
              border: '1px solid var(--border)',
              marginBlockEnd: '0.65rem',
              fontSize: '0.84rem',
            }}
          >
            {sessions.map((s) => {
              const dev = devices.find((d) => d.udid === s.udid);
              const label = dev?.alias || dev?.name || s.udid.slice(0, 8);
              const mm = Math.floor((s.remaining_seconds || 0) / 60);
              const ss = (s.remaining_seconds || 0) % 60;
              const remStr = `${mm}:${String(ss).padStart(2, '0')}`;
              return (
                <div key={s.udid} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                    <span className="badge" style={{ background: s.running ? 'rgba(16, 185, 129, 0.16)' : undefined, color: s.running ? '#059669' : undefined }}>
                      {s.running ? '运行中' : s.status}
                    </span>
                    <strong>{label}</strong>
                    {s.rule_name && <span>· 规则「{s.rule_name}」</span>}
                    {s.is_manual && <span className="badge">人工触发</span>}
                    <span className="muted">{s.message}</span>
                  </div>
                  <div className="muted" style={{ fontSize: '0.8rem' }}>
                    看 {s.notes_viewed} 篇 · 逛 {s.creators_visited || 0} 博主
                    {s.running ? ` · 剩余 ${remStr}` : ''}
                  </div>
                </div>
              );
            })}
          </div>
        )}

        <div className="table-wrapper" tabIndex={0} role="region" aria-label="浏览点击规则列表">
          <table>
            <thead>
              <tr>
                <th>规则名称 / 执行模式</th>
                <th>检索或分类目标</th>
                <th>浏览节奏</th>
                <th>自动调度</th>
                <th>已执行次数</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rules.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted">暂无浏览规则，请在下方新建规则。</td>
                </tr>
              ) : (
                rules.map((r) => (
                  <tr key={r.id}>
                    <td>
                      <div style={{ fontWeight: 600 }}>{r.name}</div>
                      <span className="badge" style={{ marginTop: '0.25rem' }}>
                        {MODE_LABELS[r.rule_mode] || r.rule_mode}
                      </span>
                    </td>
                    <td style={{ fontSize: '0.86rem' }}>
                      {r.rule_mode === 'search' && (
                        <div>
                          <div><strong>搜索词</strong>：{r.search_keywords || '（未填）'}</div>
                          <div className="muted">结果筛选：{r.search_tab || '全部'}</div>
                        </div>
                      )}
                      {r.rule_mode === 'discover_category' && (
                        <div>
                          <div><strong>发现分类</strong>：{r.content_category || '不限'}</div>
                          {r.match_keywords && <div className="muted">偏好词：{r.match_keywords}</div>}
                        </div>
                      )}
                      {r.rule_mode === 'channel' && (
                        <div>
                          <div><strong>固定频道</strong>：{r.target_channel}</div>
                          {r.match_keywords && <div className="muted">偏好词：{r.match_keywords}</div>}
                        </div>
                      )}
                      {r.rule_mode === 'mixed' && (
                        <div>
                          <div><strong>混合池</strong>：{r.search_keywords || `${r.target_channel}/${r.content_category}`}</div>
                          {r.match_keywords && <div className="muted">偏好词：{r.match_keywords}</div>}
                        </div>
                      )}
                    </td>
                    <td style={{ fontSize: '0.85rem' }}>
                      <div>默认 {r.duration_minutes} 分钟（单篇 {r.min_stay_sec}–{r.max_stay_sec}s）</div>
                      <div className="muted">
                        {r.visit_creator_profiles ? '逛博主主页' : '仅列表流'}
                        {' · '}
                        {r.switch_content_modes ? '多词/频道切换' : '单目标固定'}
                      </div>
                    </td>
                    <td>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem' }}>
                        <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.3rem', fontSize: '0.82rem' }}>
                          <input
                            type="checkbox"
                            checked={r.enabled}
                            onChange={() => void toggleRuleField(r, 'enabled')}
                          />
                          启用
                        </label>
                        <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.3rem', fontSize: '0.82rem' }}>
                          <input
                            type="checkbox"
                            checked={r.use_in_auto_rhythm}
                            onChange={() => void toggleRuleField(r, 'use_in_auto_rhythm')}
                          />
                          作息自动抽取（权重 {r.weight}）
                        </label>
                      </div>
                    </td>
                    <td>{r.hit_count} 次</td>
                    <td>
                      <div className="toolbar">
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={runningRuleId === r.id}
                          onClick={() => void runRuleNow(r)}
                        >
                          <Play size={13} /> {runningRuleId === r.id ? '启动中' : '立即执行'}
                        </button>
                        <button type="button" className="btn btn-sm" onClick={() => startEdit(r)}>
                          <Pencil size={13} /> 编辑
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={async () => {
                            await apiFetch(`/api/browse-rules/${r.id}`, { method: 'DELETE' });
                            notify('已删除浏览规则');
                            if (editingId === r.id) resetForm();
                            await loadRules();
                            onChanged();
                          }}
                        >
                          <Trash2 size={13} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card">
        <div className="toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.75rem' }}>
          <h3 style={{ margin: 0, fontSize: '0.98rem', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
            {editingId !== null ? <Pencil size={16} /> : <Plus size={16} />}
            {editingId !== null ? `编辑浏览规则 #${editingId}` : '新建模拟浏览点击规则'}
          </h3>
          <div className="toolbar">
            <button
              type="button"
              className="btn btn-sm"
              onClick={() =>
                setForm({
                  ...DEFAULT_FORM,
                  name: '精准搜AI穿搭图文规则',
                  rule_mode: 'search',
                  search_keywords: 'AI穿搭,小个子大衣,通勤风衣',
                  search_tab: '图文',
                  match_keywords: '穿搭,风衣,大衣,显瘦',
                })
              }
            >
              <Search size={13} /> 模板：模拟搜索穿搭图文
            </button>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() =>
                setForm({
                  ...DEFAULT_FORM,
                  name: '首页发现·美妆护肤垂类逛看',
                  rule_mode: 'discover_category',
                  search_keywords: '',
                  target_channel: '发现',
                  content_category: '美妆',
                  match_keywords: '底妆,显白,平价好物,日常妆',
                })
              }
            >
              <Power size={13} /> 模板：指定类型垂类流
            </button>
            {editingId !== null && (
              <button type="button" className="btn btn-sm" onClick={resetForm}>
                取消编辑
              </button>
            )}
          </div>
        </div>

        <form onSubmit={handleSaveRule} className="form-grid">
          <div className="field">
            <label htmlFor="br-name">规则名称</label>
            <input
              id="br-name"
              required
              value={form.name}
              onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
              placeholder="如：AI穿搭精准搜索 / 首页发现美妆流"
            />
          </div>

          <div className="field">
            <label htmlFor="br-mode">执行类型</label>
            <select
              id="br-mode"
              value={form.rule_mode}
              onChange={(e) => setForm((prev) => ({ ...prev, rule_mode: e.target.value as BrowseRuleMode }))}
              style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
            >
              <option value="search">模拟搜索指定关键词</option>
              <option value="discover_category">指定发现页垂直类型（如穿搭/美妆/日常）</option>
              <option value="channel">指定首页一级频道（发现/关注/附近）</option>
              <option value="mixed">混合拟人轮切（搜索 + 发现 + 关注）</option>
            </select>
          </div>

          {(form.rule_mode === 'search' || form.rule_mode === 'mixed') && (
            <>
              <div className="field">
                <label htmlFor="br-kws">搜索关键词池（逗号分隔，轮流搜索）</label>
                <input
                  id="br-kws"
                  value={form.search_keywords}
                  onChange={(e) => setForm((prev) => ({ ...prev, search_keywords: e.target.value }))}
                  placeholder="例如：AI穿搭,美拉德风衣,显瘦搭配"
                />
              </div>
              <div className="field">
                <label htmlFor="br-stab">搜索结果筛选标签</label>
                <select
                  id="br-stab"
                  value={form.search_tab}
                  onChange={(e) => setForm((prev) => ({ ...prev, search_tab: e.target.value }))}
                  style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
                >
                  {SEARCH_TAB_OPTIONS.map((t) => (
                    <option key={t} value={t}>{t}</option>
                  ))}
                </select>
              </div>
            </>
          )}

          {(form.rule_mode === 'channel' || form.rule_mode === 'mixed') && (
            <div className="field">
              <label htmlFor="br-chan">首页指定频道</label>
              <select
                id="br-chan"
                value={form.target_channel}
                onChange={(e) => setForm((prev) => ({ ...prev, target_channel: e.target.value }))}
                style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
              >
                {CHANNEL_OPTIONS.map((ch) => (
                  <option key={ch} value={ch}>{ch}</option>
                ))}
              </select>
            </div>
          )}

          {(form.rule_mode === 'discover_category' || form.rule_mode === 'mixed') && (
            <div className="field" style={{ gridColumn: '1 / -1' }}>
              <label htmlFor="br-cat">指定垂直内容类型（在发现页顶部栏点击该分类，并用于卡片优先匹配）</label>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem', alignItems: 'center' }}>
                <input
                  id="br-cat"
                  value={form.content_category}
                  onChange={(e) => setForm((prev) => ({ ...prev, content_category: e.target.value }))}
                  placeholder="输入类型词（如 穿搭、美妆、数码）"
                  style={{ maxInlineSize: '200px' }}
                />
                {CATEGORY_PRESETS.map((cat) => (
                  <button
                    key={cat}
                    type="button"
                    className={`btn btn-sm ${form.content_category === cat ? 'btn-primary' : ''}`}
                    onClick={() => setForm((prev) => ({ ...prev, content_category: cat }))}
                  >
                    {cat}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="field" style={{ gridColumn: '1 / -1' }}>
            <label htmlFor="br-match">卡片标题偏好匹配词（选填，逗号分隔；点选流卡片时优先点击标题包含这些词的笔记）</label>
            <input
              id="br-match"
              value={form.match_keywords}
              onChange={(e) => setForm((prev) => ({ ...prev, match_keywords: e.target.value }))}
              placeholder="如：风衣,大衣,OOTD,显瘦,日常"
            />
          </div>

          <div className="field">
            <label htmlFor="br-dur">默认浏览时长 (分钟)</label>
            <input
              id="br-dur"
              type="number"
              min={1}
              max={120}
              value={form.duration_minutes}
              onChange={(e) => setForm((prev) => ({ ...prev, duration_minutes: Number(e.target.value) }))}
            />
          </div>
          <div className="field">
            <label htmlFor="br-stay-min">单篇最短停留 (秒)</label>
            <input
              id="br-stay-min"
              type="number"
              min={1}
              max={120}
              value={form.min_stay_sec}
              onChange={(e) => setForm((prev) => ({ ...prev, min_stay_sec: Number(e.target.value) }))}
            />
          </div>
          <div className="field">
            <label htmlFor="br-stay-max">单篇最长停留 (秒)</label>
            <input
              id="br-stay-max"
              type="number"
              min={2}
              max={180}
              value={form.max_stay_sec}
              onChange={(e) => setForm((prev) => ({ ...prev, max_stay_sec: Number(e.target.value) }))}
            />
          </div>
          <div className="field">
            <label htmlFor="br-weight">自动调度权重 (越大越常抽中)</label>
            <input
              id="br-weight"
              type="number"
              min={1}
              max={1000}
              value={form.weight}
              onChange={(e) => setForm((prev) => ({ ...prev, weight: Number(e.target.value) }))}
            />
          </div>

          <div style={{ gridColumn: '1 / -1', display: 'flex', flexWrap: 'wrap', gap: '1rem' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
              <input
                type="checkbox"
                checked={form.visit_creator_profiles}
                onChange={(e) => setForm((prev) => ({ ...prev, visit_creator_profiles: e.target.checked }))}
              />
              点进不同博主主页看第 2 篇（多账号切换）
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
              <input
                type="checkbox"
                checked={form.switch_content_modes}
                onChange={(e) => setForm((prev) => ({ ...prev, switch_content_modes: e.target.checked }))}
              />
              多关键词 / 频道内容自动轮换
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
              <input
                type="checkbox"
                checked={form.use_in_auto_rhythm}
                onChange={(e) => setForm((prev) => ({ ...prev, use_in_auto_rhythm: e.target.checked }))}
              />
              加入全天拟人作息自动随机执行
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
              <input
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => setForm((prev) => ({ ...prev, enabled: e.target.checked }))}
              />
              启用此规则
            </label>
          </div>

          <div style={{ gridColumn: '1 / -1' }}>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? '保存中...' : editingId !== null ? '保存修改' : '保存浏览规则'}
            </button>
          </div>
        </form>
      </section>
    </div>
  );
};
