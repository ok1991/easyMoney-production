# easyMoney 公开数据生产仓库

本私有仓库只负责工作日生成 forward-only 公开快照，并把
`public-ledger/state/public-snapshots.jsonl` 推送到 `ok1991/easyMoney`。
Cloudflare Pages 仅从 `easyMoney` 构建静态站点，不参与数据更新。

## 结构

- `Strategy3/`：运行每日策略所需的代码、配置和预登记清单；不提交行情缓存、
  SQLite 或页面输出。
- `public-ledger/public_ledger/`：公开快照构建与契约校验代码。
- `public-ledger/state/public-snapshots.jsonl`：`2026-10-25` 启动快照。
- `.github/workflows/public-ledger.yml`：工作日定时任务与手动触发入口。

不包含 `Strategy3/data/`、`Strategy3/state/`、SQLite、备份、`.env`、日志、
本机路径或 `easyMoney` 的静态站点代码。

## 每日流程

北京时间每个工作日 16:30：

1. 安装 Python 依赖。
2. 运行 `python run.py` 刷新腾讯行情。
3. 运行 forward-only snapshot builder。行情尚未越过 `2026-10-25` 时任务
   fail-closed，现有公开快照保持不变。
4. checkout `easyMoney`，只复制并校验公开 JSONL。
5. 只提交 `state/public-snapshots.jsonl`，普通 push 到 `easyMoney/main`。

手动触发时默认同样刷新行情；只有显式设置 `no_refresh=true` 才使用当前缓存。

## 最小权限

生产仓库的 `EASYMONEY_DEPLOY_KEY` Actions secret 保存一把仅添加到
`ok1991/easyMoney` 的写 deploy key。生产 workflow 的 `GITHUB_TOKEN` 只有
`contents: read`，不能写任何仓库。私钥不进入 `easyMoney` 或本仓库文件。

## 本地验证

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m compileall -q Strategy3 public-ledger tests
```

完整刷新会访问腾讯行情接口并在被 `.gitignore` 排除的
`Strategy3/data/`、`Strategy3/state/` 中写入运行产物。
