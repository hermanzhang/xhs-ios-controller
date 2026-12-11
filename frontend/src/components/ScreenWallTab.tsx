import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  Home,
  Maximize2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Send,
  Smartphone,
  Sparkles,
  Square,
  Trash2,
} from 'lucide-react';
import { apiFetch } from '../api';
import { useDialogLightDismiss } from '../hooks';
import { BrowseRuleItem, BrowseRuleMode, DeviceItem, FreeBrowseSessionItem, SystemStatus } from '../types';

interface Props {
  devices: DeviceItem[];
  status: SystemStatus | null;
  onRefresh: () => void;
  notify: (msg: string) => void;
}

export const ScreenWallTab: React.FC<Props> = ({ devices, status, onRefresh, notify }) => {
  const [selectedUdids, setSelectedUdids] = useState<string[]>([]);
  const [jitter, setJitter] = useState(true);
  const [activeDevice, setActiveDevice] = useState<DeviceItem | null>(null);
  const [textInput, setTextInput] = useState('');
  const [submitOnSend, setSubmitOnSend] = useState(true);
  const [browseDuration, setBrowseDuration] = useState('10');
  const [browseUnit, setBrowseUnit] = useState<'minutes' | 'seconds'>('minutes');
  const [browseKeyword, setBrowseKeyword] = useState('');
  const [browseMinStay, setBrowseMinStay] = useState('8');
  const [browseMaxStay, setBrowseMaxStay] = useState('20');
  const [visitCreators, setVisitCreators] = useState(true);
  const [switchContent, setSwitchContent] = useState(true);
  const [browseRules, setBrowseRules] = useState<BrowseRuleItem[]>([]);
  const [selectedRuleId, setSelectedRuleId] = useState<string>('');
  const [ruleMode, setRuleMode] = useState<BrowseRuleMode>('mixed');
  const [searchTab, setSearchTab] = useState('全部');
  const [targetChannel, setTargetChannel] = useState('发现');
  const [contentCategory, setContentCategory] = useState('穿搭');
  const [matchKeywords, setMatchKeywords] = useState('');
  const [browseSessions, setBrowseSessions] = useState<FreeBrowseSessionItem[]>([]);
  const [startingBrowse, setStartingBrowse] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const dragStartRef = useRef<{ x: number; y: number } | null>(null);

  const loadBrowseStatus = useCallback(async () => {
    try {
      const [list, rules] = await Promise.all([
        apiFetch<FreeBrowseSessionItem[]>('/api/browse/status'),
        apiFetch<BrowseRuleItem[]>('/api/browse-rules'),
      ]);
      setBrowseSessions(list);
      setBrowseRules(rules);
    } catch {
      // Ignore polling glitch
    }
  }, []);

  useEffect(() => {
    void loadBrowseStatus();
    const timer = setInterval(() => void loadBrowseStatus(), 2500);
    return () => clearInterval(timer);
  }, [loadBrowseStatus]);

  useEffect(() => {
    if (!browseSessions.some((s) => s.running)) return;
    const tick = setInterval(() => {
      setBrowseSessions((prev) =>
        prev.map((s) => (s.running && s.remaining_seconds > 0 ? { ...s, remaining_seconds: s.remaining_seconds - 1 } : s)),
      );
    }, 1000);
    return () => clearInterval(tick);
  }, [browseSessions.some((s) => s.running)]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (activeDevice && !dialog.open) {
      dialog.showModal();
    } else if (!activeDevice && dialog.open) {
      dialog.close();
    }
  }, [activeDevice]);

  useDialogLightDismiss(dialogRef);

  const currentModalDevice = activeDevice
    ? devices.find((d) => d.udid === activeDevice.udid) || activeDevice
    : null;

  const onlineDevices = devices.filter((d) => d.status !== 'offline');

  const toggleSelect = (udid: string) => {
    setSelectedUdids((prev) => (prev.includes(udid) ? prev.filter((u) => u !== udid) : [...prev, udid]));
  };

  const selectAllOnline = () => {
    if (selectedUdids.length === onlineDevices.length) {
      setSelectedUdids([]);
    } else {
      setSelectedUdids(onlineDevices.map((d) => d.udid));
    }
  };

  const runGroupAction = async (
    action: 'start_worker' | 'stop_worker' | 'launch_xhs' | 'launch_youtube' | 'swipe_up' | 'swipe_down' | 'home',
  ) => {
    const targets = selectedUdids.length > 0 ? selectedUdids : onlineDevices.map((d) => d.udid);
    if (targets.length === 0) {
      notify('当前没有在线设备');
      return;
    }
    const res = await apiFetch<{ message: string }>('/api/group/command', {
      method: 'POST',
      body: JSON.stringify({ udids: targets, action, jitter }),
    });
    notify(res.message || '群控指令已执行');
    onRefresh();
  };

  const getRenderedImageNormPoint = (
    img: HTMLImageElement,
    clientX: number,
    clientY: number,
  ): { x: number; y: number } => {
    const rect = img.getBoundingClientRect();
    const nw = img.naturalWidth || rect.width;
    const nh = img.naturalHeight || rect.height;
    const boxRatio = rect.width / Math.max(1, rect.height);
    const imgRatio = nw / Math.max(1, nh);
    let drawW = rect.width;
    let drawH = rect.height;
    let offsetX = 0;
    let offsetY = 0;
    if (imgRatio > boxRatio) {
      drawH = rect.width / imgRatio;
      offsetY = (rect.height - drawH) / 2;
    } else {
      drawW = rect.height * imgRatio;
      offsetX = (rect.width - drawW) / 2;
    }
    return {
      x: Math.max(0, Math.min(1, (clientX - rect.left - offsetX) / Math.max(1, drawW))),
      y: Math.max(0, Math.min(1, (clientY - rect.top - offsetY) / Math.max(1, drawH))),
    };
  };

  const handlePointerDownScreen = (e: React.PointerEvent<HTMLImageElement>) => {
    dragStartRef.current = getRenderedImageNormPoint(e.currentTarget, e.clientX, e.clientY);
  };

  const handlePointerUpScreen = async (e: React.PointerEvent<HTMLImageElement>) => {
    if (!currentModalDevice || !dragStartRef.current) return;
    const { x: endX, y: endY } = getRenderedImageNormPoint(e.currentTarget, e.clientX, e.clientY);
    const start = dragStartRef.current;
    dragStartRef.current = null;

    const dist = Math.hypot(endX - start.x, endY - start.y);
    try {
      if (dist > 0.05) {
        await apiFetch(`/api/devices/${currentModalDevice.udid}/swipe`, {
          method: 'POST',
          body: JSON.stringify({ from_x: start.x, from_y: start.y, to_x: endX, to_y: endY, duration_ms: 350 }),
        });
      } else {
        await apiFetch(`/api/devices/${currentModalDevice.udid}/tap`, {
          method: 'POST',
          body: JSON.stringify({ x: endX, y: endY }),
        });
      }
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '操作失败');
    }
  };

  const handleSendText = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!currentModalDevice || !textInput.trim()) return;
    await apiFetch(`/api/devices/${currentModalDevice.udid}/input`, {
      method: 'POST',
      body: JSON.stringify({ text: textInput.trim(), submit: submitOnSend }),
    });
    setTextInput('');
    notify('文本已发送到手机');
  };

  return (
    <>
      <section className="kpi-grid" aria-label="系统概览指标">
        <div className="card kpi-card">
          <span className="kpi-label">在线真机 / 演示机</span>
          <span className="kpi-val">{status?.online_count ?? 0}</span>
        </div>
        <div className="card kpi-card">
          <span className="kpi-label">无人值守运行中</span>
          <span className="kpi-val" style={{ color: 'var(--ok)' }}>
            {status?.running_count ?? 0}
          </span>
        </div>
        <div className="card kpi-card">
          <span className="kpi-label">今日累计自动回复</span>
          <span className="kpi-val" style={{ color: 'var(--accent)' }}>
            {status?.today_replies ?? 0}
          </span>
        </div>
        <div className="card kpi-card">
          <span className="kpi-label">待补录链接笔记</span>
          <span className="kpi-val" style={{ color: 'var(--warn)' }}>
            {status?.pending_notes_count ?? 0}
          </span>
        </div>
        <div className="card kpi-card">
          <span className="kpi-label">风控 / 待人工接管</span>
          <span className="kpi-val" style={{ color: (status?.alert_count ?? 0) > 0 ? 'var(--danger)' : 'inherit' }}>
            {status?.alert_count ?? 0}
          </span>
        </div>
      </section>

      <section className="card">
        <div className="toolbar" style={{ justifyContent: 'space-between' }}>
          <div className="toolbar">
            <button type="button" className="btn" onClick={selectAllOnline}>
              {selectedUdids.length > 0 && selectedUdids.length === onlineDevices.length ? '取消全选' : '全选在线设备'}
            </button>
            <button type="button" className="btn btn-primary" onClick={() => runGroupAction('start_worker')}>
              <Play size={15} /> 批量开始值守
            </button>
            <button type="button" className="btn" onClick={() => runGroupAction('stop_worker')}>
              <Pause size={15} /> 批量暂停
            </button>
            <button type="button" className="btn" onClick={() => runGroupAction('launch_xhs')}>
              <Smartphone size={15} /> 批量打开小红书
            </button>
            <button type="button" className="btn" onClick={() => runGroupAction('launch_youtube')}>
              <Play size={15} /> 批量打开 YouTube
            </button>
            <button type="button" className="btn" onClick={() => runGroupAction('swipe_up')}>
              <ArrowUp size={15} /> 同步上滑
            </button>
            <button type="button" className="btn" onClick={() => runGroupAction('swipe_down')}>
              <ArrowDown size={15} /> 同步下滑
            </button>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontSize: '0.84rem' }}>
              <input type="checkbox" checked={jitter} onChange={(e) => setJitter(e.target.checked)} />
              错峰随机抖动
            </label>
          </div>
          <div className="toolbar">
            <button
              type="button"
              className="btn"
              onClick={async () => {
                const res = await apiFetch<{ message: string }>('/api/devices/scan', { method: 'POST' });
                notify(res.message);
                onRefresh();
              }}
            >
              <RefreshCw size={15} /> 扫描 USB 设备
            </button>
            <button
              type="button"
              className="btn"
              onClick={async () => {
                const res = await apiFetch<{ message: string }>('/api/devices/virtual', { method: 'POST' });
                notify(res.message);
                onRefresh();
              }}
            >
              <Plus size={15} /> 添加演示机测试
            </button>
          </div>
        </div>
      </section>

      <section className="card" aria-label="自定义时长模拟真实用户浏览">
        <div className="toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.7rem' }}>
          <div>
            <h2 style={{ margin: 0, fontSize: '0.98rem' }}>模拟真实用户刷小红书（自定义时长）</h2>
            <div className="muted">
              按你设定的时间，操控已勾选设备（未勾选则全选在线 WDA 就绪设备）像正常用户一样滑动信息流、点开图文翻图并下滑看评论，到期或点击停止自动退出
            </div>
          </div>
          {browseSessions.some((s) => s.running) && (
            <span className="status-pill running">
              浏览中 {browseSessions.filter((s) => s.running).length} 台
            </span>
          )}
        </div>

        <form
          onSubmit={async (e) => {
            e.preventDefault();
            const val = Number(browseDuration);
            if (!Number.isFinite(val) || val <= 0) {
              notify('请输入大于 0 的浏览时长');
              return;
            }
            const durationSeconds = browseUnit === 'minutes' ? Math.round(val * 60) : Math.round(val);
            if (durationSeconds < 1 || durationSeconds > 14400) {
              notify('浏览总时长需在 1 秒 ~ 240 分钟之间');
              return;
            }
            setStartingBrowse(true);
            try {
              const parsedRuleId = selectedRuleId ? Number(selectedRuleId) : null;
              const res = await apiFetch<{ message: string }>('/api/browse/start', {
                method: 'POST',
                body: JSON.stringify({
                  udids: selectedUdids,
                  rule_id: parsedRuleId,
                  rule_mode: ruleMode,
                  search_tab: searchTab,
                  target_channel: targetChannel,
                  content_category: contentCategory.trim(),
                  match_keywords: matchKeywords.trim(),
                  duration_seconds: durationSeconds,
                  keyword: browseKeyword.trim(),
                  min_stay_sec: Math.max(1, Number(browseMinStay) || 8),
                  max_stay_sec: Math.max(2, Number(browseMaxStay) || 20),
                  visit_creator_profiles: visitCreators,
                  switch_content_modes: switchContent,
                  auto_resume_worker: true,
                }),
              });
              notify(res.message);
              await loadBrowseStatus();
              onRefresh();
            } catch (err: unknown) {
              notify(err instanceof Error ? err.message : '启动模拟浏览失败');
            } finally {
              setStartingBrowse(false);
            }
          }}
          style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'flex-end' }}
        >
          <div className="field" style={{ minInlineSize: '180px' }}>
            <label htmlFor="browse-duration">浏览总时长</label>
            <div style={{ display: 'flex', gap: '0.35rem' }}>
              <input
                id="browse-duration"
                type="number"
                step={browseUnit === 'minutes' ? '0.5' : '1'}
                min={browseUnit === 'minutes' ? '0.5' : '5'}
                max={browseUnit === 'minutes' ? '240' : '14400'}
                value={browseDuration}
                onChange={(e) => setBrowseDuration(e.target.value)}
                style={{ inlineSize: '96px' }}
              />
              <select
                aria-label="时长单位"
                value={browseUnit}
                onChange={(e) => setBrowseUnit(e.target.value as 'minutes' | 'seconds')}
                style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.45rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
              >
                <option value="minutes">分钟</option>
                <option value="seconds">秒</option>
              </select>
            </div>
          </div>

          <div className="toolbar" style={{ paddingBlockEnd: '0.1rem' }}>
            {[5, 10, 15, 30].map((m) => (
              <button
                key={m}
                type="button"
                className="btn btn-sm"
                onClick={() => {
                  setBrowseUnit('minutes');
                  setBrowseDuration(String(m));
                }}
              >
                {m}分钟
              </button>
            ))}
          </div>

          <div className="field" style={{ minInlineSize: '190px' }}>
            <label htmlFor="browse-rule-pick">套用预设浏览规则（可选）</label>
            <select
              id="browse-rule-pick"
              value={selectedRuleId}
              onChange={(e) => {
                const val = e.target.value;
                setSelectedRuleId(val);
                const found = browseRules.find((r) => String(r.id) === val);
                if (found) {
                  setRuleMode(found.rule_mode);
                  setBrowseKeyword(found.search_keywords);
                  setSearchTab(found.search_tab || '全部');
                  setTargetChannel(found.target_channel || '发现');
                  setContentCategory(found.content_category || '穿搭');
                  setMatchKeywords(found.match_keywords || '');
                  setBrowseUnit('minutes');
                  setBrowseDuration(String(found.duration_minutes || 6));
                  setBrowseMinStay(String(found.min_stay_sec || 8));
                  setBrowseMaxStay(String(found.max_stay_sec || 20));
                  setVisitCreators(found.visit_creator_profiles);
                  setSwitchContent(found.switch_content_modes);
                }
              }}
              style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.45rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
            >
              <option value="">自定义（不套用预设）</option>
              {browseRules.map((r) => (
                <option key={r.id} value={String(r.id)}>
                  {r.name}
                </option>
              ))}
            </select>
          </div>

          <div className="field" style={{ minInlineSize: '150px' }}>
            <label htmlFor="browse-exec-mode">执行方式</label>
            <select
              id="browse-exec-mode"
              value={ruleMode}
              onChange={(e) => {
                setSelectedRuleId('');
                setRuleMode(e.target.value as BrowseRuleMode);
              }}
              style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.45rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
            >
              <option value="mixed">混合拟人</option>
              <option value="search">模拟搜索关键词</option>
              <option value="discover_category">指定发现类型</option>
              <option value="channel">指定首页频道</option>
            </select>
          </div>

          {ruleMode === 'search' && (
            <div className="field" style={{ minInlineSize: '115px' }}>
              <label htmlFor="browse-search-tab">搜索筛选</label>
              <select
                id="browse-search-tab"
                value={searchTab}
                onChange={(e) => {
                  setSelectedRuleId('');
                  setSearchTab(e.target.value);
                }}
                style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.45rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
              >
                {['全部', '图文', '视频', '最新', '最热'].map((t) => (
                  <option key={t} value={t}>{t}</option>
                ))}
              </select>
            </div>
          )}

          {ruleMode === 'discover_category' && (
            <div className="field" style={{ minInlineSize: '130px' }}>
              <label htmlFor="browse-cat">指定分类类型</label>
              <input
                id="browse-cat"
                value={contentCategory}
                onChange={(e) => {
                  setSelectedRuleId('');
                  setContentCategory(e.target.value);
                }}
                placeholder="穿搭 / 美妆 / 日常"
              />
            </div>
          )}

          {ruleMode === 'channel' && (
            <div className="field" style={{ minInlineSize: '115px' }}>
              <label htmlFor="browse-chan">首页频道</label>
              <select
                id="browse-chan"
                value={targetChannel}
                onChange={(e) => {
                  setSelectedRuleId('');
                  setTargetChannel(e.target.value);
                }}
                style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.45rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}
              >
                {['发现', '关注', '附近'].map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
            </div>
          )}

          <div className="field" style={{ flex: '1 1 220px' }}>
            <label htmlFor="browse-keyword">浏览范围 / 多话题词轮切（可选，逗号分隔）</label>
            <input
              id="browse-keyword"
              value={browseKeyword}
              onChange={(e) => setBrowseKeyword(e.target.value)}
              placeholder="如 AI穿搭,风衣搭配,显瘦日常；留空则自动切换发现/关注/频道"
            />
          </div>

          <div className="field" style={{ inlineSize: '150px' }}>
            <label htmlFor="browse-stay-min">单篇停留 (秒)</label>
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.3rem' }}>
              <input
                id="browse-stay-min"
                type="number"
                min={1}
                max={120}
                value={browseMinStay}
                onChange={(e) => setBrowseMinStay(e.target.value)}
                style={{ inlineSize: '62px' }}
              />
              <span className="muted">~</span>
              <input
                aria-label="单篇最长停留秒数"
                type="number"
                min={2}
                max={180}
                value={browseMaxStay}
                onChange={(e) => setBrowseMaxStay(e.target.value)}
                style={{ inlineSize: '62px' }}
              />
            </div>
          </div>

          <div className="toolbar">
            <button type="submit" className="btn btn-primary" disabled={startingBrowse}>
              <Play size={14} /> {startingBrowse ? '启动中...' : '开始模拟浏览'}
            </button>
            {browseSessions.some((s) => s.running) && (
              <button
                type="button"
                className="btn"
                onClick={async () => {
                  const res = await apiFetch<{ message: string }>('/api/browse/stop', {
                    method: 'POST',
                    body: JSON.stringify({ udids: selectedUdids }),
                  });
                  notify(res.message);
                  await loadBrowseStatus();
                  onRefresh();
                }}
              >
                <Square size={14} /> 停止模拟浏览
              </button>
            )}
          </div>

          <div className="toolbar" style={{ flexBasis: '100%', paddingBlockStart: '0.1rem' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontSize: '0.84rem' }}>
              <input type="checkbox" checked={visitCreators} onChange={(e) => setVisitCreators(e.target.checked)} />
              随机点进不同博主账号主页翻看其他笔记（多账号点击切换）
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontSize: '0.84rem' }}>
              <input type="checkbox" checked={switchContent} onChange={(e) => setSwitchContent(e.target.checked)} />
              自动切换发现 / 关注 / 频道标签或多关键词轮换（内容切换）
            </label>
          </div>
        </form>

        {browseSessions.length > 0 && (
          <div className="toolbar" style={{ marginBlockStart: '0.75rem', flexWrap: 'wrap' }}>
            {browseSessions.map((sess) => {
              const label = devices.find((d) => d.udid === sess.udid)?.alias || sess.udid.slice(0, 10);
              const mins = Math.floor(sess.remaining_seconds / 60);
              const secs = sess.remaining_seconds % 60;
              const statsTxt = `看 ${sess.notes_viewed} 篇 · 逛 ${sess.creators_visited ?? 0} 博主 · 切 ${sess.channel_switches ?? 0} 次`;
              return (
                <div key={sess.udid} className="info-box" style={{ display: 'inline-flex', alignItems: 'center', gap: '0.5rem', padding: '0.45rem 0.7rem' }}>
                  <strong>{label}</strong>
                  <span className={`status-pill ${sess.running ? 'running' : sess.status === 'paused_captcha' ? 'paused_captcha' : ''}`}>
                    {sess.running
                      ? `[${sess.current_channel_label || '发现'}] 剩余 ${mins}:${String(secs).padStart(2, '0')} · ${statsTxt}`
                      : sess.status === 'completed'
                        ? `已完成 · ${statsTxt}`
                        : sess.status === 'stopped'
                          ? `已停止 · ${statsTxt}`
                          : sess.status}
                  </span>
                  {sess.running && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={async () => {
                        await apiFetch('/api/browse/stop', {
                          method: 'POST',
                          body: JSON.stringify({ udids: [sess.udid] }),
                        });
                        await loadBrowseStatus();
                        onRefresh();
                      }}
                    >
                      停止
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {devices.length === 0 ? (
        <div className="card info-box">
          <strong>当前还没有接入屏幕壁的设备</strong>
          <p className="muted" style={{ marginBlockStart: '0.35rem' }}>
            你可以用数据线插入 iPhone 或开启 USB 调试的 Android 手机后点击右上角「扫描 USB 设备」，或先点击「添加演示机测试」体验完整的小红书自动回复与风控接管闭环。
          </p>
        </div>
      ) : (
        <section className="screen-grid" aria-label="多设备实时屏幕墙">
          {devices.map((dev) => {
            const isAlert = dev.status === 'paused_captcha' || dev.status === 'error';
            const checked = selectedUdids.includes(dev.udid);
            const isAndroid = dev.platform === 'android';
            return (
              <article key={dev.udid} className={`device-card ${isAlert ? 'is-alert' : ''}`}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '0.4rem' }}>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.4rem', fontWeight: 600, fontSize: '0.88rem' }}>
                    <input type="checkbox" checked={checked} onChange={() => toggleSelect(dev.udid)} />
                    <span>{dev.alias || dev.name}</span>
                    <span
                      className={`status-pill ${isAndroid ? 'running' : ''}`}
                      style={{ fontSize: '0.66rem', padding: '0.05rem 0.36rem' }}
                    >
                      {isAndroid ? 'Android' : 'iOS'}
                    </span>
                  </label>
                  <span className={`status-pill ${dev.status}`}>
                    {dev.status === 'running'
                      ? '值守中'
                      : dev.status === 'paused_captcha'
                        ? '待验证'
                        : dev.status === 'offline'
                          ? '离线'
                          : '在线'}
                  </span>
                </div>

                <div className="muted" style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.76rem' }}>
                  <span>
                    {dev.xhs_account || dev.connection_type.toUpperCase()} ·{' '}
                    {isAndroid ? (dev.ios_version || 'Android') : `iOS ${dev.ios_version}`}
                  </span>
                  <span>今日 {dev.today_replies} 条</span>
                </div>

                <div
                  className="device-screen-box"
                  onClick={() => dev.status !== 'offline' && dev.wda_ready && setActiveDevice(dev)}
                  title={dev.wda_ready ? '点击放大并鼠标直接操作此手机' : '请先连接设备控制通道'}
                >
                  {dev.status !== 'offline' && dev.wda_ready ? (
                    currentModalDevice ? (
                      <div style={{ color: '#9ba3b8', display: 'grid', placeItems: 'center', height: '100%', fontSize: '0.78rem' }}>
                        放大控屏中（已暂停缩略流）
                      </div>
                    ) : (
                      <img
                        src={`/api/devices/${dev.udid}/stream.mjpeg?fps=${isAndroid ? 3 : 6}`}
                        alt={`${dev.alias} 实时画面`}
                      />
                    )
                  ) : (
                    <div style={{ color: '#9ba3b8', display: 'grid', placeItems: 'center', height: '100%', padding: '1rem', textAlign: 'center', fontSize: '0.8rem' }}>
                      {dev.status === 'offline'
                        ? '设备已离线'
                        : isAndroid
                          ? 'Android 已插线，点击下方「连接 ADB」或在手机弹窗允许 USB 调试'
                          : !dev.developer_mode
                            ? '请先在 iPhone 设置 -> 隐私与安全性 开启「开发者模式」'
                            : 'USB 已连接，点击下方「启动 WDA」开始投屏'}
                    </div>
                  )}
                </div>

                <div className="muted" style={{ fontSize: '0.78rem', minBlockSize: '2.2em' }}>
                  <div>
                    {dev.current_scene && dev.current_scene !== '待识别' && (
                      <strong style={{ color: 'var(--text-main)' }}>[{dev.current_scene}] </strong>
                    )}
                    {dev.current_action}
                  </div>
                  {dev.last_scan_summary && (
                    <div style={{ fontSize: '0.72rem', marginBlockStart: '0.15rem' }}>
                      {dev.last_scan_summary}
                    </div>
                  )}
                  {dev.reply_cooldown_until && new Date(dev.reply_cooldown_until).getTime() > Date.now() && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', marginBlockStart: '0.2rem', color: '#b91c1c' }}>
                      <span>评论风控冷却至 {new Date(dev.reply_cooldown_until).toLocaleTimeString()}</span>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={async () => {
                          const res = await apiFetch<{ message: string }>(`/api/devices/${dev.udid}/worker/clear-cooldown`, {
                            method: 'POST',
                          });
                          notify(res.message);
                          onRefresh();
                        }}
                      >
                        解除冷却
                      </button>
                    </div>
                  )}
                </div>

                <div className="toolbar" style={{ justifyContent: 'space-between' }}>
                  {dev.connection_type === 'usb' && !dev.wda_ready && dev.status !== 'offline' ? (
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      onClick={async () => {
                        notify(isAndroid ? '正在检测 Android ADB 连接...' : '正在尝试拉起 iPhone 上的 WDA...');
                        const res = await apiFetch<{ ok: boolean; message: string }>(`/api/devices/${dev.udid}/launch-wda`, {
                          method: 'POST',
                        });
                        notify(res.message);
                        onRefresh();
                      }}
                    >
                      <Sparkles size={13} /> {isAndroid ? '连接 ADB' : '启动 WDA'}
                    </button>
                  ) : dev.status === 'running' ? (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={async () => {
                        await apiFetch(`/api/devices/${dev.udid}/worker/stop`, { method: 'POST' });
                        onRefresh();
                      }}
                    >
                      <Pause size={13} /> 暂停
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      disabled={dev.status === 'offline' || !dev.wda_ready}
                      onClick={async () => {
                        await apiFetch(`/api/devices/${dev.udid}/worker/start`, { method: 'POST' });
                        onRefresh();
                      }}
                    >
                      <Play size={13} /> 自动值守
                    </button>
                  )}

                  <div className="toolbar">
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={dev.status === 'offline' || !dev.wda_ready}
                      onClick={() => setActiveDevice(dev)}
                    >
                      <Maximize2 size={13} /> 放大控屏
                    </button>
                    {dev.connection_type === 'virtual' && (
                      <button
                        type="button"
                        className="btn btn-sm"
                        title="移除演示机"
                        onClick={async () => {
                          await apiFetch(`/api/devices/${dev.udid}`, { method: 'DELETE' });
                          onRefresh();
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    )}
                  </div>
                </div>
              </article>
            );
          })}
        </section>
      )}

      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="device-modal-title"
        onClose={() => setActiveDevice(null)}
      >
        {currentModalDevice && (
          <div style={{ display: 'grid', gridTemplateColumns: 'minmax(250px, 320px) minmax(240px, 1fr)', gap: '1.25rem', alignItems: 'start' }}>
            <div>
              <div
                style={{
                  borderRadius: '14px',
                  overflow: 'clip',
                  border: '1px solid var(--border)',
                  background: '#111',
                  aspectRatio: '9 / 19.5',
                }}
              >
                <img
                  src={`/api/devices/${currentModalDevice.udid}/stream.mjpeg?fps=${currentModalDevice.platform === 'android' ? 6 : 20}`}
                  alt="单机高清控制画面"
                  style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block', cursor: 'crosshair', userSelect: 'none' }}
                  draggable={false}
                  onPointerDown={handlePointerDownScreen}
                  onPointerUp={handlePointerUpScreen}
                />
              </div>
              <p className="muted" style={{ textAlign: 'center', marginBlockStart: '0.45rem' }}>
                支持鼠标直接点击与按住拖拽滑动
              </p>
            </div>

            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem' }}>
                <h1 id="device-modal-title" style={{ margin: 0, fontSize: '1.1rem' }}>
                  {currentModalDevice.alias || currentModalDevice.name}
                </h1>
                <button type="button" className="btn btn-sm" onClick={() => setActiveDevice(null)}>
                  关闭
                </button>
              </div>

              {currentModalDevice.status === 'paused_captcha' && (
                <div className="alert-box">
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontWeight: 700, color: 'var(--danger)' }}>
                    <AlertTriangle size={16} /> 检测到风控验证，值守已自动暂停
                  </div>
                  <p style={{ margin: '0.35rem 0 0' }}>
                    {currentModalDevice.last_error}。请直接在左侧实时画面上手动滑动完成验证，再点击下方“恢复自动值守”。
                  </p>
                </div>
              )}

              <div className="toolbar">
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => apiFetch(`/api/devices/${currentModalDevice.udid}/launch-xhs`, { method: 'POST' })}
                >
                  打开小红书
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => apiFetch(`/api/devices/${currentModalDevice.udid}/launch-youtube`, { method: 'POST' })}
                >
                  打开 YouTube
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => apiFetch(`/api/devices/${currentModalDevice.udid}/home`, { method: 'POST' })}
                >
                  <Home size={14} /> 桌面
                </button>
                {currentModalDevice.status === 'running' ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={async () => {
                      await apiFetch(`/api/devices/${currentModalDevice.udid}/worker/stop`, { method: 'POST' });
                      onRefresh();
                    }}
                  >
                    <Pause size={14} /> 暂停值守
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={currentModalDevice.status === 'offline' || !currentModalDevice.wda_ready}
                    onClick={async () => {
                      await apiFetch(`/api/devices/${currentModalDevice.udid}/worker/start`, { method: 'POST' });
                      onRefresh();
                    }}
                  >
                    <Play size={14} /> 恢复自动值守
                  </button>
                )}
              </div>

              <form onSubmit={handleSendText} className="field">
                <label htmlFor="remote-text-input">向手机输入框发送中文文本</label>
                <div style={{ display: 'flex', gap: '0.45rem' }}>
                  <input
                    id="remote-text-input"
                    value={textInput}
                    onChange={(e) => setTextInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        void handleSendText(e);
                      }
                    }}
                    placeholder="输入回复文字后回车发送..."
                    style={{ flex: 1 }}
                  />
                  <button type="submit" className="btn btn-primary">
                    <Send size={15} /> 发送
                  </button>
                </div>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', marginTop: '0.25rem' }}>
                  <input type="checkbox" checked={submitOnSend} onChange={(e) => setSubmitOnSend(e.target.checked)} />
                  输入后直接提交发送
                </label>
              </form>

              {currentModalDevice.connection_type === 'virtual' && (
                <div className="info-box">
                  <strong>演示机调试快捷按钮</strong>
                  <div className="toolbar" style={{ marginTop: '0.5rem' }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={async () => {
                        await apiFetch(`/api/devices/${currentModalDevice.udid}/demo/captcha`, { method: 'POST' });
                        notify('已在演示机弹出模拟滑块验证');
                      }}
                    >
                      模拟触发风控滑块
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={async () => {
                        await apiFetch(`/api/devices/${currentModalDevice.udid}/demo/reset`, { method: 'POST' });
                        notify('已重置演示机未读评论与私信');
                      }}
                    >
                      重置模拟未读消息
                    </button>
                  </div>
                </div>
              )}

              <div className="info-box">
                <div>当前状态：{currentModalDevice.current_action}</div>
                <div className="muted">UDID: {currentModalDevice.udid}</div>
                <div className="muted">
                  {currentModalDevice.platform === 'android'
                    ? '连接通道: Android ADB USB 直连'
                    : `本地映射端口: WDA ${currentModalDevice.wda_port} / MJPEG ${currentModalDevice.mjpeg_port}`}
                </div>
              </div>
            </div>
          </div>
        )}
      </dialog>
    </>
  );
};
