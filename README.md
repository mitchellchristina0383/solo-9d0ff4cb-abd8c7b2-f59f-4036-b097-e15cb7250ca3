# 缓存陈旧故障步骤回放台

源站换版后代理仍返回旧构建号时，值班员把「换版 / 查代理 / 推进时钟」的操作记录贴进页面，
系统从**同一初态**回放，并自动把故障步骤缩短到最小，交给缓存维护者。

页面另设**双层代理演示区**（值班员 → 外层代理 → 内层代理 → 模拟源站，两层各设 TTL），
用于看清旧构建号究竟在哪一层命中、各跳返回 `200` 还是 `304`，以及两层当前构建号与剩余有效期。

## 实现概览

```
app/
├── __init__.py
├── web.py                 # Flask：页面、/api/replay、/demo/* 单层演示、/demo/tiered/* 双层演示
├── templates/index.html   # 单页（原生 JS，无外部 CDN 依赖）：回放 + 双层代理可视化
└── replay/
    ├── engine.py          # 虚拟时钟、本地源站 Origin、带 TTL 的缓存代理 CacheProxy、
    │                      # 记录解析 parse_record、单轮回放 replay_record
    ├── tiered.py          # 【新增】双层模型 TieredCacheDemo：outer→inner→origin、
    │                      # 条件核验 200/304、TTL 钳制、逐跳轨迹 rows、状态快照
    ├── minimize.py        # ddmin 式记录缩短 + 回放次数预算 + 单删核验
    └── errors.py
tests/                     # pytest 50 项：原有 34 项 + test_tiered_cache.py 16 项
Dockerfile                 # base（运行）/ test（自测）两个 stage
docker-compose.yml         # replay-web 服务 + replay-selftest 一次性自测服务（未改动，直接用）
```

### 核心语义

- **同一初态**：每次回放都新建虚拟时钟（从 0 开始）、源站（初态版本可配，默认 `build-1`）
  和代理（TTL 可配，默认 30 秒），互不污染，结果完全确定可复现。
- **虚拟时钟**：只有执行「推进时钟」才前进；TTL 判定为 `当前时刻 >= 写入时刻 + TTL` 即过期回源。
- **末步固定查询**：解析时强制最后一步必须是 `查代理 / query`，否则报错。
- **目标版本对**：先完整回放原记录，在轨迹中找第一次「代理版本 ≠ 源站版本」的查询，
  以该 `(源站版本, 代理版本)` 作为缩短后末步必须复现的目标对。
- **先跑原记录**：若整条轨迹从未读到旧版，直接报出末步两边版本、状态置 `not_reproduced` 并停止，不做缩短。
- **缩短算法**：末步查询保留不动，对前置操作做 Zeller ddmin 贪心缩减；每删一段都从同一初态
  重新回放，末步版本对与目标对一致才算复现。
- **精简完毕口径**：算法细化到单元素粒度，且单独删掉当前记录的**任一**前置操作都无法复现，
  才标记 `minimal`。
- **次数上限**：表单可设回放次数上限（含原记录首跑，默认 100）。预算耗尽仍未核完时状态置
  `unverified`，给出截至目前已复现的最短记录（若一次成功缩短都没来得及做，就把原记录截断到
  第一次读到旧版的查询步兜底），并明确标明未核完与剩余预算。

### 操作记录格式

每行一步，中文或英文关键字均可，也支持 JSON 行；空行与 `#`、`//` 注释行会忽略。

```
查代理
换版 build-2
推进时钟 20
查代理
```

| 操作 | 别名 | 参数 |
| --- | --- | --- |
| 换版 | deploy / publish / 部署 / 发布 | 可选版本号；缺省自动递增 build-2、build-3… |
| 查代理 | query / get / 查询 | 无 |
| 推进时钟 | advance / sleep / tick / 推进 / 等待 | 正整数秒 |

## 双层代理演示区（outer → inner → origin）

打开首页向下滚动到「**双层代理演示区**」卡片即可操作。所有状态为进程内虚拟状态，
时钟只在点「推进虚拟时钟」时前进。

### 缓存 / 核验规则（`app/replay/tiered.py`）

1. 任一层持有**有效副本**（`t < stored_at + effective_ttl`，边界时刻即过期）就就地应答，
   不向上游发请求。
