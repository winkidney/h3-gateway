# h3-gateway

让本机程序像调用 MiniMax 官方 H3 视频接口一样，用自己的显卡或一台 Colab 出片。调用方只看到一个地址，不用知道片子在哪台机器上生成。

- 接口是 MiniMax V2 的子集：文字、首帧、首尾帧，3–15 秒，画面尺寸跟随首帧图。
- 本机 NVIDIA 显卡优先，用 [tela](https://github.com/sfumato-ai/tela)；显卡被别的程序占用时不抢。
- Colab 最多一台，只在明显更快或本机不能用时才开。余量上限、监控和关机都由 `colabctl.py` 负责。
- 只监听 `127.0.0.1`，要带密钥。

Mac 和通过 SSH 接入其他机器还没做。

## 安装

需要 Linux、NVIDIA RTX 30 系或更新的显卡、`systemd`、带 libx264 的 `ffmpeg`、[uv](https://docs.astral.sh/uv/)。

```bash
uv sync
cp config.example.toml config.toml      # 按需要改
uv run h3-gateway plan                  # 列出会下载什么、复用什么
uv run h3-gateway install               # 看过清单、确认后才下载
```

不用 sudo，也不装常驻服务。引擎和新权重都在 `var/` 里；`[local] reuse` 里已有的权重只读取，不移动也不修改。`uv run h3-gateway uninstall` 只删安装时自己建的目录，保留任务、视频和密钥。

权重依次从 ModelScope、hf-mirror、Hugging Face 下载，前一个失败才换下一个，并接着已下载的部分继续。不管从哪里下载，大小和 SHA-256 都必须和 `src/h3_gateway/data/` 里固定的一致。

| `[local] model` | 主模型大小 | 说明 |
|---|---|---|
| `int8`（默认） | 21.0 GB | 画质损失小 |
| `int4` | 11.8 GB | 省下载和磁盘；ModelScope 上没有，会从 hf-mirror 下载 |

## 使用

```bash
uv run h3-gateway serve       # http://127.0.0.1:8290
uv run h3-gateway status      # 机器和最近的任务
uv run h3-gateway token       # 调用方要填的密钥
```

| 请求 | 回答 |
|---|---|
| `POST /v2/video_generation` | 立即返回 `task_id` |
| `GET /v2/query/video_generation/{task_id}` | `queued`、`running`、`succeeded`、`failed` |
| `GET /files/{task_id}.mp4` | 视频，不用带密钥 |

不接的请求一律回 4xx：参数不对 400，密钥不对 401，只剩 Colab 可用而余量不足 402，没有能用的机器或读不到余量 429。

## 行为

- **本机什么时候接任务**：空闲显存、最近约 10 秒的显卡占用、可用内存都达到 `[local]` 里的标准才开始。开始以后不会中断。
- **派给谁**：比较两边的预计完成时间，Colab 要早 2 分钟以上才用它。速度从最近 5 条片学来。预计超过两小时的片不派给那种 Colab 显卡。
- **重启**：每条本机任务是一个独立的 systemd 用户单元，网关停掉或崩溃都不影响它；网关再启动时接着等，不会重复生成。机器中途消失的任务最多试 3 次。
- **等不到机器**：连续 `wait_minutes` 分钟没有任何机器能接，排队的任务才算失败；前面还有片子在做就继续排。
- **Colab 断线**：机器还在就用同一个任务号重连，不会在别处重做；机器确实没了才重新排队。单台 Colab 没有总时长限制，由空闲关机和停机线兜底。
- **排查**：每条任务的文件在 `var/tasks/<task_id>/`，tela 的输出在其中的 `attempt-N/tela.log`。
