# LivePrediction

在每小时 `:00`、`:15`、`:30`、`:45` 发布预测，目标为该刻钟到下一刻钟的币安现货涨跌，例如 `10:15:00 → 10:30:00`。交易对为 `BTCUSDT`、`ETHUSDT`、`SOLUSDT`、`DOGEUSDT`，狗狗币使用 DOGE。每轮同时启动四个独立 Codex 进程，各自查询对应币种的行情和新闻，答案在窗口开始前锁定。程序独立记录价格与判分；网页分别展示四币准确率、历史预测与来源。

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

`once` 为下一个具备完整调研时间的刻钟窗口并行准备四币预测，锁定后退出，不会提前在看板暴露答案。`run` 提前 3 分钟开始研究，例如 `10:12` 四路同时调研、`10:15` 生效、`10:30` 核验；每 0.5 秒检查生效与核验，并提供本地看板 <http://127.0.0.1:8765>。晚于调研启动时刻开机时，选择再下一个具备完整调研时间的窗口，不补做过去的预测。

其他命令：

```bash
python3 -m liveprediction once --wait     # 四币并行准备，等待刻钟生效及下个刻钟核验
python3 -m liveprediction run --no-web    # 仅运行研究与结算
python3 -m liveprediction serve          # 仅看板，不调用模型，也不结算
python3 -m liveprediction settle         # 补结算已到期预测
python3 -m liveprediction stats
python3 -m unittest discover -s tests -v
```

浏览器刷新回归检查位于 `tests/dashboard_refresh.cjs`，需要 Playwright 和 Chromium；安装到 `.tools/browser` 后可运行 `NODE_PATH=.tools/browser/node_modules node tests/dashboard_refresh.cjs`。覆盖旧快照恢复、缺失窗口、模型及硬币到期结果、接口限流、断网回退、回到最新记录、分币基线比较、未来答案隐藏及历史空缺。

支持 `--data-dir`、`--binance-url`、`--model`、`--codex-bin`、`--timeout` 全局参数，放在子命令前。例如 `python3 -m liveprediction --timeout 240 once`。对应环境变量为 `LIVEPREDICTION_DATA_DIR`、`BINANCE_BASE_URL`、`CODEX_MODEL`、`CODEX_BIN`。模型优先级为 `--model`、`CODEX_MODEL`、项目默认值 `gpt-6.3-astra`，不再随个人 Codex 默认模型变化。每条历史记录保留实际使用的模型；比较不同模型效果时应按模型分组。

默认行情源为币安官方公开数据域名 `https://data-api.binance.vision`，也支持 `https://api.binance.com`，不会自动改用其他交易所。

## 预测与判分规则

1. 每轮每币独立 Codex 会话、临时目录和存档，四路并行，单币失败不会取消其他币种。实时搜索 `web_search="live"`，临时工作目录允许联网。Codex 自行查询该币种的币安行情、选择指标，并且每轮必须实际执行新闻搜索；找到相关消息时读取原文，区分发布时间与事件时间。没有相关新消息或访问失败时明确记录，不编造新闻。
2. 每轮默认最多运行 180 秒，实际超时时间进一步限制在该窗口开始前 5 秒以内。必须返回方向、上涨概率、简短依据、反向证据、新闻检查结果、来源 URL 和事实摘要；不合规、超时、没有实际 web search 工具记录的结果记为失败。新闻来源在网页中单独标注。
3. 开始时刻 `t0` 固定在每小时 00、15、30、45 分，结束时刻固定为 `t0 + 900 秒`。至少提前 5 秒锁定答案，进入 `ready` 状态，网页暂不显示预测内容；到 `t0` 生效后展示。超时失败不会把窗口后移，也不会补做该窗口。调度频率、窗口和调研提前量统一定义在 `liveprediction/timing.py`，币种定义在 `liveprediction/assets.py`。
4. 两端都采用币安对应 **1 秒 K 线开盘价**，等待该秒 K 线收盘后才读取。开始前不得读取起始价格；到期前不得判分。延迟结算时查询原定时刻的历史 K 线，绝不使用当前价格替代。
5. 终点价高于起点为涨，低于为跌；相同记为持平。持平不计入方向准确率和 Brier，数量单列。方向按 `probability_up >= 0.5` 为涨，否则为跌。
6. SQLite 触发器锁定已准备的预测及其目标窗口和已结算结果。重启会把未完成研究标为失败，已锁定预测继续在原定窗口生效与核验。预测进程使用文件锁防止重复启动；同一币种、同一窗口不会重复预测。
7. 失败记录保留；价格接口失败时维持待结算并重试。停机期间没有运行的预测不会事后补做，也不包含在“已尝试任务”的成功率分母内。