2. 副本**过期**则携带**本层构建号**向上游做条件核验：上游当前构建号相同回 `304`，
   构建号不同或没有副本则回 `200` 完整应答；本层从无副本时发不带凭据的普通 GET。
3. **内层**每次收到源站答复（`200` 或 `304`）后，都按内层自身 TTL **重新计时**。
4. **即使源站对内层回 `304`，内层仍要把外层携带的构建号与自己的当前版本比较：
   不同就必须给外层完整 `200`**，不允许把源站 304 直接转手。
5. **外层**写入（200）或续期（304）时，实际有效期取
   `min(外层自身 TTL, 内层答复剩余有效期)`。
6. 每次查询最多访问源站一次（外层只访问内层，绝不直连源站），响应中的
   `origin_calls` 与快照里的 `origin_calls_total` 可核对。

### 页面展示

- 外层 / 内层 / 源站三张状态卡：构建号（与源站不一致时红色加 ⚠）、副本状态、
  配置 TTL、该副本实际 TTL、**剩余有效期**与到期虚拟时刻；≤5s 显示“快到期”。
- 「本次查询」路径表：每个环节的命中徽标（有效命中 / 已过期 / 无副本 / 未途经）、
  请求携带的核验构建号、各跳状态码（`200 完整` / `304 未修改` / `未发起`）与中文推导说明
  （含 `min(...)` 计算过程、304 为何被换成 200）。
- 命中层高亮：绿色环=本层有效命中，蓝色环=向上游核验/写入，橙色环=本次访问了源站。
- 右侧记录本页全部换版 / 推进 / 查询操作及两层+源站的迷你状态（保留最近 30 条）。

### HTTP 接口（页面按钮实际调用，也可 curl）

| 方法与路径 | 说明 |
| --- | --- |
| `GET  /demo/tiered/state` | 两层 + 源站快照与累计回源次数 |
| `POST /demo/tiered/reset` | 表单 `outer_ttl`(默认10)、`inner_ttl`(默认30)、`initial_version`(默认build-1) |
| `POST /demo/tiered/deploy` | 表单 `version`，留空按 build-2、build-3… 自动递增 |
| `POST /demo/tiered/advance` | 表单 `seconds` 正整数 |
| `GET  /demo/tiered/query?target=outer` | 查外层（默认） |
| `GET  /demo/tiered/query?target=inner` | 直查内层（模拟无条件客户端，恒拿完整 200） |

旧的单层 `/demo/*` 接口与左栏表单下方「附：单层 CacheProxy 接口演示」折叠面板保持不变。

## 用 Docker Compose 启动

```bash
# 启动 Web（http://localhost:8000，双层演示区在首页 #tiered-demo）
docker compose up -d --build

# 容器内一键自测（50 项）
docker compose --profile test run --rm replay-selftest
```

启动后可直接用 curl 体验双层链路（等价于页面按钮）：

```bash
curl -s -X POST localhost:8000/demo/tiered/reset \
  -d 'outer_ttl=10&inner_ttl=30&initial_version=build-1'
curl -s 'localhost:8000/demo/tiered/query?target=outer' | python -m json.tool
```

无 Docker 时的本地等价方式：

```bash
pip install -r requirements.txt pytest
PYTHONPATH=. pytest -v tests
gunicorn --bind=0.0.0.0:8000 --workers=1 app.web:app
```

## 实测结果

环境：Python 3.11.2、Flask 3.1.3、pytest 9.2.0、gunicorn 23.0.0、Node v22.23.4 + jsdom 24。

- `pytest -v tests`：**50 passed**（原有 34 项全部保持通过；新增 `tests/test_tiered_cache.py`
  16 项 = 双层模型语义 10 + HTTP/页面 6）。镜像 `replay-selftest` 服务跑的就是这条命令。
