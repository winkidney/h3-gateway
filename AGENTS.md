# h3-gateway

在本目录执行。

- `make`：列出全部命令；`make setup` 准备环境。
- `make test`：测试。需要 systemd 用户会话；不用显卡、网络、Mac 或 Colab。
- `make status`：各台机器和最近的任务。

规则：

- 接口路径、字段和「拒绝一律 4xx」不能变，调用方依赖它们。
- 换下载源不能换内容：`src/h3_gateway/data/` 里的大小和 SHA-256 必须对上。
- Colab 只通过 `h3-gateway colab`；不手动运行 `colab new`、`run`、`ssh`、`pay`。最多一台，由用户在网页上连接，网关只接管。不加任何自动或重复申请（有账号因此被封的报告）；`--ask` 每种卡只问一次，更贵的卡要当次批准。
- `colab/official.py` 由 Colab 命令行工具自带的 Python 运行，只能用标准库和 `colab_cli`；每次申请都要先记下编号，失败后按编号删除。
- `[comfy]` 的端口原样转发 ComfyUI，不改请求和回答；只用 Colab，不转给别的机器；任何请求都不能触发开机。
- Mac 上只写 `~/h3-gateway/`。改了 `mac.py`、`job.py`、`fetch.py`、`files.py` 或 `data/mac*`，要重新运行 `ssh install`，否则那台 Mac 不接任务。
- 不停别人的进程，不改 `[local] reuse` 里的文件。
- 行为变了就同时改 README.md。
