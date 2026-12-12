# Lilyco TG 资源搬运 CLI — 落地方案（fork tgmirror + kuake 桥接）

状态：预研完成（DEEP-DIVE 通过）、TG 账号已接入、**最小 demo 已实现**（分支 lilyco/kuake-bridge）。
调研日期：2026-12-13。上游：`tamvcspk/tgmirror` v0.3.0（MIT，活跃）。

## 0. 已实现的 demo（2026-12-13）

新增（不改 tgmirror 核心，app.py 仅 +2 行注册）：
- `src/tgmirror/bridge/kuake.py` — 桥接底层：扫描 media/、幂等游标、subprocess 调 kuake upload
- `src/tgmirror/cli/commands/lilyco.py` — 三个命令：
  - `collect <src> <dir> [--media ...] [--since ...] [--to-kuake]` 一键搜集（封装 backup）
  - `to-kuake <dir> [--dest] [--dry-run] [--limit] [--strict-hash]` 增量转存酷夸
  - `status <dir>` 查看媒体/上传状态
- `tests/unit/test_lilyco_bridge.py` — 5 个测试（扫描/幂等/limit/指纹），全过
验证：`whoami` 认出 Dont；dry-run 链路通；**真实 E2E 已通过**（2026-12-13）：
用 `~/.config/kuake/.env` 的 cookie（账号 lilyco42/SUPER_VIP），上传测试文件 999999.txt
到 `/lilyco-bridge-test/`，`kuake list` 确认 fid/路径存在，第二次运行幂等跳过；测试文件和本地产物已清理。

## 1. 需求（已确认）

基于个人号（MTProto userbot），做一个能**下载 / 发布 / 转存**媒体资源（视频/图片/音频/文档）的 TG CLI：
- 从已加入的频道搜集媒体，下载到本地
- 转存到：自己的频道 / 群 / 酷夸网盘（kuake CLI）
- 部署在 **A7A（ARM64 Linux）常驻**，用 uv 管 Python + systemd
- 复用自有 api_id/api_hash（英国号账号体系）

## 2. 决策（build-vs-buy 已定）

**fork/adopt `tgmirror`（Python/MIT/活跃）**，加一层 kuake 桥接。不自研 Rust MTProto：
- `Lonami/grammers`（Rust MTProto 库）已 archived（2026-02），生态萎缩，自研风险高
- tgmirror 覆盖 >90% 需求：`login/whoami/channels/clone/run/backup/restore/...`，FloodWait 防护、断点续传、媒体过滤全有
- 你的 `lilyco-tg` 只有 tdata 解析（无网络层）、`lilyco-bot` 是 Bot API（非 userbot）——都不适合当底座

## 3. 可行性已验证（本机 x86_64 实测）

- `git clone` → `~/work/tgmirror-lilyco`（遵守 AGENT.md，不进 /tmp）
- `uv sync` 成功（Python 3.11+ 依赖全装）
- `uv run tgmirror --help` / `backup --help` 正常，命令齐全

## 4. 架构（最小改动，解耦）

```
tgmirror backup --src @频道 --dir ./backups/X --media video,photo,audio,document
        │
        ▼  产出标准目录（上游已实现，无需改）
   backups/X/
     ├── backup.json        # 源/过滤/manifest
     ├── messages.jsonl     # 每条消息元数据
     └── media/<id>.<ext>   # ★下载的媒体文件（桥接点）
        │
        ├── lilyco to-kuake ./backups/X/media → kuake upload（新增桥接）
        └── lilyco publish  ./backups/X → tgmirror restore --dst @我的频道（新增封装）
```

**关键**：kuake 桥接只需遍历 `media/` 目录逐个 `kuake upload <file> <dest>`，
完全不改 tgmirror 核心 —— 上游升级可直接 pull，冲突面最小。

## 5. 要新增的东西（fork 后）

1. `src/tgmirror/cli/commands/lilyco.py` — Typer 子命令组：
   - `kuake <backup_dir> [--dest /tg-resources] [--since ...]`：遍历 media/ 上传酷夸
   - `publish <backup_dir> --dst @channel`：封装 restore + 可选 kuake 双写
   - `collect <src> --dir ... --media ...`：封装 backup（一键搜集）
2. kuake 调用：`subprocess.run(["kuake","upload",f,remote])`，环境变量 `KUAKE_COOKIE` 透传
3. 幂等：用 `messages.jsonl` 里已上传 id 做游标（增量），避免重复上传
4. README / CLAUDE.md 增补 lilyco 扩展用法

## 5.5 TG 账号接入（已完成，2026-12-13）

- **账号**：英国号 `Dont (@Goth_DongHaitang)`，id `7590975915`（+447476910127，与 `tg-uk` 脚本一致）
- **session**：复用已有 Telethon session，软链
  `~/.local/share/tgmirror/sessions/default.session → ~/.local/share/tg-cli-uk/tg_cli.session`
  （标准 Telethon 格式，无需重新登录/收验证码）
- **api 凭据**：当前 session 绑默认 Telegram Desktop API（api_id=2040）。
  已写入 600 权限文件：`~/.config/tgmirror/api_id`、`api_hash`，用
  `TGMIRROR_API_ID_FILE` / `TGMIRROR_API_HASH_FILE` 引用（不落命令行/日志）。
- **验证**：`tgmirror whoami` → `Dont (@Goth_DongHaitang)`；`tgmirror doctor` 全绿
  （session 有效、cryptg 已装、目录 0700）。
