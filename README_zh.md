<h1 align="center">Quark Drive Skills · 夸克充能</h1>

<p align="center">
  <img alt="skills" src="https://img.shields.io/badge/skills-4-blue"/>
  <img alt="modes" src="https://img.shields.io/badge/single%20%26%20double-supported-success"/>
  <img alt="query" src="https://img.shields.io/badge/query-offline--first-success"/>
  <img alt="languages" src="https://img.shields.io/badge/names-zh%20%7C%20en%20%7C%20ja-orange"/>
  <img alt="agents" src="https://img.shields.io/badge/Claude%20Code%20%7C%20Codex-Agent%20Skills-blueviolet"/>
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green"/>
</p>

<p align="center">
  <b>环境快照</b> · M-9 / M-D · 更新于 <b>2027-01-01</b>
</p>

<p align="center">
  <a href="README.md">English</a> | <b>中文</b> | <a href="README_ja.md">日本語</a>
</p>

<p align="center">
  <a href="https://champion.mpan.top">打开 Quark Drive Web</a> · <a href="https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest">本地版下载</a>
</p>

---

Quark Drive Skills（夸克充能）是面向《宝可梦冠军》（Pokémon Champions）的数据查询、伤害计算与建队备战工具集。把队伍交给 AI 助手，即可核对规则合法性、检索真实队伍中的常见搭配、对比换人或 66 点能力点数（SP）调校的得失，并整理选出方案与赛前备战单。单打与双打独立统计，支持中、英、日三语名称检索。

