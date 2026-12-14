# LivePrediction

在每小时 `:00`、`:10`、`:20`、`:30`、`:40`、`:50` 发布预测，目标严格为该整十分到下一整十分的币安现货 `BTCUSDT` 涨跌，例如 `10:20:00 → 10:30:00`。Codex 提前自主查询行情和新闻，答案在窗口开始前锁定。程序独立记录价格与判分；网页展示历史预测、来源、准确率与同期“始终猜涨”基线。

第一版使用 Python 标准库、SQLite 和 Codex CLI，无 Python 第三方依赖，不执行交易。

当前默认预测模型为 **GPT-6.3 Astra**（`gpt-6.3-astra`），每轮通过 Codex CLI 显式指定。

公网看板：<https://shunchaozhou.github.io/LivePrediction/>。网页由 GitHub Pages 托管，后台仍需在当前机器或另一台长期在线的 Linux 主机运行。

## 启动

要求 Linux、Python 3.11+、已安装的 Codex CLI。先使用 `codex login` 登录，也可通过运行环境提供 `CODEX_API_KEY`（不要写进仓库）。币安公开市场接口无需 API Key。

```bash
cd /home/zhou/project/LivePrediction
python3 -m liveprediction doctor
python3 -m liveprediction once
python3 -m liveprediction run
```

`once` 为下一个具备完整调研时间的整十分窗口准备一次真实预测，锁定后退出，不会提前在看板暴露答案。`run` 提前 3 分钟开始研究，例如 `10:17` 调研、`10:20` 生效、`10:30` 结算；每 0.5 秒检查生效与结算，并提供本地看板 <http://127.0.0.1:8765>。晚于调研启动时刻开机时，选择再下一个具备完整调研时间的窗口，不补做过去的预测。

其他命令：

```bash
python3 -m liveprediction once --wait     # 提前准备一次预测，等待整十分生效及下个整十分结算
python3 -m liveprediction run --no-web    # 仅运行研究与结算
python3 -m liveprediction serve          # 仅看板，不调用模型，也不结算
python3 -m liveprediction settle         # 补结算已到期预测
python3 -m liveprediction stats
python3 -m unittest discover -s tests -v
```

支持 `--data-dir`、`--binance-url`、`--model`、`--codex-bin`、`--timeout` 全局参数，放在子命令前。例如 `python3 -m liveprediction --timeout 240 once`。对应环境变量为 `LIVEPREDICTION_DATA_DIR`、`BINANCE_BASE_URL`、`CODEX_MODEL`、`CODEX_BIN`。模型优先级为 `--model`、`CODEX_MODEL`、项目默认值 `gpt-6.3-astra`，不再随个人 Codex 默认模型变化。每条历史记录保留实际使用的模型；比较不同模型效果时应按模型分组。

默认行情源为币安官方公开数据域名 `https://data-api.binance.vision`，也支持 `https://api.binance.com`，不会自动改用其他交易所。

## 预测与判分规则

1. 每轮独立 Codex 会话，实时搜索 `web_search="live"`，临时工作目录允许联网。Codex 自行查询币安行情、选择指标，并且每轮必须实际执行新闻搜索；找到相关消息时读取原文，区分发布时间与事件时间。没有相关新消息或访问失败时明确记录，不编造新闻。
2. 每轮默认最多运行 180 秒，实际超时时间进一步限制在该窗口开始前 5 秒以内。必须返回方向、上涨概率、简短依据、反向证据、新闻检查结果、来源 URL 和事实摘要；不合规、超时、没有实际 web search 工具记录的结果记为失败。新闻来源在网页中单独标注。
3. 开始时刻 `t0` 固定在整十分，结束时刻固定为 `t0 + 600 秒`。至少提前 5 秒锁定答案，进入 `ready` 状态，网页暂不显示预测内容；到 `t0` 生效后展示。超时失败不会把窗口后移，也不会补做该窗口。调度频率、窗口和调研提前量统一定义在 `liveprediction/timing.py`。
4. 两端都采用币安对应 **1 秒 K 线开盘价**，等待该秒 K 线收盘后才读取。开始前不得读取起始价格；到期前不得判分。延迟结算时查询原定时刻的历史 K 线，绝不使用当前价格替代。
5. 终点价高于起点为涨，低于为跌；相同记为持平。持平不计入方向准确率和 Brier，数量单列。方向按 `probability_up >= 0.5` 为涨，否则为跌。
6. SQLite 触发器锁定已准备的预测及其目标窗口和已结算结果。重启会把未完成研究标为失败，已锁定预测继续在原定窗口生效与结算。预测进程使用文件锁防止重复启动；同一窗口不会重复预测。
7. 失败记录保留；价格接口失败时维持待结算并重试。停机期间没有运行的预测不会事后补做，也不包含在“已尝试任务”的成功率分母内。

