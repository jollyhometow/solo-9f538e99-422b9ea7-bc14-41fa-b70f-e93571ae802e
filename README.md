# 出库质检 · 检查点演练

Flask + SQLite 的出库质检检查点演练页：扫码和称重记录按包裹号配对入账，
值班员可以暂停/恢复写入；停写期间请求保存检查点时，可选择等积压入账或把
待写记录一并存进检查点。检查点只确认「受理请求时」已收到的输入，保存成功后
模拟上游删除这些原件；失败则沿用上一个检查点，未被确认的输入仍留在上游可
重送。服务重启后从最近成功的检查点恢复，并继续处理已确认但未配对/未入账的
记录，台账对每个包裹始终只有一条。

页面另设「进程中断试验」面板：取一份已提交的现场 SQLite 数据（须有成功检查点，
以及至少一个未入账且扫码/称重两路原件都还在上游的包裹）复制成两份独立试验库，
两次试验都走现有 `wait` 保存流程，由**真实子进程**分别在「删原件后、提交事务前」
和「事务提交后、报告成功前」被 SIGKILL，再各用一个**新进程**打开试验库恢复，
网页列出恢复后的检查点、可重送原件和台账，并把「结果不符」与「未到达指定中断点」
分开判定，同时记录整轮耗时和同时保留的试验库份数。试验只写各自的库，现场服务
照常收件、配对和保存。

## 启动

### Docker Compose

```bash
docker compose up --build
# 打开 http://localhost:8080   （如端口冲突：QC_PORT=8090 docker compose up --build）
```

台账库位于命名卷 `qc-data` 的 `/data/qc.db`，容器重启/重建后数据保留。
中断试验的基线快照、两份试验库、恢复报告和日志写在同一卷的
`/data/experiments/runs/<轮次>/`（由 `QC_EXP_DIR` 指定，Compose 已配置），
同样跨容器重建保留；`docker compose down -v` 会连同卷一起删除。

