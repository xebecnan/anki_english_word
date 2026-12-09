# Anki 英语单词卡片生成器

自动批量生成高质量 Anki 英语学习卡片的工具。

## 功能特点

- **智能释义生成**: 使用可配置的 LLM API（DeepSeek / OpenAI / Kimi / 中转站等）为单词生成专业的音标、多义词解释和地道例句
- **自动音频获取**: 从有道词典或 Google TTS 自动下载单词发音
- **批量添加卡片**: 通过 Anki-Connect API 自动将卡片添加到 Anki 牌组
- **填空式学习**: 生成的卡片使用 Anki 填空（Cloze）格式，便于记忆
- **词组产出模式**: 针对短语动词/搭配的产出型卡片：从「想说什么中文时用它」讲起，覆盖可分性、近义辨析和小品词重音
- **单词辨析模式**: 对比相似单词的用法差异，生成辨析卡片

## 工作原理

流程拆成两个独立阶段（决策背景见 `docs/adr/0001-准备与导入两阶段拆分.md`）：

```
wordlist.yaml ──► 【准备阶段】（无需 Anki，词条级并发）
                    ├─ LLM API (可配置 provider) → 单词释义
                    ├─ 有道/Google TTS → 发音(MP3)
                    └─ 离线构建卡片字段 → new_info/ 中间产物
                              │  {"raw": LLM原始输出, "cards": [构好的卡片]}
                              ▼
                 【导入阶段】（需要 Anki，纯搬运，零 LLM/零构建）
                    ├─ 上传音频到 Anki 媒体库
                    ├─ addNote（allowDuplicate=false 查重兜底）
                    └─ 归档到 archived/ 并删除本地 mp3
```

1. **准备**：从 `wordlist.yaml` 读取词条，取释义、下载发音、离线构建完整卡片字段
   （音频引用的媒体文件名是确定性的 `_eauto_<word>.mp3`，所以不连 Anki 也能构卡），
   产出存入 `new_info/`。释义与音频齐备即「就绪」
2. **导入**：Anki 在线时批量搬运就绪词条；Anki 离线时提示就绪数量后正常退出
3. **一条龙**：默认命令两段都跑——已就绪的词条准备时自动跳过，所以
   「空闲时跑一次（Anki 关着）只做准备，课用时再跑一次（Anki 开着）秒级批量导入」

失败词条留在 `new_info/`，重跑自动续作；插卡成功但归档前崩溃的词条
重跑时靠查重拦截，不会重复建卡。

## 安装

