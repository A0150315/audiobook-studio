# audiobook-studio

**把一本书丢进来，得到可分章分享的中文有声书。**

本地优先的中文有声书制作台：EPUB / Markdown / TXT 进来，逐章 MP3、章节化 M4B、字幕 VTT 与可入库成品出去。文本精洗、分角、审校、选声、合成、封装全部在你的机器上完成，模型与密钥不出本机。

> **English TL;DR** — A local-first Chinese audiobook studio. Drop in an EPUB/Markdown/TXT, let an LLM cast and direct it, and render a chapterized audiobook with cloned Mandarin voices through a Docker TTS engine. Two modes (multi-role radio drama / single narrator), Pass-2 goal review, 32 studio-matched Mandarin voice seeds, per-chapter checkpointing & one-click resume, per-chapter 192 kbps MP3 ZIP, chaptered M4B, VTT, and optional Audiobookshelf sync. FastAPI + vanilla-JS Web UI, 68 offline tests, MIT licensed.

---

## 亮点

- **拖拽即开始**：`.epub` / `.md` / `.txt` 自动识别书名、作者、封面、章节层级、前言与献词；正文按章节列出，前置内容默认不勾选。
- **两种演绎模式**：`多角色广播剧` 自动分角、跨章维护人物表；`单人深沉说书` 跳过分角，一条稳定声线从头讲到尾。
- **模型自由**：自动发现本机 Pi 配置（provider / model / 鉴权），也可以指向任意 OpenAI 兼容端点（本地 Ollama、vLLM、代理服务均可）。
- **Pass-2 Goal 审校与门禁**：第二轮按批扫清存疑句、合并角色别名、生成音色档案；若审校完全失败则自动中止渲染避免错误配音，并保留 Pass-1 章节缓存供一键续跑。
- **32 套统一声纹**：同一录音棚规格、标准普通话、无方言的 24 kHz 参考音，按性别、年龄、能量画像匹配；支持上传 8–12 秒干声扩充声纹库。
- **可分享的成品**：每章 192 kbps MP3 打包 ZIP（社区分享）、章节化 128 kbps AAC M4B（整本收听）、逐句 VTT 字幕，并可自动同步到 Audiobookshelf。
- **逐句返工**：任意一句可单独重录，任意角色可换声纹且只重录该角色，其余成品保持不变。
- **全链路断点续跑**：Pass-1 剧本逐章缓存、GPU 逐章落盘并实时解锁单章 MP3 试听；失败/取消/重启后可在页面一键「断点续跑」，自动跳过已完成章节与无损 WAV。
- **密钥只写不读**：设置接口只返回 `has_api_key` 布尔值，原始密钥不会出现在任何 JSON 或页面中。

## 硬件与系统要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11（脚本入口）；其他平台可直接运行 Python 服务 |
| GPU（TTS 渲染） | NVIDIA，建议 8 GB 显存以上；RTX 3060 12 GB 实测可用 |
| 内存 / 磁盘 | 16 GB 内存；模型与依赖预留约 15 GB 磁盘 |
| Python | 3.10+，使用项目内 `.venv` |
| 音频工具 | `ffmpeg` 与 `ffprobe` 在 `PATH` 中 |
| Docker | WSL2 Ubuntu + Docker Engine，用于运行 Qwen3-TTS 容器 |
| 可选 | Audiobookshelf（听书库）、Alexandria（默认 TTS 容器名） |

> **部署边界**：开源仓库包含制作台、文本流水线、32 套声纹与离线测试。`alexandria/`、`abs/`、`e2a/` 等本机 GPU/媒体部署目录不入库（见 `.gitignore`），属于可选外部服务；缺少这些目录时，`start_studio.ps1` 会跳过对应 Docker 服务并照常启动 Web 工坊。TTS 容器名默认 `alexandria-alexandria-1`，可用 `AUDIOBOOK_TTS_CONTAINER` 覆盖。

## 快速开始（3 步）

**1. 准备 Python 环境**（同时安装并启动你自备的 TTS 容器与 `ffmpeg`）

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e .
```

**2. 启动服务**

```powershell
.\start_studio.ps1
```

脚本会以隐藏进程启动 Web 工坊、把 PID 写入 `data\studio_web.pid`，并等待 `http://127.0.0.1:8080/api/health` 返回 200；检测到 `alexandria/`、`abs/` 部署目录时一并拉起 Docker 容器。

**3. 打开制作台**

浏览器访问 <http://localhost:8080>，在右上角「模型设置」里选好模型，然后把书稿拖进页面。没有 GUI 也可以直接调用 API（见 `studio/server.py` 的 OpenAPI）。

## 启停脚本

| 命令 | 作用 |
| --- | --- |
| `.\start_studio.ps1` | 启动 Web 工坊 + Alexandria + Audiobookshelf（缺失部署目录时自动跳过） |
| `.\start_studio.ps1 -Service web` | 只启动 Web 工坊，占端口 8080 |
| `.\start_studio.ps1 -Service alexandria` | 只启动 Alexandria 容器 |
| `.\start_studio.ps1 -Service abs` | 只启动 Audiobookshelf 容器 |
| `.\stop_studio.ps1` | 停止上述全部服务，保留容器与数据 |
| `.\stop_studio.ps1 -Service web` | 只停止 PID 追踪的 Web 工坊 |

