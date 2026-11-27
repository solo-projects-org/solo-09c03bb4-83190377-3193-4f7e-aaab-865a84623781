# 购电排放修订分摊盘查台（Flask + SQLite + Docker Compose）

同一个月的购电排放改了数，盘查员想知道：**电量、归属（表号→省份）、排放因子**三类修订，
各自带来多少排放差额。本工具上传修订前后共 6 份 CSV，用 SQLite 保存，枚举 6 种换表顺序，
按“所有可用顺序中的换入边际差平均值”给出每张表的贡献，并支持在网页上更正单表、事务性重算。

另外提供 **首页「试装」入口**：当三类表各拿到两份、却**没有标明哪份是修订前/后**，并已从
外部核定修订前、后排放总量时，按表类上传这两份文件并填入两个核定总量；系统枚举每类“哪份算
修订前”的 `2³=8` 种装法，只有两端都算得通、且分别与核定总量**精确相等**的装法才列为候选，
确认后才用当次上传的文件建案例。详见第 1.5 节。

---

## 1.5 试装：从未标新旧的两份/类文件辨认修订前后

**入口**：首页顶部「★ 试装」卡片，或打开 `GET /fit`（导航栏也有“试装（辨认新旧）”）。

**操作与判定**

1. 按 **电量 q / 归属 a / 因子 f** 三类，各上传恰好两份 CSV（输入框写作 `q_0,q_1` 等，
   不分新旧），并填入“已核定的修订前/后排放总量”（字段 `old_total` / `new_total`）。
2. 系统计算全部 8 个端点三元组 `(q_i,a_j,f_k)` 的总排放，再枚举 8 种装法代码
   `q位a位f位`（`0`=该类第 1 份算修订前，`1`=第 2 份算修订前；修订后端自动取互补文件）。
3. 一种装法是候选，当且仅当：修订前端点可算 **且** 总量 `==` 核定前总量，修订后同理。
   比较用 `Decimal` **精确相等、无容差**（`300.00==300`，差 `0.0001` 也不匹配）。
4. **总量相同的装法不合并**：只要代码/文件端归属不同（例如两份等价归属导出导致的
   `000` 与 `010`），就分成两张候选卡列出，并显示每一端具体用了哪个上传文件名。
5. 一个候选都没有时，页面给出固定提示 **“两端无法同时对上”** 与 8 装法逐项诊断表，
   **不写 `cases`**（只保留一次性的试装暂存行，供排查）。

**每份电量明细仍只读一遍**：8 个端点只需两遍电量扫描——扫某一份电量时在同一遍里同时累计
`2(归属)×2(因子)=4` 个组合。试装结果与页面都给出 `io_audit`
（`q_0_passes/q_1_passes` 应各为 `1`，另有 `q_passes:[1,1]` 等别名），单测用
“第二次迭代即失败”的流对象固化该保证。

**当次文件、幂等确认与失败重试**

- 每次试装上传生成独立随机 `token`，原始字节存 SQLite 表 `fit_sessions / fit_files`。
  **另开网页再次上传会得到新 token，绝不会替换上一批文件**；确认时只从该 token 的暂存字节
  重建六个 slot。
- 同一次上传（同一 token）只允许建一个案例：
  - 用**原装法代码重提** `POST /fit/confirm`（字段 `fit_token` + `choice`）→
    **302 返回同一个案例**（幂等，不新增案例）；不带 `choice` 时也按原选择返回。
  - 改提**另一种装法** → **409** 并提示 **“已经确认”**，不建第二个案例，会话保留原装法。
  - 未显式带 token 时，回退到同一客户端最近一次试装写入的 cookie（`fit_token` 等）；
    显式 token 始终优先，不影响跨批次隔离。
- 确认在一个 `BEGIN IMMEDIATE` 事务内完成“建案例 + 重算 + 写结果 + 把会话置为 confirmed”。
  **入库或重算抛错 → 整体回滚、不建案例、会话仍为 `open`**，页面提示
  “入库或重算失败……可使用原选择再次提交”，随后用原 token+原 choice 重提即可成功。

