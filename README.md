# NUMA 同区准入演练台（Flask + Docker Compose）

给低延迟收包 Kubernetes Pod 做的准入演练：用 Flask 模拟**一台有两个 NUMA 区的节点**，
在网页上提交 Pod 的独占核数、大页数和是否需要网卡 VF；模拟设备插件的分配回执可以
**扣住 → 放行 / 拒绝**。回执等待期间其他申请照常办结；核/大页支持「先预留」与
「回执后再分」两种时机；所有资源必须在**同一个 NUMA 区**领齐才准入；预留/已分配资源
不可重领，任何失败都归还本单已领和预留的资源；页面展示每单状态、分配区、各区余量和
VF 领还台账。

**压测后停机回收（本版新增）**：压测结束后值班员在订单表确认 Pod 已停机并回收：
无 VF 的单立即归还核/大页；有 VF 的单在网页模拟设备插件解绑成功/失败，解绑成功前 VF
仍归原单、其他申请照常办结；核/大页可选「确认停机即归还」或「解绑成功后一起归还」。
解绑失败可重试，重试后旧回执作废、只认本次结果；回执重送不会多记归还，也不会动到
已经分给新单的资源；全部归还后才显示「回收完成」。

## 1. 快速启动

### 方式 A：Docker Compose（题目要求的交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 健康检查： curl http://localhost:8000/api/health
```

- `Dockerfile` 基于 `python:3.11-slim`，安装 `Flask` + `gunicorn`；
- Compose 固定 **1 个 gunicorn worker + 8 线程**：状态在进程内存，多 worker 会各自持有
  一份状态，单 worker 是正确性前提；线程锁保证并发记账安全；
- 内置 `healthcheck` 访问 `/api/health`；端口映射 `8000:8000`。

> 本仓库的验证环境没有安装/启动 Docker 守护进程（`docker: command not found`，无
> `/var/run/docker.sock`），因此镜像构建与 `compose up` 未能在该沙箱内实跑；
> 已用与 Dockerfile 完全相同的启动命令 `python -m gunicorn -w 1 --threads 8
> -b 0.0.0.0:8000 app.server:app` 在本地验证（66/66 演练核对通过），
> 并用 PyYAML 校验了 `docker-compose.yml` 结构。

### 方式 B：本地直接运行

```bash
python3 -m pip install -r requirements.txt   # 若系统 Python 受 PEP 668 限制：加 --user --break-system-packages
PYTHONPATH=. python3 -m app.server            # 默认 0.0.0.0:8000，可用 HOST/PORT 环境变量覆盖
```

### 一键端到端核对（服务启动后另开终端）

```bash
python3 scripts/drill.py --base-url http://127.0.0.1:8000 \
  --json scripts/drill-report.json