所有数据库时间使用 UTC 毫秒，网页显示 Asia/Shanghai。设置不允许的行情源、系统时钟明显偏离币安或数据格式异常时，停止该轮并记录原因。

## 数据与看板

`data/predictions.sqlite3` 保存不可变预测、时间窗口、锁定时间 `prepared_ms`、实际展示时间 `issued_ms`、原始参考 K 线、价格、结果、使用量与提示词版本。目标边界不受轮询和展示延迟影响。`data/runs/<id>/` 保存提示词、schema、最终输出、工具执行证据和本地错误日志；看板不公开工具日志。工具返回内容保存的是当时收到的结果，不保证已下载来源网页的完整正文。

页面展示准确率、样本数、Wilson 95% 区间、始终猜涨的同期准确率、Brier 概率误差和失败/持平/待完成数量。评估指标与持平数量只统计当前 10 分钟窗口；任务总数、失败、待完成与发布成功率涵盖所有已尝试任务。切换为固定整十分窗口时，旧实验数据已按要求清空，从新窗口开始累计。Wilson 区间未校正时间相关性，初期仅作描述性参考。暂未包含手续费后的交易模拟、行情专用对照模型或滚动分组统计。

HTTP 只提供读取接口：`/`、`/api/stats`、`/api/predictions?limit=100`、`/healthz`。默认绑定 localhost。健康接口只表示网页服务可访问，不代表最近预测成功。每天 144 次、30 天约 4,320 次计划预测，实际费用由模型用量决定；SQLite 保存 token 使用量，不猜测账户价格。

## 长期运行

可使用 `deploy/liveprediction.service.example` 配置 systemd 用户服务。先替换工作目录、Python 路径与 Codex 路径，然后执行：

```bash
mkdir -p ~/.config/systemd/user
cp deploy/liveprediction.service.example ~/.config/systemd/user/liveprediction.service
systemctl --user daemon-reload
systemctl --user enable --now liveprediction
journalctl --user -u liveprediction -f
```

服务需要可用的 Codex 登录状态或 API Key、稳定网络与时间同步。模型进程会读取现有 Codex 用户配置，保持已有认证/模型提供方设置；建议给正式部署使用独立系统用户。需要远程访问时，通过 SSH 隧道访问本地看板，例如 `ssh -L 8765:127.0.0.1:8765 your-server`。持续运行仍依赖服务器在线及用户服务生命周期设置。

服务使用 `KillMode=mixed`：停止时先通知调度程序，等待当前调研结束；超过停止超时后才清理所有子进程。

## GitHub Pages

`main` 分支的 `docs/` 托管网页，`live-data` 分支的 `snapshot.json` 保存公开结果。数据更新不会反复重新构建 Pages 页面。后台每 30 秒检查变化，无变化时最多每 5 分钟同步一次时间戳；浏览器每 15 秒检查更新。GitHub 缓存可能带来额外延迟，页面显示实际数据同步时间；判分仍使用原定的整十分窗口。

```bash
python3 -m liveprediction.pages export --output docs \
  --data-url https://raw.githubusercontent.com/SHUNCHAOZHOU/LivePrediction/live-data/snapshot.json
python3 -m liveprediction.pages sync --repo SHUNCHAOZHOU/LivePrediction --gh-bin .tools/gh
```

同步程序使用本机 GitHub CLI 登录状态（`gh auth login`），凭据不上传到仓库。部署时先创建 `live-data` 分支与初始 `snapshot.json`，并将 Pages 的发布来源设为 `main` 分支的 `/docs`。`deploy/liveprediction-pages.service.example` 用于常驻同步；它与预测服务分离，GitHub 暂时不可用不会阻塞预测或结算。

公开快照只包含已生效的答案、来源链接、参考价格和统计。未生效的预测保持隐藏，数据库、工具日志、模型使用量、账号凭据和内部错误详情不公开。同步本机下线后，公网网站继续展示最后一次已同步的数据，并提示数据更新延迟。

停止或检查后台服务：

```bash
systemctl --user status liveprediction liveprediction-pages
journalctl --user -u liveprediction -u liveprediction-pages -f
systemctl --user stop liveprediction-pages liveprediction
```

## 接口参考

- [Codex 非交互运行与结构化输出](https://learn.chatgpt.com/docs/non-interactive-mode)
- [Codex 实时搜索配置](https://learn.chatgpt.com/docs/config-file/config-basic#web-search-mode)
- [币安公开行情域名](https://developers.binance.com/en/docs/products/spot/faqs/market_data_only)
- [币安现货行情与 K 线接口](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market)