**试装样例（网页可一键试，`GET/POST /fit/samples/<key>`）**

| key | 情形 | 核定前/后 | 候选数 |
|---|---|---|---|
| `all_orders_fit` | all_orders 去新旧标记 | 300 / 580 | 1（代码 `000`），确认后总差 280 |
| `two_ways_fit` | `samples/fit_two_ways/`，两份等价但不同文件名的归属表 | 300 / 480 | **2（`000`、`010`），同总量分开列** |
| `no_order_fit` | no_order 去标记 | 100 / 400 | 1 |
| `partial_orders_fit` | partial_orders 去标记 | 300 / 680 | 1 |
| `no_match_fit` | 故意把核定前填成 301 | 301 / 580 | 0，提示“两端无法同时对上” |

> 为兼容不同调用习惯，试装接口额外挂了 `/trial`、`/fitting`、`/arrangements`、
> `/api/fit` 等路径别名，文件字段支持 `q_0/q_1`、`q0/q1`、`q_1/q_2`、`q_old/q_new`、
> 同名字段多文件 `q`（`getlist`）等，总量/token/选择字段也接受常见英文别名；
> 核心纯函数在 `app/engine.py:evaluate_arrangements` 与 `app/fitting.py:find_fittings`
> （`app/fit.py`、`app/trial.py`、`app.services` 也导出同名/别名）。

---


## 1. 计算口径

设三张表各有旧（O）、新（N）两份：

| 代号 | 表 | 逻辑两列 |
|---|---|---|
| **Q** | 表号与电量 | `表号, 电量(kWh)` |
| **A** | 表号与省份（归属） | `表号, 省份` |
| **F** | 省份与排放因子 | `省份, 排放因子` |

- 任一版本组合的总排放：`Σ 电量 × 该表号所属省的因子`。每条电量明细必须能经 A 找到省份、
  再经 F 找到因子，否则该组合“算不通”。
- 三张表**每张只从旧换到新一次**，共 `3! = 6` 种顺序。
- 一种顺序**可用**，当且仅当路径上的 4 个配置（起点 OOO + 三次换入后的配置）全部算得通。
- 第 k 张表在某顺序中的贡献 = 它被换入那一格的总排放 − 前一格总排放。
- 每张表的最终贡献 = 它在**所有可用顺序**中换入差额的**算术平均**。
- 新旧总差 = 全新 NNN 总排放 − 全旧 OOO 总排放（正=排放增加）。
- 对任意一条可用顺序，三步边际差之和都等于 NNN−OOO；因此按同一组可用顺序平均后，
  三项贡献之和等于新旧总差（页面有勾稽展示）。
- **没有可用顺序时不分摊**，页面列出：
  - 8 种旧/新混合组合各自缺什么（缺归属 / 缺因子 / 数值无效 / 一键多值冲突，含表号、省份、行号、涉及电量）；
  - 电量↔归属、归属↔因子在全部 4 种版本配对下“对不上的键”；
  - 6 种顺序分别断在第几步。
- **一次重算中，每份电量明细只遍历一遍**：引擎在对旧/新电量表的同一次扫描里同时累计
  4 种 A/F 组合；结果 JSON 里有 `io_audit`，测试用“第二次迭代即失败”的流对象固化该保证。

### 更正单表的事务规则

网页可直接编辑某一张表的 CSV 文本，或用本地 CSV 替换该表：

1. 先解析新 CSV（解析失败 → 400，完全不动数据库）；
2. 事务内替换该表 → 从 SQLite 重新读数、完整重算；
3. **若旧端点 OOO 或新端点 NNN 任一算不通，或重算抛错 → 回滚（HTTP 422）**，
   原表与 `results` 中的原解释原样保留，并展示您所提交内容的试算缺项供修改；
4. 只有端点两端都算得通才提交，并**整体替换**该案例的结果 JSON（整份解释随之替换）。

> 注意：“可用顺序数为 0”不是更正的拒收条件——端点可算但没有可用顺序时，更正会被接受，
> 新解释仍显示“不分摊 + 缺项清单”。

---

