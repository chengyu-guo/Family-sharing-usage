# Ultra 多车拼车用量监控 + Antigravity 额度小助手

严格遵循以下红线：
- **零反代 / 零网关**：不碰订阅转发，无连坐封号风险。
- **零账号凭证**：不收集 OAuth Token、密码、Cookie。
- **只报计数不报内容**：本地 SQL 绝不读取 `step_payload`，仅上报 token 数、模型名与时间戳，客户端内置「查看上次上报的原始 JSON」隐私自证功能。
- **严格只读本地**：SQLite 使用 `mode=ro` 打开（锁冲突时只读临时拷贝），绝不修改官方客户端及数据库。
- **额度只走官方命令行**：额度只通过官方 headless CLI `agy -p "/usage" --output-format json` 获取（实测 0 轮对话、0 token，不消耗额度），不读本地 language_server、不调任何内部 RPC。

---

## 核心特性

1. **多车管理（服务端 Docker 单容器 + SQLite WAL）**
   - 一套后台同时管理多辆 Ultra 车（5x / 20x；共享车 / 二人车 / 朋友车 / Web 车），每车池子与对账完全隔离。
   - **家庭共享池**：家庭组的 Gemini / Claude+GPT 额度是全家共用的一个池子，所以每个池子只需要一台机器采样（见下文「额度采样与对账原理」）。管理员仍可手动覆写池子模式。
   - **极简 3 页管理员网页版**：Cookie 安全鉴权（地址栏无密钥，放心截屏发群）、一键生成成员接入码 (`AGY-...`)、按周额度校准的掉额对账（估算每人用掉池子多少、还有多少对不上）、同车额度划转与公共额度池流转、一键复制群内提醒话术。不做「嫌疑人排序」，只如实列出窗口内谁的助手离线。
2. **用户端「Antigravity 额度小助手」（Go 单文件原生桌面窗 ~11MB + 零依赖 Python 命令行版）**
   - **一键接入与一键升级**：双击运行即弹出独立原生桌面窗（无需打开浏览器标签页，关闭自动收进系统托盘，左键托盘图标快速呼出/隐藏）→ 粘贴车主发来的一串 `AGY-...` 接入码即可完成绑定并开启免提权静默开机自启；支持从 GitHub Releases 自动校验 SHA256 一键升级并平滑重启。
   - **实用工具 + 迷你悬浮窗 + 同车划转**：实时上下文环形仪表与输出速率曲线、个人用量与模型拆分、KV Cache 缓存命中率体检卡、个人车队份额进度条（仅自己可见）、**同车额度互相划转或放入/领取公共池**、个人超额/满血重置本地桌面通知、原始 JSON 隐私自证，以及可置顶的**迷你悬浮 HUD 模式**。
   - **断网 / 服务端未开离线续传**：本地持久化离线队列（`~/.agy-helper/offline_queue.json`，最多缓存 2,000 条心跳；额度快照不进队列，过期快照没有对账价值），服务端恢复后通过 `POST /report/batch` 按时间顺序自动幂等补传，且脏会话不会丢失。
   - **代理环境兼容**：`agy` 不认 Windows 系统代理，小助手调用 `agy` 时会自动把系统代理（或配置里的 `agy_proxy` / 环境变量 `AGY_PROXY`）作为 `HTTPS_PROXY` 传给它；环境里已有 `HTTPS_PROXY` 时不覆盖。

---

## 额度采样与对账原理

**额度从哪来**：`agy -p "/usage" --output-format json` 返回每个模型组（「Gemini Models」「Claude and GPT models」）的周额度和 5 小时额度剩余比例（连续小数）与重置时间。官方说明：额度按 token 成本比例扣减。