```

输出每一项 `[PASS]/[FAIL]` 与汇总，任何核对失败退出码为 1。

### 单元 / HTTP 测试

```bash
python3 -m unittest discover -s tests -v
```

### 一键本地交付核对（测试 + 起服务 + 演练 + 自动关服务）

```bash
bash scripts/verify.sh          # 默认端口 8000，可传参：bash scripts/verify.sh 8010
```

本次交付前该脚本实测：**26/26** 测试通过、演练 **66/66** 核对项通过、退出码 0。

> 注：本沙箱的验证环境没有 docker CLI/daemon，Compose 未实跑；上表数据是用与
> Dockerfile 完全等价的 `gunicorn -w 1 --threads 8 app.server:app` 启动后实测的。

## 2. 样例节点与演练剧本

默认节点（可在页面「节点库存配置」里改两区数值后重置）：

| 区 | 独占核 | 大页 | 网卡 VF |
|---|---:|---:|---:|
| NUMA0 | 2 | 2 | 1（`numa0-vf0`） |
| NUMA1 | 2 | 0 | 0 |

即**两区各 2 核；全节点只有 2 个大页、1 个 VF，且都在 NUMA0**。

题面剧本（页面左栏有两个自动演练按钮，分别跑两个分支；`scripts/drill.py` 两个分支都跑）：

1. 提交 **O1：2 核 + 2 大页 + VF**，勾选「扣住回执」，策略「先预留」；
   → O1 `waiting_receipt`，NUMA0 的 2 核/2 页/1 VF 立即被本单预留，余量 `0/0/0`。
2. 提交 **O2：2 核 + 2 大页、无 VF**；
   → 唯一满足同区全部需求的是 NUMA0，但已被 O1 预留占满；NUMA1 有 2 核但 0 大页；
   → **O2 立即办结为 `failed`**（原因里逐区列出缺口），且没有领取任何资源；
   O1 仍在等回执，互不阻塞。
3. 分别处理 O1 回执：
   - **放行分支**：O1 → `admitted`（NUMA0）。终态余量：NUMA0 `{核0,页0,VF0}`，
     NUMA1 `{核2,页0,VF0}`；VF 台账有 `claim`+`confirm`、无 `return`。
   - **拒绝分支**：O1 → `receipt_rejected`，本单核/大页/VF 全部归还。
     终态余量恢复样例：NUMA0 `{2,2,1}`、NUMA1 `{2,0,0}`；VF 台账有一对
     `claim(numa0-vf0)` / `return(numa0-vf0)`。
4. 补充场景 C：申请 **3 核** → 全节点共 4 核但单区最多 2 核，
   「总量够、单区不够」→ `failed`，库存不变；对照 `2 核 + 1 大页` 可在 NUMA0 准入。
5. 补充场景 D（策略对照）：O1 用「回执后分配」扣住回执时，核/大页不扣（NUMA0 仍
   `2/2`，仅 VF 被设备插件选定预留）；O2 无 VF 单随即在 NUMA0 准入并拿走核/页；
   此时放行 O1 → 同区核/页已耗尽，O1 `failed` 并回滚已预留的 VF。
6. 补充场景 E（压测后停机回收，页面「③ 压测后停机回收」按钮或 `scripts/drill.py`）：
   - 无 VF 单（2核+2大页）准入后点「确认停机并回收」→ 立即归还核/大页 → `reclaimed`；
   - 带 VF 单停机 → `unbinding`（核/页已还、VF 仍归原单）；解绑失败 → `unbind_failed`
     （VF 仍占用，可重试）；期间新申请照常办结；
   - 重试生成新解绑回执、旧回执作废；旧回执重送返回 409，不多记归还、不动新单资源；
   - 新回执解绑成功后才 `reclaimed`，归还计数只记一次。

## 3. 实现内容

```
/workspace
├── app/
│   ├── __init__.py
│   ├── numa_engine.py      # 纯内存演练引擎：库存/owner 记账、同区选区、状态机、台账、线程锁
│   ├── server.py           # Flask 路由：页面 + /api/state|reset|orders|receipts/...
│   ├── templates/index.html# 单页控制台（拓扑/表单/订单表/VF 台账/事件流/自动演练日志）
│   └── static/style.css     # 控制台样式（状态色、资源 chip、响应式）
│   └── static/app.js       # 轮询渲染、表单、放行/拒绝、页面内自动演练与自动核对
├── scripts/drill.py        # 标准库端到端核对脚本（66 项断言，含 JSON 报告）
├── tests/
│   ├── test_engine.py      # 引擎单测：两分支、回滚、同区约束、策略对照、并发不变量、
│   │                       #   停机回收/解绑失败重试/旧回执幂等
│   └── test_server.py      # Flask 测试客户端：页面/API/状态码/完整 HTTP 剧本/回收路由
├── requirements.txt        # Flask + gunicorn
├── Dockerfile              # python:3.11-slim + gunicorn 单 worker 多线程
├── docker-compose.yml      # 端口 8000、健康检查、restart 策略
└── README.md
```

### 核心模型与规则

- **资源实例化**：每个核/大页/VF 都有具体 ID（如 `numa0-core0`、`numa0-hp1`、
  `numa0-vf0`），全局 `owners[id] -> 订单号 | None`。认领只从 owner 为空的资源中
  选取，检查与占用在同一把 `RLock` 内完成，因此**预留/已分配资源不可能被第二单重领**；
  `tests/test_engine.py` 的 40 线程并发用例验证了无双重占用与余量守恒。
- **同区准入**：`_find_zone` 只接受「单个区同时满足 核≥需求、大页≥需求、VF≥需求」
  的区，按 NUMA 序号选第一个可行区；失败原因逐区给出缺口（区分「总量够」与
  「单区够」）。
- **订单状态机**：
  `waiting_receipt`（等回执）→ `admitted`（已准入，可发起停机回收）；
  或 → `receipt_rejected`（回执被拒，回滚终态）；
  提交即发现无可行区、或回执放行时资源已被他单拿走 → `failed`（回滚终态）；
  压测后：`admitted` --确认停机--> `unbinding`（等解绑）/直接 `reclaimed`；
  `unbinding` --解绑失败--> `unbind_failed` --重试--> `unbinding`；
  `unbinding` --解绑成功且资源全部归还--> `reclaimed`（回收完成，终态）。
- **回执模拟**：带 VF 的申请会生成回执 `R<n>`；`hold_receipt=true` 时回执为 `held`
  （页面显示「放行/拒绝」按钮），否则设备插件即时 `approved`。回执操作只改内存状态、
  不阻塞请求线程，所以扣住回执期间其他 `POST /api/orders` 立即得到终态结果。
  每张回执只能处理一次，重复操作返回 `409`；未知回执 `404`；参数非法 `400`。
- **两种分配时机**：
  - `reserve_first`（默认剧本）：提交即在目标区认领核/大页（phase=`reserved`），
    回执放行后把本单资源批量转为 `allocated`；回执拒绝则全部归还。
  - `after_receipt`：提交时只认领 VF（VF 与回执是设备插件侧的分配凭证）并登记计划区，
    核/大页在回执 `release` 时才检查并认领；若届时同区余量不足，整单失败并归还 VF。
- **失败归还**：`_rollback` 遍历本单 `resources`，凡 owner 仍是本单的资源一律清空
  并写 `return` 事件，订单资源列表清空。拒绝回执、容量失败后的二次分配失败都走同一路径。
- **台账**：`ledger` 记录每次 `claim/return/confirm/receipt_created/receipt_release/
  receipt_reject/submit/admit/rollback/capacity_denied/node_reset`，以及回收相关
  `downtime_ack/cpu_hp_release/reclaim_wait/waiting_unbind/vf_release/unbind_failed/
  unbind_retry/receipt_stale/return_skip/reclaim_done`；页面单独抽取 `vf_ledger`
  展示 VF 领还记录，另有完整事件流可展开。
- **前端**：每秒轮询 `/api/state` 重绘两区资源 chip（空闲虚线灰 / 预留琥珀 / 正式
  分配蓝，chip 上带 owner 单号）、订单表（状态徽章、分配区、资源明细、逐单原因、
  回执操作按钮）、VF 台账与事件流；左栏「运行：放行/拒绝分支」会在浏览器里复现
  整套剧本并把 ✓/✗ 核对过程打到演练日志面板。
- **停机回收前端**：订单表新增「仍占用」栏（按核/大页/VF 汇总，全部归还后显示
  「无」）；已准入单显示回收方式下拉（停机即还核/大页 / 解绑成功后一起归还）与
  「确认停机并回收」；等待解绑/解绑失败单显示「模拟解绑成功 / 模拟解绑失败」与
  「重试解绑」；`reclaimed` 后显示回收完成及归还计数。左栏「运行：停机回收自测」
  在浏览器内自动覆盖无 VF 回收、解绑失败重试、旧回执重送、新申请等场景。
- **回收记账规则**：
  - 归还按具体资源 ID 校验 `owners[id] == 本单` 后再清空，本单 `resources` 同步移除；
    因所有权已转给新单的资源不会被清空（`return_skip` 事件留痕）。
  - 解绑回执每张只处理一次；`retry_unbind` 把上一张置为 `stale`，之后旧回执的
    成功/失败结果都返回 409 并计入 `stray_receipts_ignored`。
  - 只有本单 `resources` 为空时才进入 `reclaimed`；分配回执所属订单若已不在
    `waiting_receipt`，重送返回 409，不触发回滚。

### HTTP API

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 演练控制台页面 |
| `GET /api/health` | 健康检查 |
| `GET /api/state` | 全量快照：`zones`（总量/空闲/每个资源 owner）、`orders`、`receipts`、`ledger`、`vf_ledger`、`config` |
| `POST /api/reset` | 重置；body 为空用样例配置，或 `{"zones":[{"cores":2,"hugepages":2,"vf":1},{"cores":2,"hugepages":0,"vf":0}]}` |
| `POST /api/orders` | 提交：`{cores, hugepages, vf:bool, policy:"reserve_first"\|"after_receipt", hold_receipt:bool}` |
| `POST /api/receipts/<Rid>/release` | 分配回执=放行；解绑回执=解绑成功 |
| `POST /api/receipts/<Rid>/reject` | 分配回执=拒绝；解绑回执=解绑失败 |
| `POST /api/orders/<Oid>/downtime` | 确认 Pod 已停机并回收；body 可带 `{"reclaim_style":"stop_first"\|"with_unbind"}` |
| `POST /api/orders/<Oid>/unbind-retry` | 解绑失败后重试：旧回执作废、生成新回执 |

业务性容量失败返回 HTTP 201/200 且订单 `status=failed`（方便演练脚本观察）；
参数错误 400、回执不存在/订单不存在 404、回执已处理或订单状态不允许操作 409。
`/api/state` 的订单对象新增 `holds`（仍占用数量）、`holds_resources`、`reclaim`
（回收进度：归还计数、方式、回执链、尝试次数、最后错误、完成时间）；回执对象新增
`kind`（`alloc`/`unbind`）与 `kind_text`。

## 4. 实测结果（本次交付前已执行）

- `python3 -m unittest discover -s tests -v`：**26/26 通过**（17 个引擎用例 + 9 个
  HTTP 用例，含 40 线程并发抢占与 20 线程并发停机回收不变量）。
- `python3 scripts/drill.py` 对 Dockerfile 等价命令
  `gunicorn -w 1 --threads 8 app.server:app`：**核对项 66/66 通过，退出码 0**
  （报告：`scripts/drill-report.json`）。
- 用 jsdom 加载真实页面与 `app.js`，真实点击三个自动按钮：放行分支 / 拒绝分支 /
  停机回收自测均全部通过；并逐步点击订单表上的「放行回执 → 确认停机 → 模拟解绑失败
  → 重试解绑 → 模拟解绑成功」，页面状态与占用显示符合预期。
- 静态资源 `/`、`/static/style.css`、`/static/app.js` 均 200；`node --check app.js`
  语法通过；`index.html` 中的元素 id 均能在 `app.js` 中找到引用；`docker-compose.yml`
  YAML 解析与关键字段校验通过（本版未改动 Dockerfile/Compose）。

两个题面分支的关键终态（脚本实测摘录）：

| 核对点 | 放行分支 | 拒绝分支 |
|---|---|---|
| O1 提交后 | `waiting_receipt` @ NUMA0，回执 R1 held，NUMA0 余量 `0/0/0` | 同左 |
| O2（2核/2页/无VF） | **`failed`**：NUMA0 核需2仅余0、大页需2仅余0；NUMA1 大页需2仅余0；未领资源 | 同左 |
| O2 办结时 O1 | 仍 `waiting_receipt`（互不阻塞） | 同左 |
| O1 回执处理后 | `admitted` @ NUMA0 | `receipt_rejected` |
| NUMA0 终态余量 | `{核0,页0,VF0}` | `{核2,页2,VF1}`（恢复样例） |
| NUMA1 终态余量 | `{核2,页0,VF0}` | `{核2,页0,VF0}` |
| O1 的 VF 台账 | `claim numa0-vf0` + `confirm`，无 `return` | `claim numa0-vf0` + `return numa0-vf0` |
| O2 终态 | `failed`（保持） | `failed`（保持） |
| 重复操作回执 | HTTP 409 | HTTP 409 |

补充场景实测：3 核申请 `failed`（两区均「核需3仅余2」）且库存不变；
`2核+1大页` 对照单 `admitted` @ NUMA0；`after_receipt` 对照中 O2 抢先准入后
O1 放行失败、VF 自动归还（NUMA0 终态 `{核0,页0,VF1}`，O2 持有核/页）。

停机回收实测（`scripts/drill.py` 场景 E 与页面自测）：

| 步骤 | 结果 |
|---|---|
| 无 VF 单（2核+2大页）确认停机 | 立即 `reclaimed`，归还 2 核/2 页，NUMA0 恢复 `{2,2,1}` |
| 带 VF 单停机（停机即还方式） | `unbinding`，`holds={0核,0页,1VF}`，核/页已回空闲池 |
| 解绑失败 | `unbind_failed`，VF 仍归原单；期间无 VF 新申请 `admitted`、带 VF 新申请 `failed` |
| 重试后旧回执重送 | HTTP 409；VF 仍归原单，未多记归还 |
| 旧回执后新单资源 | 新单仍 `admitted` 且 owner 未变（4 个核/页资源都在新单名下） |
| 新回执解绑成功 | `reclaimed`，归还计数 `{2核,2页,1VF}` 只记一次，VF 回空闲池 |

## 5. 待补项 / 已知限制

1. **未在真实 Docker 守护进程中构建运行**：验证沙箱没有 docker CLI/daemon；
   Compose/Dockerfile 已做 YAML 与启动命令等价验证。在装有 Docker 的机器上执行
   `docker compose up --build` 即可做最终确认。
2. **纯内存状态**：重启容器/重置即清空，不做持久化；演练工具定位如此。若要长期
   审计可把台账落 SQLite/日志文件。
3. **模拟而非真实 Kubernetes/设备插件**：没有对接 kubelet、Topology Manager、
   SR-IOV Device Plugin 与 CRD；回执扣住是演练台内置的可控钩子（按单 `hold_receipt`），
   后续可把 `numa_engine` 的状态机替换为真实 K8s 调度/设备插件交互（或用 kind +
   假 device plugin 做集成测试）。
4. **单节点、固定两区**：配置接口支持改两区数量，但没有多节点、跨节点调度和
   Pod 启动失败重试/事件（K8s Events）等语义。
5. **前端自动化**：沙箱无 Chromium，改用 jsdom 加载真实页面 + `app.js` 并真实
   点击按钮（三个自动演练按钮与手动回收按钮链均通过）；未覆盖样式与真实浏览器
   渲染差异。
6. **无鉴权/限流**：演练台默认监听 0.0.0.0:8000，仅适合本地/隔离网络演练，
   不要直接暴露到公网。
7. 资源计数为整数容量模型，未模拟 CPU 拓扑（超线程、cache、NUMA 亲和掩码）、
   大页尺寸（2Mi/1Gi）差异与 VF 驱动/网络策略。
8. **回收解绑仍是演练台内的可控钩子**：真实环境需要对接设备插件的 unbind 调用和
   回执（含超时/重试退避），当前由网页按钮模拟成功/失败；重试没有自动退避与次数
   上限，也没有「Pod 停机」事件源（确认停机是人工动作）。
9. **状态除内存外无持久化审计**：回收进度、回执链在重置/重启后消失；若要跨重启
   的审计需引入持久化存储与幂等键落库（当前幂等只靠进程内回执状态）。
