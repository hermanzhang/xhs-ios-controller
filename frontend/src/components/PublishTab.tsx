import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Copy, Eye, Play, RefreshCw, RotateCcw, Send, Trash2, UploadCloud, XCircle } from 'lucide-react';
import { apiFetch } from '../api';
import { useDialogLightDismiss } from '../hooks';
import { AppSettings, DailyRhythmStatus, DeviceItem, PublishBrowseLogItem, PublishTaskItem } from '../types';

interface Props {
  devices: DeviceItem[];
  settings?: AppSettings | null;
  onSaveSettings?: (patch: Partial<AppSettings>) => Promise<void>;
  notify: (msg: string) => void;
}

const SOURCE_LABEL: Record<PublishTaskItem['source'], string> = {
  api: 'API 推送',
  upload: '表单上传',
  ui: '后台创建',
};

const STATUS_LABEL: Record<PublishTaskItem['status'], string> = {
  queued: '排队中',
  running: '执行中',
  completed: '已完成',
  paused_captcha: '风控暂停',
  failed: '失败',
  cancelled: '已取消',
};

const PLATFORM_LABEL: Record<'xiaohongshu' | 'youtube', string> = {
  xiaohongshu: '小红书',
  youtube: 'YouTube Shorts',
};

const VISIBILITY_LABEL: Record<'public' | 'unlisted' | 'private', string> = {
  public: '公开',
  unlisted: '不公开列出',
  private: '私享',
};

const VIDEO_EXT_RE = /\.(mp4|mov|m4v|avi|mkv|webm)(?:$|\?)/i;

const isVideoFile = (f: File): boolean =>
  f.type.startsWith('video/') || VIDEO_EXT_RE.test(f.name);

const isVideoUrl = (url: string): boolean => VIDEO_EXT_RE.test(url);