需要 Python 3.11+，以及安装并运行 [Anki](https://apps.ankiweb.net/) 和 [Anki-Connect](https://ankiweb.net/shared/info/2055492159) 插件。

推荐在虚拟环境中以可编辑模式安装（依赖由 `pyproject.toml` 自动装齐，同时获得 `anki-english-word` 命令行入口）：

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
```

Windows 下装好后可直接运行仓库里的 `anki.bat` 启动（内部调用 `.venv\Scripts\anki-english-word.exe`，可以带参数透传）。

不想创建虚拟环境的话，也可以手动安装依赖后直接 `python main.py` 运行：

```bash
pip install requests beautifulsoup4 gTTS pyyaml
```

## 配置

首次运行时，程序会自动生成 `config.yaml` 模板；若检测到旧版 `config.json` 则自动迁移为 `config.yaml`（原文件保留）。

LLM 服务商通过配置切换（主流服务商均兼容 OpenAI 协议，`base_url` 填根路径即可）：

```yaml
llm:
  active: deepseek              # 当前使用的 provider，切换服务商改这一行
  providers:
    deepseek:
      base_url: https://api.deepseek.com
      model: deepseek-chat
      api_key: sk-xxx
    openai:
      base_url: https://api.openai.com/v1
      model: gpt-4o-mini
      api_key: ${OPENAI_API_KEY}   # 支持 ${VAR} 环境变量引用
    relay:                         # 第三方中转站示例
      base_url: https://api.ohmygpt.com/v1
      model: gpt-3.5-turbo
      api_key: sk-xxx

# 网络代理：仅用于 Google TTS 等境外服务，不影响 LLM 请求
proxies:
  http: http://localhost:8123
  https: http://localhost:8123
```

更多 provider 示例和可选参数（timeout / temperature / retries）见 `config.yaml.example`。

### api_key 的优先级

1. 环境变量 `{PROVIDER大写}_API_KEY`（如 `DEEPSEEK_API_KEY`、`OPENAI_API_KEY`，兼容旧版行为）
2. 配置文件中的 api_key（其中 `${VAR}` 形式的引用在加载配置时展开为环境变量的值，之后与字面值等价；引用的变量未定义时解析为空并警告）

## 使用方法

### 1. 创建单词列表

在 `wordlist.yaml` 中添加要学习的单词（可参考 `wordlist.yaml.example`）：

```yaml
# wordlist.yaml
en:
  default:
    - savvy
    - tribulation
    - epiphany
  名词:
    - dough
  词组:
    - drift off

zh:
  default:
    - 你好
```

- **顶层 key**: 语言代码（如 `en`, `zh`），用于 Google TTS 发音
- **第二层 key**: 单词类型（如 `default`, `名词`, `词组`, `compare`）
  - `default`: 使用标准卡片模板（ShuffledCloze）
  - `名词`: 使用简化的正反面卡片模板
  - `词组`: 词组/短语动词模式（仍用 ShuffledCloze 模板，改用词组专属讲解，见下文）
  - `compare`: 单词辨析模式（见下文）
- **单词列表**: 每个类型下是一个字符串数组

### 单词辨析模式

用于对比相似单词的用法差异。在配置中添加 `compare` 节点：

```yaml
en:
  default:
    - savvy

  # 辨析模式：每组至少2个单词
  compare:
    - [fission, fissure]
    - [predicament, plight]
    - [affect, effect, impact]  # 支持超过2个单词
```

辨析卡片使用 Anki 的「填空题」（Cloze）模型，字段为 `文字` 和 `Back Extra`：

**正面（文字）**:
```
Nuclear {{c1::fission}} is a process that releases enormous amounts of energy.
( fission / fissure )
```

例句中答案词被挖空，根据括号里的候选词作答。

**背面（Back Extra）**:
```
答案: fission

翻译：核裂变是一个释放巨大能量的过程。

[sound:_eauto_fission.mp3]

- fission：名词，指分裂、裂变（核裂变、细胞分裂），与句子语境完美匹配
- fissure：名词，指裂缝、裂隙，与 nuclear 搭配不自然（显示为删除线）
```

### 词组模式（短语动词/搭配）

用于 drift off、give up 这类短语动词和动词搭配。学习者通常认识其中每个单词，痛点是不会在口语中主动使用整个词组，所以卡片设计是产出导向的：

- **definition 从「想说什么中文时用它」讲起**，并覆盖语法（及物性/可分性）、语域、近义辨析、发音（重音落在小品词上）四个维度
- **例句挖空整个词组**（含屈折形式，如 drifted off），例句模拟真实口语产出场景
- 卡片复用 ShuffledCloze 模板，只是讲解内容由 `prompt_phrase.txt` 生成
- 有道 TTS 对带空格短语可正常发音；本地/媒体库文件名中空格自动转为下划线（`drift off` → `drift_off.mp3`）

```yaml
en:
  词组:
    - drift off
    - give up
```

运行辨析模式：
```bash
# 只运行辨析模式
python main.py -c

# 默认模式也会处理辨析组：普通类型跑完后接着跑 compare（已处理的组自动跳过）
python main.py
```

### 2. 运行程序

用 `pip install -e .` 安装后可直接用 `anki-english-word` 命令代替 `python main.py`，参数一致。

```bash
# 一条龙（默认）：先准备，Anki 在线则接着导入；离线则提示就绪数后退出
python main.py

# 只准备（空闲时跑，Anki 关着也没关系）
python main.py --prepare

# 只导入就绪词条（Anki 打开后跑，秒级完成）
python main.py --import

# 指定准备阶段并发数（默认取 config 的 prepare.workers，缺省 4）
python main.py --workers 6

# 只获取单词释义并构卡（不下载发音，词条保持未就绪）
python main.py -i

# 只下载发音
python main.py -s

# 下载并上传发音到 Anki（维护命令，需要 Anki）
python main.py -S

# 强制重新处理（跳过已存在的单词）
python main.py -f

# 使用 Google TTS 代替有道发音
python main.py -g
```

### 修复单词发音

发现某个已添加单词的发音不对时，可只针对该单词重新获取并覆盖 Anki 里的旧音频，卡片无需重建：

```bash
# 用 gTTS 重取（修复有道念错发音的常用手段）
python main.py -r complaint

# 改用有道发音
python main.py -r complaint --youdao
```

程序会自动探测 Anki 媒体库里该单词实际使用的文件名（兼容旧版无前缀的 `<word>.mp3` 和新版的 `_eauto_<word>.mp3`）并同名覆盖，完成后 Anki 同步即可在其他设备生效。

### 排查其他设备上音频缺失

iOS 这类大小写敏感的设备上，若出现「PC 能播、手机提示音频不存在、反复同步也修不好」，
通常是卡片引用的文件名与媒体库里的实际文件名大小写不一致：Anki 会把新加入媒体库的文件名
整体小写化，而卡片里可能仍写着大写前缀（见 `docs/adr/0002`）。这类问题媒体层面没有缺失，
所以同步永远认为无事可做——用审计命令把两边的真实字符串比一遍：

```bash
# 只读审计：列出引用与文件名只差大小写的条目、真正缺失的引用、无人引用的孤儿文件
python media_repair.py audit

# 只看某几个词
python media_repair.py audit squirm chamomile

# 打印修复计划（默认 dry-run，不写入 Anki）
python media_repair.py fix

# 确认后真正改写卡片字段
python media_repair.py fix --apply
```

修复只改字段文本、不新增/删除/重传音频，写完会自动重跑校验并要求「大小写不一致」为 0，
所以不需要等媒体重新下载。

如果 iOS 报的是**播放**错误而不是「找不到」——例如
`音频播放错误 … Error Domain=NSOSStatusErrorDomain Code=1685348671`（即 `'fmt?'`）——
说明文件找到了但容器不对，最常见的是 `.mp3` 里装的其实是 WAV。桌面端按内容探测格式所以能播，
iOS 按扩展名选解码器就会失败（见 `docs/adr/0003`）：

```bash
# 只读：列出扩展名与内容不符的媒体（实际格式、体积）
python media_repair.py format

# 转成真 mp3 并同名覆盖（原文件先备份到 repairs/<日期>/）
python media_repair.py format --apply
```

### 命令行参数

| 参数 | 说明 |
|------|------|
| `--prepare` | 只运行准备阶段（不探测 Anki；空闲时跑这个） |
| `--import` | 只导入已就绪词条（需要 Anki 在线） |
| `--workers N` | 准备阶段并发数（默认 config `prepare.workers`，缺省 4） |
| `-f, --force` | 强制重新获取已存在单词的信息 |
| `-s, --sound-only` | 只下载发音到本地缓存（不连 Anki） |
| `-S, --store-sound` | 获取发音并上传到 Anki（维护命令，需要 Anki） |
| `-g, --google-sound` | 使用 Google TTS 获取发音（默认使用有道） |
| `-i, --info-only` | 只取释义并构卡，不下载发音（词条保持未就绪） |
| `-c, --compare` | 只处理辨析组（一条龙：先准备再导入） |
| `-r, --refetch-sound WORD` | 重取指定单词的发音并覆盖 Anki 媒体库（默认 gTTS，用于修复念错的发音） |
| `--youdao` | 配合 `-r` 使用有道发音 |

## 卡片格式

### 普通单词（ShuffledCloze 模型）

使用填空格式，单词在例句中高亮：

```json
{
    "word": "savvy",
    "pronunciation": "/ˈsævi/",
    "definition": [
        "n. 实际知识，见识，悟性",
        "adj. 精明的，有见识的",
        "v. 理解，懂（非正式用法）"
    ],
    "example1": "She has impressive business {{c1::savvy}}...",
    "example2": "To succeed, you need to be financially {{c1::savvy}}...",
    ...
}
```

### 名词（基础模型）

使用正反面格式：

```
正面: 例句
背面: 例句翻译
详情: 单词 意思 音标
音频: [sound:_eauto_<word>.mp3]
```

## 目录结构

```
.
├── main.py                      # CLI 入口与流程编排
├── prepare.py                   # 准备阶段（无需 Anki：LLM 释义 + 发音 + 离线构卡）
├── import_cards.py              # 导入阶段（需要 Anki：上传音频 + addNote + 归档）
├── anki_client.py               # AnkiConnect 客户端封装
├── media_repair.py              # 媒体库审计、引用修复、容器规范化（见 ADR 0002/0003）
├── llm.py                       # LLM 访问模块（配置加载 + OpenAI 兼容客户端）
├── GLOSSARY.md                  # 领域术语表（准备/就绪/导入/词条等）
├── docs/adr/                    # 架构决策记录
├── pyproject.toml               # 项目元数据与依赖声明（pip install -e . 的入口）
├── anki.bat                     # Windows 便捷启动脚本（调用 .venv 中的命令行入口）
├── prompt_1.txt                 # AI 提示词模板（名词）
├── prompt_2.txt                 # AI 提示词模板（通用）
├── prompt_phrase.txt            # AI 提示词模板（词组/短语动词，产出导向）
├── prompt_compare_sentences.txt # AI 提示词模板（辨析-例句生成）
├── prompt_compare_analysis.txt  # AI 提示词模板（辨析-句子分析）
├── config.yaml.example          # 配置文件模板（多 provider 示例）
├── config.yaml                  # 配置文件（自动生成，需填 api_key）
├── wordlist.yaml.example        # 单词列表示例
├── wordlist.yaml                # 单词列表（参考 example 创建）
├── sound/                       # 音频缓存目录（运行时生成）
├── new_info/                    # 就绪待导入词条的中间产物（运行时生成）
└── archived/                    # 已导入 Anki 的词条归档（运行时生成）
```

## 注意事项

1. **Anki 只在导入时需要**: 准备阶段（`--prepare` / Anki 离线时的默认流程）完全
   不需要 Anki；只有导入（默认流程检测到 Anki 在线，或显式 `--import`）才需要
   Anki 运行且已安装 Anki-Connect 插件

2. **牌组名称**: 默认添加到 `English::Arnan's English Sentences` 牌组，可在 `main.py` 中修改 `deck_name` 变量

3. **API 配额**: LLM API 有调用限制，批量处理大量单词时请注意

4. **网络代理**: `config.yaml` 中的 `proxies` 仅用于 Google TTS 等境外服务；LLM API 请求不走代理

5. **媒体文件名必须全小写**: Anki 会把新加入媒体库的文件名整体小写化，而 iOS 大小写敏感。
   卡片引用若与磁盘文件名大小写不一致，PC 上能播、手机上永远「音频不存在」，且同步不会修复
   （媒体层面没有缺失）。约定与排查方法见 `docs/adr/0002` 与 `python media_repair.py audit`

6. **媒体扩展名必须与内容一致**: iOS 按扩展名选解码器，`.mp3` 里装 WAV 会直接报
   `'fmt?'`（1685348671），而桌面端按内容探测所以听不出来。用 `python media_repair.py format`
   排查与修复，见 `docs/adr/0003`

## License

MIT
