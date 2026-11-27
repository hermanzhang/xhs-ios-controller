# 小红书 iOS 群控无人值守中控台 — HTTP & WebSocket 接口文档

* **默认服务地址**：`http://127.0.0.1:8765`
* **局域网放开监听**：启动时设置 `XHS_HOST=0.0.0.0 XHS_PORT=8765 ./scripts/start.sh`
* **在线交互式文档（Swagger UI）**：`http://127.0.0.1:8765/docs`
* **OpenAPI Schema**：`http://127.0.0.1:8765/openapi.json`
* **统一错误响应**：HTTP `400` / `404` / `500` 返回 `{"detail": "错误说明"}`

---

## 一、 自动化发布笔记接口（外部系统传参触发）

### 1. 提交发布任务（JSON 传参）

* **URL**：`POST /api/publish`
* **Content-Type**：`application/json`

#### 请求体参数

| 字段名 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `title` | `string` | **是** | — | 笔记标题（1~100 字符；小红书正文填写时自动截取前 20 字） |
| `images` | `string[]` | **是** | — | 图片列表（1~18 张）。每项支持：<br>① HTTP/HTTPS 图片 URL（后台自动下载转码）<br>② Mac 本地文件绝对路径（如 `/Users/.../look1.jpg`）<br>③ Base64（`data:image/jpeg;base64,...` 或纯 Base64） |
| `content` | `string` | 否 | `""` | 笔记正文内容（正文里直接写的 `#标签` 与下方 `tags` 字段均支持，后台会自动去重并输入为小红书话题标签） |
| `tags` | `string[]` | 否 | `[]` | 话题标签列表，例如 `["AI穿搭", "美拉德风衣"]`，后台会自动去重、追加到正文末尾并在手机端联想点选话题词 |
| `device_udid` | `string \| null` | 否 | `null` | 指定单台 iPhone 的 UDID |
| `target_udids` | `string[]` | 否 | `[]` | 指定多台 iPhone UDID，实现多机群发 |
| `group_name` | `string` | 否 | `""` | 按设备分组批量发布（如 `"穿搭主号组"`） |
| `mode` | `"publish" \| "draft"` | 否 | `"publish"` | `"publish"` 直接发布笔记；`"draft"` 填写后点击「存草稿」 |
| `mark_ai_content` | `boolean` | 否 | `true` | 是否自动操作手机点选小红书「内容声明 -> AI生成内容 / AI合成」，防止未声明违规 |
| `scheduled_at` | `datetime \| null` | 否 | `null` | ISO-8601 定时发布时间（如 `"2026-11-27T20:00:00+08:00"`）；`null` 时若开启全天作息调度则自动排入当天两个黄金发布时段（超出每日 2 条上限顺延次日） |
| `respect_golden_window` | `boolean \| null` | 否 | `null` | `null` 跟随系统设置（默认按每日 2 条黄金窗口排队）；传 `false` 可强制立即入队执行（仅非 0:00–10:00 宵禁期） |
| `auto_resume_worker` | `boolean` | 否 | `true` | 若发布前该手机正在跑评论无人值守，发布期间会先暂停并在发布完成后自动恢复值守 |
| `link_mapping` | `object \| null` | 否 | `null` | 可选联动配置，发布成功后自动写入单品链接库：<br>`{"item_keywords": "风衣,外套", "reply_template": "...", "dm_guide_text": "..."}` |

> **目标设备路由优先级**：`target_udids` > `device_udid` > `group_name` > 若以上均为空，自动选择第一台在线且 WDA 就绪的设备（若无就绪则选第一台在线设备）。

#### 返回示例 (`200 OK`)