export const PublishTab: React.FC<Props> = ({ devices, settings, onSaveSettings, notify }) => {
  const [tasks, setTasks] = useState<PublishTaskItem[]>([]);
  const [browseLogs, setBrowseLogs] = useState<PublishBrowseLogItem[]>([]);
  const [statusFilter, setStatusFilter] = useState('');
  const [sourceFilter, setSourceFilter] = useState('');
  const [platformFilter, setPlatformFilter] = useState('');
  const [udidFilter, setUdidFilter] = useState('');
  const [inspectTask, setInspectTask] = useState<PublishTaskItem | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [editContent, setEditContent] = useState('');
  const [editTags, setEditTags] = useState('');
  const detailDialogRef = useRef<HTMLDialogElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  useDialogLightDismiss(detailDialogRef);

  // Manual submission form state
  const [deviceUdid, setDeviceUdid] = useState('');
  const [targetPlatform, setTargetPlatform] = useState<'xiaohongshu' | 'youtube'>('xiaohongshu');
  const [youtubeVisibility, setYoutubeVisibility] = useState<'public' | 'unlisted' | 'private'>('public');
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [tags, setTags] = useState('AI穿搭,美拉德穿搭,显瘦搭配');
  const [imagePathsText, setImagePathsText] = useState('');
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [mode, setMode] = useState<'publish' | 'draft'>('publish');
  const [markAiContent, setMarkAiContent] = useState(true);
  const [itemKeywords, setItemKeywords] = useState('风衣,外套,链接,同款');
  const [replyTemplate, setReplyTemplate] = useState('{call}，这件的同款放主页橱窗啦{ending} {emoji}');
  const [autoResume, setAutoResume] = useState(true);
  const [respectGoldenWindow, setRespectGoldenWindow] = useState(true);
  const [rhythm, setRhythm] = useState<DailyRhythmStatus | null>(null);
  const [wakingRhythm, setWakingRhythm] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const loadTasks = useCallback(async () => {
    try {
      const params = new URLSearchParams();
      if (statusFilter) params.set('status', statusFilter);
      if (sourceFilter) params.set('source', sourceFilter);
      if (platformFilter) params.set('target_platform', platformFilter);
      if (udidFilter) params.set('device_udid', udidFilter);
      const [data, logs, rhythmData] = await Promise.all([
        apiFetch<PublishTaskItem[]>(`/api/publish/tasks?${params.toString()}`),
        apiFetch<PublishBrowseLogItem[]>('/api/publish/browse-logs?limit=30'),
        apiFetch<DailyRhythmStatus>('/api/rhythm/status'),
      ]);
      setTasks(data);
      setBrowseLogs(logs);
      setRhythm(rhythmData);
    } catch {
      // Ignore transient polling error
    }
  }, [statusFilter, sourceFilter, platformFilter, udidFilter]);

  useEffect(() => {
    void loadTasks();
    const t = setInterval(() => void loadTasks(), 3500);
    return () => clearInterval(t);
  }, [loadTasks]);

  useEffect(() => {
    const dialog = detailDialogRef.current;
    if (!dialog) return;
    if (inspectTask && !dialog.open) dialog.showModal();
    if (!inspectTask && dialog.open) dialog.close();
  }, [inspectTask]);

  const currentInspect = inspectTask ? tasks.find((t) => t.id === inspectTask.id) || inspectTask : null;

  useEffect(() => {
    if (inspectTask) {
      setEditTitle(inspectTask.title);
      setEditContent(inspectTask.content);
      setEditTags(inspectTask.tags.join(', '));
    }
  }, [inspectTask?.id]);

  const isYouTube = targetPlatform === 'youtube';

  const curlSnippet = isYouTube
    ? `curl -X POST http://127.0.0.1:8765/api/publish \\
  -H "Content-Type: application/json" \\
  -d '{
    "device_udid": "${deviceUdid || (devices[0]?.udid ?? '')}",
    "target_platform": "youtube",
    "youtube_visibility": "${youtubeVisibility}",
    "title": "Autumn Trench Coat AI Lookbook",
    "tags": ["Shorts", "OOTD", "AIStyle"],
    "videos": ["/绝对路径/short.mp4"],
    "mode": "publish",
    "mark_ai_content": true,
    "auto_resume_worker": true
  }'`
    : `curl -X POST http://127.0.0.1:8765/api/publish \\
  -H "Content-Type: application/json" \\
  -d '{
    "device_udid": "${deviceUdid || (devices[0]?.udid ?? '')}",
    "target_platform": "xiaohongshu",
    "title": "秋日美拉德风衣AI穿搭",
    "content": "氛围感直接拉满，小个子也能穿出大长腿~",
    "tags": ["AI穿搭", "美拉德风衣"],
    "images": ["https://example.com/look1.jpg", "/绝对路径/look2.jpg"],
    "mode": "publish",
    "mark_ai_content": true,
    "auto_resume_worker": true,
    "link_mapping": {
      "item_keywords": "风衣,外套,链接",
      "reply_template": "{call}，同款我放在主页橱窗第1个啦{ending} {emoji}"
    }
  }'`;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!title.trim()) {
      notify(isYouTube ? '请填写 YouTube Shorts 标题' : '请填写笔记标题');
      return;
    }
    setSubmitting(true);
    try {
      if (selectedFiles.length > 0) {
        const videoFiles = selectedFiles.filter(isVideoFile);
        const imageFiles = selectedFiles.filter((f) => !isVideoFile(f));
        if (isYouTube && videoFiles.length === 0) {
          notify('YouTube Shorts 发布仅支持上传视频文件（MP4/MOV/M4V/WebM）');
          setSubmitting(false);
          return;
        }
        if (videoFiles.length > 0 && imageFiles.length > 0) {
          notify('暂不支持同时上传视频和图片，请分开发布');
          setSubmitting(false);
          return;
        }
        if (videoFiles.length > 1) {
          notify('每次仅支持上传 1 个视频');
          setSubmitting(false);
          return;
        }
        const fd = new FormData();
        fd.append('target_platform', targetPlatform);
        fd.append('youtube_visibility', youtubeVisibility);
        fd.append('title', title.trim());
        fd.append('content', content.trim());
        fd.append('tags', tags);
        fd.append('device_udid', deviceUdid);
        fd.append('mode', mode);
        fd.append('source', 'ui');
        fd.append('mark_ai_content', String(markAiContent));
        if (!isYouTube) {
          fd.append('item_keywords', itemKeywords);
          fd.append('reply_template', replyTemplate);
        }
        fd.append('auto_resume_worker', String(autoResume));
        fd.append('respect_golden_window', String(respectGoldenWindow));
        selectedFiles.forEach((f) => fd.append('files', f));
        const resp = await fetch('/api/publish/upload', { method: 'POST', body: fd });
        if (!resp.ok) throw new Error(await resp.text());
        const data = (await resp.json()) as { message: string };
        notify(data.message);
      } else {
        const rawLines = imagePathsText
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean);
        if (rawLines.length === 0) {
          notify(isYouTube ? '请上传 1 个视频文件，或在下方填写视频路径/URL' : '请上传图片或视频文件，或在下方填写本地路径/URL');
          setSubmitting(false);
          return;
        }
        const videoPaths = isYouTube ? rawLines : rawLines.filter(isVideoUrl);
        const imagePaths = isYouTube ? [] : rawLines.filter((u) => !isVideoUrl(u));
        const tagList = tags
          .replace(/，/g, ',')
          .split(',')
          .map((t) => t.trim())
          .filter(Boolean);
        const res = await apiFetch<{ message: string }>('/api/publish', {
          method: 'POST',
          body: JSON.stringify({
            device_udid: deviceUdid || null,
            target_platform: targetPlatform,
            youtube_visibility: youtubeVisibility,
            title: title.trim(),
            content: content.trim(),
            tags: tagList,
            images: imagePaths,
            videos: videoPaths,
            mode,
            source: 'ui',
            mark_ai_content: markAiContent,
            auto_resume_worker: autoResume,
            respect_golden_window: respectGoldenWindow,
            link_mapping:
              !isYouTube && (itemKeywords.trim() || replyTemplate.trim())
                ? { item_keywords: itemKeywords, reply_template: replyTemplate }
                : null,
          }),
        });
        notify(res.message);
      }
      setTitle('');
      setContent('');
      setSelectedFiles([]);
      if (fileInputRef.current) fileInputRef.current.value = '';
      setImagePathsText('');
      await loadTasks();
    } catch (err: unknown) {
      notify(err instanceof Error ? err.message : '提交发布任务失败');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      {rhythm && (
        <section className="card">
          <div className="toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.65rem' }}>
            <div>
              <h2 style={{ margin: 0, fontSize: '1.02rem' }}>
                全天拟人作息（{rhythm.curfew_start}–{rhythm.curfew_end} 禁用 · 均值≤10分钟）&amp; 每日 {rhythm.daily_publish_limit} 条黄金发布调度
              </h2>
              <div className="muted" style={{ marginTop: '0.2rem' }}>
                黄金窗口：
                {rhythm.golden_slots.map((s) => `${s.name} ${s.start}–${s.end}`).join(' ｜ ')}
                {' · '}
                发布时段内先完成发布再自动触发真人刷小红书，刷完自动退回桌面休息 {rhythm.rest_min_minutes}–{rhythm.rest_max_minutes} 分钟
              </div>
            </div>
            <div className="toolbar">
              <span
                className="badge"
                style={{
                  background: rhythm.in_curfew ? 'rgba(239,68,68,0.14)' : 'rgba(16,185,129,0.14)',
                  color: rhythm.in_curfew ? '#b91c1c' : '#047857',
                }}
              >
                {!rhythm.daily_rhythm_enabled
                  ? '全天作息已关闭'
                  : rhythm.in_curfew
                    ? `夜间禁用 (${rhythm.curfew_start}-${rhythm.curfew_end})`
                    : '日间作息运行中'}
              </span>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={wakingRhythm || rhythm.in_curfew}
                onClick={async () => {
                  setWakingRhythm(true);
                  try {
                    const res = await apiFetch<{ message: string }>('/api/rhythm/trigger-wake', {
                      method: 'POST',
                      body: JSON.stringify({ udid: udidFilter || undefined }),
                    });
                    notify(res.message);
                    await loadTasks();
                  } catch (err: unknown) {
                    notify(err instanceof Error ? err.message : '触发失败');
                  } finally {
                    setWakingRhythm(false);
                  }
                }}
              >
                <Play size={13} /> {wakingRhythm ? '触发中...' : '立即模拟开启一轮（刷完回桌面休息）'}
              </button>
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', fontSize: '0.88rem' }}>
            <div className="info-box" style={{ flex: '1 1 200px', margin: 0 }}>
              <strong>今日发布配额</strong>：{rhythm.published_or_queued_today} / {rhythm.daily_publish_limit} 条
            </div>
            <div className="info-box" style={{ flex: '1 1 220px', margin: 0 }}>
              <strong>今日碎片打开</strong>：{rhythm.sessions_today} / {rhythm.daily_browse_sessions_limit} 轮（每次 {rhythm.browse_min_minutes}–{rhythm.browse_max_minutes} 分钟）
            </div>
            <div className="info-box" style={{ flex: '1 1 200px', margin: 0 }}>
              <strong>今日平均刷屏</strong>：{rhythm.avg_browse_minutes} 分钟（目标上限 ≤10 分钟）
            </div>
          </div>

          {rhythm.plans.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem', marginTop: '0.65rem' }}>
              {rhythm.plans.map((p) => (
                <div key={p.udid} className="badge" style={{ display: 'inline-flex', alignItems: 'center', gap: '0.4rem', padding: '0.35rem 0.65rem' }}>
                  <span>{devices.find((d) => d.udid === p.udid)?.alias || p.udid.slice(-6)}</span>
                  <strong>[{p.stage}]</strong>
                  <span>{p.note || '待机中'}</span>
                  {p.next_open_at && <span className="muted">下次 {new Date(p.next_open_at).toLocaleTimeString()}</span>}
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Task Records Table placed prominently first */}
      <section className="card">
        <div className="toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.85rem' }}>
          <div>
            <h2 style={{ margin: 0, fontSize: '1.02rem' }}>API 推送与发布任务记录 ({tasks.length})</h2>
            <div className="muted">所有外部调用 <code>/api/publish</code> 推送的图文及后台手动任务均在此实时记录，可查看详情、图片与重跑</div>
          </div>
          <div className="toolbar">
            <select aria-label="按来源筛选" value={sourceFilter} onChange={(e) => setSourceFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部来源</option>
              <option value="api">外部 API 推送</option>
              <option value="upload">表单上传</option>
              <option value="ui">后台手动创建</option>
            </select>
            <select aria-label="按状态筛选" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部状态</option>
              <option value="queued">排队中</option>
              <option value="running">执行中</option>
              <option value="completed">已完成</option>
              <option value="paused_captcha">风控暂停</option>
              <option value="failed">失败</option>
              <option value="cancelled">已取消</option>
            </select>
            <select aria-label="按平台筛选" value={platformFilter} onChange={(e) => setPlatformFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部平台</option>
              <option value="xiaohongshu">小红书</option>
              <option value="youtube">YouTube Shorts</option>
            </select>
            <select aria-label="按设备筛选" value={udidFilter} onChange={(e) => setUdidFilter(e.target.value)} style={{ minBlockSize: '36px', borderRadius: '8px', border: '1px solid var(--border)', paddingInline: '0.55rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
              <option value="">全部设备</option>
              {devices.map((d) => (
                <option key={d.udid} value={d.udid}>{d.alias || d.name}</option>
              ))}
            </select>
            <button type="button" className="btn btn-sm" onClick={() => void loadTasks()}>
              <RefreshCw size={14} /> 刷新
            </button>
          </div>
        </div>

        <div className="info-box toolbar" style={{ justifyContent: 'space-between', marginBlockEnd: '0.85rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.7rem', flexWrap: 'wrap' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
              <input
                type="checkbox"
                checked={settings?.recent_publish_browse_enabled ?? true}
                onChange={async (e) => {
                  if (onSaveSettings) {
                    await onSaveSettings({ recent_publish_browse_enabled: e.target.checked });
                    await loadTasks();
                  }
                }}
              />
              最近 {settings?.recent_publish_window_minutes ?? 10} 分钟内发布内容自动模拟正常用户点击浏览
            </label>
            <span className="muted">
              （每篇目标 {settings?.recent_publish_browse_target ?? 2} 次 · 停留 {settings?.recent_publish_min_stay_sec ?? 6}~{settings?.recent_publish_max_stay_sec ?? 18}s · 滑图+下滑正文评论，纯浏览不点赞）
            </span>
          </div>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={async () => {
              const res = await apiFetch<{ message: string }>('/api/publish/browse-recent', { method: 'POST' });
              notify(res.message);
              await loadTasks();
            }}
          >
            <Play size={13} /> 立即巡检并模拟浏览
          </button>
        </div>

        <div className="table-wrapper" tabIndex={0} role="region" aria-label="发布任务记录表">
          <table>
            <thead>
              <tr>
                <th>任务 / 来源</th>
                <th>首图预览</th>
                <th>推送笔记内容</th>
                <th>目标设备 / 模式</th>
                <th>状态与进度</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {tasks.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted" style={{ textAlign: 'center', padding: '1.8rem' }}>
                    暂无发布任务记录，外部向 <code>POST /api/publish</code> 推流后将自动显示在这里
                  </td>
                </tr>
              ) : (
                tasks.map((t) => (
                  <tr key={t.id}>
                    <td data-label="任务">
                      <strong>#{t.id}</strong>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.25rem', marginBlockStart: '0.2rem' }}>
                        <span
                          className={`status-pill ${t.target_platform === 'youtube' ? 'paused_captcha' : ''}`}
                          style={{ fontSize: '0.7rem' }}
                        >
                          {PLATFORM_LABEL[t.target_platform || 'xiaohongshu'] || '小红书'}
                        </span>
                        <span className={`status-pill ${t.source === 'api' ? 'online' : ''}`} style={{ fontSize: '0.7rem' }}>
                          {SOURCE_LABEL[t.source] || t.source}
                        </span>
                      </div>
                      <div className="muted" style={{ fontSize: '0.75rem', marginBlockStart: '0.2rem' }}>
                        {new Date(t.created_at).toLocaleString('zh-CN', { hour12: false })}
                      </div>
                    </td>
                    <td data-label="首图">
                      {t.media_type === 'video' || (t.media_urls?.[0] && isVideoUrl(t.media_urls[0])) ? (
                        <div style={{ position: 'relative', inlineSize: '52px', blockSize: '68px', cursor: 'pointer' }} onClick={() => setInspectTask(t)}>
                          {t.cover_url ? (
                            <img
                              src={t.cover_url}
                              alt={t.title}
                              style={{ inlineSize: '52px', blockSize: '68px', objectFit: 'cover', borderRadius: '8px', border: '1px solid var(--border)', display: 'block' }}
                            />
                          ) : (
                            <video
                              src={t.media_urls[0]}
                              muted
                              playsInline
                              preload="metadata"
                              style={{ inlineSize: '52px', blockSize: '68px', objectFit: 'cover', borderRadius: '8px', border: '1px solid var(--border)', display: 'block' }}
                            />
                          )}
                          <span style={{ position: 'absolute', insetBlockEnd: '3px', insetInlineStart: '3px', background: 'rgba(15,23,42,0.78)', color: '#fff', fontSize: '0.62rem', padding: '1px 4px', borderRadius: '4px' }}>
                            视频
                          </span>
                        </div>
                      ) : t.media_urls?.[0] ? (
                        <img
                          src={t.media_urls[0]}
                          alt={t.title}
                          style={{ inlineSize: '52px', blockSize: '68px', objectFit: 'cover', borderRadius: '8px', border: '1px solid var(--border)', cursor: 'pointer', display: 'block' }}
                          onClick={() => setInspectTask(t)}
                        />
                      ) : (
                        <span className="muted">{t.media_count} 项</span>
                      )}
                    </td>
                    <td data-label="笔记内容">
                      <strong>{t.title}</strong>
                      <div className="muted" style={{ maxInlineSize: '280px', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {t.content || '（无正文）'}
                      </div>
                      <div className="muted" style={{ fontSize: '0.75rem' }}>
                        {t.media_type === 'video' || (t.media_urls?.[0] && isVideoUrl(t.media_urls[0]))
                          ? '1 个视频'
                          : `${t.media_count} 张图`}{' '}
                        {t.tags.length > 0 ? `· ${t.tags.map((x) => `#${x}`).join(' ')}` : ''}
                      </div>
                    </td>
                    <td data-label="设备">
                      <div>{devices.find((d) => d.udid === t.device_udid)?.alias || t.device_udid.slice(0, 10)}</div>
                      <span className="muted">
                        {t.mode === 'draft' ? '存草稿' : '直接发布'}
                        {t.target_platform === 'youtube' && t.mode !== 'draft'
                          ? ` · ${VISIBILITY_LABEL[t.youtube_visibility || 'public'] || '公开'}`
                          : ''}
                      </span>
                    </td>
                    <td data-label="状态">
                      <span
                        className={`status-pill ${t.status === 'completed'
                            ? 'running'
                            : t.status === 'running'
                              ? 'online'
                              : t.status === 'failed' || t.status === 'paused_captcha'
                                ? 'paused_captcha'
                                : ''
                          }`}
                      >
                        {STATUS_LABEL[t.status] || t.status}
                      </span>
                      <div className="muted" style={{ marginBlockStart: '0.25rem' }}>
                        {t.error_message || t.progress_message}
                      </div>
                      {t.status === 'queued' && t.scheduled_at && (
                        <div className="muted" style={{ fontSize: '0.75rem', marginBlockStart: '0.15rem', color: 'var(--accent)' }}>
                          {t.golden_slot_name ? `${t.golden_slot_name} · ` : '计划时段：'}
                          {new Date(t.scheduled_at).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })}
                          {t.window_expires_at ? `（最晚 ${new Date(t.window_expires_at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })} 前发）` : '（未到点暂不发）'}
                          {(t.reschedule_count ?? 0) > 0 ? ` · 已顺延/重抽 ${t.reschedule_count} 次` : ''}
                        </div>
                      )}
                      {t.mode === 'publish' && t.target_platform !== 'youtube' && (
                        <div className="toolbar" style={{ marginBlockStart: '0.25rem', gap: '0.35rem' }}>
                          {t.within_recent_window && (
                            <span className="status-pill online" style={{ fontSize: '0.72rem' }}>
                              {settings?.recent_publish_window_minutes ?? 10}分钟内新发
                            </span>
                          )}
                          <span className="muted" style={{ fontSize: '0.75rem' }}>
                            已模拟浏览 {t.browse_count ?? 0} 次
                          </span>
                        </div>
                      )}
                    </td>
                    <td data-label="操作">
                      <div className="toolbar">
                        <button type="button" className="btn btn-sm" onClick={() => setInspectTask(t)}>
                          <Eye size={13} /> 详情
                        </button>
                        {t.status === 'completed' && t.mode === 'publish' && t.target_platform !== 'youtube' && (
                          <button
                            type="button"
                            className="btn btn-sm"
                            title="立即派在线手机像正常用户一样打开并浏览这篇笔记"
                            onClick={async () => {
                              try {
                                const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${t.id}/browse`, { method: 'POST' });
                                notify(res.message);
                                await loadTasks();
                              } catch (err: unknown) {
                                notify(err instanceof Error ? err.message : '发起模拟浏览失败');
                              }
                            }}
                          >
                            <Play size={13} /> 模拟浏览
                          </button>
                        )}
                        {t.status === 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm"
                            style={{ borderColor: 'var(--danger, #e11d48)', color: 'var(--danger, #e11d48)' }}
                            title="若任务长时间卡在执行中，可强制中止重置"
                            onClick={async () => {
                              const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${t.id}/force-fail`, { method: 'POST' });
                              notify(res.message);
                              await loadTasks();
                            }}
                          >
                            <XCircle size={13} /> 中止重置
                          </button>
                        )}
                        {t.status !== 'running' && (t.scheduled_at || t.status === 'failed' || t.status === 'cancelled' || t.status === 'paused_captcha') && (
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            title="忽略黄金时段等待，非宵禁期 2 秒内立即在真机执行"
                            onClick={async () => {
                              const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${t.id}/run-now`, { method: 'POST' });
                              notify(res.message);
                              await loadTasks();
                            }}
                          >
                            <Play size={13} /> 立即执行
                          </button>
                        )}
                        {t.status !== 'running' && t.mode === 'publish' && (
                          <button
                            type="button"
                            className="btn btn-sm"
                            title="在有效黄金时间段内重新随机摇号发帖时刻"
                            onClick={async () => {
                              const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${t.id}/reschedule-golden`, { method: 'POST' });
                              notify(res.message);
                              await loadTasks();
                            }}
                          >
                            <RefreshCw size={13} /> 重抽时刻
                          </button>
                        )}
                        {t.status === 'queued' ? (
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={async () => {
                              await apiFetch(`/api/publish/tasks/${t.id}/cancel`, { method: 'POST' });
                              notify('已取消任务');
                              await loadTasks();
                            }}
                          >
                            <XCircle size={13} /> 取消
                          </button>
                        ) : t.status !== 'running' ? (
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={async () => {
                              await apiFetch(`/api/publish/tasks/${t.id}/retry`, { method: 'POST' });
                              notify('已重新加入执行队列');
                              await loadTasks();
                            }}
                          >
                            <RotateCcw size={13} /> 重跑
                          </button>
                        ) : null}
                        {t.status !== 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm"
                            title="删除该记录"
                            onClick={async () => {
                              await apiFetch(`/api/publish/tasks/${t.id}`, { method: 'DELETE' });
                              if (inspectTask?.id === t.id) setInspectTask(null);
                              notify('已删除记录');
                              await loadTasks();
                            }}
                          >
                            <Trash2 size={13} />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        {browseLogs.length > 0 && (
          <div style={{ marginBlockStart: '1rem' }}>
            <h3 style={{ margin: '0 0 0.5rem', fontSize: '0.92rem' }}>最近模拟正常用户点击浏览流水（最近 {browseLogs.length} 条）</h3>
            <div className="table-wrapper" tabIndex={0} role="region" aria-label="模拟浏览记录表">
              <table>
                <thead>
                  <tr>
                    <th>时间</th>
                    <th>笔记标题</th>
                    <th>执行浏览设备</th>
                    <th>入口 / 行为指标</th>
                    <th>状态</th>
                  </tr>
                </thead>
                <tbody>
                  {browseLogs.slice(0, 10).map((lg) => (
                    <tr key={lg.id}>
                      <td data-label="时间" className="muted">{new Date(lg.created_at).toLocaleString('zh-CN', { hour12: false })}</td>
                      <td data-label="笔记标题">#{lg.publish_task_id} · {lg.note_title}</td>
                      <td data-label="设备">{devices.find((d) => d.udid === lg.viewer_udid)?.alias || lg.viewer_udid.slice(0, 10)}</td>
                      <td data-label="行为">
                        <span className="muted">
                          {lg.entry_path === 'profile' ? '主页进入' : '搜索点击'} · 停留 {lg.dwell_seconds}s · 翻图 {lg.image_swipes} 次 · 下滑 {lg.content_scrolls} 次
                        </span>
                      </td>
                      <td data-label="状态">
                        <span className={`status-pill ${lg.status === 'completed' ? 'running' : lg.status === 'paused_captcha' ? 'paused_captcha' : ''}`}>
                          {lg.status === 'completed' ? '已完成' : lg.status === 'not_found' ? '未找到卡片' : lg.status === 'paused_captcha' ? '风控暂停' : '失败'}
                        </span>
                        {lg.detail && <div className="muted" style={{ fontSize: '0.75rem' }}>{lg.detail}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </section>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))', gap: '1rem', alignItems: 'start' }}>
        <form className="card" onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          <h2 style={{ margin: 0, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
            <UploadCloud size={18} color="var(--accent)" /> 后台手动提交发布任务
          </h2>

          <div className="form-grid">
            <div className="field">
              <label htmlFor="pub-platform">目标发布平台</label>
              <select
                id="pub-platform"
                value={targetPlatform}
                onChange={(e) => {
                  const next = e.target.value as 'xiaohongshu' | 'youtube';
                  setTargetPlatform(next);
                  setSelectedFiles([]);
                  if (fileInputRef.current) fileInputRef.current.value = '';
                }}
              >
                <option value="xiaohongshu">小红书（图文 / 视频笔记）</option>
                <option value="youtube">YouTube Shorts（竖屏短视频）</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="pub-dev">目标发布设备</label>
              <select id="pub-dev" value={deviceUdid} onChange={(e) => setDeviceUdid(e.target.value)}>
                <option value="">自动选择第一台在线就绪设备</option>
                {devices.map((d) => (
                  <option key={d.udid} value={d.udid}>
                    [{d.platform === 'android' ? 'Android' : 'iOS'}] {d.alias || d.name} (
                    {d.status === 'offline' ? '离线' : d.wda_ready ? '就绪' : '待连接'})
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="pub-mode">发布方式</label>
              <select id="pub-mode" value={mode} onChange={(e) => setMode(e.target.value as 'publish' | 'draft')}>
                <option value="publish">{isYouTube ? '直接上传 Shorts' : '直接点击发布笔记'}</option>
                <option value="draft">{isYouTube ? '保存到 YouTube 草稿' : '自动填好后存草稿箱'}</option>
              </select>
            </div>
            {isYouTube && (
              <div className="field">
                <label htmlFor="pub-yt-vis">YouTube 可见性</label>
                <select
                  id="pub-yt-vis"
                  value={youtubeVisibility}
                  onChange={(e) => setYoutubeVisibility(e.target.value as 'public' | 'unlisted' | 'private')}
                >
                  <option value="public">公开 (Public)</option>
                  <option value="unlisted">不公开列出 (Unlisted)</option>
                  <option value="private">私享 (Private)</option>
                </select>
              </div>
            )}
          </div>

          <div className="field">
            <label htmlFor="pub-title">
              {isYouTube ? 'YouTube Shorts 标题（与 #标签 合计 ≤100 字符）' : '笔记标题（小红书建议 20 字以内）'}
            </label>
            <input
              id="pub-title"
              required
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder={isYouTube ? '例如：Autumn Trench Coat AI Lookbook' : '例如：秋日美拉德风衣 AI 穿搭'}
            />
          </div>

          <div className="field">
            <label htmlFor="pub-content">{isYouTube ? '补充说明（可选，标题与标签后仍有余量时自动拼接）' : '笔记正文'}</label>
            <textarea
              id="pub-content"
              value={content}
              onChange={(e) => setContent(e.target.value)}
              placeholder={isYouTube ? '可选简短补充文案...' : '写点穿搭心得或显瘦细节...'}
            />
          </div>

          <div className="field">
            <label htmlFor="pub-tags">
              {isYouTube ? 'Shorts 话题标签（逗号分隔，自动拼为 #tag，建议带 Shorts）' : '话题标签（逗号分隔，自动拼在正文末尾）'}
            </label>
            <input id="pub-tags" value={tags} onChange={(e) => setTags(e.target.value)} />
          </div>

          <div className="field">
            <label htmlFor="pub-files">
              {isYouTube
                ? '方式 A：选择本地短视频文件（1 个 MP4/MOV/M4V/WebM）'
                : '方式 A：选择本地图片（1~9 张）或视频文件（1 个 MP4/MOV/M4V/WebM）'}
            </label>
            <input
              ref={fileInputRef}
              id="pub-files"
              type="file"
              accept={
                isYouTube
                  ? 'video/mp4,video/quicktime,video/x-m4v,video/webm,.mp4,.mov,.m4v,.mkv,.webm'
                  : 'image/*,video/mp4,video/quicktime,video/x-m4v,video/webm,.mp4,.mov,.m4v,.mkv,.webm'
              }
              multiple={!isYouTube}
              onChange={(e) => setSelectedFiles(Array.from(e.target.files || []))}
            />
            {selectedFiles.length > 0 && (
              <span className="muted">
                {selectedFiles.some(isVideoFile)
                  ? `已选视频：${selectedFiles[0].name}（${(selectedFiles[0].size / 1024 / 1024).toFixed(1)} MB）`
                  : `已选 ${selectedFiles.length} 张本地图片`}
              </span>
            )}
          </div>

          <div className="field">
            <label htmlFor="pub-paths">
              {isYouTube ? '方式 B：或填写 Mac 本地视频路径或 HTTP URL' : '方式 B：或填写 Mac 本地图片/视频路径或 HTTP URL（每行一个）'}
            </label>
            <textarea
              id="pub-paths"
              value={imagePathsText}
              onChange={(e) => setImagePathsText(e.target.value)}
              placeholder={
                isYouTube
                  ? '/Users/hermanzhang/Movies/short.mp4\nhttps://example.com/short.mp4'
                  : '/Users/hermanzhang/Movies/outfit.mp4\n/Users/hermanzhang/Pictures/look1.jpg\nhttps://example.com/look2.jpg'
              }
            />
          </div>

          {!isYouTube && (
            <div className="info-box" style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
              <strong>联动评论值守（可选）：发布后自动绑定单品回复模板</strong>
              <div className="field">
                <label htmlFor="pub-kws">单品关键词</label>
                <input id="pub-kws" value={itemKeywords} onChange={(e) => setItemKeywords(e.target.value)} />
              </div>
              <div className="field">
                <label htmlFor="pub-reply">粉丝问链接时自动回复</label>
                <input id="pub-reply" value={replyTemplate} onChange={(e) => setReplyTemplate(e.target.value)} />
              </div>
            </div>
          )}

          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input type="checkbox" checked={markAiContent} onChange={(e) => setMarkAiContent(e.target.checked)} />
            {isYouTube
              ? '自动勾选 YouTube「已修改的内容 / Altered content」AI 声明（并自动设为非面向儿童）'
              : '自动勾选小红书「AI 生成内容」自主声明（AI穿搭必选）'}
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input type="checkbox" checked={autoResume} onChange={(e) => setAutoResume(e.target.checked)} />
            发布完成后自动恢复该设备的评论无人值守
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input type="checkbox" checked={respectGoldenWindow} onChange={(e) => setRespectGoldenWindow(e.target.checked)} />
            遵循每日 {rhythm?.daily_publish_limit ?? 2} 条黄金时段随机发布（{rhythm?.golden_slots.map((s) => `${s.start}–${s.end}`).join(' / ') || '06:15–06:50 / 12:05–13:15 / 18:45–20:30'}，取消勾选则非宵禁时立即执行）
          </label>

          <button type="submit" className="btn btn-primary" disabled={submitting}>
            <Send size={15} /> {submitting ? '正在提交...' : '提交发布任务'}
          </button>
        </form>

        <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
            <h2 style={{ margin: 0, fontSize: '1rem' }}>外部传参接口说明 (REST API)</h2>
            <div className="toolbar">
              <a className="btn btn-sm btn-primary" href="/api-docs" target="_blank" rel="noreferrer" style={{ textDecoration: 'none' }}>
                中文 API 文档
              </a>
              <a className="btn btn-sm" href="/docs" target="_blank" rel="noreferrer" style={{ textDecoration: 'none' }}>
                Swagger 在线调试
              </a>
            </div>
          </div>
          <p className="muted" style={{ margin: 0 }}>
            外部 AI 出图/视频脚本、n8n、Coze 或 Dify 可直接向 <code>POST http://127.0.0.1:8765/api/publish</code> 传入 JSON 参数（支持图片或 MP4/MOV 视频的 URL、本地路径、Base64；视频也可用 <code>videos</code> 字段），推送成功后会立刻出现在上方「API 推送与发布任务记录」中。
          </p>
          <pre
            style={{
              margin: 0,
              padding: '0.85rem',
              borderRadius: '10px',
              background: '#141720',
              color: '#e5e7eb',
              fontSize: '0.78rem',
              overflow: 'auto',
            }}
          >
            <code>{curlSnippet}</code>
          </pre>
          <div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={async () => {
                await navigator.clipboard.writeText(curlSnippet);
                notify('已复制 curl 调用命令');
              }}
            >
              <Copy size={14} /> 复制 curl 示例
            </button>
          </div>
        </section>
      </div>

      <dialog
        ref={detailDialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="publish-detail-title"
        onClose={() => setInspectTask(null)}
      >
        {currentInspect && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem', minInlineSize: 'min(86vw, 640px)' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.6rem' }}>
              <h1 id="publish-detail-title" style={{ margin: 0, fontSize: '1.08rem' }}>
                任务 #{currentInspect.id} · {currentInspect.title}
              </h1>
              <button type="button" className="btn btn-sm" onClick={() => setInspectTask(null)}>
                关闭
              </button>
            </div>

            <div className="toolbar">
              <span className={`status-pill ${currentInspect.target_platform === 'youtube' ? 'paused_captcha' : ''}`}>
                平台：{PLATFORM_LABEL[currentInspect.target_platform || 'xiaohongshu'] || '小红书'}
              </span>
              {currentInspect.target_platform === 'youtube' && (
                <span className="status-pill">
                  可见性：{VISIBILITY_LABEL[currentInspect.youtube_visibility || 'public'] || '公开'}
                </span>
              )}
              <span className={`status-pill ${currentInspect.source === 'api' ? 'online' : ''}`}>
                来源：{SOURCE_LABEL[currentInspect.source] || currentInspect.source}
              </span>
              <span className="status-pill">
                方式：{currentInspect.mode === 'draft' ? '存草稿' : '直接发布'}
              </span>
              <span className="status-pill">
                AI 声明：{currentInspect.mark_ai_content ? '已自动勾选' : '未开启'}
              </span>
              <span className={`status-pill ${currentInspect.status === 'completed' ? 'running' : currentInspect.status === 'failed' || currentInspect.status === 'paused_captcha' ? 'paused_captcha' : ''}`}>
                状态：{STATUS_LABEL[currentInspect.status] || currentInspect.status}
              </span>
            </div>

            {currentInspect.media_urls && currentInspect.media_urls.length > 0 && (
              <div>
                <div className="muted" style={{ marginBlockEnd: '0.4rem' }}>
                  {currentInspect.media_type === 'video' || isVideoUrl(currentInspect.media_urls[0])
                    ? '推送视频预览：'
                    : `推送图片（${currentInspect.media_urls.length} 张，第 1 张为封面）：`}
                </div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem' }}>
                  {currentInspect.media_urls.map((url, idx) =>
                    currentInspect.media_type === 'video' || isVideoUrl(url) ? (
                      <video
                        key={idx}
                        src={url}
                        poster={currentInspect.cover_url || undefined}
                        controls
                        playsInline
                        style={{ maxInlineSize: '260px', maxBlockSize: '340px', borderRadius: '10px', border: '1px solid var(--border)', display: 'block' }}
                      />
                    ) : (
                      <a key={idx} href={url} target="_blank" rel="noreferrer">
                        <img
                          src={url}
                          alt={`图 ${idx + 1}`}
                          style={{ inlineSize: '92px', blockSize: '122px', objectFit: 'cover', borderRadius: '10px', border: '1px solid var(--border)', display: 'block' }}
                        />
                      </a>
                    ),
                  )}
                </div>
              </div>
            )}

            <div className="info-box" style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }}>
              <div><strong>正文与话题标签（可直接编辑补充标签）</strong></div>
              <div className="field">
                <label htmlFor="det-title">标题</label>
                <input id="det-title" value={editTitle} onChange={(e) => setEditTitle(e.target.value)} disabled={currentInspect.status === 'running'} />
              </div>
              <div className="field">
                <label htmlFor="det-content">正文内容（支持直接写 #标签）</label>
                <textarea id="det-content" value={editContent} onChange={(e) => setEditContent(e.target.value)} disabled={currentInspect.status === 'running'} />
              </div>
              <div className="field">
                <label htmlFor="det-tags">话题标签（逗号分隔，自动去重转成小红书 #话题）</label>
                <input id="det-tags" value={editTags} onChange={(e) => setEditTags(e.target.value)} placeholder="AI穿搭, 显瘦搭配, 粉色大衣" disabled={currentInspect.status === 'running'} />
              </div>
              {currentInspect.status !== 'running' && (
                <div className="toolbar">
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={async () => {
                      const tagList = editTags
                        .replace(/，/g, ',')
                        .split(',')
                        .map((s) => s.trim().replace(/^#+/, ''))
                        .filter(Boolean);
                      await apiFetch(`/api/publish/tasks/${currentInspect.id}`, {
                        method: 'PATCH',
                        body: JSON.stringify({ title: editTitle, content: editContent, tags: tagList }),
                      });
                      notify('已保存任务内容与标签修改');
                      await loadTasks();
                    }}
                  >
                    保存修改
                  </button>
                </div>
              )}
            </div>

            {(currentInspect.item_keywords || currentInspect.reply_template) && (
              <div className="info-box">
                <div><strong>联动自动回复配置（发帖后自动写入单品库）</strong></div>
                <div className="muted" style={{ marginBlockStart: '0.25rem' }}>单品关键词：{currentInspect.item_keywords || '—'}</div>
                <div className="muted">评论自动回复：{currentInspect.reply_template || '—'}</div>
                {currentInspect.dm_guide_text && <div className="muted">私信引导语：{currentInspect.dm_guide_text}</div>}
              </div>
            )}

            <div className="info-box">
              <div><strong>执行日志与时间线</strong></div>
              <div className="muted">目标设备：{devices.find((d) => d.udid === currentInspect.device_udid)?.alias || currentInspect.device_udid}</div>
              <div className="muted">创建时间：{new Date(currentInspect.created_at).toLocaleString('zh-CN', { hour12: false })}</div>
              {currentInspect.scheduled_at && (
                <div className="muted">计划定时：{new Date(currentInspect.scheduled_at).toLocaleString('zh-CN', { hour12: false })}</div>
              )}
              {currentInspect.completed_at && (
                <div className="muted">结束时间：{new Date(currentInspect.completed_at).toLocaleString('zh-CN', { hour12: false })}</div>
              )}
              <div style={{ marginBlockStart: '0.3rem', color: currentInspect.error_message ? 'var(--danger)' : 'inherit' }}>
                {currentInspect.error_message || currentInspect.progress_message}
              </div>
            </div>

            {currentInspect.mode === 'publish' && (
              <div className="info-box">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem' }}>
                  <strong>模拟正常用户浏览记录（累计 {currentInspect.browse_count ?? 0} 次）</strong>
                  {currentInspect.status === 'completed' && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={async () => {
                        const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${currentInspect.id}/browse`, { method: 'POST' });
                        notify(res.message);
                        await loadTasks();
                      }}
                    >
                      <Play size={13} /> 立即模拟浏览一次
                    </button>
                  )}
                </div>
                {browseLogs.filter((lg) => lg.publish_task_id === currentInspect.id).length === 0 ? (
                  <div className="muted" style={{ marginBlockStart: '0.3rem' }}>
                    暂无浏览记录（发布完成并在 {settings?.recent_publish_window_minutes ?? 10} 分钟窗口内将自动排队浏览）
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', marginBlockStart: '0.4rem' }}>
                    {browseLogs
                      .filter((lg) => lg.publish_task_id === currentInspect.id)
                      .map((lg) => (
                        <div key={lg.id} className="muted" style={{ fontSize: '0.8rem' }}>
                          {new Date(lg.created_at).toLocaleTimeString('zh-CN', { hour12: false })} ·{' '}
                          {devices.find((d) => d.udid === lg.viewer_udid)?.alias || lg.viewer_udid.slice(0, 10)} · {lg.detail}
                        </div>
                      ))}
                  </div>
                )}
              </div>
            )}

            <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
              {currentInspect.status === 'running' && (
                <button
                  type="button"
                  className="btn"
                  style={{ borderColor: 'var(--danger, #e11d48)', color: 'var(--danger, #e11d48)' }}
                  onClick={async () => {
                    const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${currentInspect.id}/force-fail`, { method: 'POST' });
                    notify(res.message);
                    await loadTasks();
                  }}
                >
                  <XCircle size={14} /> 中止重置卡死任务
                </button>
              )}
              {currentInspect.status !== 'running' && (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={async () => {
                    const res = await apiFetch<{ message: string }>(`/api/publish/tasks/${currentInspect.id}/run-now`, { method: 'POST' });
                    notify(res.message);
                    await loadTasks();
                  }}
                >
                  <Play size={14} /> 立即执行发布
                </button>
              )}
              {currentInspect.status !== 'running' && currentInspect.status !== 'queued' && (
                <button
                  type="button"
                  className="btn"
                  onClick={async () => {
                    await apiFetch(`/api/publish/tasks/${currentInspect.id}/retry`, { method: 'POST' });
                    notify('已重新加入执行队列');
                    await loadTasks();
                  }}
                >
                  <RotateCcw size={14} /> 按原排期重跑
                </button>
              )}
              <button type="button" className="btn" onClick={() => setInspectTask(null)}>
                关闭
              </button>
            </div>
          </div>
        )}
      </dialog>
    </div>
  );
};
