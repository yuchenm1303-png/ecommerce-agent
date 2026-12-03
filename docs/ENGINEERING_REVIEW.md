# 工程审视与优化计划

审视日期：2026-12-02 · 基线：`main@00bf2a1` + `claude/repository-review-xpv3si`

本文件只记录有代码证据的结论。每一条都附了位置或数据，方便复核。

---

## 一、总体判断

**业务设计成熟，工程基础设施不成熟。**

- 成熟的部分：AGENTS.md 对 AI 与 Python 的职责边界、fail closed、Save/reopen 核对、逐张图片事务、永不 Send to QC 等规则清晰正确；核心链路（采集 → AI 解析 → Fill Plan → 执行器）分层合理；`app/` 没有循环导入；AI 层有真实截止时间、重试和用量统计；API Key 用 DPAPI 加密；发布用 lock 文件固定版本。
- 不成熟的部分：功能的**组装方式**（运行时替换方法）、**验证方式**（测试读源码字符串、CI 长期红色）、**现场可观测性**（打包版错误输出丢失）、**变更纪律**（main 无保护、修症状不修根因）。

"新电脑上总出新 bug、修不完"，是后者叠加的结果：错误看不见，所以只能修看到的那个实例；测试拦不住，所以修一个可能坏另一个；功能层层包裹，所以没人能完整推理一条执行路径。

规模：约 14.5 万行 Python。`gui/` 103 个文件、4.6 万行；`app/` 核心约 4.8 万行；28 个顶层脚本（打包程序只路由其中 9 个）；275 个测试文件。

---

## 二、发现（按影响排序）

### P0：直接导致现场故障或让故障无法诊断

**1. GUI 靠运行时替换方法组装**
- `run_local_gui.py` 依次调用 50 个 `install_*`；`gui/` 中有 41 处 `MethodType` 改写其他对象的方法。
- `BatchController.start_prepare` 被 6 个模块各包一层，`_spawn` 被包 4 层（`listing_offer_support`、`batch_product_files`、`batch_parallel_runtime`、`batch_individual_controls` 等）。
- `import gui` 本身就会替换 `app_access.install_application_access`（`gui/__init__.py`）。
- 已确认由此产生的问题：照片门只在 GUI 路径生效、CLI 路径缺失（已修）；子类在 `super().__init__` 之前使用父类属性导致启动崩溃（#45 已修）；"关键字段需确认"的门藏在 GUI 补丁里，随一个策略函数的返回值悄悄开关。

**2. 打包版看不到错误**
- `packaging/EcommerceAgent.spec` 中 GUI 为 `console=False`，此时 `sys.stdout`/`sys.stderr` 为 `None`，仓库内无任何处理。扩展安装失败、QML 回退等诊断信息全部丢失。
- 434 处 `except Exception`，其中 57 处直接 `pass`。
- 没有错误归类层：worker 的原始异常文本直接进入 `QMessageBox`（例如 `gui/main_window.py:847`），用户看到的是内部诊断信息。同一类问题每次文字不同，看起来像"新 bug"。

**3. 浏览器进程生命周期不完整（安装/更新"拒绝访问"的高可能根因）**
- `app/browser_session.py::_spawn_external` 启动 Edge 时未设置 `cwd`，Edge 继承 GUI 的工作目录（从快捷方式启动时即安装目录）；Edge 以 detached 方式常驻。
- 更新前仅关闭 9222 端口的 Edge（`app/update_browser_gate.py`、`gui/app_updater.py` 仅关闭当前账号端口），Source Edge（9333）和其他账号的浏览器不关闭；退出软件时也都不关闭。
- 只要其中一个仍在运行，安装目录就无法删除或替换。

**4. Edge 未禁用网页翻译**
- `build_edge_command` 只有端口、profile、no-first-run 等参数。中文系统上 Edge 会把 Makro 页面翻译成中文，而 Step 1 的识别依赖页面文字。
- 现有应对是加中文别名、在 prompt 里说明"页面可能被翻译"，属于症状层修补。

### P1：让问题持续产生、难以被发现

**5. 测试不验证真实行为**
- 134/275 个测试文件读取源码字符串；5799 条断言中 1559 条是"源码里包含某段文字"。
- 只有 2 个测试真正创建窗口；CI 中没有任何"在 Windows 上启动安装包"的检查。
- 生产执行器 `app/makro/fast_execution.py::fill_one_section`（365 行，真正写 Makro 的函数）只有 6 个策略级测试；详细测试测的是旧版 `app/makro/execution.py::fill_one_section`（仅旧 CLI 使用）。
- 浏览器级 probe 测试（真实 Chromium + 保存的 Makro 页面）在 CI 中属于一直被跳过的 job；本地运行 19 个中 3 个失败，其中折叠区段未被展开扫描，需排查是扫描器退化还是快照过时。
- Step 1（Vertical/品牌/taxonomy）没有任何页面快照用于离线测试，而现场截图中这类失败最多。

