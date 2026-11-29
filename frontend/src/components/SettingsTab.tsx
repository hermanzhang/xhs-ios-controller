import React, { useEffect, useRef, useState } from 'react';
import { Bell, Bot, Save, ShieldCheck } from 'lucide-react';
import { apiFetch } from '../api';
import { AppSettings } from '../types';

interface ModelPreset {
  id: string;
  group: string;
  label: string;
  baseUrl: string;
  model: string;
  vision: boolean;
}

const MODEL_PRESETS: ModelPreset[] = [
  { id: 'openai-6.2-sol', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-6.2 Sol（均衡高智 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-6.2-sol', vision: true },
  { id: 'openai-6.2-astra', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-6.2 Astra（旗舰推理 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-6.2-astra', vision: true },
  { id: 'openai-6.1-terra', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-6.1 Terra（日常多模态 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-6.1-terra', vision: true },
  { id: 'openai-6-luna', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-6 Luna（极速高性价比 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-6-luna', vision: true },
  { id: 'openai-5', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-5', baseUrl: 'https://api.openai.com/v1', model: 'gpt-5', vision: true },
  { id: 'openai-5-mini', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-5 mini', baseUrl: 'https://api.openai.com/v1', model: 'gpt-5-mini', vision: true },
  { id: 'openai-4o-mini', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-4o mini（经典轻量 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-4o-mini', vision: true },
  { id: 'openai-4o', group: 'OpenAI (GPT)', label: 'OpenAI · GPT-4o（经典多模态 · 支持看图）', baseUrl: 'https://api.openai.com/v1', model: 'gpt-4o', vision: true },

  { id: 'gemini-4-hydrogen', group: 'Google Gemini', label: 'Gemini · 4 Hydrogen（日常工作流 · 支持看图）', baseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai', model: 'gemini-4-hydrogen', vision: true },
  { id: 'gemini-4-neon', group: 'Google Gemini', label: 'Gemini · 4 Neon（高速高能效 · 支持看图）', baseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai', model: 'gemini-4-neon', vision: true },
  { id: 'gemini-4-carbon', group: 'Google Gemini', label: 'Gemini · 4 Carbon（旗舰推理 · 支持看图）', baseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai', model: 'gemini-4-carbon', vision: true },
  { id: 'gemini-2.5-flash', group: 'Google Gemini', label: 'Gemini · 2.5 Flash（经典高速 · 支持看图）', baseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai', model: 'gemini-2.5-flash', vision: true },

  { id: 'deepseek-flash', group: 'DeepSeek', label: 'DeepSeek · deepseek-flash (V4.1 Flash · 支持看图)', baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-flash', vision: true },
  { id: 'deepseek-v4-pro', group: 'DeepSeek', label: 'DeepSeek · deepseek-v4-pro (V4 Pro 推理)', baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-v4-pro', vision: false },
  { id: 'deepseek-chat', group: 'DeepSeek', label: 'DeepSeek · deepseek-chat (经典V3)', baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-chat', vision: false },
  { id: 'deepseek-reasoner', group: 'DeepSeek', label: 'DeepSeek · deepseek-reasoner (R1)', baseUrl: 'https://api.deepseek.com/v1', model: 'deepseek-reasoner', vision: false },

  { id: 'qwen-plus', group: '阿里云通义千问', label: '通义千问 · qwen-plus（中文推荐）', baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', vision: false },
  { id: 'qwen-max', group: '阿里云通义千问', label: '通义千问 · qwen-max（旗舰文案）', baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-max', vision: false },
  { id: 'qwen-vl-plus', group: '阿里云通义千问', label: '通义千问 · qwen-vl-plus（支持穿搭看图）', baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-vl-plus', vision: true },

  { id: 'kimi-8k', group: '月之暗面 Kimi', label: 'Kimi · moonshot-v1-8k', baseUrl: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', vision: false },
  { id: 'kimi-latest', group: '月之暗面 Kimi', label: 'Kimi · kimi-latest', baseUrl: 'https://api.moonshot.cn/v1', model: 'kimi-latest', vision: false },

  { id: 'zhipu-flash', group: '智谱 GLM', label: '智谱 · glm-4-flash（免费/极速）', baseUrl: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash', vision: false },
  { id: 'zhipu-plus', group: '智谱 GLM', label: '智谱 · glm-4-plus', baseUrl: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-plus', vision: false },

  { id: 'doubao-ark', group: '字节火山方舟 (豆包)', label: '火山方舟 · 豆包（需将模型名改为 ep-接入点ID）', baseUrl: 'https://ark.cn-beijing.volces.com/api/v3', model: 'ep-请替换为你的接入点ID', vision: true },

  { id: 'openrouter-gpt62', group: 'OpenRouter 聚合 (Claude/GPT)', label: 'OpenRouter · GPT-6.2 Sol（支持看图）', baseUrl: 'https://openrouter.ai/api/v1', model: 'openai/gpt-6.2-sol', vision: true },
  { id: 'openrouter-claude', group: 'OpenRouter 聚合 (Claude/GPT)', label: 'OpenRouter · Claude Sonnet 5.5（支持看图）', baseUrl: 'https://openrouter.ai/api/v1', model: 'anthropic/claude-sonnet-5-5', vision: true },
  { id: 'openrouter-claude-haiku', group: 'OpenRouter 聚合 (Claude/GPT)', label: 'OpenRouter · Claude Haiku 5.5（高性价比）', baseUrl: 'https://openrouter.ai/api/v1', model: 'anthropic/claude-haiku-5-5', vision: true },

  { id: 'ollama-qwen', group: '本地模型 (Ollama)', label: '本地 Ollama · qwen2.5:7b', baseUrl: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b', vision: false },
  { id: 'ollama-llama', group: '本地模型 (Ollama)', label: '本地 Ollama · llama3.2', baseUrl: 'http://127.0.0.1:11434/v1', model: 'llama3.2', vision: false },
];

const PRESET_GROUPS = Array.from(new Set(MODEL_PRESETS.map((p) => p.group)));

interface Props {
  settings: AppSettings;
  onSaveSettings: (patch: Partial<AppSettings>) => Promise<void>;
  notify: (msg: string) => void;
}

export const SettingsTab: React.FC<Props> = ({ settings, onSaveSettings, notify }) => {
  const [form, setForm] = useState<AppSettings>(settings);
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);
  const [apiKeyInput, setApiKeyInput] = useState('');
  const [testingAi, setTestingAi] = useState(false);
  const [sampleComment, setSampleComment] = useState('姐妹这件美拉德风衣好好看，求链接！');
  const [aiTestResult, setAiTestResult] = useState<{ ok: boolean; message: string } | null>(null);

  const patchForm = (patch: Partial<AppSettings>) => {
    dirtyRef.current = true;
    setDirty(true);
    setForm((prev) => ({ ...prev, ...patch }));
  };

  useEffect(() => {
    if (!dirtyRef.current) {
      setForm(settings);
    } else {
      setForm((prev) => ({
        ...prev,
        has_api_key: settings.has_api_key,
        ai_api_key_masked: settings.ai_api_key_masked,
      }));
    }
  }, [settings]);

  const runAiTest = async (withSample: boolean) => {
    setTestingAi(true);
    setAiTestResult(null);
    try {
      const res = await apiFetch<{ ok: boolean; message: string }>('/api/tools/test-ai', {
        method: 'POST',
        body: JSON.stringify({
          ai_base_url: form.ai_base_url,
          ai_api_key: apiKeyInput,
          ai_model: form.ai_model,
          ai_system_prompt: form.ai_system_prompt,
          sample_comment: withSample ? sampleComment : '',
        }),
      });
      setAiTestResult(res);
      notify(res.message);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '测试请求异常';
      setAiTestResult({ ok: false, message: msg });
      notify(msg);
    } finally {
      setTestingAi(false);
    }
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    const payload: Record<string, unknown> = {
      hourly_limit: Number(form.hourly_limit),
      daily_limit: Number(form.daily_limit),
      min_delay_sec: Number(form.min_delay_sec),
      max_delay_sec: Number(form.max_delay_sec),
      single_user_per_note_limit: Number(form.single_user_per_note_limit),
      praise_like_only_pct: Number(form.praise_like_only_pct ?? 60),
      reply_dedup_similarity_pct: Number(form.reply_dedup_similarity_pct ?? 70),
      risk_cooldown_minutes: Number(form.risk_cooldown_minutes ?? 120),
      comment_detail_entry_pct: Number(form.comment_detail_entry_pct ?? 35),
      public_comment_block_offplatform: form.public_comment_block_offplatform ?? true,
      high_intent_keywords: form.high_intent_keywords,
      webhook_url: form.webhook_url,
      webhook_enabled: form.webhook_enabled,
      ai_enabled: form.ai_enabled,
      ai_base_url: form.ai_base_url,
      ai_model: form.ai_model,
      ai_system_prompt: form.ai_system_prompt,
      ai_use_vision: form.ai_use_vision,
      recent_publish_browse_enabled: form.recent_publish_browse_enabled,
      recent_publish_window_minutes: Number(form.recent_publish_window_minutes),
      recent_publish_browse_target: Number(form.recent_publish_browse_target),
      recent_publish_min_stay_sec: Number(form.recent_publish_min_stay_sec),
      recent_publish_max_stay_sec: Number(form.recent_publish_max_stay_sec),
      daily_rhythm_enabled: form.daily_rhythm_enabled,
      curfew_start: form.curfew_start,
      curfew_end: form.curfew_end,
      daily_publish_limit: Number(form.daily_publish_limit),
      golden_slot_1_enabled: form.golden_slot_1_enabled ?? true,
      golden_slot_1_start: form.golden_slot_1_start,
      golden_slot_1_end: form.golden_slot_1_end,
      golden_slot_1_weight: Number(form.golden_slot_1_weight ?? 35),
      golden_slot_2_enabled: form.golden_slot_2_enabled ?? true,
      golden_slot_2_start: form.golden_slot_2_start,
      golden_slot_2_end: form.golden_slot_2_end,
      golden_slot_2_weight: Number(form.golden_slot_2_weight ?? 45),
      golden_slot_3_enabled: form.golden_slot_3_enabled ?? true,
      golden_slot_3_start: form.golden_slot_3_start || '06:15',
      golden_slot_3_end: form.golden_slot_3_end || '06:50',
      golden_slot_3_weight: Number(form.golden_slot_3_weight ?? 20),
      golden_slot_3_allow_curfew_wake: form.golden_slot_3_allow_curfew_wake ?? true,
      golden_slot_pick_mode: form.golden_slot_pick_mode || 'weighted_random',
      golden_in_window_random: form.golden_in_window_random ?? true,
      golden_strict_window_guard: form.golden_strict_window_guard ?? true,
      publish_min_gap_minutes: Number(form.publish_min_gap_minutes ?? 90),
      publish_pre_lock_minutes: Number(form.publish_pre_lock_minutes ?? 8),
      browse_min_minutes: Number(form.browse_min_minutes),
      browse_max_minutes: Number(form.browse_max_minutes),
      daily_browse_sessions_limit: Number(form.daily_browse_sessions_limit),
      rest_min_minutes: Number(form.rest_min_minutes),
      rest_max_minutes: Number(form.rest_max_minutes),
      publish_hold_for_golden_window: form.publish_hold_for_golden_window,
      cold_exit_probability_pct: Number(form.cold_exit_probability_pct ?? 25),
      weekend_offset_minutes: Number(form.weekend_offset_minutes ?? 45),
      fragment_reply_in_rhythm: form.fragment_reply_in_rhythm ?? true,
      multi_device_stagger_minutes: Number(form.multi_device_stagger_minutes ?? 20),
      humanize_typing_enabled: form.humanize_typing_enabled ?? true,
      publish_media_perturb_enabled: form.publish_media_perturb_enabled ?? true,
      publish_media_dedup_enabled: form.publish_media_dedup_enabled ?? true,
      publish_precheck_enabled: form.publish_precheck_enabled ?? true,
      publish_pre_warmup_enabled: form.publish_pre_warmup_enabled ?? true,
      publish_shuffle_tags: form.publish_shuffle_tags ?? true,
    };
    if (apiKeyInput.trim()) {
      payload.ai_api_key = apiKeyInput.trim();
    }
    dirtyRef.current = false;
    setDirty(false);
    await onSaveSettings(payload as Partial<AppSettings>);
    setApiKeyInput('');
  };

  return (
    <form onSubmit={handleSave} style={{ display: 'flex', flexDirection: 'column', gap: '1rem' }}>
      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
          <ShieldCheck size={18} color="var(--accent)" /> 防风控与拟人化频控保护
        </h2>
        <div className="form-grid">
          <div className="field">
            <label htmlFor="s-hourly">单台设备每小时回复上限</label>
            <input id="s-hourly" type="number" min={1} max={200} value={form.hourly_limit} onChange={(e) => patchForm({ hourly_limit: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-daily">单台设备每日回复上限</label>
            <input id="s-daily" type="number" min={1} max={1000} value={form.daily_limit} onChange={(e) => patchForm({ daily_limit: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-mindelay">每次回复最小随机间隔 (秒)</label>
            <input id="s-mindelay" type="number" min={5} max={600} value={form.min_delay_sec} onChange={(e) => patchForm({ min_delay_sec: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-maxdelay">每次回复最大随机间隔 (秒)</label>
            <input id="s-maxdelay" type="number" min={5} max={1200} value={form.max_delay_sec} onChange={(e) => patchForm({ max_delay_sec: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-user-limit">同一粉丝单笔记最多自动回几次</label>
            <input id="s-user-limit" type="number" min={1} max={20} value={form.single_user_per_note_limit} onChange={(e) => patchForm({ single_user_per_note_limit: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-praise-like">纯夸赞仅点赞不回复概率 (%)</label>
            <input id="s-praise-like" type="number" min={0} max={100} value={form.praise_like_only_pct ?? 60} onChange={(e) => patchForm({ praise_like_only_pct: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-dedup-sim">近期 20 条防复读查重阈值 (%)</label>
            <input id="s-dedup-sim" type="number" min={40} max={95} value={form.reply_dedup_similarity_pct ?? 70} onChange={(e) => patchForm({ reply_dedup_similarity_pct: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-risk-cool">遇频控/敏感提示自动静默时长 (分钟)</label>
            <input id="s-risk-cool" type="number" min={10} max={480} value={form.risk_cooldown_minutes ?? 120} onChange={(e) => patchForm({ risk_cooldown_minutes: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-detail-pct">进原笔记读正文后再回复比例 (%)</label>
            <input id="s-detail-pct" type="number" min={0} max={100} value={form.comment_detail_entry_pct ?? 35} onChange={(e) => patchForm({ comment_detail_entry_pct: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="s-high-intent">高意向词 (命中则转待人工并告警)</label>
            <input id="s-high-intent" value={form.high_intent_keywords} onChange={(e) => patchForm({ high_intent_keywords: e.target.value })} />
          </div>
        </div>
        <div style={{ marginTop: '0.7rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.public_comment_block_offplatform ?? true}
              onChange={(e) => patchForm({ public_comment_block_offplatform: e.target.checked })}
            />
            公域评论严禁引流词/谐音保护（命中微信/vx/绿泡泡/某宝/二维码/滴滴我等自动拦截转待人工，绝不硬发评论区）
          </label>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem' }}>
          最近发布内容 · 模拟正常用户点击浏览策略
        </h2>
        <div className="toolbar" style={{ marginBlockEnd: '0.75rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.recent_publish_browse_enabled}
              onChange={(e) => patchForm({ recent_publish_browse_enabled: e.target.checked })}
            />
            自动浏览最近发布成功的新笔记（纯浏览：打开笔记、停留看图、下滑看正文评论区后返回，不自动点赞）
          </label>
        </div>
        <div className="form-grid">
          <div className="field">
            <label htmlFor="s-browse-win">仅统计最近几分钟内发布的笔记</label>
            <input
              id="s-browse-win"
              type="number"
              min={1}
              max={120}
              value={form.recent_publish_window_minutes}
              onChange={(e) => patchForm({ recent_publish_window_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-browse-target">每篇新笔记目标模拟浏览次数</label>
            <input
              id="s-browse-target"
              type="number"
              min={1}
              max={20}
              value={form.recent_publish_browse_target}
              onChange={(e) => patchForm({ recent_publish_browse_target: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-browse-min">单次浏览最短停留秒数</label>
            <input
              id="s-browse-min"
              type="number"
              min={1}
              max={60}
              value={form.recent_publish_min_stay_sec}
              onChange={(e) => patchForm({ recent_publish_min_stay_sec: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-browse-max">单次浏览最长停留秒数</label>
            <input
              id="s-browse-max"
              type="number"
              min={2}
              max={120}
              value={form.recent_publish_max_stay_sec}
              onChange={(e) => patchForm({ recent_publish_max_stay_sec: Number(e.target.value) })}
            />
          </div>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem' }}>
          全天拟人作息（0点–10点禁用 · 均值≤10分钟）&amp; 每日2条黄金发布调度
        </h2>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem', marginBlockEnd: '0.8rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.daily_rhythm_enabled ?? true}
              onChange={(e) => patchForm({ daily_rhythm_enabled: e.target.checked })}
            />
            启用全天拟人作息：宵禁期彻底不开小红书（自动退回手机桌面），10点后不规律碎片刷且平均单次不超过 10 分钟
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_hold_for_golden_window ?? true}
              onChange={(e) => patchForm({ publish_hold_for_golden_window: e.target.checked })}
            />
            未指定定时时间的发布自动排入每日黄金窗口（按权重随机抽档、先发后刷，避免固定打点）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input
              type="checkbox"
              checked={form.golden_in_window_random ?? true}
              onChange={(e) => patchForm({ golden_in_window_random: e.target.checked })}
            />
            黄金时段内提交时在剩余有效窗口内继续随机取点（防一开档或现场提交立刻扎堆）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input
              type="checkbox"
              checked={form.golden_strict_window_guard ?? true}
              onChange={(e) => patchForm({ golden_strict_window_guard: e.target.checked })}
            />
            严格过窗顺延守卫（断线/休眠错过原黄金窗后禁止在冷时段补发，自动摇号顺延至下一黄金窗）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input
              type="checkbox"
              checked={form.golden_slot_3_allow_curfew_wake ?? true}
              onChange={(e) => patchForm({ golden_slot_3_allow_curfew_wake: e.target.checked })}
            />
            允许早班晨发档（默认 06:15–06:50）在宵禁期特许唤醒完成发帖及发后留存后继续休眠至 10:00
          </label>
        </div>
        <div className="form-grid">
          <div className="field">
            <label htmlFor="s-curfew-start">夜间禁用开始时间</label>
            <input
              id="s-curfew-start"
              type="time"
              value={form.curfew_start || '00:00'}
              onChange={(e) => patchForm({ curfew_start: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-curfew-end">夜间禁用结束时间</label>
            <input
              id="s-curfew-end"
              type="time"
              value={form.curfew_end || '10:00'}
              onChange={(e) => patchForm({ curfew_end: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-daily-pub-limit">每日定时发布上限 (条/天)</label>
            <input
              id="s-daily-pub-limit"
              type="number"
              min={1}
              max={10}
              value={form.daily_publish_limit ?? 2}
              onChange={(e) => patchForm({ daily_publish_limit: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-golden-pick-mode">黄金档挑选方式</label>
            <select
              id="s-golden-pick-mode"
              value={form.golden_slot_pick_mode || 'weighted_random'}
              onChange={(e) => patchForm({ golden_slot_pick_mode: e.target.value as 'weighted_random' | 'chronological' })}
            >
              <option value="weighted_random">按流量权重随机抽档（推荐·防周期特征）</option>
              <option value="chronological">按时间先后顺序依次排档</option>
            </select>
          </div>
          <div className="field">
            <label htmlFor="s-browse-limit">每日最多碎片打开次数 (次/天)</label>
            <input
              id="s-browse-limit"
              type="number"
              min={1}
              max={20}
              value={form.daily_browse_sessions_limit ?? 5}
              onChange={(e) => patchForm({ daily_browse_sessions_limit: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-pub-min-gap">同机发帖最小安全间隔 (分钟)</label>
            <input
              id="s-pub-min-gap"
              type="number"
              min={0}
              max={360}
              value={form.publish_min_gap_minutes ?? 90}
              onChange={(e) => patchForm({ publish_min_gap_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-pub-prelock">发前作息锁窗缓冲 (分钟)</label>
            <input
              id="s-pub-prelock"
              type="number"
              min={1}
              max={60}
              value={form.publish_pre_lock_minutes ?? 8}
              onChange={(e) => patchForm({ publish_pre_lock_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g3-enabled">早班晨发档启用 &amp; 权重</label>
            <div style={{ display: 'flex', gap: '0.45rem', alignItems: 'center' }}>
              <input
                id="s-g3-enabled"
                type="checkbox"
                checked={form.golden_slot_3_enabled ?? true}
                onChange={(e) => patchForm({ golden_slot_3_enabled: e.target.checked })}
              />
              <input
                aria-label="早班档权重"
                type="number"
                min={1}
                max={500}
                value={form.golden_slot_3_weight ?? 20}
                onChange={(e) => patchForm({ golden_slot_3_weight: Number(e.target.value) })}
              />
            </div>
          </div>
          <div className="field">
            <label htmlFor="s-g3-start">早班晨发开始（6点半档）</label>
            <input
              id="s-g3-start"
              type="time"
              value={form.golden_slot_3_start || '06:15'}
              onChange={(e) => patchForm({ golden_slot_3_start: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g3-end">早班晨发结束</label>
            <input
              id="s-g3-end"
              type="time"
              value={form.golden_slot_3_end || '06:50'}
              onChange={(e) => patchForm({ golden_slot_3_end: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g1-enabled">午休高峰档启用 &amp; 权重</label>
            <div style={{ display: 'flex', gap: '0.45rem', alignItems: 'center' }}>
              <input
                id="s-g1-enabled"
                type="checkbox"
                checked={form.golden_slot_1_enabled ?? true}
                onChange={(e) => patchForm({ golden_slot_1_enabled: e.target.checked })}
              />
              <input
                aria-label="午休档权重"
                type="number"
                min={1}
                max={500}
                value={form.golden_slot_1_weight ?? 35}
                onChange={(e) => patchForm({ golden_slot_1_weight: Number(e.target.value) })}
              />
            </div>
          </div>
          <div className="field">
            <label htmlFor="s-g1-start">午休黄金时段开始</label>
            <input
              id="s-g1-start"
              type="time"
              value={form.golden_slot_1_start || '12:05'}
              onChange={(e) => patchForm({ golden_slot_1_start: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g1-end">午休黄金时段结束</label>
            <input
              id="s-g1-end"
              type="time"
              value={form.golden_slot_1_end || '13:15'}
              onChange={(e) => patchForm({ golden_slot_1_end: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g2-enabled">晚间流量档启用 &amp; 权重</label>
            <div style={{ display: 'flex', gap: '0.45rem', alignItems: 'center' }}>
              <input
                id="s-g2-enabled"
                type="checkbox"
                checked={form.golden_slot_2_enabled ?? true}
                onChange={(e) => patchForm({ golden_slot_2_enabled: e.target.checked })}
              />
              <input
                aria-label="晚间档权重"
                type="number"
                min={1}
                max={500}
                value={form.golden_slot_2_weight ?? 45}
                onChange={(e) => patchForm({ golden_slot_2_weight: Number(e.target.value) })}
              />
            </div>
          </div>
          <div className="field">
            <label htmlFor="s-g2-start">晚间黄金时段开始</label>
            <input
              id="s-g2-start"
              type="time"
              value={form.golden_slot_2_start || '18:45'}
              onChange={(e) => patchForm({ golden_slot_2_start: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-g2-end">晚间黄金时段结束</label>
            <input
              id="s-g2-end"
              type="time"
              value={form.golden_slot_2_end || '20:30'}
              onChange={(e) => patchForm({ golden_slot_2_end: e.target.value })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-rhythm-bmin">单次碎片刷最短 (分钟)</label>
            <input
              id="s-rhythm-bmin"
              type="number"
              min={1}
              max={10}
              value={form.browse_min_minutes ?? 4}
              onChange={(e) => patchForm({ browse_min_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-rhythm-bmax">单次碎片刷最长 (分钟, ≤10)</label>
            <input
              id="s-rhythm-bmax"
              type="number"
              min={1}
              max={10}
              value={form.browse_max_minutes ?? 10}
              onChange={(e) => patchForm({ browse_max_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-rest-min">退回桌面最短休息 (分钟)</label>
            <input
              id="s-rest-min"
              type="number"
              min={10}
              max={360}
              value={form.rest_min_minutes ?? 45}
              onChange={(e) => patchForm({ rest_min_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-rest-max">退回桌面最长休息 (分钟)</label>
            <input
              id="s-rest-max"
              type="number"
              min={15}
              max={480}
              value={form.rest_max_minutes ?? 135}
              onChange={(e) => patchForm({ rest_max_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-cold-exit">日间休息冷关闭后台概率 (%)</label>
            <input
              id="s-cold-exit"
              type="number"
              min={0}
              max={100}
              value={form.cold_exit_probability_pct ?? 25}
              onChange={(e) => patchForm({ cold_exit_probability_pct: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-wknd-offset">周末早晨推迟开屏 (分钟)</label>
            <input
              id="s-wknd-offset"
              type="number"
              min={0}
              max={180}
              value={form.weekend_offset_minutes ?? 45}
              onChange={(e) => patchForm({ weekend_offset_minutes: Number(e.target.value) })}
            />
          </div>
          <div className="field">
            <label htmlFor="s-dev-stagger">多台手机开屏与发帖错峰间隔 (分钟)</label>
            <input
              id="s-dev-stagger"
              type="number"
              min={0}
              max={90}
              value={form.multi_device_stagger_minutes ?? 20}
              onChange={(e) => patchForm({ multi_device_stagger_minutes: Number(e.target.value) })}
            />
          </div>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '1rem', marginTop: '0.75rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.fragment_reply_in_rhythm ?? true}
              onChange={(e) => patchForm({ fragment_reply_in_rhythm: e.target.checked })}
            />
            刷屏结束前顺手处理 1~2 条未读评论/私信后回桌面（代替整天挂机消息页）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.humanize_typing_enabled ?? true}
              onChange={(e) => patchForm({ humanize_typing_enabled: e.target.checked })}
            />
            启用分段模拟击键（停用瞬间覆盖系统剪贴板、模拟打字间隔）
          </label>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem' }}>
          笔记发布防风控（图片去重微扰 · 违禁词预检 · 发前热身）
        </h2>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_media_perturb_enabled ?? true}
              onChange={(e) => patchForm({ publish_media_perturb_enabled: e.target.checked })}
            />
            图片自动去同质微扰（随机裁边 1~3px + ±1.5% 光影微调 + 随机 JPEG 编码质量，避免机生净图指纹雷同）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_media_dedup_enabled ?? true}
              onChange={(e) => patchForm({ publish_media_dedup_enabled: e.target.checked })}
            />
            图片感知哈希（dHash）去重拦截（30 天内高度相似图片自动拒绝发布，防止搬运/重复图扣分）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_precheck_enabled ?? true}
              onChange={(e) => patchForm({ publish_precheck_enabled: e.target.checked })}
            />
            发布标题/正文/标签违禁词与极限词预检（拦截微信/vx/绿泡泡/某宝/全网第一/根治等高敏词）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_pre_warmup_enabled ?? true}
              onChange={(e) => patchForm({ publish_pre_warmup_enabled: e.target.checked })}
            />
            发布前在首页自然热身浏览 1~2 屏后再点「+」创作（同时相册写入随机间隔并执行发后 OCR 结果校验）
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input
              type="checkbox"
              checked={form.publish_shuffle_tags ?? true}
              onChange={(e) => patchForm({ publish_shuffle_tags: e.target.checked })}
            />
            话题标签随机顺序微打散并限制单篇最多 8 个标签（保留首位核心话题）
          </label>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
          <Bell size={18} color="var(--warn)" /> 验证码熔断 & 高意向告警 Webhook
        </h2>
        <div className="form-grid">
          <div className="field" style={{ gridColumn: '1 / -1' }}>
            <label htmlFor="s-webhook">飞书 / 企业微信 / 钉钉机器人 Webhook URL（不填也会触发 Mac 系统桌面弹窗）</label>
            <input id="s-webhook" type="url" value={form.webhook_url} onChange={(e) => patchForm({ webhook_url: e.target.value })} placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." />
          </div>
        </div>
        <div className="toolbar" style={{ marginBlockStart: '0.75rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input type="checkbox" checked={form.webhook_enabled} onChange={(e) => patchForm({ webhook_enabled: e.target.checked })} />
            启用远程 Webhook 推送
          </label>
          <button
            type="button"
            className="btn btn-sm"
            onClick={async () => {
              const res = await apiFetch<{ ok: boolean; message: string }>('/api/tools/test-webhook', {
                method: 'POST',
                body: JSON.stringify({ webhook_url: form.webhook_url }),
              });
              notify(res.message);
            }}
          >
            发送测试告警
          </button>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
          <Bot size={18} color="var(--ok)" /> 大模型 API 配置（可选，不填可纯跑本地规则库）
        </h2>
        <div className="toolbar" style={{ marginBlockEnd: '0.85rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem', fontWeight: 600 }}>
            <input type="checkbox" checked={form.ai_enabled} onChange={(e) => patchForm({ ai_enabled: e.target.checked })} />
            启用大模型智能回复 / 兜底
          </label>
        </div>

        <div className="form-grid">
          <div className="field" style={{ gridColumn: '1 / -1' }}>
            <label htmlFor="s-ai-preset">快速选择主流大模型预设（选中自动填充接口地址与模型名，下方仍可微调）</label>
            <select
              id="s-ai-preset"
              value={
                MODEL_PRESETS.find(
                  (p) => p.baseUrl === form.ai_base_url.trim().replace(/\/+$/, '') && p.model === form.ai_model.trim(),
                )?.id || 'custom'
              }
              onChange={(e) => {
                const chosen = MODEL_PRESETS.find((p) => p.id === e.target.value);
                if (chosen) {
                  patchForm({
                    ai_base_url: chosen.baseUrl,
                    ai_model: chosen.model,
                    ai_use_vision: chosen.vision,
                  });
                }
              }}
            >
              <option value="custom">自定义 / 中转站 OpenAI 兼容接口（保留下方手动填写）</option>
              {PRESET_GROUPS.map((group) => (
                <optgroup key={group} label={group}>
                  {MODEL_PRESETS.filter((p) => p.group === group).map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </optgroup>
              ))}
            </select>
          </div>
          <div className="field">
            <label htmlFor="s-ai-url">OpenAI 兼容 Base URL</label>
            <input id="s-ai-url" value={form.ai_base_url} onChange={(e) => patchForm({ ai_base_url: e.target.value })} />
          </div>
          <div className="field">
            <label htmlFor="s-ai-model">模型名称</label>
            <input id="s-ai-model" value={form.ai_model} onChange={(e) => patchForm({ ai_model: e.target.value })} />
          </div>
          <div className="field">
            <label htmlFor="s-ai-key">
              API Key {form.has_api_key ? `（当前：${form.ai_api_key_masked}）` : '（未配置）'}
            </label>
            <input
              id="s-ai-key"
              type="password"
              value={apiKeyInput}
              onChange={(e) => {
                dirtyRef.current = true;
                setDirty(true);
                setApiKeyInput(e.target.value);
              }}
              placeholder={form.has_api_key ? '留空则保留当前 Key' : 'sk-...'}
              autoComplete="off"
            />
          </div>
        </div>
        <div className="field" style={{ marginBlockStart: '0.75rem' }}>
          <label htmlFor="s-ai-prompt">全局默认 AI 人设 Prompt</label>
          <textarea id="s-ai-prompt" value={form.ai_system_prompt} onChange={(e) => patchForm({ ai_system_prompt: e.target.value })} />
        </div>
        <div className="field" style={{ marginBlockStart: '0.75rem' }}>
          <label htmlFor="s-ai-sample">测试用粉丝评论（可点下方“试跑穿搭回复”直接检验实际口吻与返回速度）</label>
          <input id="s-ai-sample" value={sampleComment} onChange={(e) => setSampleComment(e.target.value)} />
        </div>
        <div className="toolbar" style={{ marginBlockStart: '0.75rem' }}>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
            <input type="checkbox" checked={form.ai_use_vision} onChange={(e) => patchForm({ ai_use_vision: e.target.checked })} />
            将当前笔记截图发给多模态模型看图回复（需模型支持 Vision）
          </label>
          <button type="button" className="btn btn-sm" disabled={testingAi} onClick={() => void runAiTest(false)}>
            {testingAi ? '测试中...' : '测试 API 连通性'}
          </button>
          <button type="button" className="btn btn-sm btn-primary" disabled={testingAi} onClick={() => void runAiTest(true)}>
            {testingAi ? '试跑中...' : '试跑穿搭回复测试'}
          </button>
        </div>
        {aiTestResult && (
          <div
            role="status"
            aria-live="polite"
            className={aiTestResult.ok ? 'info-box' : 'alert-box'}
            style={{
              marginBlockStart: '0.75rem',
              borderColor: aiTestResult.ok ? 'var(--ok)' : 'var(--danger)',
              color: aiTestResult.ok ? 'var(--ok)' : 'var(--danger)',
            }}
          >
            {aiTestResult.message}
          </div>
        )}
      </section>

      <div className="toolbar">
        <button type="submit" className="btn btn-primary">
          <Save size={16} /> 保存所有设置
        </button>
        {dirty && <span className="muted" style={{ color: 'var(--warn)' }}>有未保存的修改（可直接先测 API，确认后点此保存）</span>}
      </div>
    </form>
  );
};
