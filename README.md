# 磁盘余量告警演练台（Flask + Docker Compose）

一个用于演练「磁盘剩余空间连续低于门限 → 等待时长 → 告警」的网页应用。
样例固定只有**一块盘**；页面上每点击一次「采样」，演练时钟推进 **1 分钟**，
可手工填写剩余空间，或直接模拟一次采样失败。门限与等待时长均可在换规则流程中调整。

## 核心规则（与页面、测试一致）

1. 每条采样对应一个演练分钟（`seq` 从 1 开始，模拟时钟起点 `2026-12-01 09:00`）。
2. 采样成功且 `剩余空间 < 门限`（严格小于，**等于门限不算**）时，连续计数 +1；
   采样失败、或剩余空间 ≥ 门限，连续计数立即归零 —— 即**采样失败打断计时**。
3. 只有 `连续分钟数 ≥ 等待时长` 时，告警状态才为「告警中」。
4. 换规则必须走「**读取历史样本并暂停 → 调整草稿 → 新规则生效**」：
   - `prepare` 会读出全部历史样本并建立一个暂停会话；
   - 暂停期间采样接口**完全不受影响**，新采样仍按**旧规则**判定、照常触发/解除告警；
   - `apply` 时用全部历史样本按**新门限**重放，得到「截至生效前最后一次采样」的
     当前连续低于新门限分钟数，再按新等待时长判定告警。
5. 告警以「轮次（episode）」为单位记账：
   - 切换前后**都在告警** → 沿用当时那一轮（不关闭、不新建、不写 trigger/resolve），
     只在切换台账里记 `continued` 并给该轮的跨切换计数 +1；
   - 只有告警状态发生变化才追加 `alert_events`（trigger / resolve）并开轮或关轮；
   - 所有样本、轮次、事件、切换记录**只追加不删除**；「重置演练数据」是唯一清空入口。
6. **停机补账**（应对「重启后采样/轮次/规则版本/切换台账都在，仅触发/解除流水丢失」）：
   - 网页「③ 停机补账」可先**预演（只读不写库）**再**发起补账**；
   - 只处理四张台账（`samples` / `episodes` / `rule_versions` / `rule_switches`）
     都完整、引用一致的 SQLite 卷；缺规则版本或缺采样时预演不合格、补账返回 409；
   - 缺失事件按**当时的规则与原因**重建：采样型事件锚定该条采样记录的规则版本，
     切换型事件锚定切换台账的新规则版本；原因码与实时路径一致
     （`continuous_low` / `recovered` / `sample_failed` / `rule_switch_recompute` /
     `rule_switch_cleared`）；
   - 同一分钟内按**实际发生顺序**排列：先采样事件、后同分钟的切换事件
     （事件带 `origin_type=sample|switch` 与 `origin_id`，快照据此排序）；
   - 某次切换前后告警状态相同（`continued` / `no_change`）→ **不为该切换补事件**；
   - 补回的旧流水在**单个事务里一次公布**；进程停机则整笔回滚，重启后该次运行标记
     `interrupted`、可重试；每条事件带确定性 `dedup_key`（部分唯一索引）+
     `(轮次, 事件类型)` 双重去重，**每条只补一次**；
   - 补账在服务锁内串行、接口全程可用：补账期间仍可采样、换规则，已有流水与新写流水
     照常可查；并发新写入的同类事件会被跳过（计入 `skipped_count`）。

## 目录结构

```
.
├── app.py                  # Flask 应用与 HTTP 路由（薄一层）
├── drill/
│   ├── __init__.py
│   └── engine.py           # 领域规则 + SQLite 持久化 + 全部对账逻辑（不依赖 Flask）
├── templates/
│   └── index.html           # 单页演练界面
├── static/
│   ├── styles.css
│   └── app.js               # 原生 JS，无构建、无外部 CDN
├── tests/
│   ├── verify_flow.py       # 90+69 项场景核对（--engine 直连服务层 / --http 打真实服务，含补账）
│   └── web_smoke.mjs        # jsdom 模拟真实点击的网页冒烟（34 项，含补账面板）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .dockerignore
```

## 用 Docker Compose 启动（推荐交付方式）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build
```

启动后浏览器打开 <http://localhost:8000> 即可操作。

- 容器内 gunicorn 以 `app:app` 启动（1 worker + 4 线程；SQLite 写操作由服务内锁串行化）。
- 数据保存在命名卷 `disk-alert-drill-data` 的 `/data/drill.db`，
  对应宿主机由 Docker 管理的卷；`docker compose down` 不删卷，重启数据还在；
  `docker compose down -v` 会删除演练数据。
- 健康检查：`GET /healthz`（Compose 未显式声明 healthcheck，镜像内已带）。
- 端口可改：把 `docker-compose.yml` 的 `"8000:8000"` 左侧改成想要的宿主机端口。

## 本地直接运行（不用 Docker，便于开发/核对）

需要 Python 3.11+：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式 A：Flask 自带服务器
python app.py            # 默认 0.0.0.0:8000，可用 PORT 环境变量改端口

# 方式 B：与容器内相同的 gunicorn 启动
gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 app:app
```