**6. CI 与分支纪律**
- `ci.yml` 的 `tests` job 在 main 上连续失败（缺 GUI 依赖），下游 job 因此一直被跳过（本分支已修）。
- main 未设分支保护；PR 可在红色 CI 下合并；远端 97 个分支；GitHub 上登记着多个来自已删除分支的一次性工作流。

**7. 进程间通信依赖日志文字**
- worker 与 GUI 之间同时使用带标签的 TSV 行（`GUI_EXEC_FIELD\t…` 等 10 类）和**人类可读日志文字**。例如 `gui/preparation_progress.py` 靠匹配 `"===== DIRECT PRODUCT RESOLUTION ====="`、`"captured exact product page:"` 推进进度。修改一句日志就会让界面状态失效，且无测试可发现。

**8. Windows 文件替换无重试**
- 13 处 `os.replace`，仅 `app/source_capture_cache.py` 处理 `PermissionError`。杀毒软件或其他进程短暂占用文件时，保存 `batch.json` 等状态会直接报"拒绝访问"。另有 33 处非原子 JSON 写入（含 `required-overrides.json`、`run-manifest.json`）。
- 9 份各自实现的原子写入函数。

**9. CDP 端口与归属**
- 默认端口 9222 与常见开发工具、远程调试冲突；附着时不校验端口上的浏览器是否为本软件 profile 启动。

### P2：增加复杂度和维护成本

**10. 层级倒置与重复实现**
- 核心库 `app/makro/execution.py`、`fast_execution.py`、`user_decisions.py` 反向 import 顶层旧 CLI `makro_preview_listing.py`。
- 两份 `fill_one_section`；三套 AI 抽象（`app/ai/` 1700 行、`app/providers/` 1958 行、`app/ai_gateway/` 152 行且无人使用）。

**11. 未接入的代码**
- 21 个模块在产品代码中无人导入：`app/commerce/`（1317 行，仅测试引用）、`app/ai_gateway/`、`app/platforms/`、`gui/commerce_delivery`、`gui/telemetry_delivery`、`gui/settings_page`、`app/makro/user_decisions`（运行时价格等待，已无调用方）等。

**12. 策略散落**
- 字段策略表分布在约 15 个文件；同一条策略（价格、必填兜底）在 `business_fields`、`business_decisions`、`listing_content_policy`、`gui/listing_offer_support` 各有一份。AGENTS.md 曾与代码长期相反（已对齐）。

**13. GUI 双渲染栈与装饰层**
- 业务状态在隐藏的 QWidget 树中，再镜像到 Qt Quick 场景；QML 失败时回退到旧 QWidget 显示（`gui/static_qml_view.py::_fail_scene`），未指定图形后端，无软件渲染兜底。桥接与原生壳约 7200 行。
- 约 3000 行纯视觉特效（烟花、樱花、卡片动效、桌宠、开场动画）位于启动路径上，增加 GPU 依赖和启动失败面。

**14. 内嵌 JavaScript**
- 约 2600 行 JS 以字符串形式写在 44 段 Python 代码中，无语法检查、无独立测试；19 处在整个页面范围扫描元素（其中 `taxonomy_resilient` 一处已用 strict xfail 标记）。

---

## 三、根因归纳

1. **扩展靠"包裹"而非"接口"**：新功能通过替换已有方法插入，行为由安装顺序决定。→ 不可推理、易互相破坏。
2. **反馈回路断裂**：现场错误不可见、测试不跑真实行为、CI 红了也能合并。→ 修复只能针对看到的实例。
3. **环境假设未显式化**：工作目录、子进程生命周期、浏览器语言、端口归属、文件锁都依赖"开发机上碰巧成立"。→ 换电脑就暴露。

---

## 四、优化计划

原则：**先恢复反馈回路，再修环境根因，最后收拢架构。** 每个阶段都能独立交付、独立见效；任何阶段都不在一次改动里重写大块代码。

### 阶段 0：已完成（本分支）
- 修复 2 个无法导入的 CLI、GUI 必填面板 NameError、照片门路径不一致。
- 测试从约 95 失败恢复为全绿（3.11/3.13）；CI `tests` job 补齐 GUI 依赖。
- AGENTS.md 与价格/兜底策略对齐；清理死代码与临时文件。

