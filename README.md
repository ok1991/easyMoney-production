# easyMoney 公开数据生产仓库

本仓库只负责工作日生成只追加、不改写历史的公开快照，并把
`public-ledger/state/public-snapshots.jsonl` 推送到 `ok1991/easyMoney`。
Cloudflare Pages 仅从 `easyMoney` 构建静态站点，不参与数据更新。

## 结构

- `Strategy3/`：运行每日策略所需的代码、配置和预登记清单；不提交行情缓存、
  SQLite 或页面输出。
- `public-ledger/public_ledger/`：公开快照构建与契约校验代码。
- `public-ledger/state/public-snapshots.jsonl`：`2026-10-25` 启动快照。
- `.github/workflows/public-ledger.yml`：工作日定时任务与手动触发入口。
- `ops/public-ledger-scheduler/`：独立的 Cloudflare Worker 定时触发器，需单独部署。

不包含 `Strategy3/data/`、`Strategy3/state/`、SQLite、备份、`.env`、日志、
本机路径或 `easyMoney` 的静态站点代码。

## 每日流程

Cloudflare Worker 在北京时间周一至周五 18:52 请求 GitHub Actions 启动。
GitHub 自带排程仍为 18:13，可能先于 Cloudflare 启动，也可能延迟。
周一至周五的交易所休市日也在排程内。两种定时触发和网页手动运行走同一流程：

1. 检出生产代码和展示仓库，安装 Python 依赖，运行生产端测试和语法检查。
2. 在 `Strategy3/` 运行 `python run.py`。刷新腾讯行情前，按北京时间 15:05
   的规则确定最近已收盘交易日及其下一交易日；所需日历未核实时报告缺失年份并停止。
3. 检测原始行情和前复权行情之间的公司行动候选，上传供人工复核的 Actions 附件。
4. 确认行情日期覆盖最近已收盘交易日，再读取展示仓库的已发布历史并追加新快照。
   历史缺失、为空或被改写时停止，不覆盖最后一次成功发布的快照。
5. 校验合并后的 JSONL，再用展示仓库重建站点并运行 Python 和 JavaScript 测试。
   仅在 JSONL 有变化时提交 `state/public-snapshots.jsonl`，推送到 `easyMoney/main`。

网页上的手动运行入口不提供「只复算」选项。仅在本地且已有行情缓存时，才可在
`Strategy3/` 运行 `python run.py --no-refresh` 跳过下载；仍需满足收盘和交易日要求。

## 启用独立定时器