**谁来采、什么时候采**
- 每个家庭池只由 **一台** 机器采样。服务端在「装了 `agy` 命令行、助手在线、最近没有采样报错」的成员里挑一个，管理员（owner）优先；它离线或报错时自动换人。
- 只有在 **家里有人产生新用量** 时才采样；没人用时每 60 分钟采一次兜底（用来发现网页版、IDE 等没上报的用量）。
- 两次采样最短间隔 **5 分钟**，服务端也无法调低。
- 采样机上的 `agy` 必须已登录，且助手要运行在桌面登录会话里（通过 SSH / 服务账户运行时 `agy` 读不到登录状态）。
- 客户端参数 `--quota auto|always|never`（或配置项 `quota_sampling`）：`auto` 听服务端安排（默认），`always` 每 5 分钟采一次，`never` 永不采样。

**怎么对账**
- 每一步的 token 先按 **该模型的价格表** 换算成计费当量：`新输入 × 输入单价 + 缓存读取 × 缓存单价 + (输出 + 思考) × 输出单价`，再除以本池参考模型（Gemini 池 = Neon，Claude/GPT 池 = Sonnet）的输入单价。实测 Gemini 和 Claude 的本地记录里「输入」都只含新输入，缓存读取单独计数。
- Orchestrator 模式下，指挥模型和执行模型的每一步都按各自真实模型记录，分别计入各自的池子（例如 Neon 指挥 + Sonnet 执行，会同时扣 Gemini 池和 Claude 池）。
- 客户端按 **5 分钟 × 模型** 上报用量；服务端用周额度的下降去拟合（只用全家助手都在线的时间窗，跨重置的窗口丢弃；从没接入过助手的成员不算进「全家」，否则永远凑不齐，他们的用量计入「未归属」）：
  1. **每个模型一个实测系数**：加权最小二乘，「实际花费 / 价格表」。一个模型在完整窗口里累计对应 ≥2% 的池子、且能和其他模型分开（相对误差 ≤30%），才算「实测」；否则按价格表。总是同时出现、分不开的模型一起回到价格表，不会让其中一个背锅。
  2. **每个池子一个比例**：「每 1% 额度 ≈ 多少等效 tokens」，需要累计下降 ≥2% 才出，并给出误差范围。
  3. **近期数据权重更高**（半衰期 72 小时，回看 14 天），所以计费调整会在几天内被自动吸收，不需要人去改价格表。
- **计费变化检测**：用 48 小时以前的数据预测最近 48 小时的额度下降。如果实际一致地偏离 ≥15%（或平时误差的 2.5 倍），且多数时间段同方向偏离（一次性的未上报用量不会触发），就判定「计费可能有变化」：管理页和成员面板都会提示，校准改为更看重最近 24 小时；变化主要来自某个模型时只修正这个模型，其他模型已实测的系数保留。
- 有系数后：每人估算占池 = Σ(自己各模型的等效 tokens × 实测系数) ÷ 比例；池子总下降减去所有人的估算，剩下的就是「未归属」。
- **掉额对不上**：一个时间窗里没有任何上报用量，池子却掉了 ≥0.2%，就标「无上报掉额」（掉 ≥3% 标「高危差额」）；已校准时，掉额比上报用量对应的多出容差，标「偏差偏大」。近 24 小时里这些对不上的掉额累计 ≥1%，每个池子每天记一条「额度对不上」异常（≥5% 为高危），并列出这些时段助手不在线的成员。
- **份额超限**（滚动 7 天，每个共享池分别判断）：本人近 7 天用掉的池子百分比 > 应得份额 × 7 天总额度，就标「份额超限」。7 天总额度按周额度 100% 计；正常的每周重置只是续上这 100%，不额外加；**提前重置**（在公布的重置时间之前就回满）或不重置直接补发的额度，按补回的量加进总额度（例如 4 人车各 25%，期间提前重置补回 30%，总额度 130%，每人可用 32.5%）。比例还没校准出来之前不判定。和其他人用了多少无关：车里只有一个人在用，也不会因为「占了全车 100% 的 token」被标超限。
- 价格表在 `server/app/pricing.py`（客户端镜像 `client-go/internal/scanner/pricing.go`，只影响本机校准前的显示），支持按生效日期记多条（如 Carbon 2026-12-01 起涨价）。它只是起点，过时或缺失只会在新模型积累够用量前影响精度。旧版助手上报的不分模型用量记为「未分模型」，按池子参考价计算。