脚本行为：

- 全程使用 `$PSScriptRoot` 推导路径，可以在任意工作目录执行。
- Web 工坊以 `.venv\Scripts\python.exe -m studio.server --host 127.0.0.1 --port 8080` 启动，日志写到 `data\studio_web.out.log` 与 `data\studio_web.err.log`。
- 停止时只结束命令行含 `studio.server` 的进程，并核对 8080 端口占用；不会误杀无关进程，不执行 `wsl --shutdown`，不删除容器、镜像或媒体数据。
- WSL keepalive 只按精确命令行识别，只随 `-Service all` 的停止流程结束。

## 制作流程

1. **解析书稿**：清洗脚注、页眉页脚、乱码与多余空白，规范化中文标点，生成章节清单。
2. **Pass 1 分角**：逐块标注旁白与对白、推断说话人，保留原文跨度以便回查。
3. **Pass 2 审校**：合并别名、解决未知说话人、输出角色画像；最多审校轮数可配置。
4. **自动选声**：角色画像与 32 套声纹做匹配，抑制撞声；也可手动指定旁白或逐角色换声。
5. **TTS 渲染**：通过 Docker 容器逐句合成，24 kHz 单声道，逐句检查点与失败重试。
6. **质检与封装**：响度归一到 −18 dBFS、峰值限制 −1.5 dBFS，输出分章 MP3、M4B、VTT 与审计文件。
7. **交付**：下载 ZIP / M4B / VTT，或自动同步进 Audiobookshelf 媒体库。

## 成品格式

| 文件 | 用途 |
| --- | --- |
| `chapters.zip` | 每章一个 192 kbps MP3，适合社区分享与分章上传 |
| `book.m4b` | 128 kbps AAC，带章节书签与封面，适合整本收听与入库 |
| `book.vtt` | 逐句时间轴字幕，可做对照、剪辑或二次创作 |
| `audit.json` | 渲染审计：句级状态、时长、响度与失败原因 |
| Audiobookshelf | 可选自动入库，按「作者/书名」写入媒体库并触发扫描 |

## 架构

```text
┌─────────────────────────────┐
│ 浏览器 · studio/web/        │  index.html + styles.css + app.js（无构建步骤）
└──────────────┬──────────────┘
               │ HTTP / JSON
┌──────────────▼──────────────┐
│ FastAPI · studio/server.py  │  静态页面、REST API、WAV/MP3/M4B 流式下载
└──────────────┬──────────────┘
               │
┌──────────────▼──────────────┐
│ 任务编排 · studio/jobs.py   │  队列、持久化、取消、重录、换角、入库
└──┬────────┬────────┬────────┘
   │        │        │
   │        │        └── audio_engine.py ── FFmpeg ── MP3 / M4B / VTT / ZIP
   │        │                    │
   │        │                    └── Docker TTS 容器（Qwen3-TTS + clone_bridge.py）
   │        │
   │        └── script_director.py ── Pass 1 分角 + Pass 2 Goal 审校
   │        └── auto_caster.py ────── 角色画像 × voice_bank.py（32 套声纹）
   │
   └── llm_client.py ── 本机 Pi 配置 / 任意 OpenAI 兼容端点
```

```text
audiobook-studio/
├─ studio/
│  ├─ server.py            FastAPI 服务与静态资源
│  ├─ jobs.py              任务编排、持久化与续渲
│  ├─ epub_cleaner.py      EPUB / Markdown / TXT 解析与精洗
│  ├─ script_director.py   分角与 Goal 式审校
│  ├─ auto_caster.py       角色画像与声纹匹配
│  ├─ voice_bank.py        声纹库（32 套 studio-mandarin）
│  ├─ llm_client.py        Pi 自动配置与 OpenAI 兼容客户端
│  ├─ audio_engine.py      容器合成、响度、封装与入库
│  ├─ clone_bridge.py      容器内 TTS 桥
│  └─ web/                 前端页面（原生 HTML / CSS / JS）
├─ tests/                  68 个离线单测，不需要 GPU 或网络
├─ voice_seeds/
│  └─ studio-mandarin/     32 套 24 kHz 普通话参考音与 casting.json
├─ start_studio.ps1        启动 Web 工坊与可选 Docker 服务
├─ stop_studio.ps1         停止服务并保留数据
├─ pyproject.toml
├─ LICENSE                 MIT
└─ README.md
```

## 配置

### 模型接入

- **本机 Pi 自动配置（默认）**：读取 `PI_CODING_AGENT_DIR`（默认 `~/.pi/agent`）下的 `models.json`、`auth.json`、`settings.json`，自动列出 provider、模型与 `has_key` 状态，不读取也不回显密钥内容。
- **自定义 OpenAI 兼容端点**：在设置里填写 `base_url`、`model` 与 API Key；服务端只保存 `has_api_key`，密钥单独写入 `data/llm_secret.json`（已被 `.gitignore` 排除），任何 API 响应都不会回显。