- **待办（可选）**：改用自有 api_id/api_hash（my.telegram.org 申请）——需重登一次（要收验证码），
  当前 2040 是公开默认值，有封号风险提示。
- **注意**：doctor 警告「不要多工具/多 session 同时跑同账号」——`tg-uk`(kabi-tg-cli) 和 tgmirror
  共用同一 session 文件，避免同时运行，否则可能互相顶掉授权。

## 6. A7A 部署（ARM64）

```bash
# 0) 装基础
sudo apt install -y build-essential pkg-config curl   # cryptg C 扩展兜底
curl -LsSf https://astral.sh/uv/install.sh | sh        # uv（含 ARM64）

# 1) 代码放持久目录（不进 /tmp）
git clone <your-fork> ~/work/tgmirror-lilyco
cd ~/work/tgmirror-lilyco
uv sync --frozen

# 2) 账号：把英国号 session 和凭据文件一起迁过去（本机已接入，见 §5.5）
#    session: ~/.local/share/tg-cli-uk/tg_cli.session → ~/.local/share/tgmirror/sessions/default.session
#    凭据:    ~/.config/tgmirror/api_id / api_hash (600)
#    A7A 上验证: TGMIRROR_API_ID_FILE=... TGMIRROR_API_HASH_FILE=... tgmirror whoami
#    （若要改用自有 api_id/hash，需重登一次收验证码）

# 3) systemd 常驻（user unit）
# ~/.config/systemd/user/tgmirror-collect.service
[Service]
Type=oneshot
WorkingDirectory=%h/work/tgmirror-lilyco
Environment=PATH=%h/.local/bin:%h/work/tgmirror-lilyco/.venv/bin
Environment=TGMIRROR_API_ID_FILE=%h/.config/tgmirror/api_id
Environment=TGMIRROR_API_HASH_FILE=%h/.config/tgmirror/api_hash
Environment=KUAKE_COOKIE=<...>
ExecStart=%h/work/tgmirror-lilyco/.venv/bin/tgmirror collect @src --dir %h/work/backups/x --media video,photo,audio,document
# 定时用 OnCalendar（用户已有：不要建 system timer；user timer 需用户确认）
```

> 注意：用户此前约束「清理但不要 system 的」——这里只用 **user** systemd，不碰 /etc、不建 system timer。
> 是否建 user timer 定时轮询，需用户单独确认。

## 7. 风险与边界

- **封号**：个人号自动化违反 TG ToS；建议专用小号，FloodWait/限速由 tgmirror 处理
- **敏感凭据**：api_id/hash、验证码、KUAKE_COOKIE 不写日志、不入库、不回显
- **cryptg**：ARM64 若无 wheel 会回退纯 Python（慢但可用），已装 build-essential 兜底
- **版权**：只搬运你有权分发的内容，工具本身是传输层

## 7.5 零落盘 stream 命令（2026-12-13 实现并实测）

需求：给两个频道（`t.me/lps999` 安卓黄油、`t.me/zyzzz6` 资源中转群），**完全不写本地磁盘**地
提取文字链接 + 媒体转存酷夸，并快速返回两种链接（酷夸分享 + TG 原消息）。

- **命令**：`tgmirror lilyco stream <频道> [--dest] [--limit N] [--links-only] [--dry-run] [--days 0]`
- **零落盘实现**：媒体字节写入匿名 `memfd_create`（`st_nlink=0`，无文件系统路径），
  子进程经 `/proc/self/fd/N` + `pass_fds` 继承读取 → 酷夸 upload；上传后即 close fd。
  唯一落盘是幂等游标 `stream_cursor.jsonl`（只有 msg_id + remote 元数据，无媒体字节）。
- **链接提取**：`bridge/stream.py::extract_links` 正则识别 pan.quark.cn / xunlei / aliyundrive /
  t.me 等，每条都附 `t.me/c<id>/<msgid>` 原消息链接。
- **合规改造**：走 `rt.connect()` 复用 tgmirror 的 session lock（防与 `tg-uk` 顶号）、
  凭据解析和错误映射；`TelethonAuth` 新增 `iter_messages_stream` / `iter_media_chunks`
  两个受控方法（Telethon 只在 gateway 模块内使用，符合 CLAUDE.md 硬规则 1/10）。
  `bridge/stream.py` 用 duck typing 判断媒体类型、不 import telethon（硬规则 8，由
  `test_architecture.py` 强制；全量测试曾据此抓出并修复一次违规）。
- **实测**：lps999 的 msg#14206（4.1MiB mp4）→ 酷夸分享链接成功；重跑幂等跳过。
  测试产物（酷夸测试目录、游标）已清理。
- **快速用法**：
  - `zyzzz6`（文字网盘链接多）→ `tgmirror lilyco stream zyzzz6 --links-only --limit 200`
    只提取文字链接，不下载，秒级返回
  - `lps999`（媒体为主）→ `tgmirror lilyco stream lps999 --dest /tg-resources --limit 50`
    媒体内存流直传酷夸，返回分享链接
- **注意**：`--days` 控制分享链接有效期（0=永久）。该命令面向公开频道资源的个人备份，
  请遵守版权与平台 ToS。

## 8. 下一步（待确认）

1. 确认 fork 策略：GitHub 建个人 fork 还是本地分支改造
2. 开始实现 §5 的 `lilyco` 子命令组（最小 demo 先跑通 `kuake` 上传一个文件）
3. A7A 上验证登录 + 一次真实搜集→上传闭环