- 用与 Dockerfile 完全相同的命令本地起服务：
  `gunicorn --bind=0.0.0.0:8000 --workers=1 --timeout=60 app.web:app`，
  再以标准库脚本按页面真实调用顺序打 HTTP，三个场景断言全部通过：
  - **内层快到期**（外层 TTL=10 / 内层 TTL=30）：重置 → 直查内层（内层 build-1，TTL 30）
    → `+26s` 后内层剩 **4s** → 查外层：内层有效命中回 `200`（不回源），
    外层写入 TTL `min(10, 4)=4s`，两层均显示剩 4s；再 `+3s` 均剩 **1s**（页面标“快到期”）；
    再 `+1s` 到 t=30 边界查外层：外→内 `304`、内→源 `304`，内层按自身 TTL 重置为 30s、
    外层续期 `min(10,30)=10s`，本次回源 1 次。
  - **两层版本不同 + 304 穿透规则**：重置 → 查外层（两层 build-1）→ 换版 build-2 → `+30s`
    → 直查内层（内→源 `200`，内层变 build-2；外层仍 build-1，状态卡红色 ⚠ 显示版本不同）
    → 再 `+30s` → 查外层：内层持 build-2 核验，**内→源 `304`**；但外层持 build-1 与内层
    build-2 不同，**外→内为 `200 完整`**（路径表明确写出“不能转手 304”），外层写入 build-2、
    TTL `min(10,30)=10s`，全程回源恰好 1 次。
  - **旧构建号在哪层命中**：重置 → 查外层 → 换版 build-2 → 立即查外层：
    `outer_fresh_hit`，外层有效副本 build-1 就地应答，外层→内层与内层→源站均“未发起”；
    `+10s` 外层到边界再查：外层过期带 build-1 核验，内层有效且版本相同，**外→内 `304`**、
    不回源，外层按 `min(10,20)=10s` 续期，旧构建号这一次命中的是内层。
- jsdom 无头真实 DOM 点击核验（加载 gunicorn 返回的页面、桥接 fetch 打真实接口）：
  上述场景 A/B/C 的关键文案、`min(...)` 公式、304/200 徽标、命中高亮环、回源次数与
  16 行操作历史均正确渲染，两个内联 `<script>` 通过 `node --check`，无 JS 运行时错误。
- 错误处理实测：`GET /demo/tiered/query?target=bogus` 与
  `POST /demo/tiered/reset outer_ttl=0` 均返回 HTTP 400 + 中文 JSON 错误
  （顺带把 `ReplayError` 注册到 app 级，修复了原先演示蓝图参数错误没有 JSON 处理器的隐患）。
- 原有回放能力实测结论与此前一致：示例 6 步记录（TTL=30）→ `minimal`、7 次回放、
  最短 3 步 `查代理 → 换版 build-2 → 查代理`；上限 1 → `unverified/exhausted`；
  推进到 TTL 外 → `not_reproduced`；旧 `/demo/*` 单层接口测试与手测均正常。

## 余项 / 边界说明

- **本沙箱内没有 Docker**：无 `docker`/`podman`/`nerdctl` 可执行文件、无
  `/var/run/docker.sock`，当前 uid=1001 且无 sudo，因此没能在本机实际执行
  `docker compose up -d --build`；本次未改动 `docker-compose.yml` 与 `Dockerfile`
  （新模块在 `COPY app/ ./app/` 范围内、新测试在 test stage 的 `COPY tests/` 范围内，
  `requirements.txt` 未变），并用 PyYAML 对 compose 文件做了结构校验。
  有 Docker daemon 的环境按下面命令即可启动并跑自测；上述 gunicorn/pytest 是在等价的
  Python 3.11 虚拟环境中实跑的。
- `/demo/*` 与 `/demo/tiered/*` 的状态都是进程内状态，因此 gunicorn 固定 `--workers=1`；
  回放接口 `/api/replay` 本身无状态、每次从初态重建组件，不受影响。
- 双层模型是**教学模拟**：304 只携带构建号语义、不模拟真实 HTTP 的 `Cache-Control`/ETag
  头与网络故障；“内层答复剩余有效期”由模型放在 JSON 快照与路径说明中，供外层做 min 钳制。
- 在 min 钳制规则下，外层副本的到期时刻不会晚于其写入时内层副本的到期时刻；因此
  “两层版本不同”稳定出现在：内层经「直查内层」先行刷新、而外层仍持旧副本（通常已过期）时，
  这正是观察“源站 304 但内层给外层完整 200”的标准姿势（页面附了分步脚本）。
- 页面为服务端渲染 + 原生 fetch，无前端构建与外部网络依赖，离线内网可用。