### 阶段 1：让错误看得见（约 2–3 天）
1. 打包版启动时将 stdout/stderr 重定向到 `logs/gui-<日期>.log`（按大小轮转），并统一使用 `logging`。
2. 启动结束时汇总每个 `install_*` 的结果（成功/失败/耗时）写入日志；任一失败在界面状态栏提示一次，而不是静默。
3. 建立**错误归类**：定义少量用户可理解的错误类型（环境/浏览器/网络/Makro 页面变化/AI/数据），每类给出"原因 + 下一步"；弹窗显示归类结果，原始信息折叠在"详情"中。
4. "导出诊断包"按钮：打包 `logs/` 与最近一次 run 的 manifest（脱敏）。

验收：在一台干净 Windows 上制造 3 种失败（端口占用、无网络、QML 失败），每种都能从诊断包中直接定位原因。

### 阶段 2：让测试与 CI 重新有意义（约 1 周，可与阶段 1 并行）
1. 开启 main 分支保护：CI 全绿才能合并。
2. CI 增加 Windows 冒烟：构建安装包 → 静默安装 → 启动 GUI 30 秒 → 检查诊断日志无异常 → 执行一次自更新 → 卸载。
3. probe 测试进入 CI 必跑；排查并修复本地失败的 3 个。
4. 为 Step 1（Vertical、品牌、taxonomy）保存英文与"被翻译"两种页面快照，建立离线回归测试。
5. 为生产执行器 `fast_execution.fill_one_section` 补行为测试（基于现有 Step 3 页面快照）。
6. 规则：新增测试不得以"源码包含某段文字"为主要断言；存量字符串测试在相关模块被修改时顺手替换。

验收：CI 包含 Windows 安装/更新冒烟与浏览器 probe，且连续两周保持绿色。

### 阶段 3：修复新电脑环境根因（约 2–3 天）
1. 所有外部进程（Edge、子 worker）显式设置 `cwd=runtime_root()`。
2. 维护一份"本软件启动的浏览器"登记表（端口 + profile + PID）；更新前与退出时关闭登记表中的全部进程，而不是只关 9222。
3. Edge 启动参数禁用翻译、固定界面语言（`--lang=en-US`，并在 profile 偏好中关闭翻译）。
4. CDP 端口避开 9222（改用专属端口段）；附着前校验目标浏览器的 `user-data-dir` 属于本软件。
5. 提供统一的 `atomic_write_json/text`（Windows 下对 `PermissionError` 有限重试），替换 9 份重复实现和 33 处非原子写入。
6. QML 场景加载失败时切换到软件渲染后端重试一次，并在界面明确提示。

验收：在已开启 Edge 翻译、9222 被占用、杀毒软件实时扫描的干净 Windows 上，完成安装 → 一次 Single → 一次 Batch → 自更新，全程无报错。

### 阶段 4：收拢架构（3–6 周，逐模块推进）
1. **显式扩展点替代方法替换**：为 `BatchController` 与主窗口定义少量钩子（例如 `before_prepare`、`build_execution_args`、`on_job_finished`），把 6 层 `start_prepare` 与 4 层 `_spawn` 包装逐个迁移为钩子注册。每迁移一个模块，删除对应的 `MethodType`。目标：`gui/` 中 `MethodType` 为 0。
2. **单一执行器**：把 `makro_preview_listing.py` 中被核心库借用的函数移入 `app/makro/`，删除旧 `execution.fill_one_section` 和对旧 CLI 的反向依赖。
3. **结构化进程通信**：worker 输出统一为一种带版本号的 JSON Lines 事件（阶段、进度、字段结果、错误归类）；GUI 只解析事件，不匹配日志文字。人类可读日志照常保留，但不再承担协议职责。
4. **策略单一来源**：价格、必填兜底、字段级策略集中到一个模块（配合配置文件），GUI 与执行器都只读取它。
5. 内嵌 JS 移到独立 `.js` 文件，加入语法检查，并在 probe 测试中覆盖。

验收：`gui/` 中无运行时方法替换；`app/` 不依赖任何顶层脚本；GUI 不解析日志文字；修改任一策略只需改一处。

### 阶段 5：瘦身（持续进行）
1. 删除或归档未接入的模块（`app/commerce`、`app/ai_gateway`、`app/platforms`、`app/makro/user_decisions` 等），或明确接入计划。
2. 合并三套 AI 抽象为一套。
3. 视觉特效改为可关闭、默认在检测到低端或远程显示时关闭，且不在启动关键路径上。
4. 开发/探测类脚本移入 `tools/`，与 9 个生产入口分开。
5. 清理远端过期分支与已登记的一次性工作流。

