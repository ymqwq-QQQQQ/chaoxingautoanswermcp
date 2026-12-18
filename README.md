# Chaoxing MCP Server（超星学习通）

一个面向 [Hermes Agent](https://hermes-agent.nousresearch.com/docs) 等 MCP 客户端的 stdio MCP Server，
把超星学习通（`i.chaoxing.com` / `mooc1.chaoxing.com` / `mooc2-ans.chaoxing.com`）的常用操作暴露为工具：

- 查询「我学的课」及每门课的任务点完成进度
- 按课程标题定位未完成的**章节测验**，提取题目（文字 + 图片，自动解码 `font-cxsecret` 字体混淆）
- 调用**任意 OpenAI 兼容的大模型**（OpenAI / DeepSeek / 智谱 GLM / 通义千问 / Kimi / OpenRouter / 本地 Ollama 等）解题并归一化答案
- 自动填答、提交、验证任务点是否完成
- 按**单个任务点**逐个推进（同步单步工具 + 后台任务 + 实时状态查询），每完成一个任务点返回可直接汇报的进度文案
- 检查**「作业」栏目**（与章节同级）的完成情况（已完成 / 未完成仍可提交 / 未完成但已截止），并自动作答其中**选择题与填空题**；
  遇到大题/主观题（简答、计算、论述、拍照上传等）不自动作答，而是把题目要求标准回传

> 仅供个人学习辅助使用，请遵守所在学校与平台的使用规范。

## 架构

```
server.py            MCP 工具封装（stdio）：只做参数校验 + JSON 结果返回，不含业务逻辑
client.py            ChaoxingClient：会话/抓取/解析调度/LLM 调用/填答提交/重试节流/后台任务
├─ auth.py           登录（账号密码 / 环境变量 Cookie / cookies.json 兜底）与 Cookie 持久化
├─ parser.py         课程列表、章节、任务点卡片（cards）、章节测验页面解析
├─ solver.py         LLMSolver：OpenAI 兼容 Chat Completions 文本 + 图片解题、答案归一化
├─ homework.py       作业（「作业」栏目）：列表/状态检查、作业页解析、选择填空题自动作答、大题要求回传
├─ font_decoder.py   超星 font-cxsecret 字体混淆离线解码（Noto Sans SC / 思源黑体字形匹配，带缓存）
└─ config.py         配置中心（.env 支持 KEY=VALUE 与 KEY: VALUE）
```

- `client.py` 不依赖 MCP 传输层，可独立测试；`server.py` 仅做轻量包装。
- stdio 模式下 `stdout` 只用于 MCP 协议帧；日志一律写 `stderr`（ASCII）。

## 环境要求

- Python ≥ 3.11，包管理使用 [`uv`](https://docs.astral.sh/uv/)
- 用于解码超星字体混淆的本地 CJK 字体（任选其一，Windows 通常自带）：
  `Noto Sans SC (TrueType).otf`、`NotoSansSC-VF.ttf`、`SourceHanSansCN-Normal.otf`，
  Linux 下的 `NotoSansCJK-Regular.ttc`，macOS 下的 `PingFang.ttc`。
- 一个大模型 API（任意 OpenAI 兼容接口）或本地 Ollama；若模型不支持图片输入，
  解题会自动降级为纯文本重试（图片 URL 仍会保留在结果中）。

## 快速开始

```bash
git clone <your-repo-url> chaoxing-mcp-server
cd chaoxing-mcp-server

# 1. 安装依赖（创建 .venv 并写入 uv.lock）
uv sync

# 2. 配置环境变量
cp .env.example .env      # Windows: copy .env.example .env
# 编辑 .env：填写超星账号密码，以及 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

# 3. 直接测试客户端（不经过 MCP）
uv run python test_client.py                # 登录 + 课程进度 + 章节 + 任务点
uv run python test_client.py solve          # 只提取题目并解题、不提交（dry run）
uv run python test_client.py submit         # 真实处理一个任务点并提交
uv run python test_client.py solve "高等数学"   # 指定课程标题（支持模糊匹配）

# 作业工具的直接测试（不经过 MCP）
uv run python test_homework.py list "高等数学"            # 作业状态检查（单门课）
uv run python test_homework.py listall                    # 作业状态检查（全部未结束课程）
uv run python test_homework.py parse "高等数学" <work_id>  # 只解析作业页（不调用大模型）
uv run python test_homework.py dry "高等数学" <work_id>    # 解题但不保存不提交
uv run python test_homework.py solve "高等数学" <work_id> auto   # 真实作答（auto/always/never）

# 4. 测试 MCP 协议（用真实 MCP stdio 客户端启动 server.py）
uv run python test_mcp_client.py            # login_status + get_courses
uv run python test_mcp_client.py quiz       # 再加 get_quiz（不提交）
uv run python test_mcp_client.py step       # 再加 solve_task_point dry_run
uv run python test_mcp_client.py job        # 再加 start_advance_job(limit=1, dry_run)
uv run python test_mcp_client.py homework "高等数学"   # 再加 list_homework（作业状态）
```

## 配置说明（`.env`）

所有变量见 [`.env.example`](.env.example)，核心只有两组：

### 1）超星账号

```dotenv
CHAOXING_USERNAME=your_phone_or_account
CHAOXING_PASSWORD=your_password
```

登录采用 `passport2.chaoxing.com/fanyalogin` 接口；成功后 Cookie 保存到
`~/.chaoxing-mcp/cookies.json`（可用 `CX_DATA_DIR` 修改目录），下次自动复用。

如果遇到验证码 / 滑块 / 风控导致账号密码登录失败，工具会如实返回原因，此时可改用 Cookie 兜底：

```dotenv
# 方式 A：直接粘贴浏览器里已登录的 Cookie 字符串
CHAOXING_COOKIE=UID=...; _d=...; uf=...; vc3=...; xxtenc=...
# 方式 B：指向导出的 Cookie 文件（JSON 列表或 "a=b; c=d" 文本）
CX_COOKIE_FILE=C:/Users/<you>/.chaoxing-mcp/cookies.json
```

### 2）大模型（任意 OpenAI 兼容接口）

代码不绑定任何厂商，统一通过三个变量配置：

```dotenv
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=sk-your-key-here
LLM_MODEL=gpt-4o-mini
```

`solver.py` 会请求 `POST {LLM_BASE_URL}/chat/completions`，带 `Authorization: Bearer {LLM_API_KEY}`
（若 `LLM_API_KEY` 为空则不带鉴权头，适用于无需密钥的本地服务），请求体为
`{"model": LLM_MODEL, "messages": [...], "max_tokens": ..., "temperature": 0.2}`。

常见提供商的填写示例（均已写在 `.env.example` 注释中）：

| 提供商 | `LLM_BASE_URL` | `LLM_MODEL` 示例 |
|---|---|---|
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` / `gpt-4o` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash`（视觉：`glm-4v-flash`） |
| 通义千问 DashScope | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus`（视觉：`qwen-vl-plus`） |
| Moonshot Kimi | `https://api.moonshot.cn/v1` | `kimi-latest` / `moonshot-v1-8k` |
| OpenRouter | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` |
| 本地 Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:7b`（视觉：`llava` / `qwen2.5vl`） |
| 本地 vLLM / LM Studio | `http://127.0.0.1:8000/v1` 等 | 服务中加载的模型名 |

可选调优：`LLM_TIMEOUT`（默认 120 秒）、`LLM_MAX_TOKENS`（默认 16384）。
推理模型（如 `deepseek-flash` / `deepseek-reasoner`）的推理 token 也计入 `max_tokens`，默认值过小会耗尽预算导致空回复；
若所用服务商限制最大输出长度，可把 `LLM_MAX_TOKENS` 调小（如 2048–4096）。
旧变量名 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`、
`AGENTLY_BASE_URL`、`AGENTLY_MODEL`、`CX_LLM_*` 仍会作为 fallback 被读取。

## MCP 工具一览

| 工具 | 作用 |
|---|---|
| `login_status(refresh=false)` | 检查登录状态与来源（密码 / Cookie 文件 / 环境变量 Cookie） |
| `get_courses(refresh=false)` | 全部课程 + 任务点进度 + 未完成课程列表 |
| `get_course_progress(course_title, max_chapters=30)` | 单门课的章节、整体进度、未完成任务点 |
| `list_task_points(course_title, include_videos=true, max_chapters=30)` | 待完成任务点列表（`quiz` 可自动做；`video/document/read` 标注为暂不支持） |
| `get_quiz(course_title, chapter="", task_index=0)` | 只提取所选章节测验的题目、题型、选项、图片 URL（不调用模型、不提交） |
| `solve_task_point(course_title, task_index=0, chapter="", auto_submit=true, dry_run=false)` | **核心**：处理一个未完成任务点（提取 → 模型解题 → 填答 → 提交 → 验证），返回 `progress_line` |
| `start_advance_job(course_title, limit=0, auto_submit=true, dry_run=false)` | 启动后台任务，按顺序逐个推进多个任务点（一次一个），立即返回 `job_id` |
| `get_advance_job(job_id)` | 查询后台任务状态、`course_progress`、`results`（每条含 `progress_line`）、剩余未完成数 |
| `list_advance_jobs()` / `cancel_advance_job(job_id)` | 列出 / 取消后台任务 |
| `list_homework(course_title="", include_completed=false, refresh=false)` | 检查某门课（`course_title` 留空 = 全部未结束课程）「作业」栏目的完成情况：`completed` 已完成/待批阅、`pending` 未完成仍可提交、`expired` 未完成但时间已结束（已截止） |
| `solve_homework(course_title, work_id="", title_keyword="", dry_run=false, submit="auto")` | 自动作答「作业」中的**选择题与填空题**（单选/多选/判断/填空）；**大题/主观题**（简答、计算、论述、拍照上传等）不自动作答，把题目要求放进 `big_questions` / `big_questions_text` 标准回传 |

**进度汇报约定**：`solve_task_point` / `get_advance_job` 的每条结果都带 `progress_line`，例如：

> 已完成第 1/12 个任务点：「2.2 劳动的本质、分类及作用」— 提交成功并已验证任务点完成；课程任务点进度 87/166；剩余未完成可做题任务点 11 个

`server.py` 的 instructions 要求智能体每完成一个任务点就立刻把这条进度转告用户，而不是等整批结束。

### 作业（「作业」栏目）工具

- `list_homework(course_title="", include_completed=false, refresh=false)`
  - `course_title` 留空 = 扫描全部未结束课程（结果缓存 120 秒）；传课程标题（模糊匹配）= 只查该门课。
  - 每条作业三种状态：`completed`（列表显示 已完成/待批阅/已批阅）、`pending`（未交且作业页仍可作答，即使页面上的截止时间已过）、`expired`（未交且作业页只读，已截止）。同一 `workId` 的「互评」行会合并去重。
  - 附带 `counts`（`total/completed/pending/expired/unknown`）、`progress_text`（如 `15/20`）、`deadline`（`start/end/remaining_seconds/passed`）、`question_count`、`full_score`、`page_type`。
- `solve_homework(course_title, work_id="", title_keyword="", dry_run=false, submit="auto")`
  - 可用 `work_id`（来自 `list_homework`）或 `title_keyword` 指定作业；都不传则取第一份仍可提交的未完成作业。
  - 只自动作答**选择题与填空题**（`qtype` 0 单选 / 1 多选 / 2 填空 / 3 判断），答案按随机选项的 `data` 值提交（选项顺序每次刷新都会变）。
  - **大题/主观题**（简答、计算、论述、拍照上传等）不自动作答：题目要求通过 `big_questions`（结构化）与 `big_questions_text`（可直接转告用户的文本）标准回传，包含题干文字、图片 URL、题型、分值和要求说明。
  - `submit="auto"`（默认）：全部是客观题 → 自动提交；含大题 → 只「暂时保存」（`pyFlag=1`）客观题答案，用户完成大题后自行提交。`"always"` 含大题也提交（大题留空）；`"never"` 只暂存；`dry_run=true` 只解题不写服务器。
  - 已截止 / 已提交的只读作业页：返回 `status` 为 `expired` / `already_submitted`，并附全部题目的 `requirements` / `requirements_text`。
  - 解题按 3 题一批调用大模型（单批失败自动二分重试）；返回 `{status, message, progress_line, homework, objective_questions, big_questions, big_questions_text, submit, verify}`。

## 接入 Hermes Agent

`hermes_config_example.yaml` 是完整示例；推荐用 CLI 注册（路径换成你的实际目录）：

```bash
hermes config set mcp_servers.chaoxing.command "<PROJECT_DIR>/.venv/Scripts/python.exe"
hermes config set mcp_servers.chaoxing.args '["<PROJECT_DIR>/server.py"]'
hermes config set mcp_servers.chaoxing.timeout 300
hermes config set mcp_servers.chaoxing.connect_timeout 60
hermes config set mcp_servers.chaoxing.env.CX_DATA_DIR "<HOME>/.chaoxing-mcp"
hermes mcp test chaoxing        # 期望：Connected + Tools discovered: 12
```

- macOS / Linux 的 Python 路径是 `.venv/bin/python`。
- `server.py` 按脚本所在目录加载 `.env`，因此不依赖启动时的 cwd；Hermes 过滤后的环境变量里
  如果没有 `USERPROFILE/HOME`，可用 `CX_DATA_DIR` 显式指定数据目录。
- **MCP 连接在 Hermes 启动时建立**：注册或修改配置后需重开一个会话 / 重启 Hermes。
- 之后在对话里直接说「查一下我哪些课没完成」「帮我做《高等数学》下一个任务点」即可。

## 工作原理（关键接口与处理）

- 课程与进度：`POST /mooc2-ans/visit/courselistdata` 获取课程卡片，
  `GET /mooc2-ans/mycourse/stu-job-info?clazzPersonStr=clazzId_cpi,...` 获取每门课的任务点完成数。
- 章节与任务点：`stucoursemiddle` → `mycourse/stu`（拿 `enc`）→ `studentcourse` 解析章节树与总体进度 →
  `mooc-ans/knowledge/cards?num=0..` 解析 `mArg.attachments`（`num=0` 多为视频、`num=1` 多为章节测验；
  测验待完成 = 附件带 `job:true`）。
- 提取题目：走 work 模块同款入口 `GET /mooc-ans/api/work?...&enc=&utenc=&ktoken=...`（302 到
  `doHomeWorkNew`），解析 `div.singleQuesId` 中的题型、题干、选项和图片。
- 字体混淆：测验题干被 `font-cxsecret` 子集字体重映射（HTML 里是乱码字符，浏览器靠自定义字体显示正确文字）。
  `font_decoder.py` 用 `fontTools` 取出内嵌 TTF 的 cmap，用 PIL 栅格化每个字形并与本机 Noto Sans SC 全字表做
  IoU 匹配，从而离线还原真实文字；参考矩阵与映射结果会缓存到 `CX_DATA_DIR`。
- 提交与验证：先 `GET /mooc-ans/work/validate`，再 `POST addStudentWorkNewWeb?...`（form data = 页面 hidden 字段 +
  `answer<qid>` / `answertype<qid>` + `answerwqbid`；填空题写入 `answerEditor<qid><n>`），
  成功后重新读取章节卡片确认任务点状态并刷新课程总体进度。
- 作业：`stucoursemiddle` → `stu` 页隐藏 `#workEnc` → `GET /mooc-ans/mooc2/work/list?courseId=&classId=&cpi=&enc=<workEnc>&status=0&pageNum=N`
  解析作业列表（进度 `div.work-progress-box`）；点开作业 `GET /mooc-ans/mooc2/work/task?...` 跟随 302：
  落到 `/work/dowork` = 仍可作答（`div.singleQuesId`、选项 `span.num_option[data]`），`/work/preview` 或 `/work/view` = 已截止/只读。
  作答页 `form#submitForm` → POST `form.action + "&ua=pc&formType=post&saveStatus=1&version=1"`；
  「暂时保存」再加 `&pyFlag=1` 且表单 `pyFlag=1`，提交时 `pyFlag=""`；提交前同样先 `validate`（`status=2` 需验证码则中止）。

## 题型支持

- 已支持：单选题（0）、多选题（1）、判断题（3）、填空题（2，支持多空 `||` 分隔）、简答/论述等文字题（写入 `answer<qid>`）。
- 尽力而为：连线、排序、完形填空、阅读理解等特殊题型没有专门的结构化处理，可能以文本题方式作答或返回未完成。
- 作业工具：只自动作答选择题/填空题（单选、多选、判断、填空）；简答、计算、论述、拍照上传等大题只回传题目要求，不自动作答、不自动提交。

## 已知限制

- 视频、文档、阅读类任务点**不会**自动完成，会以 `solvable=false` 出现在任务列表中并说明原因。
- `stu-job-info` 只会返回部分课程的任务点进度；没有进度数据的课程 `progress_known=false`。
- 超星页面结构可能随版本变化，若接口返回异常请更新 `parser.py` / `client.py` / `homework.py` 中的路径与参数。
- 作业提交若遇到超星验证码（`/work/validate` 返回 `status=2`）会中止并提示手动提交；`submit="always"` 时大题会留空提交，可能影响得分，按需使用。
- 作业选项为随机顺序（`randomOptions=true`）：同一作业每次打开选项顺序不同，必须以当次解析的 `data` 值为准。
- 推理模型（如 `deepseek-flash`）的推理 token 计入 `max_tokens`，过小（如 2048）会被推理耗尽导致空回复；本仓库默认 `LLM_MAX_TOKENS=16384`（`.env` 可覆盖，限制最大输出长度的服务商请调小）。
- 仅用于个人学习辅助；自动答题结果不保证正确，请自行核对。

## 目录结构

```
.
├─ server.py                 # MCP Server（stdio）
├─ client.py                 # 业务逻辑（抓取/解析调度/LLM/提交/后台任务）
├─ auth.py                   # 登录与会话
├─ parser.py                 # HTML 解析
├─ solver.py                 # OpenAI 兼容模型解题
├─ homework.py               # 作业（「作业」栏目）状态检查与选择/填空自动作答
├─ font_decoder.py           # font-cxsecret 字体解码
├─ config.py                 # 配置加载
├─ test_client.py            # 直接客户端测试
├─ test_homework.py          # 作业工具直接测试
├─ test_mcp_client.py        # MCP stdio 客户端测试
├─ .env.example              # 环境变量模板
├─ hermes_config_example.yaml
├─ pyproject.toml / uv.lock
└─ README.md
```