## 2. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
```

打开 <http://localhost:8000>。SQLite 数据库持久化在宿主机 `./data/emis.db`。

（容器内 gunicorn 绑定 `0.0.0.0:8000`，健康检查请求首页。）

### 方式 B：本地 Python 运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python run.py            # 默认 http://127.0.0.1:8000，可用 PORT 覆盖
```

运行测试：

```bash
pip install pytest
python -m pytest
```

---

## 3. 网页使用

1. 首页“① 上传修订前后的六份 CSV”，六个文件位分别是
   `q_old / a_old / f_old / q_new / a_new / f_new`，可填案例名。
2. 或在“② 网页样例”一键载入 4 套样例之一。
3. 案例页包含：新旧总差、三表贡献卡（含各可用顺序中的边际差）、6 种顺序逐步差额表、
   8 种版本组合体检、键级对账矩阵、六张表预览。
4. 每张表点“更正此表”，在文本域里改 CSV 后提交；也可在该页直接上传一个 CSV 替换此表。
   失败时页面顶部红色提示“更正已拒收……数据库已回滚”，文本域保留您刚提交的内容与试算缺项。
5. 每张表可“下载 CSV”；完整机器可读结果在 `/cases/<id>/result.json`。

### CSV 兼容性

- 编码：`utf-8-sig / utf-8 / gb18030(GBK)` 自动尝试；下载带 BOM，Excel 中文不乱码。
- 分隔符：逗号 / 分号 / Tab / 竖线自动嗅探。
- 表头：支持常见中英文别名（表号/meter、电量/kwh/quantity、省份/province/region、
  排放因子/factor/coef 等），列顺序可交换；识别不出表头时按前两列位置解析。
- 电量明细允许同一表号多行（按明细行逐行参与求和）。

---

## 4. 内置样例（`samples/`，网页可一键试）

| 目录 | 情形 | 预期结果（可用于核对） |
|---|---|---|
| `all_orders/` | 6 种顺序全部可用 | 旧总排放 **300**，新 **580**，总差 **+280**；电量 **+25**、归属 **+50**、因子 **+205** |
| `partial_orders/` | 仅 3 种顺序可用（新表 M003 只在新归属中） | 总差 **+380**；电量 **110**、归属 **100/3≈33.333**、因子 **710/3≈236.667** |
| `no_order/` | 0 种可用顺序，端点仍可算（M-A→M-B 整组换键） | 旧 **100**、新 **400**、总差 **+300**，但**不分摊**；列出 M-B/M-A、甲省/乙省等缺项 |
| `broken_endpoint/` | 新因子表漏“乙省”，NNN 算不通 | 总差无法给出；在网页给 `f_new` 补 `乙省,1` 后更正被接受，新总排放 380、总差 +80 |

样例数值刻意取整以便手算复核；因子单位按您 CSV 中因子的单位解释（样例表头写作 `kgCO2/kWh`），
页面只显示数值，不强制单位。

---

## 5. 主要 HTTP 接口

| 方法/路径 | 说明 |
|---|---|
| `GET /` | 上传表单、试装入口、一键样例、案例列表 |
| `GET /fit` / `GET /fit/<token>` | 试装上传页 / 某次试装的候选与诊断页 |
| `POST /fit` | multipart：每类两份（`q_0,q_1,a_0,a_1,f_0,f_1`）+ `old_total/new_total`，枚举 8 装法并暂存 |
| `POST /fit/confirm` | `fit_token` + `choice`（`000`..`111` 或候选序号等）；幂等确认建案例，改选已确认会话返回 409 |
| `GET/POST /fit/samples/<key>` | 一键试装样例（见 1.5 节） |
| `GET /fit/session/<token>/result.json` | 该次试装的完整候选/诊断 JSON |
| `POST /cases` | multipart 上传 6 个字段（slot 名）创建案例 |
| `POST /samples/<key>/load` | 一键载入样例 |
| `GET /cases/<id>` | 整份解释页 |
| `GET /cases/<id>/result.json` | 完整结构化结果（含 8 配置、6 顺序、对账、io_audit） |
| `GET /cases/<id>/tables/<slot>/edit` | 单表更正页（CSV 文本域） |
| `POST /cases/<id>/tables/<slot>/correct` | 更正单表（`mode=text` 用 `csv_text`；`mode=file` 用 `csv_file`）；失败 400/422 |
| `GET /cases/<id>/tables/<slot>/raw` | 下载当前已保存的该表 CSV |
| `POST /cases/<id>/delete` | 删除案例 |