```json
{
  "ok": true,
  "message": "已提交 1 条发布任务",
  "task_ids": [12],
  "tasks": [
    {
      "id": 12,
      "device_udid": "00008020-000E6D821108002E",
      "title": "秋日美拉德风衣 AI 穿搭",
      "content": "这套显瘦又高级，小个子闭眼冲～",
      "tags": ["AI穿搭", "美拉德风衣"],
      "media_count": 2,
      "media_urls": [
        "/api/publish/media/a1b2c3d4e5f6/01.jpg",
        "/api/publish/media/a1b2c3d4e5f6/02.jpg"
      ],
      "mode": "publish",
      "source": "api",
      "mark_ai_content": true,
      "item_keywords": "风衣,外套,链接",
      "reply_template": "{call}，同款风衣放主页橱窗第1个啦{ending} {emoji}",
      "dm_guide_text": "美拉德风衣清单：点击主页橱窗第1款",
      "auto_resume_worker": true,
      "status": "queued",
      "progress_message": "已入队，等待发布",
      "error_message": "",
      "scheduled_at": null,
      "created_at": "2026-11-27T08:22:10.123456+00:00",
      "completed_at": null
    }
  ]
}
```

#### Python 调用示例

```python
import httpx

resp = httpx.post(
    "http://127.0.0.1:8765/api/publish",
    json={
        "title": "秋日美拉德风衣 AI 穿搭",
        "content": "氛围感直接拉满，小个子也能穿出大长腿~",
        "tags": ["AI穿搭", "美拉德风衣"],
        "images": [
            "https://example.com/look1.jpg",
            "https://example.com/look2.jpg",
        ],
        "mode": "draft",  # 首次真机联调建议先用 draft 存草稿验证
        "auto_resume_worker": True,
        "link_mapping": {
            "item_keywords": "风衣,外套,链接",
            "reply_template": "{call}，同款风衣放主页橱窗第1个啦{ending} {emoji}",
            "dm_guide_text": "美拉德风衣清单：点击主页橱窗第1款",
        },
    },
    timeout=30.0,
)
print(resp.json())
```

---

### 2. 上传图片文件并发布（表单上传）

* **URL**：`POST /api/publish/upload`
* **Content-Type**：`multipart/form-data`
* **Form 字段**：
  * `title`（必填，string）
  * `files`（必填，多文件二进制数组）
  * `content`（string，默认 `""`）
  * `tags`（string，逗号分隔，例如 `"AI穿搭,风衣"`）
  * `device_udid`（string，默认 `""`）
  * `group_name`（string，默认 `""`）
  * `mode`（`"publish"` | `"draft"`，默认 `"publish"`）
  * `item_keywords` / `reply_template` / `dm_guide_text`（string，可选联动映射）
  * `auto_resume_worker`（boolean，默认 `true`）
  * `respect_golden_window`（boolean，可选，默认跟随系统黄金发布时段配置）

---

### 3. 查询发布任务列表

* **URL**：`GET /api/publish/tasks`
* **Query 参数**：
  * `device_udid`（可选，按设备过滤）
  * `status`（可选：`queued` | `running` | `completed` | `paused_captcha` | `failed` | `cancelled`）
  * `source`（可选：`api` | `upload` | `ui`，用于只看外部 API 推送任务）
  * `limit`（整数 `1~200`，默认 `50`）
* **返回**：`PublishTaskOut[]` 任务数组（包含完整 `media_urls` 图片预览地址、正文与联动链接配置）。

---

### 4. 查询单条发布任务进度

* **URL**：`GET /api/publish/tasks/{task_id}`
* **返回**：单条任务详情（含实时 `status`、`progress_message`、`error_message` 及 `media_urls`）。
* **任务状态枚举**：
  * `queued`：排队等待或定时等待中
  * `running`：正在推送相册 / 操作小红书填写发布
  * `completed`：发布成功或已存草稿
  * `paused_captcha`：执行过程中检测到风控/滑块弹窗，已自动暂停等待人工在屏幕墙手动通过
  * `failed`：执行失败（查看 `error_message`）
  * `cancelled`：已取消

---

### 5. 修改 / 取消 / 重跑 / 模拟浏览 / 删除发布任务