**已知盲区**
- IDE（`~/.gemini/antigravity-ide/conversations/*.pb`）的会话还没解析，IDE 里的用量目前只会出现在「未归属」里。
- 网页版和没装助手的设备同样只会体现为「未归属」。
- 实测系数需要家里每个人的助手都在线的时间窗；只有一个人用某个模型时，这个模型的系数要等他用够约 2% 池子才会从价格表切换成实测。

**需要维护的地方**（agy 升级后最可能出问题的）
- 本地会话库的 protobuf 字段号和 `step_type`（`client-go/internal/scanner/scanner.go`）：agy 改格式后读不到用量，面板会显示 0，而不是悄悄算错。
- 模型编号表 `client-go/internal/scanner/enums.go`：新模型优先从会话库自带的模型名读取，读不到的显示为 `enum-数字`，计入「其他」池。
- `agy /usage` 的 JSON 结构（`client-go/internal/usagecli`）：解析失败会作为「采样警告」显示在管理页。
- 计费变化不需要维护（见上），价格表只在出了全新模型、想让它一开始就更准时才值得补一行。

---

## 快速开始

### 1. 服务端 Docker 一键部署（车主）

```bash
cp .env.example .env
# 编辑 .env，务必修改 ADMIN_KEY 与 PUBLIC_URL（用于生成成员接入码）

# 方式 A：直接暴露端口（配合你自己的 Nginx / Cloudflare Tunnel）
docker compose up -d --build

# 方式 B：内置 Caddy 全自动 HTTPS（先复制 Caddyfile.example 为 Caddyfile 并改域名）
cp Caddyfile.example Caddyfile
docker compose --profile caddy up -d --build
```

打开浏览器访问 `http://你的服务器:8080`（或你的 HTTPS 域名）：
1. 输入 `.env` 中配置的 `ADMIN_KEY` 登录。
2. 点击 **「+ 新建车队」** 创建车队（如 `Ultra 20x 1号车`）。
3. 点击 **「+ 添加成员」**（建议先给自己建一个 `owner` 成员，并在自己电脑上装好、登录 `agy` 命令行，这样额度由你的电脑采样）。
4. 点 **「复制接入码」** 把 `AGY-...` 发给对应成员即可。

---

### 2. 成员侧：Go 单文件托盘小助手（推荐）

#### 编译方式（如本机无 Go 环境，可直接用 Docker 一键编译 Windows 无黑框 `.exe`）

```powershell
# 使用 Docker 编译 Windows 64 位无黑框单文件 .exe（无需本机装 Go）
docker run --rm -v "${PWD}\client-go:/src" -w /src golang:1.23-alpine sh -c "go mod tidy && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -ldflags='-s -w -H=windowsgui' -o /src/agy-helper.exe ./cmd/agy-helper"
```

或在已装 Go 1.23+ 的环境中进入 `client-go/` 执行 `make windows` / `make darwin-arm64` / `make linux`。

#### 成员使用方式
1. 双击运行 `agy-helper.exe`（自动打开独立桌面小窗；若加 `--tray` 则静默启动到右下角托盘）。
2. 粘贴车主发来的 `AGY-...` 接入码 → 点击 **「立即绑定」**，自动开启开机自启并常驻右下角托盘（左键托盘图标随时呼出/收起窗口，右上角可一键切换迷你置顶悬浮窗或深浅主题）。
3. 支持的命令行参数（适合排查或车主轮询）：
   - `agy-helper.exe --tray`：静默最小化启动到系统托盘（开机自启默认使用）
   - `agy-helper.exe --version`：打印当前客户端版本号与升级仓库地址
   - `agy-helper.exe --dry-run`：仅本地扫描并打印 JSON，不联网
   - `agy-helper.exe --pair AGY-...`：命令行绑定接入码
   - `agy-helper.exe --once`：单次同步/续传
   - `agy-helper.exe --quota always`：强制本机每 5 分钟采一次额度（默认 `auto`，听服务端安排）

