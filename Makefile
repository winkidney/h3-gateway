# Short names for the commands in README.md; `make` lists them.

H3 := uv run h3-gateway
WHO ?= $(USER)
LIMITS = $(if $(HOURS),--hours $(HOURS)) $(if $(IDLE),--idle $(IDLE))
WEB = $(LIMITS) $(if $(TAKE),--take)

.DEFAULT_GOAL := help
.PHONY: help setup start stop status logs test \
	colab-login colab-setup colab-usage colab-status colab-up colab-limits colab-down colab-logs \
	comfy-up comfy-status comfy-down \
	mac-login mac-plan mac-install mac-status mac-uninstall local-plan local-install

help: ## 列出所有命令
	@awk -F ':.*## ' '/^[a-z-]+:.*## / {printf "  make %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## 准备环境；没有 config.toml 就从示例复制一份
	uv sync
	@test -e config.toml || { cp config.example.toml config.toml && echo "已生成 config.toml，请在里面打开要用的机器"; }

start: ## 启动或重启网关，以后登录自动运行；改了 config.toml 后也用它
	$(H3) service install

stop: ## 停掉网关并取消自动启动；任务和视频保留
	$(H3) service uninstall

status: ## 各台机器和最近的任务
	$(H3) status

logs: ## 持续显示网关日志，Ctrl-C 退出
	journalctl --user -u h3-gateway -n 50 -f

test: ## 跑测试；不用显卡、网络、Mac 或 Colab
	uv run python -m unittest discover -s tests

colab-login: ## 安装 Colab 命令行并登录 Google 账号（只做一次）
	command -v colab >/dev/null || uv tool install google-colab-cli
	PATH="$$HOME/.local/bin:$$PATH" colab usage

colab-setup: ## 检查 Colab 登录和余量，不开机
	$(H3) colab setup

colab-usage: ## 还剩多少计算单元
	$(H3) colab usage

colab-status: ## Colab 现在有没有机器在跑
	$(H3) colab status

colab-up: ## 等你在网页连接 Colab 机器，然后接管；可加 HOURS=最长小时 IDLE=空闲分钟 WHO=名字
	$(H3) colab up --who "$(WHO)" $(WEB)

colab-limits: ## 改正在运行的机器：HOURS=从现在起几小时后关 IDLE=空闲几分钟关；都不填则取消时限
	$(H3) colab extend $(LIMITS)

colab-down: ## 保存结果并关掉 Colab；有人在用时会拒绝
	@$(H3) colab release --who "$(WHO)" >/dev/null
	$(H3) colab down

colab-logs: ## 最近的 Colab 看守日志
	journalctl --user -u h3-gateway-colab -n 50 --no-pager

comfy-up: ## 等你在网页连接机器，接管给 ComfyUI 用并等到能用；可加 HOURS= IDLE=
	$(H3) comfy up $(WEB)

comfy-status: ## ComfyUI 现在能不能用，不能用是为什么
	$(H3) comfy status

comfy-down: ## 关掉 ComfyUI 的机器；正在出片时会拒绝
	$(H3) comfy down

mac-login: ## 让本机免密登录 Mac：make mac-login HOST=用户名@机器名.local
	@test -n "$(HOST)" || { echo "用法：make mac-login HOST=用户名@机器名.local"; exit 2; }
	ssh-copy-id "$(HOST)"
	ssh -o BatchMode=yes "$(HOST)" 'echo ok'

mac-plan: ## 看这台 Mac 和将要安装的内容，不改动
	$(H3) ssh plan

mac-install: ## 一键安装到 Mac；中断后再运行就接着装
	$(H3) ssh install

mac-status: ## Mac 能不能接任务
	$(H3) ssh status

mac-uninstall: ## 删掉 Mac 上的整个安装目录，会先询问
	$(H3) ssh uninstall

local-plan: ## 看本机显卡要下载什么，不改动
	$(H3) local plan

local-install: ## 安装本机显卡的引擎和缺少的权重
	$(H3) local install