若要避开 [GitHub 定时事件延迟](https://docs.github.com/en/actions/writing-workflows/choosing-when-your-workflow-runs/events-that-trigger-workflows#schedule)，
在 `ops/public-ledger-scheduler/` 用已登录 Cloudflare 的 Wrangler 部署 Worker：

```powershell
wrangler deploy
wrangler secret put GITHUB_ACTIONS_TOKEN
```

为 Worker 单独创建细粒度 GitHub 令牌，只授权 `ok1991/easyMoney-production` 的
`Actions: Read and write`，在第二条命令的交互提示中录入。不要复用写部署密钥，也不要
将令牌写入配置或提交仓库。Worker 不开放公网地址，只请求运行 `main` 上的现有工作流。
启用前只有 GitHub 兜底排程；启用后若两路都运行，同日同内容也不会重复发布。
实际站点更新还取决于 GitHub 运行与 Cloudflare Pages 构建完成时间。

仅调整时间时，在 `wrangler.toml` 中按 UTC 修改 `crons`，再运行
`wrangler triggers deploy --config wrangler.toml`，无需重新录入令牌。

## 历史保护与财务校验

生产端启动文件不是最新账本。工作流在 `public-ledger/` 目录传入展示仓库的已发布历史：

```powershell
python -m public_ledger.strategy_snapshot --history ../deploy/easyMoney/state/public-snapshots.jsonl
```

若本地两个仓库同级，在同一目录改用 `--history ../../easyMoney/state/public-snapshots.jsonl`。
结果写入生产仓库的 `public-ledger/state/public-snapshots.jsonl`；本地核对不推送，
也不要提交这个启动文件的变化。正式发布不可省略 `--history`。同日同内容重跑
保持幂等，同日不同内容、倒退日期、重叠窗口内成交或资产曲线改变均停止
发布，旧文件不覆盖。写入使用临时文件原子替换；失败后清除临时文件。
所有历史行保留，365 天仅限制当前页面的展示窗口。基准资产从上线日固定
归一化，避免滚动窗口每日重置基准而改写历史。

生产与展示仓库各保留相同的 `snapshot_validation.py` 和契约测试；修改校验
时需同步两端。校验数量/价格/金额、持仓汇总/成本/盈亏、账户资产恒等式、
曲线日期与末点。份额不强制整手，价格容差只覆盖六位展示舍入与分位金额。
历史改写需要核实并单独审核更正，本流程不提供绕过保护的开关。

## ETF 份额折算与除息边界

当前生产快照以腾讯前复权行情生成信号，以原始价格模拟成交和估值。
生产端只导入人工核实的公司行动台账，不会从价格跳变自动修改持仓。

- 现金分红通常不改变份额，应按登记日记录应收红利，到账日再增加现金。
- 拆分/合并/份额折算会按基金公告改变份额和单位成本；原始买入成交不能
  跟着重写。底层目前只支持已核实整数倍拆分，非整数折算会拒绝，不擅自取整。
- ETF 全市场总份额因申赎而变化，不代表本账户份额自动变化。
- 前复权价格不是份额事件；若它改变历史模拟成交或资产，本次历史保护会
  拒绝发布，但这只是防静默改写，不是完整的除权检测或自动修复。

事件仍需独立核实来源、比例、生效/到账/可交易日期及零股规则；不能仅靠
价格跳变推测事件。事件后历史成交成本与现有份额不匹配时，页面成本/盈亏
留空，不伪造成本；完整公司行动成本分摊不在本次改动范围。

## 1 万元标准模型参考计划

- 初始本金固定 10000 元，此后随模型盈亏变化，不每日重置。页面金额不对应
  个人资金，不接入券商、不采集实际账户、不自动下单。
- 信号在收盘确认，下一交易日按原始开盘价模拟执行；晚间计划按当前原始
  收盘价估算，换仓按先卖后买顺序列出数量、金额和费用，买入预算扣除卖出
  佣金。只用可用现金，不提前花应收红利。买入按 100 股/份整手，卖出允许零股。
- 现有费用假设保持不变：双边佣金万 1.5、最低 0 元、滑点 0；模型未计
  印花税、额外规费、涨跌停排队和市场冲击，实际开盘成交量价不保证一致。
- 连续策略状态和原 20 交易日锚点自 **2026-11-02 开盘**接入。此前保留
  上线日起算的目标，模型资金不重置，已发布成交和资产不重写。
- 新快照按原锚点与已核实的交易日历提供主策略下次 20 个交易日复核的预计收盘日期。
  复核不等于成交。如果只是这项预测缺少未来日历，页面显示「待交易日历确认」，
  不影响已满足日历和行情要求的当日发布；同日重跑不回填旧快照。
- 休市日按[上交所休市公告](https://www.sse.com.cn/disclosure/dealinstruc/closed/)维护，
  不用公共假期推算交易日。待 2027 年安排正式公布后，更新
  `Strategy3/core/trading_calendar.py` 和跨年测试并记录公告链接，目标为
  2026 年 12 月 31 日收盘前；每日预检缺少所需年份时停止发布。
- 计划是收盘估算，不预知次日跳空、停牌或公司行动后的最终可交易份额。
  涉及份额折算/分红时仍需核对公告和人工台账，不应直接照抄估算数量。

## GitHub 人工确认流程

仓库保留 `Strategy3/corporate_actions.json` 作为人工审核台账，初始为空。
行情刷新成功后，`Strategy3/detect_actions.py` 将 raw/qfq 因子跳变候选写入
Actions 附件，保留 30 天。候选只提示可能事件，状态固定为 `unconfirmed`，
不会自动改持仓。

确认步骤：下载 artifact，打开基金管理人或交易所官方公告，核对事件类型、生效日、
登记日、比例、分红到账日和零股规则；然后在分支/PR 中把已核实事件写入
`corporate_actions.json`，填入公告编号或 URL 的 `source_ids`，再合并并手动运行
workflow。生产端读取并校验台账，将确认事件传给 raw 价格回放；qfq 只用于策略信号。
没有官方依据、比例非整数或零股规则不明时，保持台账为空/不提交，流程不会猜测或取整。

## 最小权限

生产仓库的 `EASYMONEY_DEPLOY_KEY` Actions secret 保存一把仅添加到
`ok1991/easyMoney` 的写 deploy key。生产 workflow 的 `GITHUB_TOKEN` 只有
`contents: read`，不能写任何仓库。私钥不进入 `easyMoney` 或本仓库文件。

## 本地验证

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m compileall -q Strategy3 public-ledger tests
node --test tests/test_public_ledger_scheduler.mjs
```

完整刷新会访问腾讯行情接口并在被 `.gitignore` 排除的
`Strategy3/data/`、`Strategy3/state/` 中写入运行产物。