### 本地（可选）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
QC_DB_PATH=data/qc.db python -m qc     # http://localhost:8080
```

### 测试

```bash
pip install pytest
python -m pytest tests/ -q
```

## 页面怎么演练

1. **提交记录**：扫码表单和称重表单都写包裹号。正常写入时，两半到齐立即配对
   入账（台账一包裹一条）。
2. **暂停写入**：点「暂停写入」后，两个表单仍可提交，记录进入「待配对 / 未入账」，
   不写台账。
3. **模拟上游输入**：「放入上游」在 `upstream_inputs` 里生成尚未接收的扫码/称重
   原件（一半包裹有两半，一半只有扫码）。
4. **保存检查点**：
   - `wait`：先把受理时已确认的输入全部接收，再把已配对/可配对的记录入账，然后
     快照。积压会尽量在保存中入账，表现为「等待时补入账」。
   - `pending`：台账现状 + 已暂存的待写记录一并写入检查点，配对留到重启后继续。
   - 「模拟等待（秒）」期间页面照常提交新记录：这些记录不会被本次检查点确认。
   - 勾选「模拟保存失败」：事务回滚，检查点保持上一个，未确认输入仍在上游，可重送。
5. **看结果**：保存状态区显示当前检查点、字节数、用时、删除的原件数和结果；
   下方有台账、待配对、上游剩余输入、检查点历史、保存尝试和事件日志。
6. **验证重启**：`docker compose restart`（或 `docker compose down` 后 `up`），
   页面顶部会显示「启动恢复」：从哪个检查点恢复、续跑配对了哪些包裹、上游有
   多少输入重新可送、中断了几个保存请求。

### 演练脚本建议

- 复位：页面「清空演练」，或 `rm -f data/qc.db*`（Compose 下用 `down -v`）。
- 停写保存 → 删除原件 → 重启：暂停 → 提交几对 → 放入上游 → `wait` 保存 →
  确认上游剩余为 0 → 重启 → 台账条数不变、待配对仍在。
- 保存失败：暂停 → 提交一条 → 勾选失败保存 → 结果「失败（模拟）」、当前检查点
  仍是上一个、该输入回到「上游剩余」→ 重送后再保存成功。

### 进程中断试验（升级前崩溃恢复验证）

页面中部的「进程中断试验」面板把上面的原子性承诺变成可重复的真实进程试验。

**基线数据要求**：一份已提交的现场 SQLite 数据，包含 ① 至少一个成功检查点；
② 至少一个未入台账、且扫码与称重两路原件都还在 `upstream_inputs` 的包裹。
点「① 一键准备标准现场」会通过**现有经理流程**在当前现场库（`QC_DB_PATH`）
追加一个带基准检查点的 `SCENE-…-BASE` 包裹和一个 `SCENE-…-TARGET` 双原件
目标包裹；也可以先用上方控制台手工造出同样形态的现场，再点「检查现场基线」。

**一轮试验**（点「② 运行两轮中断试验」，可勾选试验期间持续现场收件）：

1. 用 SQLite 在线备份 API 把现场库一致复制为
   `experiments/runs/<run_id>/baseline/scene.db`——两份试验都从这同一份数据出发。
2. 再复制出两个互不干扰的试验库：
   - `cases/pre_commit/qc.db`：子进程跑现有 `wait` 保存，在事务内
     **已删除确认原件、已写检查点行但尚未 `commit`** 的钩子点写 marker 并
     `SIGKILL` 自己；
   - `cases/post_commit/qc.db`：在事务**已提交**（新检查点、删除、尝试结果
     全部落盘）之后、后台线程发布 `succeeded` 进度之前被 `SIGKILL`。
   钩子由 `QC_KILL_POINT` 环境变量门控，正常 Web 服务不设置该变量，完全惰性。
3. 每个案例都另起一个**全新进程** `python -m qc.experiment_worker recover`
   打开试验库，执行与 Web 启动相同的 `recover_on_startup()`，把恢复后的检查点、
   台账、上游原件、尝试状态写成 `recovery.json`。
4. 每个案例再用一个不带杀钩的新进程跑一次现有 `wait` 保存做**重送/幂等验证**，
   然后又用新进程读回最终状态。

**判定与页面展示**（每个案例一张卡片）：

- `符合预期`：中断点 marker 存在且进程确为 SIGKILL（returncode -9），并且
  恢复状态满足该案例的预期；
- `结果不符`：到达了指定中断点，但恢复后的检查点/原件/台账与预期不一致，
  卡片列出每条不符原因；
- `未到达指定中断点`：钩子 marker 缺失或进程不是在该点被终止（例如保存提前
  异常或走了别的路径）——这一类与「结果不符」严格区分，避免把没打到点的试验
  误判成恢复正确；
- `试验异常`：试验/恢复子进程本身失败，附日志尾部。

卡片列出恢复后的检查点（#id、模式、字节、台账/待写数、时间）、启动恢复摘要
（中断尝试数、续跑配对、重新可送数）、**可重送原件表**和**恢复后台账表**
（目标包裹行高亮），以及重送验证结论。面板顶部的指标卡记录**整轮耗时**、
**本轮峰值同时保留的试验库份数**（基线 1 + 两个案例库 = 3）、当前实验目录
保留份数和历史高峰（`experiments/metrics.json`）；下方历史轮次表可逐轮回看
完整结果与现场收件计数。

**试验期间的现场**：轮次可并行启动一个后台流量线程，经同一个
`CheckpointManager` 持续向**现场库**提交成对扫码/称重（也可用页面表单手工
提交）。试验子进程只打开各自的复制库，对现场库仅做备份读；现场台账在试验
期间照常增长。流量计数（提交对数、错误数、现场台账前后差值）写入轮次摘要并
显示在面板上；「开始/停止现场收件」按钮也可手动控制。

**命令行自测**（不需要浏览器）：

```bash
python scripts/selfcheck_experiment.py
# 或 pytest tests/test_experiment.py -q   # 7 个用例，含真实子进程强杀
```

## 语义要点（也由 `tests/test_drill.py`、`tests/test_experiment.py` 断言）

- **确认边界**：保存请求受理瞬间冻结上游输入 id 列表；之后到达的记录不进入
  该检查点（`wait` 等待期间和最终提交窗口内都如此）。
- **原子性**：快照生成、检查点行写入、上游原件删除在同一 `BEGIN IMMEDIATE`
  事务中提交；进程在保存中途被杀，重启后该尝试标记为 `interrupted`，按最近
  成功检查点恢复，未确认输入不会被误删。
- **失败沿用**：模拟失败整事务回滚并把域状态恢复到上一个检查点快照；
  上游原件从未被删，因此可重送。
- **重启续跑**：恢复检查点后立即把已确认且两半齐全的暂存记录配对入账；缺一半的
  留在待配对。台账 `parcel_id` 主键 + `INSERT ... ON CONFLICT DO NOTHING` 保证
  每个包裹至多一行。
- **跨检查点携带**：早先检查点已确认、上游原件已删除但尚未配对的暂存记录，会被
  后续检查点一并携带，不会丢。
- **检查点内容**：JSON 快照（`ledger` + `scans` + `weights`），`byte_size` 为
  该 JSON 的 UTF-8 字节数；`duration_ms` 从「受理」计到保存结束。
- **中断试验的两个杀点**：杀点 A 位于同一 `BEGIN IMMEDIATE` 事务内、
  `delete_upstream_inputs` 与检查点/尝试写入之后、`commit` 之前；SIGKILL 后
  SQLite 回滚整个事务，故恢复到旧检查点、被删的原件随回滚回来、目标包裹未
  入账（阶段一已逐笔提交的暂存记录会被旧快照恢复清掉并把上游 `ingested_at`
  清回，原件重新可送）。杀点 B 位于 `commit` 之后、成功进度发布之前；提交
  即耐久，故新检查点、原件删除、尝试 `succeeded` 都保留，恢复后配齐包裹在
  台账中恰有一行。
- **试验隔离与进程边界**：基线是现场库的在线备份；两个案例各用独立库目录，
  杀进程与恢复都在独立子进程中完成；编排进程（Web 服务）不直接打开试验库做
  恢复。试验目录下保留 `summary.json`、各案例 `kill-point.json`、
  `recovery.json`、worker 日志和重送报告，便于复核。

## 交付前核对记录

### 2026-12-05 · 进程中断试验升级

环境：Python 3.11.2、Flask 3.1.3、pytest 9.2、ruff（本沙箱无 Docker  CLI/守护进程）。

本次新增（已实现）：

- `qc/chaos.py`：试验编排。现场库在线备份取基线；每轮一个
  `runs/<run_id>/` 目录（`baseline/scene.db` + `cases/<pre_commit|post_commit>/qc.db`）；
  真实子进程跑现有 `wait` 保存并在杀点被 SIGKILL；每案例另起新进程恢复；
  结果判定（`match` / `mismatch` / `missed_point` / `error`）、重送幂等验证、
  整轮耗时与峰值/累计保留试验库计数（`metrics.json`）、试验期间现场收件流量线程。
- `qc/experiment_worker.py`：`save` / `recover` 两个子命令入口。
- `qc/checkpoint.py`：两个由 `QC_KILL_POINT`/`QC_KILL_MARKER` 门控的杀点钩子
  （正常服务不设置环境变量，钩子惰性）；新增 `add_upstream_pair()` 用于构造
  标准基线目标包裹。
- `qc/app.py`：`/api/experiment/{state,inspect,prepare-scene,run,traffic}`
  五个接口；`create_app(..., exp_root=...)` 与 `QC_EXP_DIR`。
- 页面新增「进程中断试验」面板（`templates/index.html`、`static/app.js`、
  `static/style.css`）：一键准备基线、运行两轮、现场收件开关、基线条件、
  六项轮次指标、两张案例卡片（中断点到达/进程结局/判定与不符原因/恢复检查点/
  可重送原件表/台账表/重送验证/产物路径）、历史轮次表与回看。
- `docker-compose.yml` 增加 `QC_EXP_DIR=/data/experiments`（复用 `qc-data` 卷）；
  `scripts/selfcheck_experiment.py` 一键自测脚本；`tests/test_experiment.py` 7 个用例。

自测结果（已验证，均为本机真实进程/真实 HTTP）：

- `python -m pytest tests/ -q` → **15 passed**（原 8 个 + 新增 7 个）。新用例
  覆盖：标准现场形态、两轮真实 SIGKILL 与新进程恢复的全部断言、试验期间现场
  流量零错误且现场台账增长、未知杀点归类为 `missed_point`、空现场拒绝开轮、
  Flask API 端到端 + 页面/静态资源、recover CLI 子进程。
- `python -m ruff check qc tests scripts` → All checks passed；`node --check
  static/app.js` 通过。
- `python scripts/selfcheck_experiment.py` → **9/9 PASS**。实测一轮约 0.8 s、
  峰值同时保留 3 份试验库；现场流量 12 对、0 错误、现场台账 1→13；
  pre_commit：rc=-9、marker 命中 `after_delete_before_commit`、恢复 `#1`、
  目标台账 0 行、上游剩目标双原件 id `[3,4]`、尝试标记 `interrupted`，重送后
  `#2` 且目标恰 1 行；post_commit：rc=-9、marker 命中
  `after_commit_before_report`、恢复 `#2`、目标台账 1 行、上游 0 条、
  尝试 `succeeded→#2`，再次保存后目标仍 1 行。
