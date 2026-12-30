# h3-gateway

让本机程序像调用 MiniMax 官方 H3 视频接口一样出片，片子由 Colab、一台 Mac 或本机显卡生成。调用方只看到一个本机地址，不用知道是哪台机器做的。

- 接口是 MiniMax V2 的子集：文字、首帧、首尾帧，3–15 秒，画面尺寸跟随首帧图。
- 每条片交给 `order` 里第一台能接的机器，默认 Colab → SSH 上的 Mac → 本机。三台默认都关着，各自在 `config.toml` 里打开。
- 只监听 `127.0.0.1`，默认不用密钥。

## 开始

需要 Linux、`systemd` 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
cp config.example.toml config.toml        # 打开要用的机器
uv run h3-gateway service install         # 现在运行，以后登录自动启动
uv run h3-gateway status                  # 机器和最近的任务
```

调用方填 `http://127.0.0.1:8289`；非要填密钥的程序随便填一段文字即可。

## 机器

### Colab

需要带计算单元的 Colab 或 Google AI 套餐。

```bash
uv tool install google-colab-cli
colab usage                               # 在自己的终端里登录一次
uv run h3-gateway colab setup             # 检查登录和余量，不开机
```

有任务时自动开机：先要 L4，没有再要 T4，同时最多一台。T4 实测开机安装约 5 分钟，512×512、3 秒一条 8.1 分钟，每小时 2.17 个单元。开机后由单独的用户服务 `h3-gateway-colab` 看守，网关停了也照样关机：

- 空闲 15 分钟关机；余量到 100 个单元提醒，到 50 个关机，低于 50 不再开机。
- 读不到余量超过 15 分钟就关机。本机关机或断网约半小时后，机器自己释放。
- 不购买单元，也不用其他收费产品。

手动使用：`colab up --who 名字`、`status`、`generate`、`run`、`extend`、`release`、`down`、`probe`，见 `uv run h3-gateway colab --help`。`colab check` 给定时任务用，只输出新消息。

### Mac（SSH）

需要 Apple 芯片、macOS 14 以上、24 GB 以上内存、约 150 GB 空闲磁盘，并且 `ssh 主机名` 不用输密码就能登录。

```bash
uv run h3-gateway ssh plan                # 看这台 Mac 和将要做的事
uv run h3-gateway ssh install             # 确认许可和清单后安装；中断了再运行一次就接着装
uv run h3-gateway ssh status
uv run h3-gateway ssh uninstall           # 删掉整个目录
```

全部内容都在 Mac 的 `~/h3-gateway/` 里，不用 sudo，不装 Homebrew，不留常驻服务，不开端口。引擎是 [minimax-h3-mac](https://github.com/akari-sora/minimax-h3-mac)，int8 主模型。Mac 的内存就是显存，所以权重逐层从 SSD 读，用完即放。

下载约 118 GB，装好后占 64 GB。M2 Max 32 GB 上，512×512、3 秒、8 步实测 10.2 分钟；更大更长的片按像素数估算，768×768、5 秒约 35 分钟，未实测。

接着电源、可用内存够才接任务。出片时不会自动睡眠，但合上盖子仍会。

### 本机显卡

需要 NVIDIA RTX 30 系或更新的显卡和带 libx264 的 `ffmpeg`；引擎是 [tela](https://github.com/sfumato-ai/tela)。

```bash
uv run h3-gateway local plan              # 列出会下载什么、复用什么
uv run h3-gateway local install
```

`[local] reuse` 里已有的权重只读取。空闲显存、最近约 10 秒的占用和可用内存都达标才开始，不和别的程序抢。`local uninstall` 只删安装时建的目录。

`model = "int8"` 主模型 21.0 GB；`"int4"` 11.8 GB，画质损失更大。

## 下载

依次试 ModelScope、hf-mirror、Hugging Face，前一个失败才换下一个，并接着已下载的部分继续。大小和 SHA-256 都必须和 `src/h3_gateway/data/` 里固定的一致。Colab 机器直接从 Hugging Face 下载，同样校验 SHA-256。

## 接口

| 请求 | 回答 |
|---|---|
| `POST /v2/video_generation` | 立即返回 `task_id` |
| `GET /v2/query/video_generation/{task_id}` | `queued`、`running`、`succeeded`、`failed` |
| `GET /files/{task_id}.mp4` | 视频，不用带密钥 |

不接的请求一律回 4xx：参数不对 400，密钥不对 401，余量不足 402，网页发来的 403，没有能用的机器 429。只要还有一台能接就不拒绝。

提交要用 `Content-Type: application/json`。带外部 `Origin` 的请求会被拒，免得网页偷偷提交任务。设 `[server] auth = true` 后要带密钥，用 `uv run h3-gateway token` 查看。

## 行为

- **派任务**：Colab 正在开机时，第一条任务等它，后面的给下一台机器。Colab 在忙、没有显卡、余量不足或没登录，就轮到下一台。
- **太长的片**：预计超过两小时的片不派给那种机器。速度从最近 5 条片学来。
- **重启**：网关停掉不影响正在做的片，再启动时接着等，不会重复生成。机器中途消失的任务最多试 3 次。
- **断线**：Mac 或 Colab 断线后继续重连同一条任务；确认它没了才重新排队。
- **等不到机器**：连续 `wait_minutes` 分钟没有任何机器能接，排队的任务才算失败。
- **排查**：任务文件在 `var/tasks/<task_id>/`；日志看 `journalctl --user -u h3-gateway` 和 `-u h3-gateway-colab`；Mac 上看 `~/h3-gateway/tasks/` 和 `setup.log`。
