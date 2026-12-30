# 开发与部署

## 部署

1. 准备 Docker Compose、Navidrome 和兼容 go-music-api v1 的音源服务。所有能登录该 Navidrome 的用户均可提交归档，共用目标目录。请使用允许播放和永久保存的音源。
2. 用能访问归档库的 Navidrome 管理员账号，在 **设置 → 播放器 → 创建** 添加播放器。启用 **Report Real Path** 并复制 API Key，供 RoamGate 扫描和核对文件。箭头音乐继续使用原有的 Navidrome 账号。
3. 复制 [`compose.example.yaml`](compose.example.yaml) 为 `compose.yaml`。在 `environment` 填写以下配置，在 `volumes` 填写归档和状态目录的宿主机路径。部署配置都在这一个文件里。

| 配置 | 用途 |
| --- | --- |
| `NAVIDROME_URL` | RoamGate 可访问的 Navidrome 根地址 |
| `NAVIDROME_API_KEY` | 启用 **Report Real Path** 的 Navidrome 播放器密钥 |
| `GO_MUSIC_API_URL` | RoamGate 可访问的音源根地址。Docker Desktop 容器可用 `http://host.docker.internal:8080` 访问宿主机的 8080 端口 |
| `GO_MUSIC_SOURCES` | 可选。以逗号分隔，按填写顺序优先匹配。留空使用音源默认范围 |

提前创建归档目录，将同一个宿主机目录加入 Navidrome 的扫描范围。RoamGate 需要写入及创建硬链接的权限，Navidrome 需要读取权限。状态目录默认是 `./data`，归档目录默认是 `./music`，均相对于 Compose 文件。修改挂载时保留容器内的 `/data` 和 `/music`。

在 `compose.yaml` 所在目录拉取镜像并启动。

```sh
docker compose pull
docker compose up -d
docker compose logs -f roamgate
```

从源码构建时，将配置文件放在项目根目录，把 `image:` 那一行替换成 `build: .`，再执行 `docker compose up -d --build`。

Compose 默认在宿主机所有网卡发布 4534 端口。在箭头音乐新增 **Subsonic** 服务，填宿主机的局域网地址和端口，例如 `http://192.168.1.10:4534`。同机反向代理可用 `127.0.0.1:4534:4534`。远程访问使用 HTTPS，避免记录含凭据的查询字符串。

升级时保留原状态目录，每份状态目录只运行一个实例。启动时会清理超过 30 天未被搜索结果引用且从未提交归档的在线条目。旧在线 ID 过期后重新搜索即可。

## 本地运行

使用 uv 管理 Python 3.12 环境。需要 Docker Compose、FFmpeg 和 FFprobe，以及已运行的 go-music-api。开发配置默认连接本机 8080 端口的音源。

