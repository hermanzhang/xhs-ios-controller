import React, { useEffect, useState } from 'react';
import { Download, RefreshCw } from 'lucide-react';
import { apiFetch } from '../api';
import { DeviceItem, RepliedLog } from '../types';

interface Props {
  devices: DeviceItem[];
}

export const LogsTab: React.FC<Props> = ({ devices }) => {
  const [logs, setLogs] = useState<RepliedLog[]>([]);
  const [statusFilter, setStatusFilter] = useState('');
  const [channelFilter, setChannelFilter] = useState('');
  const [udidFilter, setUdidFilter] = useState('');

  const loadLogs = async () => {
    const params = new URLSearchParams();
    if (statusFilter) params.set('status', statusFilter);
    if (channelFilter) params.set('channel', channelFilter);
    if (udidFilter) params.set('udid', udidFilter);
    const data = await apiFetch<RepliedLog[]>(`/api/logs?${params.toString()}`);
    setLogs(data);
  };

  useEffect(() => {
    void loadLogs();
  }, [statusFilter, channelFilter, udidFilter]);

  return (
    <section className="card" style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem' }}>
      <div className="toolbar" style={{ justifyContent: 'space-between' }}>
        <div className="toolbar">
          <select aria-label="按状态筛选" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} style={{ minBlockSize: '38px', borderRadius: '9px', border: '1px solid var(--border)', paddingInline: '0.6rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
            <option value="">全部状态</option>
            <option value="sent">已自动发送</option>
            <option value="needs_human">待人工处理 / 高意向</option>
            <option value="paused_captcha">触发风控暂停</option>
            <option value="skipped">规则静默跳过</option>
          </select>
          <select aria-label="按渠道筛选" value={channelFilter} onChange={(e) => setChannelFilter(e.target.value)} style={{ minBlockSize: '38px', borderRadius: '9px', border: '1px solid var(--border)', paddingInline: '0.6rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
            <option value="">全部渠道</option>
            <option value="comment">评论区</option>
            <option value="dm">私信</option>
          </select>
          <select aria-label="按设备筛选" value={udidFilter} onChange={(e) => setUdidFilter(e.target.value)} style={{ minBlockSize: '38px', borderRadius: '9px', border: '1px solid var(--border)', paddingInline: '0.6rem', background: 'var(--bg-page)', color: 'var(--text-main)' }}>
            <option value="">全部设备</option>
            {devices.map((d) => (
              <option key={d.udid} value={d.udid}>{d.alias || d.name}</option>
            ))}
          </select>
          <button type="button" className="btn" onClick={() => void loadLogs()}>
            <RefreshCw size={15} /> 刷新
          </button>
        </div>

        <a className="btn" href="/api/logs/export.csv" download="xhs_reply_logs.csv" style={{ textDecoration: 'none' }}>
          <Download size={15} /> 导出 CSV
        </a>
      </div>

      <div className="table-wrapper" tabIndex={0} role="region" aria-label="互动流水日志">
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>设备 / 渠道</th>
              <th>笔记与粉丝留言</th>
              <th>意图 / 来源</th>
              <th>自动回复内容</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            {logs.length === 0 ? (
              <tr>
                <td colSpan={6} className="muted" style={{ textAlign: 'center', padding: '2rem' }}>
                  暂无互动日志
                </td>
              </tr>
            ) : (
              logs.map((row) => (
                <tr key={row.id}>
                  <td data-label="时间" className="muted">
                    {new Date(row.created_at).toLocaleString('zh-CN', { hour12: false })}
                  </td>
                  <td data-label="设备">
                    <div>{devices.find((d) => d.udid === row.device_udid)?.alias || row.device_udid.slice(0, 8)}</div>
                    <span className="status-pill">{row.channel === 'dm' ? '私信' : '评论'}</span>
                  </td>
                  <td data-label="粉丝留言">
                    <div className="muted">{row.note_title}</div>
                    <strong>{row.user_name}：</strong>
                    {row.comment_text}
                  </td>
                  <td data-label="意图">
                    <div>{row.intent_type}</div>
                    <span className="muted">{row.match_source}</span>
                  </td>
                  <td data-label="回复内容">{row.reply_text || '—'}</td>
                  <td data-label="状态">
                    <span className={`status-pill ${row.status === 'sent' ? 'running' : row.status === 'paused_captcha' || row.status === 'needs_human' ? 'paused_captcha' : ''}`}>
                      {row.status === 'sent'
                        ? '已发送'
                        : row.status === 'needs_human'
                          ? '待人工'
                          : row.status === 'paused_captcha'
                            ? '风控暂停'
                            : '跳过'}
                    </span>
                    {row.screenshot_path && (
                      <div style={{ marginTop: '0.35rem' }}>
                        <a href={row.screenshot_path} target="_blank" rel="noreferrer" style={{ fontSize: '0.78rem' }}>
                          查看现场截图
                        </a>
                      </div>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
};
