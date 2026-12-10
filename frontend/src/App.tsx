import React, { useCallback, useEffect, useState } from 'react';
import {
  Compass,
  FileText,
  MessageCircle,
  MonitorSmartphone,
  Moon,
  Send,
  Settings,
  Sliders,
  Smartphone,
  Sun,
} from 'lucide-react';
import { apiFetch } from './api';
import { BrowseRulesTab } from './components/BrowseRulesTab';
import { DevicesTab } from './components/DevicesTab';
import { InteractionsTab } from './components/InteractionsTab';
import { LogsTab } from './components/LogsTab';
import { PublishTab } from './components/PublishTab';
import { RulesTab } from './components/RulesTab';
import { ScreenWallTab } from './components/ScreenWallTab';
import { SettingsTab } from './components/SettingsTab';
import { AppSettings, DeviceItem, SystemStatus } from './types';

type MenuKey = 'wall' | 'interactions' | 'publish' | 'browse_rules' | 'rules' | 'devices' | 'settings' | 'logs';

export function App() {
  const [menu, setMenu] = useState<MenuKey>('wall');
  const [devices, setDevices] = useState<DeviceItem[]>([]);
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [settings, setSettings] = useState<AppSettings | null>(null);
  const [toast, setToast] = useState('');
  const [theme, setTheme] = useState<'auto' | 'light' | 'dark'>('auto');

  const notify = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(''), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    if (theme === 'auto') {
      document.documentElement.removeAttribute('data-theme');
    } else {
      document.documentElement.setAttribute('data-theme', theme);
    }
  }, [theme]);

  const refreshAll = useCallback(async () => {
    try {
      const [devs, sys, st] = await Promise.all([
        apiFetch<DeviceItem[]>('/api/devices'),
        apiFetch<SystemStatus>('/api/system/status'),
        apiFetch<AppSettings>('/api/settings'),
      ]);
      setDevices(devs);
      setStatus(sys);
      setSettings(st);
    } catch {
      // Ignore transient startup polling errors
    }
  }, []);

  useEffect(() => {
    void refreshAll();
    const timer = setInterval(() => void refreshAll(), 5000);
    return () => clearInterval(timer);
  }, [refreshAll]);

  useEffect(() => {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${window.location.host}/api/ws/events`);
    ws.onmessage = () => {
      void refreshAll();
    };
    return () => ws.close();
  }, [refreshAll]);

  const handleSaveSettings = async (patch: Partial<AppSettings>) => {
    const res = await apiFetch<{ message: string }>('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify(patch),
    });
    notify(res.message || '配置已保存');
    await refreshAll();
  };

  return (
    <div className="app-shell">
      <aside className="sidebar" aria-label="主导航">
        <div className="brand">
          <div className="brand-mark">红</div>
          <div>
            <p className="brand-title">XHS 双端群控中控台</p>
            <p className="brand-sub">iOS & Android 自动互动值守</p>
          </div>
        </div>

        <nav className="nav-list">
          <button type="button" className="nav-btn" aria-current={menu === 'wall' ? 'page' : undefined} onClick={() => setMenu('wall')}>
            <MonitorSmartphone size={17} />
            <span>群控屏幕墙</span>
            {(status?.alert_count ?? 0) > 0 && <span className="nav-badge">{status?.alert_count}</span>}
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'interactions' ? 'page' : undefined} onClick={() => setMenu('interactions')}>
            <MessageCircle size={17} />
            <span>笔记互动与回复</span>
            {(status?.pending_interactions_count ?? 0) > 0 && <span className="nav-badge">{status?.pending_interactions_count}</span>}
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'publish' ? 'page' : undefined} onClick={() => setMenu('publish')}>
            <Send size={17} />
            <span>自动化发布 & API</span>
            {(status?.publish_active_count ?? 0) > 0 && <span className="nav-badge">{status?.publish_active_count}</span>}
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'browse_rules' ? 'page' : undefined} onClick={() => setMenu('browse_rules')}>
            <Compass size={17} />
            <span>模拟浏览规则</span>
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'rules' ? 'page' : undefined} onClick={() => setMenu('rules')}>
            <Sliders size={17} />
            <span>话术与链接库</span>
            {(status?.pending_notes_count ?? 0) > 0 && <span className="nav-badge">{status?.pending_notes_count}</span>}
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'devices' ? 'page' : undefined} onClick={() => setMenu('devices')}>
            <Smartphone size={17} />
            <span>设备与人设</span>
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'settings' ? 'page' : undefined} onClick={() => setMenu('settings')}>
            <Settings size={17} />
            <span>风控与 API 配置</span>
          </button>
          <button type="button" className="nav-btn" aria-current={menu === 'logs' ? 'page' : undefined} onClick={() => setMenu('logs')}>
            <FileText size={17} />
            <span>回复日志与待办</span>
            {(status?.needs_human_count ?? 0) > 0 && <span className="nav-badge">{status?.needs_human_count}</span>}
          </button>
        </nav>

        <div className="info-box" style={{ marginBlockStart: 'auto', fontSize: '0.78rem' }}>
          <div><strong>合规风控边界</strong></div>
          <div className="muted" style={{ marginTop: '0.25rem' }}>
            遇到滑块或人机验证弹窗时系统自动熔断停机，请在屏幕墙手动操作通过后恢复。
          </div>
        </div>
      </aside>

      <div className="main-area">
        <header className="topbar">
          <div>
            <strong style={{ fontSize: '1.02rem' }}>
              {menu === 'wall' && '多设备实时屏幕墙'}
              {menu === 'interactions' && '笔记互动评论与回复总览'}
              {menu === 'publish' && '自动化发布任务与外部 API 接口'}
              {menu === 'browse_rules' && '模拟真人浏览点击 · 搜索与内容类型规则设定'}
              {menu === 'rules' && 'AI 穿搭话术、单品链接与洗稿规则'}
              {menu === 'devices' && 'USB 真机连接向导与设备人设管理'}
              {menu === 'settings' && '安全风控阈值、Webhook 告警与模型配置'}
              {menu === 'logs' && '自动互动流水记录与待人工接管列表'}
            </strong>
          </div>
          <div className="toolbar">
            <a className="btn btn-sm" href="/api-docs" target="_blank" rel="noreferrer" style={{ textDecoration: 'none' }}>
              API 接口文档
            </a>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))}
              title="切换浅色/深色主题"
            >
              {theme === 'dark' ? <Sun size={14} /> : <Moon size={14} />}
              {theme === 'dark' ? '浅色模式' : '深色模式'}
            </button>
          </div>
        </header>

        <main className="page-content">
          {menu === 'wall' && (
            <ScreenWallTab devices={devices} status={status} onRefresh={refreshAll} notify={notify} />
          )}
          {menu === 'interactions' && (
            <InteractionsTab devices={devices} notify={notify} onChanged={refreshAll} />
          )}
          {menu === 'publish' && (
            <PublishTab devices={devices} settings={settings} onSaveSettings={handleSaveSettings} notify={notify} />
          )}
          {menu === 'browse_rules' && (
            <BrowseRulesTab devices={devices} notify={notify} onChanged={refreshAll} />
          )}
          {menu === 'rules' && settings && (
            <RulesTab settings={settings} onSaveSettings={handleSaveSettings} notify={notify} onCountsChanged={refreshAll} />
          )}
          {menu === 'devices' && (
            <DevicesTab devices={devices} status={status} onRefresh={refreshAll} notify={notify} />
          )}
          {menu === 'settings' && settings && (
            <SettingsTab settings={settings} onSaveSettings={handleSaveSettings} notify={notify} />
          )}
          {menu === 'logs' && <LogsTab devices={devices} />}
        </main>
      </div>

      {toast && (
        <div className="toast-banner" role="status" aria-live="polite">
          {toast}
        </div>
      )}
    </div>
  );
}
export default App;