- 以容器同款入口本地起服务（`PORT=8090 QC_DB_PATH=.../data/qc.db
  QC_EXP_DIR=.../data/experiments python -m qc`），用 curl 走通
  prepare-scene → run（`live_traffic=true`）→ 轮询 state 的完整网页后端流程，
  结果与上述一致；试验期间 5 对现场流量全部入账（现场台账 1→6，上游另留
  10 条流量原件等待后续检查点确认，符合既有语义）。
- jsdom 24 加载真实页面并把 fetch 指向该服务：面板、基线、6 个指标卡、
  2 张案例卡（判定均「符合预期」）、恢复检查点行（#1 649 B / #2 939 B）、
  可重送原件表、台账表、重送块、历史表均渲染，初始轮询无 JS 报错；
  历史「查看」交互正常（并对 jsdom 缺失的 `scrollIntoView` 做了特性保护）。
- `docker-compose.yml` 通过 YAML 解析与字段核对；`python -m qc.experiment_worker
  --help` 在任意 cwd 配合 `PYTHONPATH` 可运行（与编排器子进程调用方式一致）；
  Dockerfile 的 `COPY qc ./qc` 会自动带上两个新模块。

待补项 / 已知限制：

- 本沙箱没有 `docker`/`dockerd`/docker socket（非 root、无运行时），
  `docker compose up --build` 仍未能在本机实跑；需在有 Docker 的机器上做一次
  冒烟（构建 → 打开 http://localhost:8080 → 一键准备 → 运行试验 → 两张卡片
  均「符合预期」）。服务入口、子进程调用和 Compose 配置均已在本机用等价命令
  验证。
