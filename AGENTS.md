# h3-gateway

在本目录执行。

- `uv sync`：准备环境。
- `uv run python -m unittest discover -s tests`：测试。需要 systemd 用户会话；不用显卡、网络或 Colab。
- `uv run h3-gateway plan`：看安装会改什么，不下载。

规则：

- 接口路径、字段和「拒绝一律 4xx」不能变，调用方依赖它们。
- 换下载源不能换内容：`src/h3_gateway/data/` 里的大小和 SHA-256 必须对上。
- 不直接调用 Colab，只通过 `colabctl.py`；最多一台，只用 L4 和 T4。
- 不停别人的进程，不改 `[local] reuse` 里的文件。
- 行为变了就同时改 README.md。