1. 在项目根目录执行 `uv sync --locked` 和 `docker compose -f compose.dev.yaml up -d`。开发 Compose 只启动本地 Navidrome。
2. 首次使用时复制 [`.env.dev.example`](.env.dev.example) 为 `.env.dev`。打开 [本地 Navidrome](http://127.0.0.1:4533)，创建管理员账号和播放器，启用 **Report Real Path**，将密钥填入 `.env.dev`。
3. 执行 `uv run --env-file .env.dev python -m roamgate`。默认监听所有网卡的 4534 端口，直接运行时可通过 `PORT` 修改端口。手机测试时使用电脑的局域网地址。
4. 箭头音乐选择 **Subsonic**，连接网关的 4534 端口，使用本地 Navidrome 账号。搜索库外单曲并拖动进度，确认音乐目录没有新增文件。点红心后等待归档完成，在 4533 的网页确认文件已入库且保留该用户的收藏。

验证歌词时，选一首有同步歌词的库外歌曲，在箭头音乐打开歌词页。归档后从本地库重新播放，检查时间轴。若已有内嵌同步歌词，目录中无需额外的 `.lrc`。

| 目录 | 内容 |
| --- | --- |
| `.dev/music` | RoamGate 归档，Navidrome 只读挂载到 `/music` |
| `.dev/data` | 在线曲目映射、任务状态和失败原因 |
| `.dev/navidrome` | 测试账号、索引和缓存 |

`DATA_DIR` 与 `LIBRARY_DIR` 不得互相嵌套。开发配置和测试数据已忽略，切换服务器时请分开保存状态。执行 `docker compose -f compose.dev.yaml down` 停止测试容器。

归档队列与待收藏仅记录账户名和曲目 ID，不保存请求凭据。归档后按发起账户同步红心；重启时，配置密钥所属账户可继续同步，其他账户在本人再次通过网关认证时继续。

## 测试

```sh
uv run --locked python -m unittest -v
```

设置 `NAVIDROME_BIN` 为本地 Navidrome 可执行文件的绝对路径，可启用真实扫描测试，覆盖归档后读取同步歌词和取词失败时的入库流程。测试在 `.dev/test-*` 临时目录使用合成音频、自写歌词和独立账号，不依赖手测服务。完整测试需要文件系统允许创建硬链接。

## 代码结构

| 文件 | 职责 |
| --- | --- |
| `app.py`、`gateway.py` | 应用组装、后台任务、Subsonic 转发与搜索合并 |
| `catalog.py`、`lyrics.py`、`audio.py` | 目录查询、音源播放与取词、歌词解析、音频校验与标签 |
| `archive.py`、`navidrome.py`、`state.py` | 归档发布、扫描与路径核对、任务与本地 ID 持久化 |

音源需提供 `/api/v1/music/search` 和 `/api/v1/music/stream`，可通过 `/api/v1/music/lyric` 的 `data.lyric` 返回歌词。客户端的 `getLyricsBySongId` 按 ID 取词。旧版 `getLyrics` 先查 Navidrome，缺词时仅回退到唯一精确匹配的在线曲目。两者均支持 JSON 和 XML。

## 归档与故障排查

播放请求 `high`。归档依次请求 `lossless`、`high`、`standard`，使用首个通过校验的文件。两者使用同一来源和曲目 ID。

归档支持 FLAC、MP3、AAC、ALAC、Vorbis、Opus 和 16 位小端 PCM WAV。音频须能完整解码，单首上限 256 MiB，时长与目录相差最多 3 秒。归档保留原编码，按搜索结果写入歌名和艺人，缺少专辑标签时补写。

新归档的路径为 `专辑歌手 - 专辑名/歌曲名.扩展名`。专辑歌手优先取自音频标签，其次取音源明确提供的专辑歌手，仍缺失时以曲目艺人为回退写入新文件标签；均缺失才使用 `Unknown Album Artist`。专辑名取自搜索结果，缺失时用 `Unknown Album`。
同一专辑目录内，已有同名音频时依次加 ` (2)`、` (3)`，不覆盖已有文件。内部曲目 ID 不写入新文件名，已归档文件仍沿用原路径。

没有内嵌同步歌词和同名 `.lrc` 时，随新归档保存可用的同步歌词。取词或写词失败时，音频仍可入库。

| 情况 | 处理 |
| --- | --- |
| 红心已亮但歌曲未入库 | 查看日志确认归档进展或失败原因，修复后重新点在线红心。取消红心会取消待同步的收藏，不撤销任务或删除已入库文件 |
| 文件已写入但扫描失败 | 检查目录挂载和 **Report Real Path**，然后重新搜索或点在线红心。已写入的音频可复用 |
| 手动删除了归档文件 | 让 Navidrome 重新扫描。再次访问在线 ID 时可恢复串流并重新归档 |
| 后台任务意外退出 | 检查日志并重启 RoamGate，已排队任务会继续执行 |

## 发布到 Docker Hub

在 Docker Hub 创建 `roamgate` 仓库。以下示例沿用 RoamKeep 的 Docker Hub 命名空间，版本标签对应 [`pyproject.toml`](pyproject.toml) 的当前版本。请在项目根目录运行。登录提示输入密码时，使用有写权限的 Docker Hub 访问令牌。

```powershell
docker login --username chrisgray0626
docker buildx build --platform linux/amd64,linux/arm64 --tag chrisgray0626/roamgate:v0.1.0 --tag chrisgray0626/roamgate:latest --push .
docker buildx imagetools inspect chrisgray0626/roamgate:v0.1.0
```