---

### 进度记录（2026-12-03）

| 分支 | 内容 | 状态 |
|---|---|---|
| `claude/repository-review-xpv3si` | 阶段 0；本文档 | 已推送 |
| `claude/phase1-observability` | 阶段 1 全部；另修复：全新数据目录启动即崩溃（批量通道无限递归）、崩溃诊断自身在递归崩溃时丢失记录、遥测脱敏泄露 Bearer 令牌 | 已推送 |
| `claude/phase2-environment` | 阶段 3 的 1、2、3、5 项（Edge 工作目录、更新前关闭全部自有 Edge、禁用网页翻译、统一原子写入）；发现旧的安装清理只关 9222，而账号浏览器实际在 12000–31999 端口 | 已推送 |
| `claude/phase3-test-ci` | 阶段 2 的 2、3、5 项：Windows 安装包冒烟加入"启动安装版 GUI"和"Edge 运行中卸载"；probe 测试全部修复（扫描器在图库区段白等 10 秒）；生产执行器的真实 DOM 行为测试 | 已推送 |

| `claude/phase4-architecture` | 阶段 4 第 1、2 项部分完成：核心执行器不再依赖旧 CLI；删除无调用方模块；`start_prepare`（7 层）与 `_spawn`（4 层）改为显式扩展点，方法替换 41 → 28 处；意图环境变量改为只注入子进程。修复：同链接多行意图在重启后错乱；批量/单品自动上架图从未按意图排序；删除永远不触发的"关键字段需确认"门 | 已推送 |

| `claude/unify-v069` | **统一分支**：发现 v0.1.69 实际从 `feat/local-test-gui` 打包，与 `main` 在 2026-09-24 后分叉。以 v0.1.69 为基线移植以上全部工作；`start_execution`、单品启动（`ReadOnlyRunner.register_launch_extension`）、AI 设置绑定改为显式扩展点。在 69 上额外修复：更新前只关 9222 Edge（源 9333、账号端口未关）；单品真实执行绕过 Product Photos 门；`ci.yml` 合并后重复的 job 键导致整份工作流被 GitHub 拒绝；官方 Qwen 的 Base URL 只读，业务空间 Key（`sk-ws-…`）无法使用。69 自带 29 个失败测试，现全量 1623 通过 | 已推送 |

仍待处理的方法替换（28 处）：`editor.add_row` / `set_locked`（批量链接编辑器，6 处）、`start_execution` / `_finished`（各 2 处）、`window._start_mode`（3 处）及单品执行入口若干。另有 `app/batch_step3_prepare` 对顶层工作流脚本的延迟导入。

新发现（Windows CI 实测）：`gui/native_window_shell.py` 用 Win32 `SetParent` 把 QWidget 层嵌入 Qt Quick 窗口，嵌入失败时直接抛异常，进程随后以 0xC0000005 退出，没有降级路径。真实桌面通常能嵌入成功，但远程桌面/特殊显卡环境下的失败会表现为"启动即崩溃"。列入阶段 4：嵌入失败时回退到不嵌入的兼容显示，并登记为降级组件。

暂缓：阶段 3 第 4 项（换端口/校验归属，受 AGENTS.md 端口约定约束，需 Windows 实机）；阶段 3 第 6 项（QML 软件渲染兜底，需 Windows 实机）；阶段 2 第 1 项（main 分支保护，需所有者确认，且应在 CI 转绿后开启）。

## 五、建议的执行顺序

| 顺序 | 内容 | 预计 | 主要收益 |
|---|---|---|---|
| 1 | 阶段 1 可观测性 | 2–3 天 | 现场问题从"猜"变成"查" |
| 2 | 阶段 3 环境根因 | 2–3 天 | 直接消除安装锁、翻译、端口类故障 |
| 3 | 阶段 2 测试与 CI | 约 1 周 | 防止修一个坏一个 |
| 4 | 阶段 4 架构收拢 | 3–6 周 | 根治"修不完" |
| 5 | 阶段 5 瘦身 | 持续 | 降低长期维护成本 |

阶段 1 与阶段 3 改动小、可以先做；阶段 3 的最终效果需要在 Windows 实机上确认。

## 六、今后的工程约定（建议写入 AGENTS.md）
- 新功能通过显式扩展点接入，禁止在运行时替换其他模块或对象的方法。
- CI 必须为绿才能合并；修 bug 必须附带一个能在修复前失败的测试。
- worker 与 GUI 之间只通过结构化事件通信。
- 所有外部进程必须登记、必须指定工作目录、必须在退出和更新前可被关闭。
- 文档、代码、测试三者在同一个提交中保持一致。