### Linux 纯命令行（无桌面）

无桌面的服务器 / VPS 可用 `-headless` 常驻，并交给 systemd 用户服务托管：

```bash
# 1. 安装二进制（从 GitHub Releases 下载 linux 版，或在 client-go/ 执行 make linux）
install -Dm755 agy-helper ~/.local/bin/agy-helper

# 2. 绑定接入码，并用 -dry-run 本地自检（不联网）
~/.local/bin/agy-helper -pair AGY-xxx
~/.local/bin/agy-helper -dry-run

# 3. 安装 systemd 用户单元并启动
mkdir -p ~/.config/systemd/user
cp deploy/systemd/agy-helper.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now agy-helper

# 4. 未登录也保持运行（开机自启）
loginctl enable-linger $USER

# 5. 查看日志
journalctl --user -u agy-helper -f
```

> **额度采样限制**：`agy` 需已登录且在桌面登录会话中运行；SSH / 服务账号下 `agy` 读不到登录态，因此单元中使用 `-quota never` 关闭额度采样（也可在配置里设 `quota_sampling: "never"`）。用量上报不受影响，额度由车队中其它有桌面会话的成员采样。

Python 备选：把 `client-py/agy_reporter.py` 复制到 `~/.local/share/agy-helper/`，改用 `deploy/systemd/agy-reporter-py.service`（`--quota never --loop`），服务名为 `agy-reporter-py`。

---

### 3. 成员侧备用：纯 Python 标准库零依赖版（`client-py/agy_reporter.py`）

适合 macOS / Linux 用户或不想用 `.exe` 的成员，无需任何 `pip install`：

```bash
# 1. 绑定接入码
python client-py/agy_reporter.py --pair AGY-xxxx

# 2. 本地自检（验证统计数字与零隐私泄露）
python client-py/agy_reporter.py --dry-run

# 3. 常驻运行（上报间隔默认跟随服务端设置，通常 300 秒；额度采样由服务端安排，最短 5 分钟）
python client-py/agy_reporter.py --loop
```

---

### 4. 发布新版客户端（自动触发用户端一键升级）

只需推送形如 `v*` 的 Git Tag，GitHub Actions 会自动运行服务端与客户端全量测试、编译 Windows/macOS/Linux 二进制并生成 `SHA256SUMS.txt` 发布到 GitHub Releases：

```bash
git tag v1.0.1
git push origin v1.0.1
```

成员在桌面小助手「设置与隐私 → 版本与一键升级」点击「检查更新 → 一键升级」即可自动下载校验并无缝重启升级。

---

## 目录结构

```text
├── docker-compose.yml          # Docker Compose（服务端 + 可选 Caddy 自动 HTTPS）
├── Caddyfile.example           # 自动 HTTPS 反代示例
├── .env.example                # 环境变量模板
├── server/                     # FastAPI + SQLite WAL 服务端 + 极简多车网页版
├── client-go/                  # Go 单文件托盘小助手（5 大实用工具 + 离线续传）
├── client-py/                  # 纯 Python 标准库零依赖命令行版（含离线续传）
└── tests/                      # 自动化测试（扫描解析、离线续传、额度采样、校准对账）
```

---

## 风险与条款

- 额度查询只用官方命令行，不调用内部接口。Google 曾提醒，直接调用内部 API 可能导致账号被标记，所以本项目已移除旧的本地 language_server RPC 方案。
- 本地统计只以只读方式读取官方客户端写在你电脑上的会话数据库，并且只读 token 计数、模型名和时间戳。这种读取是否完全符合 Google 最新的 Antigravity 条款，目前没有官方明确说法，请自行判断。
- 校准结果是估算，不是官方账单。请把它当作家庭内部「心里有数」的参考，不要用来追责。