* `PATCH /api/publish/tasks/{task_id}`：修改排队中、失败或历史任务的 `title`、`content`、`tags`、`mode`、`mark_ai_content`（例如给外部推送的任务临时补充标签）。
* `POST /api/publish/tasks/{task_id}/browse`：立即安排在线设备对指定发布任务模拟正常用户点击浏览（点击卡片 -> 停留 `6~18s` -> 左右翻看图片 -> 下滑看正文与评论区后返回；可传 `{"viewer_udids": [...]}`，Query 可带 `?wait=true`）。
* `POST /api/publish/browse-recent`：立即巡检最近窗口内（默认 `10` 分钟）发布成功的笔记并触发一次拟人浏览。
* `GET /api/publish/browse-logs`：查询模拟点击浏览记录（支持 `?task_id=&limit=50`）。
* `POST /api/browse/start`：启动**自定义时长**模拟真实用户自由刷小红书（支持直接传 `rule_id` 套用预设规则，或传 `rule_mode`=`"search"`/`"discover_category"`/`"channel"`/`"mixed"`、`search_tab`、`target_channel`、`content_category`、`match_keywords`、`keyword`、`duration_minutes`/`duration_seconds` 等参数）。
* `GET /api/browse-rules` / `POST /api/browse-rules` / `PATCH /api/browse-rules/{rule_id}` / `DELETE /api/browse-rules/{rule_id}`：增删改查「模拟浏览点击规则」（指定搜索关键词+图文/视频/最新筛选、指定发现页分类类型、指定频道流，并可被全天拟人作息自动加权抽取）。
* `POST /api/browse-rules/{rule_id}/run`：按指定规则 ID 立即在已选/在线设备启动一次模拟浏览。
* `POST /api/browse/stop`：停止指定或全部设备的定时模拟浏览（`{"udids": []}`）。
* `GET /api/browse/status`：查询各设备当前定时模拟浏览进度、剩余秒数与已看篇数。
* `GET /api/rhythm/status`：查询全天作息与黄金发布调度状态（`00:00–10:00` 宵禁及周末推迟窗口状态、持久化回桌面休眠点、今日已发布/排期数与每日 `2` 条上限、平均刷小红书时长（严格 `≤ 10` 分钟）、各设备当前阶段及上次冷/热退出时间与日志）。
* `POST /api/rhythm/trigger-wake`：在非宵禁时段手动触发一轮全天作息拟人刷（可传 `{"udid": "..."}`；刷完后自动 `press_home()` 回桌面休息）。
* `GET /api/interactions/notes`：按笔记聚合查询所有互动评论与对应回复流水（支持 `device_udid` / `channel` / `status` / `q` 筛选）。
* `POST /api/interactions/sync`：立即通过 OCR 读取当前手机屏幕（「收到的评论和@」或笔记评论区）并同步到互动列表。
* `POST /api/interactions/{record_id}/ai-draft`：为指定粉丝评论生成一条 AI/规则建议回复草稿。
* `POST /api/interactions/{record_id}/reply`：发送人工/确认回复（`{"reply_text": "...", "execute_on_phone": true}`）。
* `POST /api/devices/{udid}/worker/clear-cooldown`：当设备因小红书频控提示进入自动静默冷却时，人工确认安全后提前解除 `reply_cooldown_until`。
* `POST /api/publish/tasks/{task_id}/cancel`：取消排队中（`queued`）任务。
* `POST /api/publish/tasks/{task_id}/retry`：重新入队执行失败、取消或历史任务。
* `DELETE /api/publish/tasks/{task_id}`：删除任务记录。
* `GET /api/publish/media/{task_key}/{filename}`：访问已推送任务的本地转码图片预览（若开启发布防风控将包含自动去同质微扰与 dHash 指纹记录；`mode="publish"` 时会自动预检违禁词/引流词并拦截近 30 天重复高相似图）。

---

## 二、 设备管理、屏幕墙与群控接口

