import React, { useCallback, useEffect, useState } from 'react';
import { Check, MessageCircle, Pause, Play, RefreshCw, Send, ShieldCheck, Sparkles, Trash2, XCircle } from 'lucide-react';
import { apiFetch } from '../api';
import { DeviceItem, NoteInteractionGroup, NoteInteractionItem } from '../types';

const STAGE_LABEL: Record<string, string> = {
  idle: '待机',
  navigating: '自动切页定位中',
  scanning: '实时巡检扫描',
  thinking: 'AI/规则研判',
  replying: '点赞回复发送中',
  cooldown: '拟人安全冷却',
  sleeping: '非工作时段休眠',
  rate_limited: '达到频控上限',
  paused_captcha: '风控熔断',
  error: '异常待恢复',
  browsing: '自由浏览中',
};

interface Props {
  devices: DeviceItem[];
  notify: (msg: string) => void;
  onChanged?: () => void;
}

const STATUS_META: Record<string, { label: string; cls: string }> = {
  sent: { label: '已回复', cls: 'running' },
  pending: { label: '待回复', cls: 'online' },
  needs_human: { label: '待人工', cls: 'paused_captcha' },
  paused_captcha: { label: '风控暂停', cls: 'paused_captcha' },
  failed: { label: '发送失败', cls: 'paused_captcha' },
  skipped: { label: '已跳过', cls: '' },
};

const SOURCE_TEXT: Record<string, string> = {
  ai: 'AI 生成',
  rule: '意图规则',
  note_mapping: '单品链接库',
  manual: '人工发送',
  manual_phone: '手机端已回',
  fallback: '礼貌兜底',
  sync: '手机抓取',
  dedup: '去重跳过',
};