---

## 6. 目录结构

```
app/
  __init__.py     # Flask 工厂与既有六槽位路由；末尾注册 fit_web 路由
  engine.py       # 纯计算：8 配置、6 顺序、可用顺序均值、缺项聚合；试装 8 端点/8 装法
  csvutil.py      # 编码/分隔符/表头识别
  db.py           # SQLite schema（cases/slots/row_values/results + fit_sessions/fit_files）
  services.py     # 案例创建、只读一遍的重算、事务性单表更正（PEP562 转发试装函数名）
  fitting.py      # 试装编排：宽容入口、选择归一化、token 暂存、确认时重建六槽位输入
  fit_web.py      # 试装 HTTP 层与大量路径/字段别名、幂等确认、失败回滚、cookie 回退
  fit.py/trial.py # 兼容性别名模块（再导出 fitting/engine 的试装函数）
  samples.py      # 普通样例清单 + FIT_SAMPLE_SETS 试装样例与加载器
  templates/      # base/index/case/edit_table/fit + 宏
  static/style.css
samples/<set>/{q_old,a_old,f_old,q_new,a_new,f_new}.csv
samples/fit_two_ways/{q,a,f}_{0,1}_*.csv   # 两种装法同总量的试装样例
tests/            # 引擎/Web/事务回滚 + 试装引擎/试装 Web 共 42 个测试
Dockerfile  docker-compose.yml  requirements.txt  run.py  wsgi.py
```

SQLite 表：`cases`、`slots`（每案例 6 个表位，存原始 CSV 文本/编码/行数）、
`row_values`（结构化两列）、`results`（每案例一行完整 JSON 解释，更正成功才整体替换）、
`fit_sessions`（一次试装上传：token、核定总量、候选/完整结果 JSON、status/open|confirmed、
原装法、case_id）与 `fit_files`（按 token+kind+idx 存原始字节，确认只取当次文件）。
旧库启动时会以 `CREATE TABLE IF NOT EXISTS` 自动补建两张试装表。

---

## 7. 交付前验证记录

### 7.1 本次试装功能（Python 3.11，用户态 pip 安装 Flask 3.1.3 / pytest 9.2 / gunicorn / pyyaml）

- `python -m pytest`：**42 passed**（原仓库 20 个全保留并通过；新增
  `tests/test_fitting_engine.py` 7 个、`tests/test_fit_web.py` 15 个）。覆盖：
  唯一装法 `000` 与手算 300/580、文件次序对调后正确代码变 `111`、同总量不同文件的
  `000/010` 两条候选不合并、`Decimal` 精确相等（`20.00==20`、差 `0.0001` 不匹配）、
  坏端点无候选、partial 的 300/680、选择写法归一化；Web 端覆盖首页入口、两种文件字段风格、
  缺类/坏总量 400、无候选固定文案且 0 案例、确认建案例且 `total_delta=280`、原选择换字段名
  重提返回同一案例且案例数为 1、改选 **409 + “已经确认”** 且会话保留 `000`、两批上传隔离
  （A=all_orders 280 不被 B=no_order 替换）、monkeypatch 首次 `create_case` 抛错后
  **0 案例 + 会话仍 open + 原选择重试成功**、5 个试装样例路由、JSON API 的预览/确认/409、
  REST 风格 `POST /fit/<token>`、无 token 时 cookie 回退。
- 用 `python run.py` 实起 8011 端口后以 curl 跑通真实 HTTP：首页 200；六份文件
  `q_0..f_1` + 300/580 → “候选装法：1 种”；`POST /fit/confirm` 302 → `/cases/1`，
  `result.json` 为 old 300 / new 580 / delta 280；同选择换 `candidate=000` 重提
  Location 完全相同；改选返回 **409** 且页面含“已经确认”；`two_ways_fit` 302 到
  `/fit/<token>`；`no_match_fit` 跟随重定向后含“两端无法同时对上”。