| 方法 | 路径 | 说明 | 请求体 / 参数 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/system/status` | 获取系统诊断、在线设备数、运行中、待补录笔记及告警计数 | 无 |
| `GET` | `/api/devices` | 获取所有设备及今日回复统计、端口分配与状态 | 无 |
| `POST` | `/api/devices/scan` | 立即扫描 USB 总线发现新接入 iPhone | 无 |
| `POST` | `/api/devices/virtual` | 添加一台离线演示测试机 | 无 |
| `DELETE` | `/api/devices/{udid}` | 删除离线设备记录或移除演示机 | Path: `udid` |
| `PATCH` | `/api/devices/{udid}` | 更新设备别名、绑定的小红书账号、分组、人设、工作时段等 | `DeviceUpdate` JSON |
| `POST` | `/api/devices/{udid}/launch-wda` | 通过 USB 自动拉起手机上已安装的 WDA 服务 | Path: `udid` |
| `POST` | `/api/devices/{udid}/worker/start` | 启动该设备的评论/私信无人值守自动回复协程 | Path: `udid` |
| `POST` | `/api/devices/{udid}/worker/stop` | 暂停该设备的无人值守协程 | Path: `udid` |
| `POST` | `/api/devices/{udid}/tap` | 归一化坐标点击（`0.0 ~ 1.0`） | `{"x": 0.5, "y": 0.5}` |
| `POST` | `/api/devices/{udid}/swipe` | 归一化坐标贝塞尔拟人滑动 | `{"from_x": 0.5, "from_y": 0.7, "to_x": 0.5, "to_y": 0.3, "duration_ms": 380}` |
| `POST` | `/api/devices/{udid}/input` | 向当前焦点输入框发送文本 | `{"text": "回复内容", "submit": false}` |
| `POST` | `/api/devices/{udid}/launch-xhs` | 打开/切到前台小红书 App (`com.xingin.discover`) | 无 |
| `POST` | `/api/devices/{udid}/home` | 返回 iPhone 主屏幕 | 无 |
| `GET` | `/api/devices/{udid}/screen.jpg` | 获取设备实时 JPEG 截图 | 无 |
| `GET` | `/api/devices/{udid}/stream.mjpeg` | 获取实时 MJPEG 视频流（`?fps=6` 或 `?fps=20`，范围 `1~30`） | Query: `fps` |
| `POST` | `/api/group/command` | **群控广播指令**（支持错峰抖动） | `{"udids": [...], "action": "tap\|swipe_up\|swipe_down\|launch_xhs\|home\|start_worker\|stop_worker", "x": null, "y": null, "jitter": true}` |

* **演示机调试接口**（仅限 `virtual` 类型设备）：
  * `POST /api/devices/{udid}/demo/captcha`：弹出模拟风控滑块弹窗，测试熔断告警与人工接管流程。
  * `POST /api/devices/{udid}/demo/reset`：重置演示机未读评论与私信。

---

## 三、 话术规则、单品链接库、私信与安全词接口

### 1. 意图规则 (`/api/rules`)
* `GET /api/rules`：列出所有意图规则（按 `priority` 升序）
* `POST /api/rules`：新增规则
  ```json
  {
    "name": "明确求单品链接",
    "intent_type": "LINK_REQUEST",
    "keywords": "链接,同款,哪家,怎么买",
    "exclude_keywords": "AI,教程",
    "template": "{call}，同款放{guide}啦{ending} {emoji}",
    "like_comment": true,
    "priority": 20,
    "enabled": true,
    "group_scope": "all"
  }
  ```
  `intent_type` 可选：`LINK_REQUEST` | `AI_TOOL_QUERY` | `PRAISE_CHAT` | `IGNORE_RISK`
* `PATCH /api/rules/{rule_id}`：修改规则（同上请求体）
* `DELETE /api/rules/{rule_id}`：删除规则

### 2. 笔记与单品链接映射 (`/api/note-mappings`) & 待完善笔记池 (`/api/pending-notes`)
* `GET /api/note-mappings` / `POST /api/note-mappings` / `PATCH /api/note-mappings/{mapping_id}` / `DELETE /api/note-mappings/{mapping_id}`
  ```json
  {
    "note_title_keyword": "美拉德",
    "item_keywords": "风衣,外套,阔腿裤",
    "reply_template": "{call}，这件风衣放在主页橱窗第1个啦{ending}",
    "dm_guide_text": "美拉德风衣清单已备好~",
    "album_photo_index": null,
    "enabled": true
  }
  ```
* `GET /api/pending-notes`：列出巡检发现但尚未配置链接的新笔记
* `POST /api/pending-notes/{pending_id}/resolve`：补录链接并转正为 `NoteLinkMapping`
  ```json
  {
    "note_title_keyword": "新笔记关键词",
    "item_keywords": "裙子,链接",
    "reply_template": "{call}，裙子在主页橱窗哦{ending}",
    "dm_guide_text": "",
    "album_photo_index": null
  }
  ```
* `POST /api/pending-notes/{pending_id}/ignore`：忽略该待完善笔记

### 3. 私信关键词接待 (`/api/dm-rules`)
* `GET /api/dm-rules` / `POST /api/dm-rules` / `DELETE /api/dm-rules/{rule_id}`
  ```json
  {
    "name": "私信回复1领链接",
    "keywords": "链接,同款,1",
    "reply_text": "{call}久等啦！同款清单放主页橱窗啦 {emoji}",
    "album_photo_index": null,
    "priority": 10,
    "enabled": true
  }
  ```

### 4. 防吞评安全词替换 (`/api/safe-words`)
* `GET /api/safe-words` / `POST /api/safe-words` / `DELETE /api/safe-words/{word_id}`
  ```json
  {
    "risky_word": "微信",
    "safe_variants": "小窗|vx|绿泡泡",
    "action": "replace",
    "enabled": true
  }
  ```
  `action` 可选：`replace`（自动随机替换）| `block`（拦截并转待人工）

---

## 四、 全局配置、沙盒测试与日志接口

### 1. 全局风控与大模型设置 (`/api/settings`)
* `GET /api/settings`：获取当前全局设置（API Key 脱敏返回 `ai_api_key_masked` 与 `has_api_key`）
* `PATCH /api/settings`：局部更新任意设置字段（只传需要改的字段即可）：
  * `reply_engine_mode`：`rules_only` | `ai_only` | `rules_first_ai_fallback`
  * `ai_enabled` / `ai_base_url` / `ai_api_key` / `ai_model` / `ai_system_prompt` / `ai_use_vision`
  * `hourly_limit` (`1~200`) / `daily_limit` (`1~1000`)
  * `min_delay_sec` (`5~600`) / `max_delay_sec` (`5~1200`)
  * `single_user_per_note_limit` (`1~20`)
  * `high_intent_keywords`（逗号分隔）
  * `webhook_url` / `webhook_enabled`
  * `spintax_vars_json`（JSON 字符串）

### 2. 沙盒与连通性测试工具 (`/api/tools/*`)
* `POST /api/tools/spintax-preview`：预览随机洗稿结果与安全词替换
  `{"template": "{call}好{ending}", "count": 5, "apply_safe_words": true}`
* `POST /api/tools/simulate-reply`：干跑测试一条评论/私信的最终意图与回复文本（不写库）
  `{"note_title": "美拉德风衣", "comment_text": "求风衣链接", "user_name": "测试粉丝", "channel": "comment"}`
* `POST /api/tools/test-ai`：测试大模型连通性或试跑单条回复
  `{"ai_base_url": "...", "ai_api_key": "...", "ai_model": "...", "ai_system_prompt": "...", "sample_comment": "可选测试评论"}`
* `POST /api/tools/test-webhook`：发送一条测试告警到配置的 Webhook（及 Mac 桌面弹窗）
  `{"webhook_url": "https://..."}`

### 3. 日志与导出
* `GET /api/logs`：查询回复审计日志（支持 Query：`udid`、`status`、`channel`、`limit`）
* `GET /api/logs/export.csv`：下载全部回复记录 CSV（UTF-8 BOM 编码，Excel 打开不乱码）
* `GET /api/screenshots/{filename}`：查看风控拦截或待补录笔记现场截图

### 4. 实时事件推送 WebSocket
* **URL**：`ws://127.0.0.1:8765/api/ws/events`
* **推送格式**：`{"type": "<event_type>", "payload": {...}}`
  * `device_status`：设备上下线、WDA 就绪状态、值守状态或风控熔断变化
  * `reply_log`：每产生一条自动回复/跳过/风控记录时实时推送
  * `publish_updated`：发布任务入队、进度更新、完成或失败时实时推送
