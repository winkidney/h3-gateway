# h3-gateway

让本机程序像调用 MiniMax 官方 H3 视频接口一样出片，片子由 Colab、一台 Mac 或本机显卡生成。调用方只看到一个本机地址，不用知道是哪台机器做的。

- 接口是 MiniMax V2 的子集：文字、首帧、首尾帧，3–15 秒，画面尺寸跟随首帧图。
- 每条片交给 `order` 里第一台能接的机器，默认 Colab → SSH 上的 Mac → 本机。三台默认都关着，各自在 `config.toml` 里打开。
- 要直接用 ComfyUI 的程序，另有一个原样转发的地址，见「ComfyUI」一节。
- 只监听 `127.0.0.1`，默认不用密钥。

## 开始

需要 Linux、`systemd` 和 [uv](https://docs.astral.sh/uv/)。

```bash
make setup        # 准备环境，生成 config.toml
                  # 在 config.toml 里打开要用的机器，按下面「机器」一节配置
make start        # 启动网关，以后登录自动运行；改了 config.toml 后再运行一次
make status       # 机器和最近的任务
```

直接运行 `make` 会列出全部命令。`make logs` 看日志，`make stop` 停掉网关。它们都是 `uv run h3-gateway …` 的简写，更多参数见 `uv run h3-gateway --help`。

调用方填 `http://127.0.0.1:8289`；非要填密钥的程序随便填一段文字即可。

## 机器

### Colab

需要带计算单元的 Colab 或 Google AI 套餐。同一个账号只在一台电脑上启用。

1. `make colab-login`：打开给出的网址登录，把验证码贴回自己的终端。只做一次。
2. 在 `config.toml` 里打开：

   ```toml
   [colab]
   enabled = true
   ```

3. `make colab-setup`：检查登录和余量，不开机。看到 `ready: True` 后运行 `make start`。

**机器由你在网页上申请，网关负责接管、监控和关机。** 网关不会自己申请：反复自动申请的账号有被 Colab 封锁的[报告](https://github.com/googlecolab/colabtools/issues/6594)，而且命令行工具约 30 秒就断开，基本只能要到 T4。

1. 运行 `make colab-up`（给 ComfyUI 用则是 `make comfy-up`），它最多等 30 分钟。
2. 用登录命令行的同一个 Google 账号打开 [Colab](https://colab.research.google.com/#create=true)，在「代码执行程序 → 更改运行时类型」里选显卡并保存，再点右上角「连接」。连上就开始扣单元。
3. 网关发现机器后登记、安装 ComfyUI 和模型。装好之前不要关网页。

网页有时给的不是所选的卡，以命令显示的为准。账号里同时有两台带显卡的机器时不接管，先在网页上关掉多余的；没有显卡的笔记本不受影响。运行命令之前就开着的机器默认不接管，因为上面可能有你自己的东西；确定不要了才加 `TAKE=1`，它最后会连同内容一起删除。接管后安装失败，机器会被关掉，免得空转扣费。机器只按 ComfyUI 的队列算忙闲，别在同一台上跑自己的笔记本。

T4 实测安装约 5 分钟，512×512、3 秒一条 8.1 分钟，每小时 2.17 个单元。每小时约：T4 2.2、L4 2.8、G4 12.5、A100 13.5、H100 19 个单元。接管后由单独的用户服务 `h3-gateway-colab` 看守，网关停了也照样关机：

- 空闲 30 分钟关机，不限总时长；每次可以单独指定，见下。余量到 100 个单元提醒，到 50 个关机，不够让这种卡在 50 以上再用一小时就不接管，并提示你在网页上关掉它。
- 为了少打扰 Colab，等你连接时每 30 秒看一次机器列表，运行时每 5 分钟读一次余量，读取失败才 2 分钟后重试；连续 15 分钟读不到就关机。本机关机或断网约半小时后，机器自己释放。
- 不购买单元，也不用其他收费产品。
- 没有机器时，视频任务交给下一台；只启用了 Colab 就排队，等你连接。

每次任务不同，可以在开机时说明最长开多久（`HOURS`，小时）和空闲多久关机（`IDLE`，分钟），两个都可省略，只对这一台有效：

```bash
make comfy-up HOURS=3 IDLE=60     # 最长 3 小时，或空闲 60 分钟就关
make colab-up IDLE=10             # 不限总时长，空闲 10 分钟就关
make colab-limits HOURS=2         # 运行中改成从现在起 2 小时后关
make colab-limits IDLE=45         # 运行中只改空闲时间
make colab-limits                 # 取消总时长限制
```

`HOURS` 从接管时算起，包括安装；到时间就关，正在出的片也会中断，提前 15 分钟提醒。余量停机线始终有效。默认空闲时间是 `[colab] idle_minutes`。

```bash
make colab-usage      # 还剩多少单元
make colab-status     # 有没有机器在跑
make colab-up         # 等你在网页连接机器，然后接管
make colab-down       # 保存结果并关机；有人在用时会拒绝
```

`h3-gateway colab up --ask` 改由网关申请，每种卡只问一次，不重试。填了 `[colab] project` 就走官方接口，还没有在真机上验证：用同一个 Google 账号[新建项目](https://console.cloud.google.com/projectcreate)，[启用 Colab API](https://console.cloud.google.com/apis/library/colaboratory.googleapis.com)，再填项目 ID。

还有 `generate`、`run`、`extend`、`release`、`probe`，见 `uv run h3-gateway colab --help`。`colab check` 给定时任务用，只输出新消息。

### Mac（SSH）

需要 Apple 芯片、macOS 14 以上、24 GB 以上内存、约 150 GB 空闲磁盘。同时只能用一台。

1. 在 Mac 上打开「系统设置 → 通用 → 共享 → 远程登录」。
2. `make mac-login HOST=用户名@机器名.local`：设置免密登录，最后显示 `ok` 就行。
3. 在 `config.toml` 里填上：

   ```toml
   [ssh]
   enabled = true
   host = "用户名@机器名.local"
   ```

4. 安装，然后让网关用上它：

   ```bash
   make mac-plan         # 可选：只看机器情况和要装什么
   make mac-install      # 确认许可和清单后安装；中断了再运行一次就接着装
   make start
   make mac-status       # 显示 ready 就能接任务
   ```

`make mac-uninstall` 删掉 Mac 上的整个目录。不想逐项确认，用 `uv run h3-gateway ssh install --yes --accept-license`，表示接受 MiniMax H3 社区许可。

全部内容都在 Mac 的 `~/h3-gateway/` 里，不用 sudo，不装 Homebrew，不留常驻服务，不开端口。引擎是 [minimax-h3-mac](https://github.com/akari-sora/minimax-h3-mac)，int8 主模型。Mac 的内存就是显存，所以权重逐层从 SSD 读，用完即放。

下载约 118 GB，装好后占 64 GB。M2 Max 32 GB 上，512×512、3 秒、8 步实测 10.2 分钟；更大更长的片按像素数估算，768×768、5 秒约 35 分钟，未实测。

接着电源、可用内存够才接任务。出片时不会自动睡眠，但合上盖子仍会。

### 本机显卡

需要 NVIDIA RTX 30 系或更新的显卡和带 libx264 的 `ffmpeg`；引擎是 [tela](https://github.com/sfumato-ai/tela)。

```bash
make local-plan       # 列出会下载什么、复用什么
make local-install
```

再在 `config.toml` 的 `[local]` 里设 `enabled = true`，运行 `make start`。

`[local] reuse` 里已有的权重只读取。空闲显存、最近约 10 秒的占用和可用内存都达标才开始，不和别的程序抢。`uv run h3-gateway local uninstall` 只删安装时建的目录。

`model = "int8"` 主模型 21.0 GB；`"int4"` 11.8 GB，画质损失更大。

## ComfyUI

给自己写工作流的程序用：`http://127.0.0.1:8290` 就是 Colab 机器上的 ComfyUI，网页、`/prompt`、`/upload/image`、`/view`、`/ws` 和自定义节点的接口都原样通过。只用 Colab，不会转给 Mac 或本机。

```toml
[colab]
enabled = true

[comfy]
enabled = true
preset = "my-preset"               # 装哪些模型和节点，默认 fl2va
```

预设写在 `[colab.presets.<名字>]`，`models` 用 `src/h3_gateway/data/colab.toml` 里的名字，`nodes` 是要送上去的节点目录，里面的符号链接会带上实际内容。改完运行 `make start`。

```bash
make comfy-up         # 等你在网页连接机器，接管并等到能用
make comfy-status     # 能不能用，不能用是为什么
make comfy-down       # 关机；正在出片时会拒绝
```

- **没开机时**：一律回 503，JSON 里的 `phase` 和 `error.message` 说明原因和去哪里连接机器。任何请求都不会开机，机器好了要再发一次。
- **机器在跑别的预设**：回 503，`phase` 是 `in_use`，不打断它。反过来，这里占着机器时，视频接口的任务交给下一台。
- **取回大批文件**：逐帧图片这类结果不要走 `/view`，用 `uv run h3-gateway colab bring <输出目录> <本机目录>`。机器只有一条 SSH 连接，离得远时每秒只有几十 KB，取大文件还会堵住别的请求；`bring` 走 Colab 的文件接口，8 路并行，中断后再运行会接着取。
- **关机规则和上面 Colab 一样**：队列空 30 分钟（或 `IDLE` 指定的时间）就关，机器上的文件随之消失。历史记录里列出的成品会自动存到 `var/colab/outputs/`，自定义节点另外写的文件要自己及时取回。
- 节点代码在开机时送上去，改了节点要关机再开。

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

## 许可

本项目代码用 [MIT](LICENSE)。安装时下载的引擎和权重不在其中，各按自己的许可；MiniMax H3 权重用 [MiniMax H3 社区许可](https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE)，不适用于美国、欧盟、英国和韩国，公开发布的片子要标明由 AI 生成。