数据库路径由环境变量 `DRILL_DB` 控制，默认 `./data/drill.db`（自动建目录）。

## 网页操作与推荐演练脚本

页面左栏是采样与换规则操作，右栏是采样历史、告警轮次/事件流水、规则切换对账记录，
顶部六张状态卡实时显示进度、当前规则、连续计数（带进度条）、告警状态、换规则会话状态。

建议按页面「🧭 推荐演练路径」走一遍，也就是本次交付实测的主线：

1. 默认规则 `50 GB / 3 分钟`，依次采样 `45 → 40 → 35`：第 3 分钟触发**第 1 轮**。
2. 点「读取历史样本并暂停换规则」，设新规则 `42 GB / 2 分钟`，**先不生效**。
3. 暂停期间正常采样 `30`（第 4 分钟）：旧规则 50 下连续 4 分钟，告警持续、无新事件。
4. 点「新规则生效」：历史 `[45,40,35,30]` 对 `<42` 重放为 `0→1→2→3`，
   连续 3 ≥ 等待 2，切换前后都告警 → **沿用第 1 轮**，事件流水不新增，
   切换记录显示「沿用同一轮」，并保留 `旧连续 4 → 新连续 3`。
5. 切到「模拟采样失败」采一次（第 5 分钟）：计数归零，第 1 轮以
   「采样失败打断连续计时」解除，事件流水追加一条 resolve。
6. 再采 `40 → 38`（均 < 42）：满 2 分钟触发**第 2 轮**；
   再把规则换成 `10 GB / 1 分钟` 并生效：历史无 <10 样本，重算连续 0，
   第 2 轮因规则切换解除 —— 可在切换记录里看到 `resolved` 对账。

页面上的「填入低于门限 / 等于门限 / 高于门限」快捷按钮会按当前规则自动填值，
换规则草稿区还有「生效预览」，用与后端相同的重放逻辑实时显示新连续分钟数与是否告警。

## HTTP API（均返回 JSON，错误为 `{"ok":false,"error":"..."}`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 全量快照：规则、pending、streak、告警、样本/轮次/事件/切换台账、计数 |
| POST | `/api/samples` | 追加一次采样。body：`{"free_gb": 30.5, "note": ""}` 或 `{"failed": true, "note": ""}` |
| POST | `/api/rule-switch/prepare` | 读取历史并进入暂停会话（可带草稿，默认取当前规则） |
| POST | `/api/rule-switch/apply` | 新规则生效并重算对账。body：`{"threshold_gb": 42, "wait_minutes": 2}`；无 pending 时返回 409 |
| POST | `/api/rule-switch/cancel` | 取消暂停会话，规则不变 |
| GET | `/api/backfill/preview` | 补账预演（只读）：是否合格、不合格原因、计划补记的事件清单 |
| POST | `/api/backfill/run` | 发起补账并一次公布；无缺口返回 `empty`，台账不完整或已有运行中补账返回 409 |
| POST | `/api/reset` | 清空全部数据并恢复默认规则 `50/3` |

### 命令行快速试一次

```bash
curl -s -X POST http://localhost:8000/api/reset
for v in 45 40 35; do
  curl -s -X POST http://localhost:8000/api/samples \
    -H 'Content-Type: application/json' -d "{\"free_gb\": $v}" | python3 -m json.tool | grep -E '"message"|"alert_active"'
done
curl -s -X POST http://localhost:8000/api/rule-switch/prepare
curl -s -X POST http://localhost:8000/api/samples -H 'Content-Type: application/json' -d '{"free_gb": 30}'
curl -s -X POST http://localhost:8000/api/rule-switch/apply \
  -H 'Content-Type: application/json' -d '{"threshold_gb": 42, "wait_minutes": 2}' | python3 -m json.tool
curl -s -X POST http://localhost:8000/api/samples -H 'Content-Type: application/json' -d '{"failed": true}'
```

## 测试与交付前核对

