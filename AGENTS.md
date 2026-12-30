# h3-gateway

在本目录执行。

- `uv sync`：准备环境。
- `uv run python -m unittest discover -s tests`：测试。需要 systemd 用户会话；不用显卡、网络、Mac 或 Colab。
- `uv run h3-gateway status`：各台机器和最近的任务。

规则：

- 接口路径、字段和「拒绝一律 4xx」不能变，调用方依赖它们。
- 换下载源不能换内容：`src/h3_gateway/data/` 里的大小和 SHA-256 必须对上。
- Colab 只通过 `h3-gateway colab`；不手动运行 `colab new`、`run`、`ssh`、`pay`。最多一台，只用 L4 和 T4。
- Mac 上只写 `~/h3-gateway/`。改了 `mac.py`、`job.py`、`fetch.py`、`files.py` 或 `data/mac*`，要重新运行 `ssh install`，否则那台 Mac 不接任务。
- 不停别人的进程，不改 `[local] reuse` 里的文件。
- 行为变了就同时改 README.md。