| 想做的事 | 从哪里开始 |
|---|---|
| 查环境与图鉴、算伤害与速度线、根据实战伤害反推对手配置 | 打开 [Quark Drive Web](https://champion.mpan.top)，数据浏览与浏览器内计算免登录。 |
| 在项目或终端里让 AI 助手读取队伍文件，多轮讨论组队与改队 | 在 Claude Code、Codex 等能运行本地 Python 的助手中安装四个技能及同级 `quark_core/`。 |
| 在浏览器管理本地队伍库、查看计算记录，并与本地助手协作 | 下载 [Quark Drive Console](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest)。预构建包已内置技能，仅做浏览与计算无需配置助手。 |

## 安装技能

需要 **Python 3.10 或更高版本**。如果所用助手能执行终端命令，可以直接把下面这段话发给它完成安装：

> 请从 https://github.com/pmwl0128/quark_drive_skills 的 `.agents/skills/` 安装全部四个技能及同级共享包 `quark_core/` 到当前助手的技能目录。在运行技能的 Python 环境中安装 `quickjs-ng>=0.15`，然后验证计算器 `schema`、当前规则和双打使用率前五名能否正常读取。

**安装或升级时，请将四个技能目录与共享包 `quark_core/` 一并更新并保持在同一父目录下。** `quark_core/` 是共享运行时库而非第五个技能，不含 `SKILL.md`，助手正常应识别到四个技能。

- **Claude Code**：执行下方插件安装命令（自动包含 `quark_core/`），或将 `.agents/skills/` 下的五个目录复制到 `~/.claude/skills/`（仓库内的 `.claude/skills/` 为同一套文件的镜像）。如果此前装过旧插件 `pokemon-champions@pmwl`，请先运行 `/plugin uninstall pokemon-champions@pmwl` 卸载；后续升级可执行 `/plugin marketplace update`。
- **Codex**：将 `.agents/skills/` 下的五个目录复制到 `~/.agents/skills/`。
- **WorkBuddy 及其他兼容助手**：可按 [WorkBuddy 上传指南](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Skills-Market)导入，或通过 [Skills CLI](https://github.com/vercel-labs/skills) 运行 `npx skills add pmwl0128/quark_drive_skills`（全局安装加 `-g`）。这类安装器通常只复制包含 `SKILL.md` 的目录，安装后请从同一版本手动将 `quark_core/` 复制到技能父目录中。

**Claude Code 插件命令**

```text
/plugin marketplace add pmwl0128/quark_drive_skills
/plugin install quark-drive-skills@quark-drive
```

**安装计算器依赖并自检**

`quickjs-ng` 用于在 Python 进程内运行计算器及对手配置反推；未安装时，基础伤害与速度计算会自动回退到 Node.js。在包含上述五个目录的父文件夹中运行以下命令完成安装与自检（最后两条会输出当前规则与双打前五名）：

```bash
python -m pip install "quickjs-ng>=0.15"
python ncp-damage-calculator/scripts/ncp-calc-api.py schema
python pokemon-champions-team/scripts/team.py inspect rules-facts --output json
python pokemon-champions-meta/scripts/meta_query.py ranking --format double --limit 5 --output json
```

## 从一支队伍开始

新开一次助手会话，直接粘贴 Showdown 文本或 JSON、附上游戏内队伍界面的两张截图（特性/招式页与能力页），或指定本地队伍文件。例如将队伍保存为 `team.txt`，按备战顺序逐步追问：

> 1. 检查 `team.txt` 这支双打队在当前规则下是否合法，对照当前环境常见配置与上位队伍找出最难处理的两个对手。
> 2. 保留现有六只成员，扫描或对比两套 SP 调校方案，说明哪些对位能抢先出手，又有哪些原本能扛下的招式会变成乱数或被击倒。
> 3. 根据我发来的对手阵容生成六选四备战单，按可行的选出组合列出各自负责应对的威胁和剩余盲点。

从零组队时，说明赛制、核心成员与排除条件；如果只想从已有宝可梦中挑选，附上持有列表并明确要求只用其中成员。长期备战可将仓库根目录的 [AGENTS.md](AGENTS.md) 放入项目文件夹（Claude Code 用户请同时放入同级的 [CLAUDE.md](CLAUDE.md)）。若个别助手或模型跳过工具直接凭印象作答，可要求它先阅读 `pokemon-champions-team/SKILL.md` 并按完整流程核验。

| 技能 | 可直接提问的内容 |
|---|---|
| [pokemon-champions-dex](.agents/skills/pokemon-champions-dex/SKILL.md) | 种族值、属性、特性、道具、超级石、《宝可梦冠军》学习集，以及中英日名称解析与多条件反查。 |
| [pokemon-champions-meta](.agents/skills/pokemon-champions-meta/SKILL.md) | 单双打使用率、常用配置与队友、多期趋势、双向击倒（KO）暴露分析，以及高分段与赛事真实队伍统计（`topmeta --scope high`）。 |
| [ncp-damage-calculator](.agents/skills/ncp-damage-calculator/SKILL.md) | 精确伤害乱数、确一/确二与击倒概率、耐久线、顺风与戏法空间下的出手顺序，以及根据实战承伤反推对手配置。 |
| [pokemon-champions-team](.agents/skills/pokemon-champions-team/SKILL.md) | 建队与换人对比、合法性与结构诊断、加权对手池对位、成员联防职责见证、66-SP 前沿调校、选出筛选与可打印赛前备战单。 |

### 如何阅读分析结果

- **规则合法性**：按《宝可梦冠军》口径检查。`valid` 表示通过现有检查，`invalid` 指明具体违规项，`unknown` 表示信息不足。每只宝可梦单项最多分配 32 SP、合计最多 66 SP；种族值、学习集和部分机制可能与正作不同。
- **对位与职责**：可对照环境前列、按真实队伍出现频率加权的对手池（`field-buckets`）或指定对手配置测试。先核对双方配置、场地与速度状态——KO 与静态 CHECK 等级（及成员极小职责见证 `slot_duty`）刻画的是给定条件下的单轮攻防关系，不能代替强化、回复或长局轮转判断。
- **SP 调校、选出与备战单**：对比不同 SP 方案跨过了哪些速度、耐久与击倒断点，按必选成员或必须覆盖的威胁筛选单打六选三、双打六选四方案，并导出带数据快照水印的备战单到实战中检验。

## 网页与本地工作台

| 能力 | Quark Drive Web | Quark Drive Console |
|---|---|---|
| 环境与竞技环境、图鉴、算伤与速度线、配置反推、对位表、备战单打印 | 在线即用 | 本地运行 |
| 游戏内队伍界面双截图识别导入 | 支持 | 支持 |
| 队伍库、宝可梦箱子、计算与对位记录 | 保存在当前浏览器 | 保存在本地工作区文件夹 |
| 66-SP 前沿扫描与精确断点调校 | 按当前开放功能与服务额度提供 | 本地直接计算，无额度限制 |
| AI 问答、建队向导与队伍诊断 | 按在线服务功能与额度提供 | 由你配置的本地 AI 助手驱动 |
| 多轮会话交接、澄清提问与改队方案确认 | 不支持 | 内置会话工作台 |

### 启动本地版

下载 [Quark_Drive_Web.zip](https://github.com/pmwl0128/quark_drive_skills/releases/download/data-latest/Quark_Drive_Web.zip)，解压后在该目录打开终端。预构建包需要 Python 3.10+，无需安装 Node.js。

Windows PowerShell：

```powershell
python -m pip install -r requirements-runtime.txt
.\start-local.ps1
```

Linux / macOS：

```bash
python3 -m pip install -r requirements-runtime.txt
chmod +x start-local.sh
./start-local.sh
```

在浏览器打开终端打印的 `http://127.0.0.1:<port>/` 地址即可使用。如需修改端口，可在 `~/.pokemon-champions/config.env`（兼容旧 `pc.env`）中设置 `PCUI_LOCAL_PORT`。

接入本地 AI 助手时，按工作台首页引导运行 `python bridge/pcui install-agent`（Codex 用户加 `--target codex`）。将会话页生成的交接指令发给助手后，即可在同一页面回答助手追问、审批改队候选并查看写回的核验报告。若使用 MCP 客户端，运行 `python bridge/pcui mcp --print-config` 可打印 Claude Code 与 Codex 的注册配置。

<details>
<summary>从源码构建</summary>

需要 Python 3.10+，以及与发布校验一致的 Node.js 22：

```powershell
git clone https://github.com/pmwl0128/quark_drive_skills.git
Set-Location .\quark_drive_skills
python -m pip install -r frontend/requirements-ui.txt
.\frontend\build-ui.ps1
.\frontend\start-ui.ps1
```

Linux / macOS 请将 `frontend/build-ui.sh` 与 `frontend/start-ui.sh` 设为可执行后运行。构建脚本会自动安装 npm 依赖、生成静态数据投影并打包前端界面；请确保本地 bridge、技能、数据投影与前端界面来自同一版本。

</details>

### 存储、隐私与更新

本地服务默认仅监听 `127.0.0.1`，数据浏览与各类计算无需配置模型 API Key。预构建包的工作区默认保存在 `~/.pokemon-champions/workspace`，源码启动默认保存在当前启动目录下的 `storage/`，均可在「存储」页迁移位置；备份时先停止本地服务，再完整复制工作区文件夹。

使用 Quark Drive Web 的在线 AI 功能时，相关提问与队伍输入会发送至在线服务端处理；在本地运行技能或 Console 时，计算在你的电脑上完成，但 AI 助手自身的对话通信仍取决于你所选用的模型服务与客户端配置。

升级预构建本地包时，请将新版压缩包完整解压到新文件夹（若此前曾把工作区放在旧程序目录内，删除旧目录前请先迁出工作区）。源码版拉取更新后重新运行构建与启动脚本即可，切勿只覆盖单个生成目录以免混用不同版本的数据快照。

## 环境数据与下载

页首徽章展示了当前随包技能数据的赛季、规则与更新日期。日常查询直接离线读取本地数据，单打与双打分别统计：随包环境使用率与衍生对位缓存对应当前赛季与规则（过往赛季环境归档保留在历史 GitHub Release 中），真实队伍库则按规则分区保存并在查询时严格按规则隔离。使用率与 KO 记录可能采集自不同日期（例如单打 KO 沿用同赛季较早快照），击倒与被击倒列表中的数字代表顺位名次而非胜率或单次击倒概率。

[data-latest](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest) 中的 `Quark_Drive_Web.zip` 会在每次完整版本发布时同步替换；仅刷新仓库技能数据时不会重打本地版压缩包，可在界面设置面板核对当前加载的数据日期。

### 数据来源与致谢

| 类别 | 来源 |
|---|---|
| 环境数据 | [Silph Scope](https://silph-scope.com/) 提供单双打使用率、常见配置与 KO 记录。使用率备用来源为 [ChampionsBattleData](https://championsbattledata.com/)、[PokeChamp DB](https://pokechamdb.com/) 和 [GameWith](https://gamewith.jp/)，双打 KO 备用来源为 [MetaRoll](https://metaroll.app/ladder)。 |
| 图鉴与译名 | [Serebii](https://www.serebii.net/)、[神奇宝贝百科（52Poke）](https://wiki.52poke.com/)、[PokéAPI](https://pokeapi.co/) |
| 伤害计算内核 | 内置 [NCP VGC Damage Calculator](https://github.com/nerd-of-now/NCP-VGC-Damage-Calculator) 计算核心，并与 [smogon/damage-calc](https://github.com/smogon/damage-calc) 独立交叉核验 |
| 单打队伍 | [ポケモン徹底攻略](https://yakkun.com/)、[OP.GG](https://op.gg/)、[GameWith](https://gamewith.jp/)、[Game8](https://game8.jp/)、[POCH](https://poch.ms/en) |
| 双打队伍 | [Limitless](https://play.limitlesstcg.com/)、[Nimbasa City Post](https://www.nimbasacitypost.com/)、[VGCPastes / Pokepaste](https://pokepast.es/) |
| 单双打构筑文章 | [PokeSol](https://pokesol.app/) |

感谢上述公开资料与工具的作者、赛事组织者及社区贡献者。公开版本仅分发整理脱敏后的查询表与衍生缓存，不包含原始抓取缓存。

## 许可

本项目采用 [MIT 许可证](LICENSE)。第三方组件许可与署名详见 [NCP 计算器上游许可](.agents/skills/ncp-damage-calculator/references/upstream-LICENSE)及 [NOTICE](NOTICE)。

Pokémon 及相关角色名称是 Nintendo / Creatures Inc. / GAME FREAK inc. 的商标。本项目为非官方爱好者工具，与上述公司无关联，亦未获其背书。