export const InteractionsTab: React.FC<Props> = ({ devices, notify, onChanged }) => {
  const [groups, setGroups] = useState<NoteInteractionGroup[]>([]);
  const [selectedFp, setSelectedFp] = useState<string>('');
  const [deviceFilter, setDeviceFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [channelFilter, setChannelFilter] = useState('');
  const [searchQ, setSearchQ] = useState('');
  const [syncing, setSyncing] = useState(false);
  const [syncMode, setSyncMode] = useState<'quick' | 'full' | null>(null);
  const [cleaning, setCleaning] = useState(false);
  const [drafts, setDrafts] = useState<Record<number, string>>({});
  const [executeOnPhone, setExecuteOnPhone] = useState(true);
  const [busyId, setBusyId] = useState<number | null>(null);

  const groupKey = (g: NoteInteractionGroup) => `${g.device_udid}::${g.note_fingerprint}`;

  const loadInteractions = useCallback(async () => {
    try {
      const params = new URLSearchParams();
      if (deviceFilter) params.set('device_udid', deviceFilter);
      if (statusFilter) params.set('status', statusFilter);
      if (channelFilter) params.set('channel', channelFilter);
      if (searchQ.trim()) params.set('q', searchQ.trim());
      const data = await apiFetch<NoteInteractionGroup[]>(`/api/interactions/notes?${params.toString()}`);
      setGroups(data);
      setSelectedFp((prev) =>
        prev && data.some((g) => `${g.device_udid}::${g.note_fingerprint}` === prev)
          ? prev
          : data[0]
            ? `${data[0].device_udid}::${data[0].note_fingerprint}`
            : '',
      );
    } catch {
      // Ignore transient poll error
    }
  }, [deviceFilter, statusFilter, channelFilter, searchQ]);

  useEffect(() => {
    void loadInteractions();
    const timer = setInterval(() => void loadInteractions(), 5000);
    return () => clearInterval(timer);
  }, [loadInteractions]);

  const activeGroup = groups.find((g) => groupKey(g) === selectedFp) || groups[0] || null;

  const handleSyncPhone = async (mode: 'quick' | 'full') => {
    setSyncing(true);
    setSyncMode(mode);
    try {
      const res = await apiFetch<{ message: string }>('/api/interactions/sync', {
        method: 'POST',
        body: JSON.stringify({ device_udid: deviceFilter, mode, clean_dirty: true }),
      });
      notify(res.message);
      await loadInteractions();
      onChanged?.();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '抓取手机评论失败');
    } finally {
      setSyncing(false);
      setSyncMode(null);
    }
  };

  const handleCleanDirty = async () => {
    setCleaning(true);
    try {
      const res = await apiFetch<{ message: string }>('/api/interactions/clean-dirty', {
        method: 'POST',
        body: JSON.stringify({ device_udid: deviceFilter }),
      });
      notify(res.message);
      await loadInteractions();
      onChanged?.();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '清理异常记录失败');
    } finally {
      setCleaning(false);
    }
  };

  const handleDeleteRecord = async (item: NoteInteractionItem) => {
    setBusyId(item.id);
    try {
      const res = await apiFetch<{ message: string }>(`/api/interactions/${item.id}`, {
        method: 'DELETE',
      });
      notify(res.message);
      await loadInteractions();
      onChanged?.();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '删除记录失败');
    } finally {
      setBusyId(null);
    }
  };

  const handleDeleteNoteGroup = async (grp: NoteInteractionGroup) => {
    try {
      const params = new URLSearchParams();
      if (grp.device_udid) params.set('device_udid', grp.device_udid);
      const res = await apiFetch<{ message: string }>(
        `/api/interactions/notes/${encodeURIComponent(grp.note_fingerprint)}?${params.toString()}`,
        { method: 'DELETE' },
      );
      notify(res.message);
      await loadInteractions();
      onChanged?.();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '移除笔记组失败');
    }
  };

  const handleAiDraft = async (item: NoteInteractionItem) => {
    setBusyId(item.id);
    try {
      const res = await apiFetch<{ reply_text: string; reason: string }>(`/api/interactions/${item.id}/ai-draft`, {
        method: 'POST',
      });
      if (res.reply_text) {
        setDrafts((prev) => ({ ...prev, [item.id]: res.reply_text }));
        notify('已生成建议回复，可直接微调后发送');
      } else {
        notify(res.reason || '未生成回复建议');
      }
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '生成建议失败');
    } finally {
      setBusyId(null);
    }
  };

  const handleSendReply = async (item: NoteInteractionItem) => {
    const text = (drafts[item.id] ?? item.reply_text ?? '').trim();
    if (!text) {
      notify('请先输入回复内容，或点击「AI 建议回复」');
      return;
    }
    setBusyId(item.id);
    try {
      const res = await apiFetch<{ message: string }>(`/api/interactions/${item.id}/reply`, {
        method: 'POST',
        body: JSON.stringify({ reply_text: text, execute_on_phone: executeOnPhone }),
      });
      notify(res.message);
      setDrafts((prev) => {
        const next = { ...prev };
        delete next[item.id];
        return next;
      });
      await loadInteractions();
      onChanged?.();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '发送回复失败');
      await loadInteractions();
      onChanged?.();
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      <section className="card">
        <div className="toolbar" style={{ justifyContent: 'space-between' }}>
          <div className="toolbar">
            <input
              aria-label="搜索笔记或评论关键词"
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              placeholder="搜索笔记标题 / 粉丝 / 评论内容..."
              style={{ minInlineSize: '210px', minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.6rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
            />
            <select aria-label="按设备筛选" value={deviceFilter} onChange={(e) => setDeviceFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部设备</option>
              {devices.map((d) => (
                <option key={d.udid} value={d.udid}>{d.alias || d.name}</option>
              ))}
            </select>
            <select aria-label="按互动状态筛选" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部互动</option>
              <option value="pending_all">待回复 / 待人工</option>
              <option value="sent">已回复</option>
              <option value="skipped">已跳过</option>
            </select>
            <select aria-label="按渠道筛选" value={channelFilter} onChange={(e) => setChannelFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部渠道</option>
              <option value="comment">笔记评论区</option>
              <option value="dm">私信互动</option>
            </select>
          </div>
          <div className="toolbar">
            <button type="button" className="btn btn-primary" disabled={syncing || cleaning} onClick={() => void handleSyncPhone('quick')}>
              <MessageCircle size={15} /> {syncing && syncMode === 'quick' ? '快速同步中...' : '快速同步(多屏)'}
            </button>
            <button type="button" className="btn" disabled={syncing || cleaning} onClick={() => void handleSyncPhone('full')}>
              <ShieldCheck size={15} /> {syncing && syncMode === 'full' ? '全量对账中...' : '全量对账(主页笔记)'}
            </button>
            <button type="button" className="btn" disabled={syncing || cleaning} onClick={() => void handleCleanDirty()}>
              <Trash2 size={15} /> {cleaning ? '清理中...' : '清理异常'}
            </button>
            <button type="button" className="btn" onClick={() => void loadInteractions()}>
              <RefreshCw size={15} /> 刷新
            </button>
          </div>
        </div>

        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem', marginBlockStart: '0.75rem' }}>
          {devices.filter((d) => d.status !== 'offline').length === 0 ? (
            <div className="info-box muted">当前暂无在线真机或演示机，连接手机后可一键开启「自动切页监控 + 智能回复」。</div>
          ) : (
            devices
              .filter((d) => d.status !== 'offline')
              .map((dev) => (
                <div key={dev.udid} className="info-box" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.7rem', flexWrap: 'wrap', padding: '0.55rem 0.75rem' }}>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '0.2rem' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                      <strong>{dev.alias || dev.name}</strong>
                      <span className={`status-pill ${dev.status}`}>
                        {dev.status === 'running' ? '自动监控运行中' : dev.status === 'paused_captcha' ? '风控暂停' : '未开启监控'}
                      </span>
                      {dev.monitor_stage && (
                        <span className="status-pill">{STAGE_LABEL[dev.monitor_stage] || dev.monitor_stage}</span>
                      )}
                      {dev.current_scene && (
                        <span className="muted" style={{ fontSize: '0.78rem' }}>页面：{dev.current_scene}</span>
                      )}
                    </div>
                    <div className="muted" style={{ fontSize: '0.78rem' }}>
                      状态：{dev.current_action}
                      {dev.last_scan_at ? ` · 最近巡检 ${new Date(dev.last_scan_at).toLocaleTimeString('zh-CN', { hour12: false })}` : ''}
                    </div>
                  </div>
                  <div className="toolbar">
                    {dev.connection_type === 'usb' && !dev.wda_ready && (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={async () => {
                          const isAndroid = dev.platform === 'android';
                          notify(
                            isAndroid
                              ? `正在检测 [${dev.alias || dev.name}] 的 Android ADB 连接...`
                              : `正在尝试拉起 [${dev.alias || dev.name}] 上的 WDA...`,
                          );
                          const res = await apiFetch<{ message: string }>(`/api/devices/${dev.udid}/launch-wda`, {
                            method: 'POST',
                          });
                          notify(res.message);
                          onChanged?.();
                        }}
                      >
                        <Sparkles size={13} /> {dev.platform === 'android' ? '连接 ADB' : '启动 WDA'}
                      </button>
                    )}
                    {dev.status === 'running' ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          await apiFetch(`/api/devices/${dev.udid}/worker/stop`, { method: 'POST' });
                          notify(`已暂停 [${dev.alias}] 自动监控`);
                          onChanged?.();
                        }}
                      >
                        <Pause size={13} /> 暂停监控
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={!dev.wda_ready}
                        onClick={async () => {
                          await apiFetch(`/api/devices/${dev.udid}/worker/start`, { method: 'POST' });
                          notify(`已开启 [${dev.alias}] 自动监控：将自动从任意页面前往「收到的评论和@」并持续回复`);
                          onChanged?.();
                        }}
                      >
                        <Play size={13} /> 开启自动监控回复
                      </button>
                    )}
                  </div>
                </div>
              ))
          )}
        </div>
      </section>

      {groups.length === 0 ? (
        <section className="card info-box">
          <strong>暂无笔记评论与回复记录</strong>
          <p className="muted" style={{ marginBlockStart: '0.35rem' }}>
            如果手机当前停留在小红书「收到的评论和@」或笔记详情页，点击右上角 <strong>「立即抓取手机当前评论」</strong>，即可实时读取粉丝互动并在此查看与人工/AI 回复；开启「自动值守」后也会全自动同步并回复。
          </p>
        </section>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'minmax(270px, 340px) minmax(0, 1fr)', gap: '1rem', alignItems: 'start' }}>
          <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <strong style={{ fontSize: '0.96rem' }}>互动笔记列表 ({groups.length})</strong>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem', maxBlockSize: '68vh', overflowY: 'auto' }}>
              {groups.map((grp) => {
                const gKey = groupKey(grp);
                const selected = activeGroup ? groupKey(activeGroup) === gKey : false;
                const latest = grp.items[0];
                const devLabel = devices.find((d) => d.udid === grp.device_udid)?.alias || grp.device_udid;
                return (
                  <button
                    key={gKey}
                    type="button"
                    onClick={() => setSelectedFp(gKey)}
                    style={{
                      textAlign: 'left',
                      display: 'flex',
                      gap: '0.65rem',
                      padding: '0.7rem',
                      borderRadius: '10px',
                      border: `1.5px solid ${selected ? 'var(--accent)' : 'var(--border)'}`,
                      background: selected ? 'rgba(255, 36, 66, 0.06)' : 'var(--bg-page)',
                      color: 'var(--text-main)',
                      cursor: 'pointer',
                    }}
                  >
                    {grp.cover_url && (
                      <img
                        src={grp.cover_url}
                        alt={grp.note_title}
                        style={{ inlineSize: '46px', blockSize: '60px', objectFit: 'cover', borderRadius: '6px', flexShrink: 0 }}
                      />
                    )}
                    <div style={{ minInlineSize: 0, flex: 1 }}>
                      <div style={{ fontWeight: 600, fontSize: '0.88rem', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {grp.note_title}
                      </div>
                      <div className="muted" style={{ fontSize: '0.76rem', marginBlockStart: '0.2rem', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {latest ? `${latest.user_name}: ${latest.comment_text}` : ''}
                      </div>
                      <div className="toolbar" style={{ marginBlockStart: '0.35rem', gap: '0.35rem' }}>
                        {devices.length > 1 && (
                          <span className="status-pill" style={{ fontSize: '0.7rem' }}>{devLabel}</span>
                        )}
                        <span className="status-pill running" style={{ fontSize: '0.72rem' }}>已回 {grp.sent_count}</span>
                        {grp.pending_count > 0 && (
                          <span className="status-pill paused_captcha" style={{ fontSize: '0.72rem' }}>待回 {grp.pending_count}</span>
                        )}
                        <span className="muted" style={{ fontSize: '0.72rem' }}>共 {grp.total_count} 条</span>
                      </div>
                    </div>
                  </button>
                );
              })}
            </div>
          </section>

          <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            {activeGroup && (
              <>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.6rem', borderBottom: '1px solid var(--border)', paddingBlockEnd: '0.7rem' }}>
                  <div>
                    <h2 style={{ margin: 0, fontSize: '1.02rem' }}>{activeGroup.note_title}</h2>
                    <div className="muted" style={{ fontSize: '0.8rem', marginBlockStart: '0.2rem' }}>
                      设备：{devices.find((d) => d.udid === activeGroup.device_udid)?.alias || activeGroup.device_udid} · 共 {activeGroup.total_count} 条互动（已回复 {activeGroup.sent_count} / 待处理 {activeGroup.pending_count}）
                    </div>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.65rem', flexWrap: 'wrap' }}>
                    <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontSize: '0.82rem' }}>
                      <input type="checkbox" checked={executeOnPhone} onChange={(e) => setExecuteOnPhone(e.target.checked)} />
                      点击发送时同步操作手机在小红书回复
                    </label>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => void handleDeleteNoteGroup(activeGroup)}
                    >
                      <Trash2 size={13} /> 删除该组
                    </button>
                  </div>
                </div>

                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.8rem' }}>
                  {activeGroup.items.map((item) => {
                    const meta = STATUS_META[item.status] || { label: item.status, cls: '' };
                    const draftText = drafts[item.id] ?? item.reply_text ?? '';
                    const isBusy = busyId === item.id;
                    return (
                      <article key={item.id} className="info-box" style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                            <strong>{item.user_name}</strong>
                            <span className="status-pill">{item.channel === 'dm' ? '私信' : '评论'}</span>
                            {item.intent_type && item.intent_type !== 'PENDING' && (
                              <span className="muted" style={{ fontSize: '0.76rem' }}>意图：{item.intent_type}</span>
                            )}
                            {item.like_sent && <span className="muted" style={{ fontSize: '0.76rem' }}>♥ 已赞评</span>}
                          </div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                            <span className="muted" style={{ fontSize: '0.76rem' }}>
                              {new Date(item.created_at).toLocaleString('zh-CN', { hour12: false })}
                            </span>
                            <span className={`status-pill ${meta.cls}`}>{meta.label}</span>
                            <button
                              type="button"
                              className="btn btn-sm"
                              aria-label={`删除 ${item.user_name} 的记录`}
                              disabled={isBusy}
                              onClick={() => void handleDeleteRecord(item)}
                            >
                              <Trash2 size={12} /> 删除
                            </button>
                          </div>
                        </div>

                        <div style={{ padding: '0.55rem 0.75rem', borderRadius: '8px', background: 'var(--bg-card)', border: '1px solid var(--border)' }}>
                          {item.comment_text}
                        </div>

                        {item.fail_reason && item.status !== 'sent' && (
                          <div className="alert-box" style={{ fontSize: '0.8rem', padding: '0.45rem 0.65rem', color: 'var(--danger)' }}>
                            失败原因：{item.fail_reason}
                          </div>
                        )}

                        {item.status === 'sent' && item.reply_text && (
                          <div style={{ padding: '0.55rem 0.75rem', borderRadius: '8px', background: 'rgba(34, 197, 94, 0.08)', border: '1px solid rgba(34, 197, 94, 0.25)' }}>
                            <div style={{ fontSize: '0.78rem', fontWeight: 600, marginBlockEnd: '0.2rem' }}>
                              我的回复（{SOURCE_TEXT[item.match_source] || item.match_source}
                              {item.replied_at ? ` · ${new Date(item.replied_at).toLocaleTimeString('zh-CN', { hour12: false })}` : ''}）
                            </div>
                            <div>{item.reply_text}</div>
                          </div>
                        )}

                        {item.screenshot_path && (
                          <div>
                            <a href={item.screenshot_path} target="_blank" rel="noreferrer" style={{ fontSize: '0.8rem' }}>
                              查看当时手机截图
                            </a>
                          </div>
                        )}

                        {item.status !== 'sent' && (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
                            <textarea
                              aria-label={`回复 ${item.user_name}`}
                              value={draftText}
                              onChange={(e) => setDrafts((prev) => ({ ...prev, [item.id]: e.target.value }))}
                              placeholder="输入或点击「AI 建议回复」生成要发送给该粉丝的回复内容..."
                              rows={2}
                            />
                            <div className="toolbar">
                              <button type="button" className="btn btn-sm" disabled={isBusy} onClick={() => void handleAiDraft(item)}>
                                <Sparkles size={13} /> AI 建议回复
                              </button>
                              <button type="button" className="btn btn-sm btn-primary" disabled={isBusy} onClick={() => void handleSendReply(item)}>
                                <Send size={13} /> {executeOnPhone ? '发送回复到手机' : '保存回复记录'}
                              </button>
                              {item.status !== 'skipped' && (
                                <button
                                  type="button"
                                  className="btn btn-sm"
                                  disabled={isBusy}
                                  onClick={async () => {
                                    await apiFetch(`/api/interactions/${item.id}/status`, {
                                      method: 'PATCH',
                                      body: JSON.stringify({ status: 'skipped' }),
                                    });
                                    await loadInteractions();
                                    onChanged?.();
                                  }}
                                >
                                  <XCircle size={13} /> 忽略
                                </button>
                              )}
                              {item.status === 'skipped' && (
                                <button
                                  type="button"
                                  className="btn btn-sm"
                                  disabled={isBusy}
                                  onClick={async () => {
                                    await apiFetch(`/api/interactions/${item.id}/status`, {
                                      method: 'PATCH',
                                      body: JSON.stringify({ status: 'pending' }),
                                    });
                                    await loadInteractions();
                                    onChanged?.();
                                  }}
                                >
                                  <Check size={13} /> 移回待回复
                                </button>
                              )}
                            </div>
                          </div>
                        )}
                      </article>
                    );
                  })}
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </div>
  );
};