所有数据库时间使用 UTC 毫秒，网页使用英文界面，表格与状态时间显示为 Asia/Shanghai（UTC+8）。后续预测的判断依据、反向证据、新闻检查和来源摘要均以英文生成。既有 15 分钟预测通过匹配原始内容的 SHA-256 提供英文展示译文，并标注为翻译；数据库中的原文、预测方向、概率、来源 URL 和核验结果保持不变。设置不允许的行情源、系统时钟明显偏离币安或数据格式异常时，停止该轮并记录原因。

## 随机抛硬币基线

每个币种、每个新窗口独立调用一次 `secrets.randbits(1)`，以各 50% 的概率选择涨或跌。通过时钟和启动时间检查后、调用 Codex 前生成，至少提前 5 秒锁定；窗口开始后才公开。结果写入独立的 `coin_flips` 表，数据库禁止修改方向、时间、已核验结果及删除记录，重启不会重抽。不调用模型，不额外消耗模型 token。

基线与 Codex 使用相同币安交易对、15 分钟窗口和两端 1 秒 K 线开盘价核验；持平单列并排除在准确率之外。硬币已锁定后，即使 Codex 超时或失败，仍按原定窗口核验。价格暂时不可用时自动重试。

历史 15 分钟记录可以执行一次补抽：每个缺失且已结束的窗口独立生成方向，然后复用已存档的参考 K 线判分，缺失价格时由正常核验程序查询币安。补抽记录的 `origin=backfill`，保留实际生成与公开时间，不倒填成事前锁定。现有实时记录的 `origin=live`；数据库禁止修改这个标识。重复执行不会重抽，旧 10 分钟窗口和未结束的窗口不补抽。操作不修改原有 Codex 预测或既有硬币结果。可在调研间隙停止后台后执行，完成后立即恢复：

```bash
systemctl --user stop liveprediction
python3 -m liveprediction backfill-coins
systemctl --user start liveprediction
```

英文看板按 BTC、ETH、SOL、DOGE 分别显示硬币累计准确率、正确数/有效样本、待核验及持平数量；累计统计包含实时和补抽记录，并列出两类数量。历史补抽行标注 **Backfilled**，详情说明其为事后模拟。另显示 **Same scored windows** 对比，仅使用 Codex 和硬币双方均已核验且非持平的相同窗口。硬币的理论期望准确率为 50%，实际小样本准确率可以高于或低于 50%；尚无有效样本时显示 `—`。

## 数据与看板

`data/predictions.sqlite3` 保存不可变预测、时间窗口、锁定时间 `prepared_ms`、实际展示时间 `issued_ms`、原始参考 K 线、价格、结果、使用量与提示词版本。目标边界不受轮询和展示延迟影响。`data/runs/<id>/` 保存提示词、schema、最终输出、工具执行证据和本地错误日志；看板不公开工具日志。工具返回内容保存的是当时收到的结果，不保证已下载来源网页的完整正文。

页面为 BTC、ETH、SOL、DOGE 各自展示准确率和有效样本数，点击币种卡片查看该币记录、Wilson 95% 区间、始终猜涨的同期准确率、Brier 概率误差和失败/持平/待完成数量。所有新统计只使用对应币种的 15 分钟窗口；准确率分母仅包含已核验且非持平的记录。看板固定显示 15 分钟预测，不提供记录范围选项。旧 10 分钟预测保留在后台存档，未到期记录继续按原定时间核验，不混入新统计。数据库首次启动会在单一事务中迁移到 `(symbol, slot_ms)` 唯一约束，保留已有字段与不可变规则。Wilson 区间未校正时间相关性，初期仅作描述性参考。暂未包含手续费后的交易模拟、行情专用对照模型或滚动分组统计。

HTTP 只提供读取接口：`/`、`/api/stats`、`/api/predictions?limit=100`、`/healthz`。`stats.by_symbol` 按交易对返回独立指标；顶层指标为四币 15 分钟任务合计，`legacy_total` 为旧窗口记录数。默认绑定 localhost。健康接口只表示网页服务可访问，不代表最近预测成功。每币每天 96 次，四币合计 384 次、30 天约 11,520 次计划预测，实际费用由模型用量决定；SQLite 保存 token 使用量，不猜测账户价格。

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

`main` 分支的 `docs/` 托管网页，`live-data` 分支的 `snapshot.json` 保存公开结果。数据更新不会反复重新构建 Pages 页面。后台每 10 秒检查变化，无变化时最多每 5 分钟同步一次时间戳；浏览器每 15 秒检查更新。GitHub 缓存可能带来额外延迟，页面显示实际数据同步时间；判分仍使用原定窗口。当前窗口超过 45 秒仍缺少预测或存在到期未核验的记录时，网页会查询公开的 GitHub 分支版本，再读取对应提交的快照，避免分支地址缓存回退。版本查询每个页面最多每两分钟一次，遇到接口限流时遵守重置时间并继续展示已有数据。Refresh data 可手动检查并回到最新预测，Show latest forecast 可退出历史详情查看。公开快照和页面最多展示最近 500 条记录，统计使用全部已保存样本。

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
