# GitHub PR Stats

统计 GitHub 上**已合入 PR 的新增行数**，按文件类型加权，并生成可追溯的 Excel 报表。

参考 [baihe_scripts](https://gitcode.com/wiyr0/baihe_scripts) 的业务口径独立实现：无需 clone 被统计仓库，支持多账号、多组织/仓库、多目标分支、日期筛选、相似 PR 标记。**相似 PR 只标记，不扣减行数或 PR 数。**

> 这不是仓库总代码量、commit 累计 churn 或个人生产力评分。人员口径是 **PR 创建者**，时间口径是 **PR 合入时间**，删除行数仅展示，不参与加权。

## 安装

需要 Python **3.11+**，支持 Windows / Linux。

```bash
git clone https://github.com/Libotry/pr-stats.git
cd pr-stats
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install --no-deps .
github-pr-stats doctor --offline
```

开发时无需安装项目本身：设置 `PYTHONPATH=src` 后运行 `python -m github_pr_stats`。运行依赖只有 openpyxl、et_xmlfile 和 tzdata；HTTP 使用标准库。

## 快速使用

认证优先级：`GH_TOKEN` → `GITHUB_TOKEN` → `gh auth token --hostname github.com`。先执行 `gh auth login`，或通过环境变量/CI secret 配置令牌。**没有 `--token` 参数**，不要把令牌写进源码、TOML 或命令历史。

```bash
# 推荐先查一个仓库；下面的账号/仓库/分支和日期均可替换
github-pr-stats --only-repo AISBench/benchmark --account Libotry --base master --start 2026-01-01 --end 2026-12-31 --output report.xlsx

# 多组织、多账号、多分支（参数可重复）
github-pr-stats --org example-org --org another-org --account alice --account bob --base main --base release/1.0 --start 2026-01-01 --end 2026-12-31

# 明确统计所有创建者；不能与 --account 同时使用
github-pr-stats --only-repo owner/repo --all-accounts --base main --start 2026-01-01 --end 2026-12-31

# 无凭据时必须显式要求匿名，仅能看到公开资源，通常只有60请求/小时
github-pr-stats --anonymous --only-repo owner/repo --account alice --base main --start 2026-01-01 --end 2026-12-31
```

默认要求填写账号（或 `--all-accounts`）、范围、目标分支以及开始/结束日期。不会空参数静默全员统计、猜测 main/master 或扫描全历史时间；明确需要不限日期时用 `--all-time`。**为避免漏掉早创建、晚合入的 PR，底层仍需扫描仓库全部历史 PR 列表。**

### 配置文件

```bash
github-pr-stats init-config --output github-pr-stats.toml
# 编辑模板后运行
github-pr-stats --config github-pr-stats.toml
```

```toml
schema_version = 1
accounts = ["alice", "bob"]
orgs = ["example-org"]
repos = []
base_branches = ["main"]
start = "2026-01-01"
end = "2026-12-31"
timezone = "Asia/Shanghai"
exclude_repo_patterns = ["*bak", "*dev"]
output = "github_pr_stats.xlsx"
policy_version = "baihe-v1"
workers = 4
rate = 1.0
max_wait_seconds = 7200
cache_mode = "auto"

[similarity]
enabled = true
threshold = "0.90"
file_overlap = "0.30"
min_lines = 5
same_author_only = false

# 每仓覆盖全局目标分支（键加引号）
[repo_branches]
"example-org/project" = ["main", "release/1.0"]
```

CLI > TOML > 默认值；CLI 列表覆盖而不是追加。显式 `--only-repo` 或非空 `repos` **覆盖**组织发现，仍执行排除规则。排除规则匹配仓库短名或 owner/repo，不区分大小写；设 `exclude_repo_patterns=[]` 可关闭默认排除。

日期默认按 `Asia/Shanghai` 含开始日与结束日，内部转换为 UTC 半开区间 `[开始日00:00, 结束次日00:00)`；结束时刻不晚于运行开始时刻。IANA 时区支持夏令时，分支名精确匹配且区分大小写。

## 权重规则

| 优先级 | 文件 | 权重 |
|---|---|---|
| 1 | 配置后缀 | **0** |
| 2 | `.md` / `.markdown` | **0.2** |
| 3 | 完整 `skill/` 目录段下的其他文件 | **0.5** |
| 4 | 其他文件 | **1.0** |

配置后缀：`.yaml .yml .json .xml .ini .cfg .conf .properties .toml .env .config .htaccess .gitignore .dockerignore .babelrc .eslintrc .prettierrc .editorconfig`。

**先配置、再 Markdown、再 skill**：`skill/note.md` 为 0.2，`skill/config.json` 为 0。继承参考源码的区分大小写后缀匹配：`A.MD`、`.env.prod` 未命中上述后缀，归普通文件；`skills/` 不是 `skill/`。未知/生成/锁文件不会额外自动排除。

`W = Σ(文件新增行数 × 权重)`；使用 Decimal，汇总后再按 ROUND_HALF_UP 显示两位。纯删除、纯重命名（API 新增为0）W=0；重命名并修改按新路径分类。多分支 cherry-pick 是不同 PR，分别计数，仅用相似标记辅助核对。

## 相似 PR 检测

默认开启，同仓库内比较：

1. 新增至少5行，且存在同仓可比较对象才参与；可配置仅同作者。
2. 文件集合 Jaccard ≥0.30 后，再计算新增行集合 Jaccard ≥0.90。
3. patch 新增行去首尾空白、过滤空行、集合去重，包含文档/配置；缩进和重复次数不影响相似度。
4. 不自动合并相似组、不做传递推断、不扣减。路径完全不同的相同内容可能被粗筛漏掉；模板代码可能误报。
5. 文件数值完整但 patch 缺失/截断时，W仍有效，相似状态为 unknown，而不是“无重复”。不够5行或无可比较对象为 skipped。

`--no-dedup` 关闭检测；`--dedup-threshold 0.95` 调行阈值；`--file-overlap` 必须在 (0,1]。签名只在内存中使用运行随机盐哈希，不在报表/日志保存 patch 正文。

## 输出与完整性

成功输出同名的一组产物：

- `report.xlsx`：统计说明、全部PR详情、仓库汇总、人员汇总、分支汇总、重复PR、异常清单；每个有数据仓库另有详情/汇总两表。
- `report.json`：schema v1 业务结果、文件数值（不含patch）、完整性和问题。
- `report.metrics.json`：请求/重试/缓存/覆盖/耗时等低基数指标。
- `report.manifest.json`：最后发布的提交标记，记录产物 SHA-256、范围、规则和采集信息。

合法零结果仍生成报表。已有同名**任意产物**默认不覆盖；显式 `--overwrite` 才替换。输出目录必须已存在，不可经符号链接/重解析点；报表暂存及 worksheet XML 均在输出目录内。文件系统须支持原子替换/硬链接（例如 NTFS、ext4），不支持时明确失败。

GitHub 文件接口最多3000文件/PR；文件数与 PR detail、增删总数及采集前后 SHA/updated_at 不一致时，**加权行数未知，不当作0**。API 没有跨仓事务快照，报告仅声明凭据可见范围内的采集完整性，不能证明组织无其他不可见私仓。

不完整时退出3，默认只发布 `.partial.json/.partial.metrics.json/.partial.manifest.json` 诊断结果，不发布正式Excel。`--allow-partial` 可另发布醒目标明部分结果的 `.partial.xlsx`，退出码仍为3。汇总标注“已完成部分小计”和未知数量，不能当完整总量。

```bash
# 不联网重导出，保持原有规则/完整性，不重新计算权重
github-pr-stats export --input report.json --output copied.xlsx
# 允许重导出部分报表
github-pr-stats export --input report.partial.json --output review.xlsx --allow-partial
# 健康/权限冒烟；在线模式不扫描全量PR
github-pr-stats doctor --only-repo owner/repo
```

### 主要选项

| 选项 | 默认/说明 |
|---|---|
| `--workers` / `--rate` | 4 / 1请求每秒，线程数1..16，rate (0,10]；所有worker共用限流和冷却 |
| `--max-wait-seconds` | 7200；累计限流/重试等待预算（不是运行时长），最大604800 |
| `--no-cache` / `--refresh` | 不读写缓存 / 在线重验证；互斥，所有缓存命中本来就会在线核验 |
| `--cache-dir` | `.cache_github_pr_stats`，按凭据隔离、TTL24h、上限2GiB、OS锁 |
| `--same-author-only` / `--min-lines` | 相似检测同作者限制 / 最小新增行数，默认false / 5 |
| `--overwrite` / `--allow-partial` | 显式覆盖 / 显式输出部分Excel，默认均false |

REST 常见认证额度5000次/小时，匿名60次/小时，以响应头为准。预估请求数约为：历史列表页 + 命中PR的2次详情 + 文件页。1万命中PR常需3万以上请求，耗时可能数小时；应拆仓/时间窗口运行、扩大等待预算，不能靠盲目提高并发绕过额度。

## 安全和私有仓库

- 推荐 fine-grained PAT，指定仓库，Pull requests只读及Metadata只读；SSO组织需授权。CI的默认 GITHUB_TOKEN 不等于全组织权限。
- 固定 HTTPS GitHub.com API、TLS1.2+、系统CA；不提供跳过证书校验选项，不支持任意API主机或GitHub Enterprise Server。
- 只发 GET；分页/重定向受固定同源端点约束；标题写为Excel字符串防公式注入，链接仅允许合法GitHub PR URL；远端路径不作为宿主文件路径。
- 日志/trace不含令牌、代码正文、远端响应或标题。stdout为最终JSON摘要，stderr为结构化阶段日志/错误。
- **持久缓存仅用于显式匿名模式、经确认公开仓库的pulls相关响应**，在线ETag核验；认证请求不读写响应缓存，以避免采集中公开仓转私有造成泄露，仍保留认证请求配额。响应出现私有标志也拒绝缓存。失效/撤权不能回退旧数据。
- 私有报表必须在当前用户隔离且OS加密的**专用目录**。Windows检查DACL+完整BitLocker或EFS继承；Linux检查目录0700/文件0600及活动LUKS父链。查询权限不足、未知挂载或不支持平台均拒绝，不自动提权、不降级明文。
- 用 `--output` 指向已准备好的私有加密目录；不要把整个混有他人文件的目录当私有输出目录。详细检查和故障码见实现；本项目不宣称已经取得ICSL认证。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 请求指标采全（仅可见范围，合法空结果也为0） |
| 2 | 参数/配置/schema/缓存并发锁错误 |
| 3 | 数据或相似检测不完整、超等待/资源预算 |
| 4 | 认证、权限、SSO或安全存储预检失败 |
| 5 | 依赖、输出或内部错误 |
| 130 | 用户取消；正式报表不发布 |

排障：先 `doctor --offline` → 检查账号/分支/排除规则 → 在线 `doctor` 看权限/SSO → 查 `.partial.manifest.json` → 查看限流与等待预算 → `--refresh` 小范围重跑。3001文件不能靠重试解决。请勿在issue中上传令牌或私有报表。

## 开发与测试

```bash
# 已安装项目后，tests使用标准库unittest，不需要pytest
python -m unittest discover -s tests -v
github-pr-stats doctor --offline
python -m pip wheel --no-deps . -w dist
```

测试包含手写真值（F1：新增300、删除16、W=132.00）、1000个固定种子不变量、精确0.90相似边界、32组合/全二元覆盖、严格分页负向契约、虚拟时钟限流、缓存隔离/撤权、Excel注入、输出故障回滚与schema兼容。CI覆盖Python3.11/3.12/3.13 × Windows/Linux；真实网络不参与确定性单测。

实现模块位于 `src/github_pr_stats`：`config`、`github/collect`、`policy/similarity`、`transport/cache/security`、`report`、`cli`。版本化保留 `baihe-v1` 含义，v1结果只追加兼容字段；首版没有既往历史版本。

### 当前边界

- 设计包络200仓、每仓10万历史PR、2万命中PR；单PR20万唯一新增行签名/每仓100万候选对/32MiB响应，超限明确失败，不截断冒充完整。
- 无常驻服务、调度器或HTTP健康端点；`doctor`替代服务健康检查。
- 本地缓存可加速重跑，但首版不提供跨中断的执行检查点恢复；取消后重新分页和重验证，不把历史offset视为快照。
- JSON当前单文件保存去patch文件数值，不进行文件级分片；大范围请拆批。峰值RSS硬预算为1.5GiB，不能保证所有超大输入都在本地处理完成。
- 当前不支持自动扣重、commit作者分摊、跨仓相似、未合入PR、仓库存量SLOC、离线新规则重加权或原工具Python顶部配置导入。