```bash
# 1) 领域逻辑 + SQLite 全场景（仅标准库，系统 Python 即可）
python3 tests/verify_flow.py --engine

# 2) 先启动服务（docker compose 或 gunicorn），再打真实 HTTP 路由
python3 tests/verify_flow.py --http http://127.0.0.1:8000

# 3) 网页真实点击冒烟（需先 npm i jsdom，测试脚本在 tests/ 下）
JSDOM_PATH=/path/to/jsdom/lib/api.js BASE_URL=http://127.0.0.1:8000 node tests/web_smoke.mjs
```

本次在交付环境中的实测结果（沙箱无 Docker 守护进程，故用与 Dockerfile 相同的 gunicorn
命令在本机 Python 3.11 + Flask 3.1.3 上起服务实测；镜像目标为 python:3.12-slim）：

- `verify_flow.py --engine`：**90/90 通过**，在原有主场景/边界场景之外，新增补账专项
  28 项：停机丢流水后预演与一次公布、同分钟「采样触发→切换解除」顺序、`continued`
  切换不补事件、按当时规则与原因还原（含轮次中途切换后采样解除的规则归属）、
  幂等重试、部分缺口、中断重启标记 `interrupted` 后重试、引用不完整拒绝（409）、reset 清理。
- `verify_flow.py --http http://127.0.0.1:8011`（真实 gunicorn + HTTP + 页面/静态资源）：
  **69/69 通过**，含补账 HTTP 路由契约与同分钟顺序。
- `web_smoke.mjs`（jsdom 加载真实 `index.html`/`app.js` 并模拟点击、填表、提交）：
  **34/34 通过**，含补账面板预演/发起/运行记录与事件来源、补账徽章渲染，无前端脚本错误。
- 额外人工/脚本实测（未计入上面数字）：
  - 真实 HTTP 全链路「删 `alert_events` → 植入 running → 杀进程重启 → 预演 →
    网页同款 API 补账 → 重试幂等」，验证中断恢复与一次公布；
  - 4 线程并发（采样 / 换规则 / 反复补账 / 高频只读）无异常、无重复事件、最终收敛为
    `empty`；
  - 手工构造 v1 结构旧库，验证 `schema_version 1→2` 自动迁移（补列 + 去重索引）。
- `docker-compose.yml` 已用 YAML 解析校验；`requirements.txt` 在干净虚拟环境可安装
  （Flask、gunicorn）；Python/JS 文件均通过编译/语法检查。

## 设计说明与已知边界

- **补账为什么不重放全部历史**：补账以轮次台账 `episodes` 为锚，用 `rule_switches`
  区分每个 trigger/resolve 来自采样还是切换，再从 `samples` / `rule_versions` 取当时的
  规则与原因。这样只补 `alert_events` 一张流水，绝不重写采样、轮次、规则版本与切换台账，
  也不会改动任何已存在的事件。重建计划是确定性纯函数（同样台账 → 同样 `dedup_key`），
  配合部分唯一索引 `idx_alert_events_dedup` 与 `(轮次, 类型)` 双重去重实现「每条只补一次」。
- **补账与在线写操作的并发**：重建与发布都在服务锁内串行，发布是单个短事务；
  接口全程可用，补账期间采样/换规则只会短暂等待。若补账期间并发产生了同类事件，
  发布前会再校验一次并跳过（`skipped_count`），不会重复。
- **失败采样对已活跃告警的影响**：本演练把告警状态定义为「连续低余量计数 ≥ 等待时长」
  的派生状态，失败会把计数打断为 0，因此已活跃的轮次会在失败当分钟解除，
  解除原因记为 `sample_failed`。若希望「已触发的告警保持到空间恢复才解除、
  失败只打断触发前计时」，只需调整 `drill/engine.py` 中 `add_sample` 的状态对账，
  页面与台账结构已支持两种策略。
- 演练时钟是**手动推进**的虚拟分钟，不与真实时间挂钩；所有 `at` 字段是操作发生的
  真实墙钟时间，`minute_label` 是演练模拟时刻。补账事件的 `at` 锚定对应采样的落库时间，
  同分钟切换事件排在采样事件之后。
- 单盘是固定样例（`data-disk-01`，总量 200 GB），不提供多盘管理。
- 沙箱环境内没有 `docker`/`dockerd` 守护进程，因此**镜像未在本沙箱实际 build、
  compose 未实际 up**；上述运行实测使用与容器内完全相同的 gunicorn 启动命令，
  等价覆盖了容器入口与全部路由/前端流程。请在装有 Docker Engine + Compose v2 的机器上
  执行 `docker compose up --build` 做最终确认；数据卷 `disk-alert-drill-data` 中的旧库
  会在首次启动时自动从 schema v1 迁移到 v2，不影响存量数据。
- 前端为原生 JS + 内联样式资源，无 CDN/外网依赖，容器内离线可用（构建期 pip 除外）。