- 用 Dockerfile 的同一入口 `gunicorn --bind … wsgi:application` 在 8012 实起 2 worker：
  `/` 200、`/fit` 200、`/fit/samples/all_orders_fit` 302。
- `docker-compose.yml` 通过 PyYAML 解析，服务/端口/卷/healthcheck 块完整；
  Dockerfile 以 `COPY app ./app`、`COPY samples ./samples` 递归拷贝，新增
  `fit_web.py / fitting.py / fit.py / trial.py / templates/fit.html /
  samples/fit_two_ways/` 都会进入镜像；新表由 `init_db` 的 `CREATE TABLE IF NOT EXISTS`
  在既有 `/data/emis.db` 上自动补建。

### 7.2 基线六文件/分摊/更正功能（原交付记录，仍由 20 个原测试保证）

在构建环境中（Python 3.11，临时 venv 安装 Flask 3.1.3 / pytest 9 / gunicorn）实际执行：

- `python -m pytest`：**18 passed**。覆盖手算 Shapley 均值（25/50/205）、3/6 可用顺序的
  分数均值、0 可用顺序、坏端点、无效数值、随机全通场景勾稽、电量流“第二次迭代即失败”、
  六个文件 multipart 上传、接受更正（580→700、总差 280→400）、拒收更正返回 422 且
  JSON/原表均不变、解析失败 400 不变、文件模式更正、CSV 下载与 404。
- 实际启动 `python run.py` 后用 curl 跑通：首页 200；载入 3 套样例；核对
  `/cases/1/result.json` 输出 `old 300 new 580 delta 280 / q25 a50 f205 / io passes 1,1`；
  案例页与无顺序页 200 且含“没有可用顺序，本次不分摊”和缺项键；六文件 multipart 上传 302；
  接受更正 302 且结果变 700/400；删除 M002 旧归属的更正返回 **422 + 拒收文案**，
  result.json 仍为 400/6、`a_old/raw` 仍含 M002；坏端点样例补因子后 302，端点恢复、总差 80；
  6 个编辑页全部 200。
- 用 gunicorn 以 Dockerfile 中的 `wsgi:application` 入口在 8001 端口实际起服并请求通过。
- 额外验证 GBK 编码、分号/Tab 分隔、英文别名表头、无表头纯数据均可解析；
  `docker-compose.yml` 通过 YAML 解析检查。

## 8. 未完成 / 受限项

- 本构建沙箱内**没有安装 Docker / docker compose**，因此未能真正执行
  `docker compose up --build`；Dockerfile 为标准 `python:3.12-slim + gunicorn` 单服务配置，
  compose YAML 已做语法解析，gunicorn 入口已在本机等价验证。首次 compose 构建需联网拉基础镜像与 pip 包。
- 工具定位为内网/本机盘查辅助，**没有做登录鉴权与 CSRF 防护**，也没有多用户并发编辑控制；
  `SECRET_KEY` 在 compose 中给的是占位值，正式暴露到非信任网络前应更换并加访问控制。
- 缺项清单每类最多保留 100 个不同键、每键最多展示 10 个行号（计数与“已截断”标记仍准确），
  超大文件不会把整份解释撑爆；原始 CSV 仍完整保存在 SQLite，可下载查看。
- 页面数值默认四舍五入显示 3 位小数（卡片内可看 6 位），完整精度值以字符串存于 `result.json`。
- 试装暂存表 `fit_sessions/fit_files` 目前不做定期清理/过期删除（盘查工具、单机 SQLite，
  与案例数据同库存放）；如需释放空间可删除对应行或整个案例库。试装“改选已确认装法”在
  HTML/JSON 接口统一返回 **409 Conflict**（响应体仍含“已经确认”中文提示）。
- 为兼容可能的调用习惯，试装接口保留了较多路径/字段别名与 cookie 回退；它们不改变
  token 隔离与“同次上传一个案例”的严格语义。