可用环境变量覆盖路径与端点：

| 变量 | 作用 |
| --- | --- |
| `AUDIOBOOK_STUDIO_DATA` | 运行时数据目录（默认 `data/`） |
| `AUDIOBOOK_SEEDS_DIR` | 声纹目录（默认 `voice_seeds/`） |
| `AUDIOBOOK_LIBRARY_DIR` | Audiobookshelf 媒体库目录（默认 `library/audiobooks/`） |
| `AUDIOBOOKSHELF_URL` | 听书库地址（默认 `http://localhost:13378`） |
| `AUDIOBOOK_TTS_CONTAINER` | TTS 容器名（默认 `alexandria-alexandria-1`） |
| `AUDIOBOOK_WSL_DISTRO` | WSL 发行版（默认 `Ubuntu`） |
| `AUDIOBOOK_LLM_BASE_URL` / `AUDIOBOOK_LLM_MODEL` / `AUDIOBOOK_LLM_API_KEY` | 自定义 OpenAI 兼容端点覆盖 |

### 声纹库

`voice_seeds/studio-mandarin/` 内置 32 套参考音（同名 `.wav` + `casting.json` + `CASTING_REPORT.md`），覆盖男/女、青年/中年/年长、稳重/活泼/严厉等画像。页面里可试听、筛选、设为旁白；自定义声纹建议 8–12 秒、安静环境、24 kHz 以上单声道 WAV，参考文本须与录音逐字一致。

## 测试

离线单测不依赖 GPU、Docker 或外网，覆盖文本清洗、分角审校、声纹库、音频封装与 FastAPI 契约：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

当前为 **60 个测试全部通过**。真实端到端验证另见「快速开始」：启动服务后访问 `/api/health`、`/api/settings`、`/api/voices` 与页面本身即可复核。

## 安全与隐私

- 服务默认只绑定 `127.0.0.1`，CORS 只放行 `localhost` / `127.0.0.1`；没有遥测、没有外部统计。
- API Key 只写不读：`/api/settings` 仅返回 `has_api_key`，页面上永远看不到原始密钥。
- 书稿与音频只写入本机 `data/` 与 `library/`；唯一的外部请求是你自己配置的模型端点。
- 上传文件名、扩展名与大小均做校验；静态文件访问限制在 `studio/web/` 内，防止路径穿越。
- 仓库中的源码、测试与声纹不含个人路径、内部域名或密钥字面量，可安全公开发布。
- 如需局域网访问，请自行加反向代理与鉴权；不要把 8080、4200、13378 直接暴露到公网。

## FAQ

**Q：页面显示「TTS 引擎未就绪」怎么办？**
A：Web 工坊本身不跑模型，合成依赖 Docker TTS 容器。先确认容器在运行（`docker ps`），再检查 `/api/health` 的 `docker_tts`；若容器名不同，用 `AUDIOBOOK_TTS_CONTAINER` 指定。没有 GPU 时仍可使用文本解析、分角与设置页面。

**Q：没有 Pi 配置也能用吗？**
A：可以。设置里切到「自定义 OpenAI 兼容模型」，填 `base_url` 与模型名即可。

**Q：为什么正文默认勾选、前言/献词默认不勾？**
A：前置内容通常不是叙事主体，默认跳过能避免把版权页、年表读进正文；需要时手动勾选即可。

**Q：成品在哪里？**
A：任务完成后在任务台直接下载 ZIP / M4B / VTT；勾选自动同步时会写入 `library/audiobooks/<作者>/<书名>/`，由 Audiobookshelf 扫描发现。

**Q：Audiobookshelf 里没有自动出现？**
A：确认 `AUDIOBOOKSHELF_URL` 指向正确实例，媒体库已指向 `/audiobooks`，并手动 Scan 一次；对挂载目录建议同时开启定时扫描。

**Q：端口被占用？**
A：默认 Web 8080、Alexandria 4200、Audiobookshelf 13378。先运行 `.\stop_studio.ps1 -Service web`，或找出占用 8080 的进程后再启动。

**Q：支持英文书吗？**
A：解析与流水线对中文优化，内置声纹是标准普通话；英文可解析但发音质量取决于所用 TTS 模型与声纹，不作为默认目标。

**Q：和 Alexandria、ebook2audiobook 是什么关系？**
A：本项目自带制作台、分角与封装流水线，TTS 通过容器调用外部推理服务；`alexandria/` 与 `e2a/` 是可选的本地部署，不随仓库分发，也不影响 Web 工坊独立运行。

## 贡献

欢迎提交 Issue 与 PR。改动请保持离线测试可运行，并确保 `studio/`、`tests/`、`voice_seeds/studio-mandarin/` 中不出现个人路径、内部域名或密钥。新增声纹时请保留固定的参考文本与可复现的录制规格。

## License

[MIT](LICENSE) © 2026 audiobook-studio contributors
