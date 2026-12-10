import React, { useRef, useState } from 'react';
import { CheckCircle2, Edit3, RefreshCw, XCircle } from 'lucide-react';
import { apiFetch } from '../api';
import { useDialogLightDismiss } from '../hooks';
import { DeviceItem, SystemStatus } from '../types';

interface Props {
  devices: DeviceItem[];
  status: SystemStatus | null;
  onRefresh: () => void;
  notify: (msg: string) => void;
}

export const DevicesTab: React.FC<Props> = ({ devices, status, onRefresh, notify }) => {
  const [editing, setEditing] = useState<DeviceItem | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  useDialogLightDismiss(dialogRef);

  const openEditor = (dev: DeviceItem) => {
    setEditing({ ...dev });
    setTimeout(() => dialogRef.current?.showModal(), 0);
  };

  const closeEditor = () => {
    dialogRef.current?.close();
    setEditing(null);
  };

  const diag = status?.diagnostics;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      <section className="card">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.6rem' }}>
          <div>
            <h2 style={{ margin: 0, fontSize: '1rem' }}>iOS / Android 真机接入与环境部署检查</h2>
            <p className="muted" style={{ margin: '0.25rem 0 0' }}>
              插上数据线即可同时自动发现 iPhone（WDA 独立端口池）与 Android（开启「USB 调试」后经 ADB / uiautomator2 直连）。
            </p>
          </div>
          <button
            type="button"
            className="btn"
            onClick={async () => {
              const res = await apiFetch<{ message: string }>('/api/devices/scan', { method: 'POST' });
              notify(res.message);
              onRefresh();
            }}
          >
            <RefreshCw size={15} /> 重新扫描 USB
          </button>
        </div>

        <div className="kpi-grid" style={{ marginBlockStart: '0.9rem' }}>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.xcode_installed ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--danger)" />}
            <span>Xcode 环境：{diag?.xcode_installed ? '已安装' : '未检测到'}</span>
          </div>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.ocr_ready ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--danger)" />}
            <span>Apple Vision OCR：{diag?.ocr_ready ? '就绪' : '未编译'}</span>
          </div>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.wda_cloned ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--warn)" />}
            <span>WDA 源码：{diag?.wda_cloned ? '已下载' : '待执行 setup_wda.sh'}</span>
          </div>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.has_signing_identity ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--warn)" />}
            <span>Apple 签名证书：{diag?.has_signing_identity ? '已就绪' : '需在 Xcode 登录 Apple ID'}</span>
          </div>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.adb_installed ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--warn)" />}
            <span>Android ADB：{diag?.adb_installed ? '已就绪' : '未安装 (brew install android-platform-tools)'}</span>
          </div>
          <div className="info-box" style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            {diag?.uiautomator2_installed ? <CheckCircle2 size={18} color="var(--ok)" /> : <XCircle size={18} color="var(--warn)" />}
            <span>Android uiautomator2：{diag?.uiautomator2_installed ? '已就绪' : '未安装（将使用 ADB 降级）'}</span>
          </div>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem' }}>设备资产与独立人设绑定</h2>
        <div className="table-wrapper" tabIndex={0} role="region" aria-label="设备管理表格">
          <table>
            <thead>
              <tr>
                <th>设备备注 / 账号</th>
                <th>系统 / 通道</th>
                <th>端口映射</th>
                <th>值守范围</th>
                <th>工作时段</th>
                <th>开发者模式</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {devices.map((d) => {
                const isAndroid = d.platform === 'android';
                return (
                <tr key={d.udid}>
                  <td data-label="设备备注">
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', flexWrap: 'wrap' }}>
                      <strong>{d.alias || d.name}</strong>
                      <span
                        className={`status-pill ${isAndroid ? 'running' : ''}`}
                        style={{ fontSize: '0.68rem', padding: '0.08rem 0.42rem' }}
                      >
                        {isAndroid ? 'Android' : 'iOS'}
                      </span>
                    </div>
                    <div className="muted">小红书：{d.xhs_account || '未填写'} · 分组：{d.group_name}</div>
                    <div className="muted" style={{ fontSize: '0.72rem' }}>{d.udid}</div>
                  </td>
                  <td data-label="系统">
                    {isAndroid ? (d.ios_version || 'Android') : `iOS ${d.ios_version}`}
                    <div className="muted">{d.connection_type.toUpperCase()}</div>
                  </td>
                  <td data-label="端口">
                    {isAndroid
                      ? d.connection_type === 'virtual'
                        ? 'Android 模拟通道'
                        : 'ADB 通道直连'
                      : `WDA:${d.wda_port} / MJPEG:${d.mjpeg_port}`}
                  </td>
                  <td data-label="值守范围">
                    {d.worker_mode === 'both' ? '评论+私信' : d.worker_mode === 'comments' ? '仅评论区' : '仅私信'}
                    <div className="muted">{d.reply_depth === 'top_only' ? '仅一级评论' : '含楼中楼'} · {d.auto_like ? '赞评论' : '不点赞'}</div>
                  </td>
                  <td data-label="工作时段">
                    {d.active_start} ~ {d.active_end}
                  </td>
                  <td data-label="开发者模式">
                    {isAndroid ? (
                      d.status === 'offline' ? (
                        <span className="status-pill offline">离线</span>
                      ) : (
                        <span className={`status-pill ${d.wda_ready ? 'running' : 'paused_captcha'}`}>
                          {d.wda_ready ? 'ADB 已授权' : '待授权 USB 调试'}
                        </span>
                      )
                    ) : d.developer_mode ? (
                      <span className="status-pill running">已开启</span>
                    ) : (
                      <span className="status-pill paused_captcha">未开启</span>
                    )}
                  </td>
                  <td data-label="操作">
                    <button type="button" className="btn btn-sm" onClick={() => openEditor(d)}>
                      <Edit3 size={13} /> 编辑配置
                    </button>
                  </td>
                </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <dialog ref={dialogRef} {...({ closedby: 'any' } as Record<string, string>)} aria-labelledby="edit-device-title" onClose={() => setEditing(null)}>
        {editing && (
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              await apiFetch(`/api/devices/${editing.udid}`, {
                method: 'PATCH',
                body: JSON.stringify({
                  alias: editing.alias,
                  xhs_account: editing.xhs_account,
                  group_name: editing.group_name,
                  worker_mode: editing.worker_mode,
                  reply_depth: editing.reply_depth,
                  auto_like: editing.auto_like,
                  active_start: editing.active_start,
                  active_end: editing.active_end,
                  persona_prompt: editing.persona_prompt,
                }),
              });
              notify('设备配置已更新');
              closeEditor();
              onRefresh();
            }}
            style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem', minInlineSize: 'min(85vw, 520px)' }}
          >
            <h1 id="edit-device-title" style={{ margin: 0, fontSize: '1.08rem' }}>编辑设备配置 ({editing.name})</h1>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="dev-alias">设备备注名</label>
                <input id="dev-alias" value={editing.alias} onChange={(e) => setEditing({ ...editing, alias: e.target.value })} />
              </div>
              <div className="field">
                <label htmlFor="dev-xhs">绑定小红书账号名</label>
                <input id="dev-xhs" value={editing.xhs_account} onChange={(e) => setEditing({ ...editing, xhs_account: e.target.value })} />
              </div>
              <div className="field">
                <label htmlFor="dev-group">设备分组</label>
                <input id="dev-group" value={editing.group_name} onChange={(e) => setEditing({ ...editing, group_name: e.target.value })} />
              </div>
              <div className="field">
                <label htmlFor="dev-mode">自动值守通道</label>
                <select id="dev-mode" value={editing.worker_mode} onChange={(e) => setEditing({ ...editing, worker_mode: e.target.value as DeviceItem['worker_mode'] })}>
                  <option value="both">评论区 + 私信同时值守</option>
                  <option value="comments">仅值守评论区</option>
                  <option value="dm">仅值守私信</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="dev-depth">评论回复深度</label>
                <select id="dev-depth" value={editing.reply_depth} onChange={(e) => setEditing({ ...editing, reply_depth: e.target.value as DeviceItem['reply_depth'] })}>
                  <option value="top_only">仅回复一级评论（推荐）</option>
                  <option value="all">含楼中楼追问一并回复</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="dev-start">每日开工时间</label>
                <input id="dev-start" type="time" value={editing.active_start} onChange={(e) => setEditing({ ...editing, active_start: e.target.value })} />
              </div>
              <div className="field">
                <label htmlFor="dev-end">每日收工休眠时间</label>
                <input id="dev-end" type="time" value={editing.active_end} onChange={(e) => setEditing({ ...editing, active_end: e.target.value })} />
              </div>
            </div>

            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.4rem' }}>
              <input type="checkbox" checked={editing.auto_like} onChange={(e) => setEditing({ ...editing, auto_like: e.target.checked })} />
              回复评论前先点赞对方评论（提升账号互动权重）
            </label>

            <div className="field">
              <label htmlFor="dev-persona">该设备专属 AI 人设 Prompt（仅在启用 AI 时生效）</label>
              <textarea id="dev-persona" value={editing.persona_prompt} onChange={(e) => setEditing({ ...editing, persona_prompt: e.target.value })} />
            </div>

            <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
              <button type="button" className="btn" onClick={closeEditor}>取消</button>
              <button type="submit" className="btn btn-primary">保存设置</button>
            </div>
          </form>
        )}
      </dialog>
    </div>
  );
};