- 试验库与报告按轮次保留在 `/data/experiments/runs/`（每轮 3 个约 68 KB 的
  库加 JSON/日志），目前没有自动清理/保留份数上限；需要时可手工删除旧轮次或
  `docker compose down -v`。页面记录的「历史最多同时保留」是实验目录内
  `*.db` 文件数的高水位。
- 前端验证为 jsdom + 真实 API 的 DOM 冒烟，未做真实浏览器截图/视觉走查；
  上游删除仍是同一 SQLite 表的模拟，未对接真实上游。
- 杀点钩子是演练专用的进程内插桩，仅在显式设置 `QC_KILL_POINT` 的试验子进程
  中生效；它演示的是「进程突然退出」而非真实硬件/OS 故障。

### 2026-12-04 · 初版演练台

核对日期：2026-12-04。环境：Python 3.11.2、Flask 3.1.3、pytest、ruff。

做成了什么：

- `qc/app.py` Flask 页面与 API；`qc/checkpoint.py` 停写/保存/恢复语义；
  `qc/db.py` SQLite 模式与快照；`qc/txn.py` 配对与台账唯一性。
- 单页 UI（`templates/index.html`、`static/app.js`、`static/style.css`）：两个提交
  表单、暂停/恢复、两种保存方式、模拟等待、模拟失败、模拟上游、台账/待配对/
  上游剩余/检查点/尝试/日志，以及保存状态、用时和字节数。
- `Dockerfile` + `docker-compose.yml`（命名卷持久化、healthcheck）。

验证结果：

- `python -m pytest tests/ -q` → 8 passed。覆盖：配对入账、停写只收不写、`wait`
  积压入账且只删已确认原件、`pending` 带走待写记录、模拟失败沿用旧检查点并可
  重送、重启续跑且台账无重复、检查点字节数/用时、上游原件被确认后删除。
- 真实进程（`python -m qc`）实测：停写 → 提交 → `wait` 保存（3 条台账、8 条
  暂存、字节 1822）→ `kill` 重启 → 恢复报告 checkpoint #1、台账不变；模拟失败
  后检查点仍为 #1、失败输入留在上游；重送后保存成功生成 #2；在 4 秒等待中
  `kill -9`，重启把该尝试标记 `interrupted` 并恢复到 #2。
- 并发实测：保存等待期间持续提交记录，检查点 `staged_count` 只等于受理时确认数，
  等待期间的新记录保持在上游/待配对，未混入检查点；保存结束后（未停写时）自动
  补入账。
- 前端用 jsdom 加载真实页面与 mock fetch 实测：暂停、两个表单提交、保存后
  状态胶囊/统计/表格/日志更新，无 JS 报错。
- `python -m ruff check qc tests` → All checks passed。

当时的待补项 / 已知限制：

- 本机没有 Docker 守护进程，`docker compose up` 未能在本环境实跑；镜像与 Compose
  文件按标准写法交付，需在有 Docker 的机器上执行一次 `up --build` 冒烟
  （服务本身已用本地 Python 进程验证）。
- 上游删除是模拟（同一个 SQLite 表），未对接真实上游系统；截图/压测未做。
- 保存为进程内后台线程：若在最终提交前被杀，本次尝试算 `interrupted` 而非
  「部分成功」——这正是演练要演示的「按最近成功检查点恢复」。
