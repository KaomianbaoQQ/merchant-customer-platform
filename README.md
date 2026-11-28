# 测试商城 · 客服 / 售后 / 物流

> **这个项目还在测试完善阶段。**
>
> - **核心是 Dify 工作流**：`客服/商品咨询.yml`、`售后/售后客服.yml`、`售后/订单定位.yml` 这三套流程  
>   （知识库检索 → 订单定位 → 转人工判定）才是我想做的东西，也是我最希望有人来试的部分。
> - **前端业务代码是 AI 辅助生成的**，界面细节与工程规范都还没打磨，部分场景下也缺少验证。
> - 所以：**目前不具备实际应用条件**。鉴权、支付、并发、异常兜底都很简陋，数据也不保证安全。
>
> **欢迎大佬们来测试，我会尽力修改bug**

前端 + Flask 后端，客服与售后接入本地 Dify 工作流。代码按业务分门别类放在各自文件夹中，  
所有功能都封装在对应模块里，**入口 `main.py` 只负责调用，不含其它函数**。

【我是在mac上跑的，目前还没有做出windows适配，逐渐完善中】

## 一、启动

### 一键启动（推荐）

| 双击                | 做什么                                                          |
| ----------------- | ------------------------------------------------------------ |
| `一键启动全部.command`  | **全部**：Dify（Docker）+ MongoDB + 后端 + 集群 + 公网隧道，再打开顾客商城 / 商家后台 / 平台管理三个页面 |
| `启动.command`      | 只启动后端并打开统一入口页（不想开 Docker 时用）                                 |
| `工具/公网访问.command` | 单独把顾客商城发布到公网（常驻，关窗口不断）                                      |

「一键启动全部.command」做的事：Docker 没开就先拉起来 → 在 `~/dify/docker` 跑  
`docker compose up -d` → 等 Dify 响应 → 后端 8000 没在跑就启动 → 集群（种子 + 本机 Worker）
没在跑就拉起 → 开启公网隧道并打印对外地址 → 打开三个页面。  
Dify 装在别处时先 `export DIFY_DIR=/你的/dify/docker`。

### 手动启动

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Web 后端（会自动建表 / 补字段）
.venv/bin/python main.py
# 浏览器打开 http://127.0.0.1:8000

# 售后模块命令行对话
.venv/bin/python main.py --cli
```

> 直接双击 `前端/客户前端.html`（file://）也能用，前端会自动请求 `http://127.0.0.1:8000`。

### 三端演示账号

三个端的账号密码都是 **`admin` / `12345`**，打开页面直接登录即可：

| 端      | 入口                          | 账号      | 密码      |
| ------ | --------------------------- | ------- | ------- |
| 顾客商城   | `http://127.0.0.1:8000/`    | `admin` | `12345` |
| 商户后台   | `http://127.0.0.1:8000/merchant` | `admin` | `12345` |
| 平台管理   | `http://127.0.0.1:8000/platform` | `admin` | `12345` |

- 顾客与商户的账号存在 MySQL（`cs.user` / `cs.merchant`），平台账号存在 `售后/admin.json`；
- **跑过「清空数据」之后顾客、商户账号会被清掉**（平台账号保留），执行下面这条即可补回：

```bash
.venv/bin/python 工具/创建演示账号.py          # 缺哪个建哪个，已存在就跳过
.venv/bin/python 工具/创建演示账号.py --reset  # 密码被改乱了，强制重置回 12345
```

- 也可以自己在页面上注册：顾客点右上角 👤 → 注册（需邮箱验证码）；商户在 `/merchant` 点「注册」。
  注意注册密码要求 **至少 6 位**，所以 `12345` 只能由上面的脚本写入，不能手工注册。

### 公网访问（让不同网络的人打开顾客商城）

```bash
.venv/bin/python 工具/公网服务.py start     # 开启并打印对外地址（已在跑就直接打印）
.venv/bin/python 工具/公网服务.py status    # 地址 / 通道 / 守护进程 / 后端
.venv/bin/python 工具/公网服务.py stop      # 关闭公网访问
```

- **常驻守护**：`工具/公网服务.py` 把隧道做成后台服务，关掉终端不断、掉线自动重连，
  后端挂了约 30 秒内自动拉起；地址与状态在 `公网状态.json`，日志在 `公网日志.txt`。
- **三个入口**：`一键启动全部.command`（启动完自动开启并打印地址）、
  `工具/公网访问.command`（旧入口，双击即开）、平台管理 →「公网访问」（看地址 / 复制 / 开关 / 看日志）。
- 访问路径：`公网 → Cloudflare 隧道 → 本机 8000`。**Dify（80）、MySQL（3306）、MongoDB（27017）不对外**；
  接口在同源下自动走隧道域名，前端无需改代码。
- 安全边界：`后端/public_access.py` 只放行顾客商城；`/merchant`、`/platform`、`/api/merchant/*`、
  `/api/platform/*` 从公网访问一律 403，本机 `127.0.0.1` 不受限（局域网其它设备按“外部”处理）。
  详细清单见 [公网部署说明.md](公网部署说明.md)。
- 游客可以直接浏览商品（`access.public_read_paths = ["/api/products"]`），下单 / 订单 / 售后仍需登录。
- 快速隧道的地址每次重启都会变；要固定域名用 Tailscale Funnel 或 Cloudflare 命名隧道，
  步骤见 [公网部署说明.md](公网部署说明.md) 第三节。

### 全站准入控制（默认开启）

后端在 `后端/access_control.py` 统一拦截所有 `/api/*` 请求，不改动各业务路由：

1. **强制登录**：除登录 / 注册 / 验证码 / 密码找回 / 健康检查 / 行政区划外，所有业务接口必须带有效令牌；页面与静态资源照常可打开（否则无法登录）。
2. **角色权限**：`/api/platform/*` 仅平台管理员、`/api/merchant/*` 仅已审核商户、其余业务接口仅顾客 / 管理员；旧式「只报 id + name 就认人」已默认关闭。
3. **次数限制**：通用 120 次/分钟；客服类 `consult / chat / after-sales` 另加 30 次/天；登录 10 次/分钟/IP；注册与验证码 5 次/小时/IP。超限返回 429。
4. **全量留痕**：所有 `/api/*` 请求（含被拒绝的）写入 MySQL `cs.audit_log`，密码 / 令牌 / 验证码自动打码；平台管理 →「操作留痕」可查。

**商户注册审核**：新注册商户为 `pending`，不能登录；平台管理 →「商户审核」点「通过」后才可用，「驳回」会同时清空其登录令牌。升级前已有的商户账号自动视为已通过，不会被锁死。

配置在 `config.json` 的 `access` 段；`enabled: false` 可一键停用强制策略，想让游客仅浏览商品可把 `public_read_paths` 设为 `["/api/products"]`。**改动配置或代码后需重启后端才生效。**

## 二、目录结构

```
模块/
├── main.py                  唯一入口：只调用 run_server() / run_cli()
├── 一键启动全部.command     双击 = Dify(Docker) + 后端 + 三个页面
├── 启动.command             双击 = 只启动后端 + 打开统一入口页
├── config.example.json      配置模板（复制成 config.json 后填写，config.json 不进版本库）
├── requirements.txt
├── README.md
├── Dify接入指南.md          三个工作流怎么导入、绑知识库、发应用拿 Key、填配置
│
├── 前端/                    三个前端（全部放在一起，由同一个后端提供页面）
│   ├── 入口.html            统一入口导航（顾客 / 商家 / 平台）
│   ├── 客户前端.html        商城前端（商品、购物袋、售前 / 售后客服、物流）
│   ├── 商户界面.html        商户后台（登录注册 / 商品 / 订单 / 顾客消息 / 售后）
│   ├── 平台界面.html        平台管理（仲裁 / 商家管控 / 商品 / 对话 / 评价 / 集群数据）
│   └── i18n/                中英文词条与切换内核（core.js + 各页面词条）
│
├── 商品咨询/                商品资料落盘目录（运行期由后端按上架商品自动写入，初始为空）
│
├── 公共/
│   ├── db_config.py         数据库连接配置（MySQL + MongoDB，各模块共用）
│   ├── store.py             共享存储：商品 / 图片（聊天记录已转发到 chat_store）
│   ├── chat_store.py        聊天记录（NoSQL）：售前会话 + 售后对话都存 MongoDB
│   ├── behavior.py          用户行为埋点（NoSQL）：浏览 / 加购 / 下单，供智能分析
│   ├── knowledge.py         商品资料落盘 + 同步 Dify 知识库（含商家元数据）
│   ├── accounts.py          cs.merchant 商户账号（注册 / 登录 / token）
│   └── platform_state.py    平台管控状态（商家停用 / 禁言、商品下架、罚款）
│
├── 智能分析/                用户画像 + 购买可能性（轻量可解释算法）
│   ├── 用户画像.py          RFM 分层 + 行为统计 + 品类偏好 → 用户画像
│   ├── 购买预测.py          顾客 × 商品 购买概率评分（每个分数都带中文依据）
│   └── LSTM购买序列.py      参考「GitHub LSTM算法」的序列模型脚本（数据够时可跑）
│
├── 商户界面/                商户后台数据目录（页面已移至 前端/商户界面.html）
│   ├── 后端服务 server.py        启动器（实际启动主后端 Flask）
│   ├── products.json             商品数据（与客户前端共享）
│   └── chat.json / images/       旧会话文件（历史数据，已迁到 MongoDB）与上传图片
│
├── 物流/                    物流模块
│   ├── waybill.py           退换货单号生成 / 送达计时（订单运单号由商家填写）
│   ├── status.py            物流状态动态计算（按时间段匹配）
│   └── repository.py        cs.logistics 表 + cs.order 物流字段读写
│
├── 客服/                    在线客服（商品咨询）
│   └── workflow.py          商品咨询 Dify 工作流调用
│
├── 售后/                    售后模块
│   ├── config.py            读取 admin.json
│   ├── auth.py              权限校验（管理员判定 / 订单归属）
│   ├── user.py              cs.user     登录校验
│   ├── order.py             cs.order    增删改查 / 下单 / 操作日志
│   ├── address.py           cs.address_book 地址簿（保存 / 复用 / 增删改 / 默认地址）
│   ├── chat.py              对话记录读写（已迁 MongoDB，见 公共/chat_store.py）
│   ├── workflow.py          售后 Dify 工作流调用
│   ├── service.py           售后主流程的 Web 封装
│   ├── session_state.py     售后会话临时状态（待选订单 / 是否已转人工）
│   ├── returns.py           退换货流程（校验物流 / 新运单 / 我已发出 / 换货重新发货）
│   ├── cli.py               命令行对话流程 run_cli()
│   ├── admin.json           管理员账号
│   └── 客服.yml             售后工作流导出备份
│
├── 后端/                    Flask HTTP 层
│   ├── app.py               应用工厂 / 启动 / CORS
│   ├── common.py            请求用户解析
│   ├── public_access.py     公网访问限制（外网只放行顾客商城）
│   └── routes/              各接口蓝图
│       ├── pages.py         页面 + 图片（含 /merchant 商户页）
│       ├── health.py        健康检查
│       ├── auth.py          客户登录 / 注册
│       ├── consult.py       在线客服
│       ├── after_sales.py   售后客服
│       ├── orders.py        下单结算 + 我的订单
│       ├── addresses.py     地址簿（增删改查 + 默认地址）
│       ├── returns.py       退换货
│       ├── logistics.py     物流查询
│       ├── products.py      客户侧商品接口
│       ├── chat.py          顾客 ↔ 商家留言
│       └── merchant.py      商户后台接口（账号 / 商品 / 会话）
│
└── 工具/
    ├── set_time_config.py   修改默认物流等待秒数
    ├── test_waybill.py      运单号生成测试
    ├── 迁移聊天记录到Mongo.py  一次性把 chat.json + cs.chat_log 历史数据导入 MongoDB
    ├── 清空数据.py           一键清空全部业务数据（保留行政区划），默认只预览
    ├── 创建演示账号.py       补回三端 admin / 12345 演示账号（--reset 重置密码）
    ├── 初始化配置.py         交互式填写 config.json（数据库 / Dify / 快递 / 邮箱密钥）
    ├── 精简注释.py           批量去掉代码里的分节横幅与长篇注释
    ├── 仿真压测.py           模拟上千用户的注册/下单/退款/客服 + 商家上架（产出落 结果/）
    ├── 公网访问.command       Cloudflare 隧道（只发布 8000 端口 / 顾客商城）
    └── 全国行政区划数据.xlsx 省 / 市 / 区数据源
```

### 界面中英文切换（`前端/i18n/`）

三个页面右上角都有一个 `EN / 中文` 小按钮，点一下整页换语言，选择记在 `localStorage`。

- `i18n/core.js`：切换内核。遍历页面文本节点与 `placeholder / title / aria-label / alt` 属性，  
  按词条替换；动态渲染出来的内容用 `MutationObserver` 追着翻译，`alert / confirm / prompt`  
  的文案也一并处理。切回中文时按记录还原原文，不做反向翻译。
- `i18n/customer.js`、`merchant.js`、`platform.js`、`entry.js`：各页面词条，格式 `{"中文原文": "English"}`，  
  键里带 `${x}` 的是占位符（例如 `已带出「${x}」的地址`），按正则匹配变量部分。
- 想补词条：在对应文件里加一行即可，不用改页面代码；页面里不想被翻译的节点加 `data-no-i18n`。
- 打开时想直接进英文：`http://127.0.0.1:8000/?lang=en`（或 `?lang=zh`）。
- 调试：控制台执行 `KB_I18N.missing()`，会列出当前页面还没翻译的中文，方便照着补。

## 三、Dify 工作流

> **从没碰过 Dify 的话，先看 [`Dify接入指南.md`](Dify接入指南.md)** —— 里面有逐步的截图级操作路径：
> 怎么导入三个 yml、导入后的黄色警告怎么处理、知识库怎么建和怎么重新绑定、
> 每个应用怎么拿 Key、填哪个字段、怎么用 curl 先验证工作流再开页面。

密钥**不写在代码里**，全部来自 `config.json` 的 `dify.workflows` 段（首次配置运行  
`python 工具/初始化配置.py` 按提示填写；`config.json` 已在 `.gitignore` 中）。

| 用途         | 配置项                                     | 工作流地址                                                                           |
| ---------- | --------------------------------------- | ------------------------------------------------------------------------------- |
| 在线客服（商品咨询） | `dify.workflows.consult.api_key`        | 网页 `http://localhost/workflow/<工作流ID>`，实际调用 `http://localhost/v1/workflows/run` |
| 售后客服       | `dify.workflows.after_sales.api_key`    | `http://localhost/v1/workflows/run`                                             |
| 订单定位       | `dify.workflows.order_locate.api_key`   | `http://localhost/v1/workflows/run`                                             |
| 知识库（建库/检索） | `dify_knowledge.api_key` + `dataset_id` | `http://localhost/v1`                                                           |

这些 Key 也支持用环境变量覆盖（`KB_DIFY_CONSULT_KEY` / `KB_DIFY_AFTER_SALES_KEY` /  
`KB_DIFY_ORDER_LOCATE_KEY` / `KB_DIFY_DATASET_KEY`），详见 `公共/app_config.py`。

商品咨询工作流输出 `one`（单品咨询）/ `two`（多品对比）/ `three`（闲聊）/  
`four`（物流查询），后端自动去掉 `thinking` 思考内容。  
进入商品详情页点「咨询这件商品」时，会把当前商品名称、价格、参数，以及  
**该顾客在这件商品上的订单与物流**（`客服/workflow.py · build_product_prompt(orders=...)`）  
一起拼进 `user_input` 上传给 Dify，`four` 分支直接引用这段上下文作答。

### 客服入口（只对接具体商家，无平台公共客服）

- **商品详情页右侧顶部的「联系商家客服」按钮** → 绑定该商品所属商家（`openProductCS`，  
  入口就在商品名上方最显眼的位置，`.detail-cs-btn`）
- **我的订单卡片「联系商家客服」** → 绑定该订单所属商家（`openOrderMerchantCS`）
- 重新打开某商家的售前客服会**显示与该商家的历史聊天记录**（按商家各存一份，顾客可回看，  
  见 `前端/客户前端.html · loadConsultHistory`）
- 顾客问物流时，后端会先按「当前商品 + 当前顾客」确定性作答（`客服/auto_reply_service.py ·
  answer_product_logistics`）；查不到该商品订单时才交给 Dify 的 `four` 分支

### 售前「机器人 ↔ 人工」的切换

| 阶段                                             | 谁在回答                                      |
| ---------------------------------------------- | ----------------------------------------- |
| 默认                                             | **Dify 机器人**自动回答（商品咨询工作流）                 |
| 顾客**连续**说 3 次「人工」（机器人 / 商家回复不打断连续，中间说了别的就重新计数） | 会话标记「待人工」，机器人**暂停**，等商家真人回复（商家 / 平台出现强提醒） |
| 商家在「顾客消息」里回复之后                                 | 本次人工结束，**机器人恢复自动回答**                      |

- 「连续 3 次」判定见 `客服/auto_reply_service.py · count_human_hits`，与售后的  
  `售后/chat.py · count_recent_consecutive` 同一口径；
- 暂停条件是「顾客正在等人工」（`needs_human`），**不是**「商家回复过」——  
  所以顾客退出浏览器再进来、继续提问，仍然有机器人应答，不会被历史消息永久静音；
- `human_handled` 只作为「商家真人回复过」的记录（平台「全部对话」据此标注、前端不再重复提示「已转人工」）。

### 客服按商家隔离（每个商家的客服互不串）

| 层面   | 做法                                                                                                  |
| ---- | --------------------------------------------------------------------------------------------------- |
| 会话   | 会话 key 是「商户 + 顾客」（`公共/chat_store.py · _thread_key`），同一顾客咨询不同商家是两段独立会话                               |
| 后端接口 | 商户后台读 / 回会话时 `merchant_id` **强制取当前登录商家**（`后端/routes/merchant.py`），伪造参数也读不到别人家的会话                    |
| 前端   | 每个商家各存一份本地聊天记录（`consultCache`），切商家不会把上一家的消息带过来                                                      |
| 知识库  | 上传商品时给知识库文档写 `merchant_id / merchant_name` 元数据（`公共/knowledge.py · _doc_set_metadata`），Dify 检索节点按它过滤 |

知识库这一步需要你在 Dify 里配一次：

1. 知识库（dataset `dab2daf8-8937-4048-ae08-faf089ae6fb2`）的元数据里**新建两个字段**：  
   `merchant_id`、`merchant_name`（都选字符串）——当前还没有这两个字段，没建的话后端写入时只会打印告警；
2. 「商品咨询」工作流**开始节点**加两个入参：`merchant_id`、`merchant_name`（文本、可空，后端已经在传）；
3. **检索节点**开「元数据过滤」：`merchant_id 等于 {{#开始.merchant_id#}}`，设为严格匹配；
4. 已有商品重新打标：在商户后台对每个商品点一次「同步知识库」（走 update，正文与元数据都会重写）。

> 若检索节点的元数据过滤不方便配，替代方案是「每个商家一个 dataset」：在 Dify 里各建一个知识库，  
> 把 dataset_id 配进 `config.json`，再改 `knowledge.py` 按店主选库。

### 聊天记录（MongoDB / NoSQL）

售前（顾客 ↔ 商家 / 机器人）与售后的**全部聊天记录都存在 MongoDB**，MySQL 只留订单、售后单等业务数据。

| 集合                     | 内容                                                           |
| ---------------------- | ------------------------------------------------------------ |
| `presale_threads`      | 售前会话：一条会话一个文档，`messages[]` 放消息，另带未读、是否待人工等状态                 |
| `after_sales_messages` | 售后对话：一条消息一个文档（按 `session_id` 分组，MySQL 原自增 id 存在 `legacy_id`） |
| `user_behaviors`       | 用户行为埋点（浏览 / 加购 / 下单），供「智能分析」做画像与购买预测                         |

```bash
# 容器（「一键启动全部.command」会自动拉起）
docker run -d --name testmall-mongo -p 127.0.0.1:27017:27017 \
  -v testmall_mongo_data:/data/db --restart unless-stopped mongo:7

# 历史数据一次性导入（幂等，可重复跑；加 --dry-run 只看条数不写库）
.venv/bin/python 工具/迁移聊天记录到Mongo.py

# 看数据
docker exec testmall-mongo mongosh testmall_chat --eval "db.presale_threads.countDocuments()"
```

- 连接配置在 `公共/db_config.py · MONGO_CONFIG`（不放 config.json，避免被 `工具/set_time_config.py` 整体覆盖）；
- 实现都在 `公共/chat_store.py`；`公共/store.py` 与 `售后/chat.py` 只做同名转发，调用点没改；
- MongoDB 连不上时**只打印告警、不影响下单与客服**（只是聊天记录写不进去）；
- `cs.chat_log` 表与历史数据保留不删，只是不再写入。

### 消息的已读 / 未读

**回执只挂在自己发出的消息上**：A 给 B 发消息，只有 A 的界面能看到 B 有没有读；
B 的界面（顾客、商家，以及平台管理员查看别人会话的监控视图）在收到的消息旁
**不显示**「已读 / 未读」。**点进这个会话就算读过了**（没点进去一直显示未读）。

| 界面 | 只有这些消息带小字 | 判读 |
| --- | --- | --- |
| 顾客的客服面板（售前 `cs-read`） | 顾客自己发的（`role=user`） | `read_merchant` —— 商家是否已读 |
| 顾客的售后面板 | 顾客自己发的（`role=user`） | `read_agent` —— 售后客服是否已读 |
| 商户后台「顾客消息」 | 商家真人发的（`role=merchant`） | `read_user` —— 顾客是否已读 |
| 平台「全部对话」（监控 / 平台客服介入） | 平台客服以商家侧身份发的（`role=merchant`） | `read_user` —— 顾客是否已读 |
| 平台「与商家的沟通」 | 平台管理员发的（`role=user`） | `read_merchant` —— 商家是否已读，抽屉按 5 秒轮询增量刷新 |

机器人自动回答不会冒充「商家真人已看」；顾客消息在商家真人回复前保持「未读」。
> 注：平台管理员在「全部对话」点开会话时，后端仍会按原有逻辑把该会话的顾客消息标为
> 商家侧已读（用于接手转人工会话）。若要求严格区分「管理员旁观」与「商家本人已读」，
> 需再调整 `/api/platform/conversations/thread` 的标记时机。

标记存在 MongoDB 的消息里（售前 `read_user` / `read_merchant`，售后 `read_user` / `read_agent`）：
顾客打开面板（GET `/api/chat`）或刚发完消息（POST `/api/chat`）标 `read_user`；
商家 / 平台打开会话（`/api/merchant/chats/thread`、`/api/platform/conversations/thread`）标 `read_merchant`；
平台与商家会话由 `/api/platform/chats/thread` 标 `read_user`。
从 `chat.json` 迁移进来的历史消息没有这两个字段，读取时按「发送方已读、接收方未读」补齐。

### 商家侧的「及时回复」提醒（售前）

顾客在「联系商家 / 商品咨询」里发的**每一条消息**都会计入 `unread_merchant`，商户后台
「顾客消息」红点、顶部横幅与提示音据此提醒商家及时回复；机器人自动回答**不算商家回复**，
顾客消息在商家真人回复前保持「未读」。会话还会带 `awaiting_reply`：即使商家点开会话清了
未读，只要没真人回复，横幅仍会提醒。

`客服/auto_reply_service.py · RETURN_INTENT_RE` 命中「退货 / 换货 / 退款 / 换新 …」时，
除给顾客「请走售后客服通道」的固定话术外，还会在会话上写 `return_intent / return_intent_pending /
return_intent_text / return_intent_at`（`公共/chat_store.py · mark_return_intent`）：商户后台会话列表
亮「退换货意向」标签、聊天窗口顶部亮提醒条、横幅提示优先跟进，点击横幅优先跳到这类会话。
已转人工的会话命中退换货意图时**只打标、机器人不插话**。商家真人回复后 `awaiting_reply`
与 `return_intent_pending` 解除，历史意向标签保留。

### 聊天记录查询（商家 / 平台）

两边的对话界面都带**关键词 + 时间范围**的聊天记录查询（数据源就是 MongoDB 里的历史消息）：

| 界面   | 位置                                            | 接口                                                                         |
| ---- | --------------------------------------------- | -------------------------------------------------------------------------- |
| 商户后台 | 「顾客消息」页顶部搜索框 + 时间下拉（全部 / 今天 / 近 7 天 / 近 30 天） | `GET /api/merchant/chats/search?q=&since=&until=` —— **只搜本店会话**（后端按登录商家过滤） |
| 平台后台 | 「全部对话」页顶部同样的搜索框                               | `GET /api/platform/conversations/search?q=&since=&until=` —— 搜全部会话（含售后转人工） |

- 关键词同时匹配**顾客姓名 / 顾客 ID**与**任意一条消息内容**，结果里会显示「命中内容」原文；
- 点结果里的会话即可在右侧 / 抽屉里读**完整对话记录**（仅自己发出的消息带已读 / 未读小字）；
- 商户侧查询时不会被轮询刷新覆盖（`chatSearching` 标记），点「清除」回到正常会话列表。

### 商品评价门槛

评价是**订单完成之后**的事：只有该商品存在一笔属于本人、**已签收**的订单才允许评价  
（`售后/review.py · can_review`，提交时二次校验）。前端行为：

| 情况               | 表单 `#dReviewForm` | 提示                                                                                                                                       |
| ---------------- | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| 有该商品「已签收」订单      | 显示                | `#dReviewOrder` **明示靠哪笔订单**：「可以评价：订单 ORD…（商品 ×N，已签收）」（数据来自接口 `review_order`，由 `售后/review.py · reviewable_order` 给出，与 `can_review` 同一份判断） |
| 没下单 / 还没签收 / 未登录 | 隐藏                | `#dReviewRule` 明说规则：「订单完成后才能评价这件商品：这件商品你还没有「已签收」的订单，确认收货后这里会出现写评价的入口。」                                                                   |

- 评价表单**默认隐藏**（HTML 里就带 `display:none`），只在后端确认可评价时才显示，不会出现「还没买就能写评价」的错觉；
- **同一顾客对同一商品只有一条评价**（`review` 表唯一键 `uq_product_user`），再次提交是**更新**原评价而不是新增；
- 一个商品的多条评价（不同顾客）会**全部展示**，按时间倒序。

### 顾客「个人中心」（地址簿 / 修改密码）

顾客登录后点右上角 👤 进入「个人中心」（`前端/客户前端.html · openAccount`），三块内容：

| 区块    | 能力                                                                                |
| ----- | --------------------------------------------------------------------------------- |
| 账号信息  | 顾客ID / 姓名 / 性别 / 年龄（资料由平台维护）+ 退出登录                                                |
| 我的地址簿 | 读 `cs.address_book`，可**新增 / 编辑 / 删除 / 设为默认**；与下单弹窗共用同一套地址接口与校验规则（`售后/address.py`） |
| 修改密码  | 两种验证方式，见下                                                                         |

**修改密码的两种验证方式**（`售后/user.py · change_password` → `POST /api/change-password`）：

| 方式          | 传参                | 说明                                                                      |
| ----------- | ----------------- | ----------------------------------------------------------------------- |
| 用原密码        | `old_password`    | 校验原密码通过即可改                                                              |
| 忘记原密码，用资料核对 | `sex` / `address` | **账号有哪项资料就校验哪项，没有的跳过**：性别不是「未知」时必须一致；地址簿里有地址时必须命中其中一条；两项资料都没有则拒绝，只能用原密码 |

密码格式沿用注册规则（≥6 位，仅字母和数字，两次输入一致），新密码不能与原密码相同  
（`公共/accounts.py · validate_password`）。

### 一键清空数据（`工具/清空数据.py`）

演示前想回到「空商城」时用：

```bash
.venv/bin/python 工具/清空数据.py          # 只预览将清空的内容，不动数据
.venv/bin/python 工具/清空数据.py --yes    # 真正执行（不可恢复）
```

清空 MySQL 业务表（user / merchant / order / return_order / logistics / review /  
address_book / chat_log / operate_log）、MongoDB 聊天与行为集合、商品（products.json）、  
平台管控状态、知识库映射、商品资料（`商品咨询/*.md`）与商家上传图片；  
**保留** `cs.region`（省市区参考数据，选地址靠它）与 `售后/admin.json`（平台管理员账号）。  
Dify 知识库里的文档不在清理范围内，需要时在 Dify 里手动删。

### 仿真压测（`工具/仿真压测.py`）

模拟上千个顾客 + 多个商家的**完整业务链路**，用来给画像 / 购买预测 / 客服灌数据：

```
商家注册 → 商家上架商品 → 顾客注册 → 存收货地址 → 客服咨询 → 下单 →
申请退款 / 退货（4 条路径）→ 商家处理 → 物流流转 → 结束
```

全部走**真实 HTTP 接口**，所以产出的订单 / 售后 / 聊天记录与真人操作完全一致。

```bash
.venv/bin/python 工具/仿真压测.py                       # 2000 用户 / 并发 24
.venv/bin/python 工具/仿真压测.py --users 50            # 小规模先跑通
.venv/bin/python 工具/仿真压测.py --yes                 # 跳过确认提示
.venv/bin/python 工具/仿真压测.py --dify-rate 0.1       # 10% 客服真调 Dify
.venv/bin/python 工具/仿真压测.py --no-short-delay      # 不改物流等待时间
```

| 参数                           | 默认    | 说明                                                       |
| ---------------------------- | ----- | -------------------------------------------------------- |
| `--users`                    | 2000  | 顾客数量                                                     |
| `--concurrency`              | 24    | 并发线程数（**别超过 60**，MySQL `max_connections` 只有 151）         |
| `--merchants` / `--products` | 2 / 6 | 商家数、每个商家的商品数                                             |
| `--dify-rate`                | 0.03  | 客服**真调 Dify** 的比例，其余直接写 MongoDB 模拟回复                     |
| `--short-delay`              | 1     | 仿真期间把 `config.json` 的 `default_delay` 改成这个秒数（**结束自动还原**） |

**售后四条路径**（按比例随机，保证都覆盖到）：

| 路径       | 流程                                          |
| -------- | ------------------------------------------- |
| 未发货退款    | 提交即完成（无需商家同意）                               |
| 未发货退货    | 同上                                          |
| 已发货退款    | 商家发货 → 申请退款 → 商家多次「推进」直到「已退款」               |
| 已发货退货全链路 | 商家发货 → 物流自动签收 → 申请退货 → 商家同意 → 顾客寄回 → 「退换完成」 |

**产出**（默认 `结果/仿真_时间戳/`）：

| 文件                  | 内容                                                     |
| ------------------- | ------------------------------------------------------ |
| `users/<顾客ID>.json` | 该顾客的**完整操作流水**（每步成功 / 失败 + 耗时）+ **完整对话** + 最终订单 / 售后状态 |
| `users.csv`         | 一行一个顾客的汇总（性别、成功与否、耗时、步骤、失败原因）                          |
| `对话.jsonl`          | 全部对话，一行一条（含真调 Dify 的标记 `source`）                       |
| `summary.json`      | 总汇总：成功率、各步骤通过数、售后结果分布、数据库最终行数                          |
| `失败清单.txt`          | 失败用户与原因（没有失败则不生成）                                      |

> 跑之前请确保：后端在跑、MongoDB 已启动（`一键启动全部.command` 或  
> `docker start testmall-mongo`）。库里已有数据也能再跑（顾客姓名带本次运行的短标识，  
> 不会与上一批账号重名）；想从空库开始先执行 `工具/清空数据.py --yes`。

### IP 查询（`IP检测/`）

在线查询 IP 归属地（主源 ip-api.com，备源 ipinfo.io），内置 10 分钟内存缓存，不走系统代理。

```bash
.venv/bin/python IP检测/查询.py                # 查本机出口公网 IP
.venv/bin/python IP检测/查询.py 8.8.8.8        # 查指定 IP
.venv/bin/python IP检测/查询.py 8.8.8.8 --json # JSON 输出
```

代码中可直接 `from IP检测 import query_ip`；后端已注册 `GET /api/ip?ip=8.8.8.8`（不传 `ip` 则查本机公网 IP），默认需登录，若要对游客开放请在 `config.json` 的 `access.public_read_paths` 中加入 `"/api/ip"`。免费接口有频率限制（约 45 次/分钟），不要用于高频批量查询。

#### IP 风险判定（`IP检测/风控.py`）

已接入 `后端/access_control.py` 的准入钩子，全部 `/api/*` 请求都会判定。判定分三类：

| 类别 | 触发条件 | 处置 |
| ---- | -------- | ---- |
| 来源真实性（硬） | IP 非法、代理头互相矛盾、公网入口伪造私网 IP | 拦截 |
| 人工名单（硬） | 命中 `ip_guard.blacklist` | 拦截 |
| 行为异常（硬） | 登录失败 ≥10 次/10 分钟、注册 ≥20 个/小时、下单 ≥30 笔/分钟、同 IP 关联 ≥20 个账号、枚举 ≥20 个用户订单/分钟 | 拦截 |
| IP 画像（软） | 代理 / VPN、IDC ASN、同账号 5 分钟内跨国 | 默认只记录；`block_proxy=true` 时代理升为拦截 |

**白名单（`127.0.0.0/8`、内网段等）完全放行，仿真压测不受影响。** 外部 IP 查询失败时 fail-open，不阻断正常用户。

`config.json` 的 `ip_guard.mode` 默认是 `"observe"`（只记录命中到 `cs.audit_log.risk_note`，不拦截）。观察几天确认无误杀后改为 `"enforce"` 才会真正拦截；涉及阈值和名单的改动需重启后端生效。

### 分布式订单 POC（`分布式/`）

目标：把下单从「同步写库」改成「Redis 原子预占 + 队列削峰 + 多 Worker 异步落库」，验证秒级 1000–10000 单峰值。原有 `/api/orders` 同步链路保持不变。

队列默认是 **Redis Streams**，与库存、抢占锁、订单状态共用同一个 Redis——不需要 Kafka，少一个端口和一套中间件。仍可通过 `KB_DIST_BACKEND=kafka` 切回 Kafka。

```bash
# 1. 启动 Redis（库存、抢占锁、订单状态、队列全在这里；A 上跑 集群.py seed 会自动拉起）
docker run -d --name kb-redis --restart unless-stopped -p 6379:6379 \
  -v kb-redis-data:/data redis:6-alpine \
  redis-server --appendonly yes --maxmemory 512mb --maxmemory-policy noeviction

# 2. 安装依赖（注意 venv 的 pip 软链可能指向旧路径，推荐用 python -m pip）
.venv/bin/python -m pip install -r requirements.txt

# 3. 启动后端：必须用 Gunicorn 多进程，Flask 开发服务器在 100 并发下只有 ~19 单/秒
.venv/bin/gunicorn --workers 8 --threads 4 --worker-class gthread \
  --bind 127.0.0.1:8000 --timeout 120 --graceful-timeout 30 '后端.app:create_app()'

# 4. 启动 8 个 Worker（另一个终端）
.venv/bin/python -m 分布式.Worker --workers 8
```

需要 Kafka 时：`docker compose up -d`（Redis + Kafka 3.9 KRaft），建 16 分区主题后设 `KB_DIST_BACKEND=kafka`。Kafka 自动建的主题只有 1 个分区，会让 8 个 Worker 里只有 1 个干活：

```bash
docker exec poc-kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 \
  --create --if-not-exists --topic poc.orders --partitions 16 --replication-factor 1
```

压测脚本、资源监控脚本与压测报告只保留在本地，不纳入仓库；需要复测时请向项目维护者索取。

接口：

```text
POST /api/v2/orders/async      # 返回 202 + request_id，需顾客令牌
GET  /api/v2/orders/async/{id} # 查询 queued / processing / done / failed
```

请求体与 `/api/orders` 基本一致，额外可传 `request_id` 或用请求头 `X-Request-Id`；同一 `request_id` 重复提交只返回已有状态，不会重复预占。

配置在 `config.json` 的 `distributed` 段：

| 字段 | 含义 |
| ---- | ---- |
| `enabled` | 总开关 |
| `backend` | 队列实现：`redis`（默认，Redis Streams）或 `kafka` |
| `redis_url` / `kafka_brokers` | 中间件地址，可用 `KB_DIST_REDIS_URL` / `KB_DIST_KAFKA_BROKERS` 覆盖 |
| `topic` / `consumer_group` | 队列名与消费组（两种后端共用字段名） |
| `auto_offset_reset` | 仅 Kafka：新消费组的起始位点，压测时可设 `latest` 避免重放历史消息 |
| `status_ttl` / `reservation_ttl` | 状态与预占过期时间（秒） |
| `catalog_ttl` | 商品目录缓存时间（秒），避免每单抢 `fcntl` 文件锁 |
| `batch_size` / `poll_timeout_ms` | Worker 批量消费参数 |
| `bypass_access_control` | **压测专用**：高频入口跳过 IP 判定、限流与逐请求审计；配置模板默认 `false`，只有本地压测时才在 `config.json` 临时打开 |

**POC 边界**：库存以 Redis 为准（MySQL `cs.sku_stock` 只做初始种子），下单成功后 Worker 调 `create_checkout_orders(..., reservation_id="poc:"+request_id)` 跳过 MySQL 行锁预占。它验证的是削峰与并行落库能力，**不是**淘宝级一致性方案。生产化还需要：MySQL 分库分表、Outbox 事务消息、幂等表持久化、消费者重放与监控告警、网关级限流、异地多活。

**任意机器一条命令加入计算集群**：A 上只运行 `./集群`（第一次可先 `./集群 install` 装进 PATH，之后在任意目录直接敲 `集群`；macOS/Linux 只有 `python3`，没有 `python`；Windows 用 `python 集群.py`）。这一条命令会先把没开的依赖自己打开——Docker Desktop / OrbStack、MySQL、Tailscale，起不来才打印要手工执行的那一条；然后问「一共部署几台电脑」，自动取 Tailscale 地址、构建/重建 Worker 镜像、创建 MySQL 账号、**后台常驻** 8899 种子服务，并给 A 自己也起一个 Worker（A 不再只当报名处）。最后打印其他机器要执行的**那一条命令**，B/C/D 不用装 Python、不用先接收文件，粘进去就行：

```powershell
# Windows：PowerShell 蓝窗口，整段粘贴（探测 + 自愈都在这一段里，不依赖下载）
$h='<A的IP>'; $p=8899; $ok=$false
$probe={ try { $c=New-Object Net.Sockets.TcpClient; $r=$c.ConnectAsync($h,$p).Wait(2500); $c.Close(); $r } catch { $false } }
$ok = & $probe
if (-not $ok) { 打印本机 tailscale status；启动 Tailscale 客户端；每 2 秒重试，最多 30 秒 }
if ($ok) { 下载 /i.ps1 并执行 } else { 打印四条结论，不执行任何文件 }
```
```bash
# macOS / Linux
curl --noproxy '*' -fsSL --connect-timeout 5 http://<A的IP>:8899/i -o /tmp/kb-join.sh && sh /tmp/kb-join.sh
```

Windows 这块的关键是**探测与自愈内联在粘贴的文本里**：早期版本先 `curl` 下载 `/i.ps1` 再执行、自愈写在脚本里，网络断了就下载不到脚本，自愈永远没机会跑，最后还去执行一个不存在的文件（`CommandNotFoundException`）。现在先探测 A，不通就打印本机 `tailscale status`（能直接区分 `Logged out` 与 `offline`）、启动客户端并重试 30 秒，通了才下载，下载失败不再执行任何文件。全 ASCII、不用 `&&`/`||`/三元，兼容 PowerShell 5.1；只提供一种 Windows 写法，避免两种语法被一起粘进去（CMD 黑窗口先输 `powershell`）。

所有机器执行的是**同一条命令**：命令会先按「局域网 → Tailscale」顺序探测 A，用第一个通的地址；`/env` 再按这个来源地址下发对应的 Redis/MySQL 地址，所以不存在「8899 通了、3306 连不上」。**同一个 Wi-Fi 下完全不需要 Tailscale，也不需要登录任何账号**。节点名由 A 按到达顺序自动分配（B、C、D…，同机重跑按来源 IP 复用，不会越加越多），口令随 `/env` 下发，不用填 IP、名字或密码。引导脚本自动完成：识别容器运行时（docker/podman/nerdctl）→ 拉取集群参数并申请节点名 → 下载并加载镜像 → **容器出网自检** → 启动 Worker 容器 → 注册节点 → 打印日志。命令带 `--noproxy`，挂梯子也能用；若梯子 TUN 吞掉容器流量，自检会在启动前发现并自动切换 `--network host`（也可用 `--net host|bridge` 手动指定），两种网络都不通时才报错并打印该改的防火墙/规则。`python3 集群.py doctor --seed <A的IP>` 可分层诊断宿主机与容器到 Redis/MySQL 的连通性。需要容器运行时是硬条件——鸿蒙/iOS/Android 手机平板跑不了容器，不能当计算节点。`python3 集群.py status` 显示「在线 N / 预期 M 台」、每台节点的进程数、累计处理单量和是否掉线（按 120 秒心跳判定，不再只数注册表），`python3 集群.py invite` 可随时重新打印加入命令。完整说明见 `集群使用说明.md`。

停止用 `./集群 down`（同时停掉 A 的 Worker），前台调试用 `./集群 seed`。**加机器不用重装也不用重启**：A 上 `./集群 3`（等价 `--nodes 3`）把预期台数改大，立即生效，再把同一条命令发给 C 即可；改小不会踢掉已在算的机器，要停某台就在那台执行 `集群 stop`。**撤机器**：临时关机直接关即可（未确认消息 60 秒后由其他节点接管；若原节点的抢占锁还没过期，接管方会先跳过、不确认这条消息，等锁过期再补上，不丢单）；永久退役在 A 上 `./集群 forget C`，名字可复用、预期台数自动减 1——只有 A 不能关，状态都在它上面。`status` 会提示「还差 1 台（下一个节点名 C）」，浏览器打开 `http://<A的地址>:8899/` 也有一个只读状态页（节点表、还差几台、下一个节点名、加入命令）。后台机制：各节点 Worker 加入同一消费组分摊订单；订单统一落库到 A 的 MySQL；Worker 用 Redis `SET NX` 抢占锁（`poc:claim:<request_id>`，TTL 300 秒）防止重平衡时重复落库；每 30 秒上报心跳供 status 查询。节点崩溃后未确认的消息 60 秒后由其他节点 `XAUTOCLAIM` 接管。重新粘贴一次加入命令即可让该节点升级到最新镜像：脚本会拿 `/env` 下发的镜像 ID 与本地比对，不一致就重新下载（45MB）并重建容器。手工部署原理见 `分布式/双节点计算部署说明.md`，镜像构建脚本为 `分布式/构建Worker镜像.sh`。注意这只提升计算并发度，MySQL 单点写入仍是吞吐上限。

### 管理员后台看集群数据 / 管集群

平台管理后台（`前端/平台界面.html`，8000 端口）顶部有「集群数据」页，登录后直接看全集群：在线 / 预期节点、每台进程数与最后心跳、队列待确认与各消费者积压、异步请求的 queued/processing/done/failed、**Redis 实时库存与 MySQL 账面库存对照**、订单汇总、集群配置（口令脱敏）。默认 5 秒自动刷新。

页面顶部「集群管理」不再依赖命令行：可以直接**启动 / 停止 / 重启** A 的集群服务、**改预期台数**（等价 `./集群 3`）、**生成加入命令**（Windows / macOS 两段，带复制按钮）、在节点表里**移除**某台（等价 `./集群 forget C`）。按钮只影响 A，不会远程停 B/C/D。读接口 `GET /api/platform/cluster`，写接口 `POST /api/platform/cluster/{start|stop|restart|expect|forget}` 和 `GET /api/platform/cluster/join`（`后端/routes/cluster.py`），都需要管理员令牌；后端不在 A 上时会自动回退到 `集群状态.json` 里记录的 Redis 地址。双击 `一键启动全部.command` 会把后端与集群一起拉起，并在换 Wi-Fi / IP 变化时自动按新地址重建本机 Worker。详见 `集群使用说明.md` 的「管理员后台：集群数据 + 集群管理」。

### 数据库分布：读写分离 + 分表

见 `数据库分布方案.md`。要点：

- **读写分离**：`公共/db_config.py` 提供 `get_read_conn()`，读密集查询（订单列表、统计、日志）走从库，写与强一致读走主库。配置 `KB_DB_READ_HOST` 等环境变量启用；未配置、或从库连接失败时都会自动落回主库（只告警一次），从库机器关机不影响可用性。
- **下单性能修复**：`ensure_tables()` 加 300 秒 TTL 守卫，不再每单跑 DDL。
- **分表**：`工具/订单分区.py` 用 MySQL 原生 KEY(user_id) 分区，表名不变、读写 SQL 零改动。工具支持 `check`/`apply`/`rollback`。
- **主从配置**：`工具/配置主从复制.py` 检查 A 主库状态并生成 B 从库指令。A 的 binlog 已开启。

重要实测：当前压测订单的 `user_id` 全是 `"2"`，分区后全落一片，因此已回滚到未分区状态。分区需真实多用户场景才有意义。真正制约吞吐的是下单链路串行写入，不是存储容量。

### 其他机器只是算力，状态全在 A

B/C/D 是随时可能关机的临时机器，因此**不能持有任何集群状态**：

- Redis（库存预占、抢占锁、订单状态、心跳、消息队列）全部跑在 **A** 上；
- 其他机器只跑 Worker 容器，连 A 的 `6379` 与 `3306`；
- B 关机不影响集群：未处理消息留在 A，60 秒后由其他节点接管，抢占锁与状态判重保证不会重复落库。

这也是把 Kafka 从拓扑里去掉的原因——它原本跑在 B 上，B 一关整个集群（包括 A 的 Worker）就停摆。

迁移旧拓扑（Redis/Kafka 在 B 上）：

```bash
# 1. 停掉所有 Worker，让队列跑空
docker rm -f kb-order-worker
# 2. A 上重建状态存储（会起 kb-redis，开启 AOF）
./集群 seed
# 3. 重新加入节点，Worker 首次启动会从 MySQL 同步库存种子
# 4. B 上的旧中间件可以删掉
docker rm -f poc-redis poc-kafka
```

Redis 用 `noeviction` 而不是 `allkeys-lru`：库存键绝不能被内存策略淘汰。

## 四、智能分析（用户画像 / 商品购买可能性）

用「算法」把顾客与商品数据变成看得懂的结论：**管理员**看全体用户画像与商品购买可能性，  
**商家**看本店相关顾客画像与本店商品购买可能性。参考了  
`/Users/kaomianbao/Downloads/GitHub LSTM算法`（天池「用户购买行为预测」）的思路，  
并按本项目数据量做了取舍（见本节末尾）。

| 界面                   | 位置         | 看到什么                               |
| -------------------- | ---------- | ---------------------------------- |
| 平台后台（`前端/平台界面.html`） | 顶部「智能分析」标签 | 用户画像表 + 「最可能成交的顾客 × 商品」+ 每个商品的潜在买家 |
| 商户后台（`前端/商户界面.html`） | 顶部「顾客洞察」标签 | 本店相关顾客画像 + 本店每个商品的潜在买家（按购买概率排序）    |

### 用户画像（`智能分析/用户画像.py`）

| 维度   | 说明                                                     |
| ---- | ------------------------------------------------------ |
| RFM  | R 最近购买距今天数 / F 订单数 / M 消费金额，各打 **1~5 分**               |
| 客户分层 | 按 RFM 归到「重要价值 / 重要保持 / 重要发展 / 重要挽留 / 一般保持 / 流失预警 / 新客」 |
| 行为统计 | 浏览 / 加购 / 购买次数（来自行为埋点）                                 |
| 品类偏好 | 买得最多的商品与类目（tag）                                        |
| 标签   | 活跃 / 高价值 / 复购达人 / 犹豫未购 / 兴趣浓厚 / 流失风险 / 偏好：xx 类目        |

### 商品购买可能性（`智能分析/购买预测.py`）

给每个「顾客 × 商品」算一个 **0~100% 的购买概率**，并给出中文依据（不是黑盒）：

```
概率 = sigmoid(偏置 + Σ 权重·特征)
特征（均归一化到 0~1）：复购 / 加购 / 浏览 / 类目偏好匹配 / 商品热度 / 商品口碑 / 顾客活跃度
```

权重在 `购买预测.py` 顶部 `WEIGHTS`，可按业务调整；展示时会列成  
「买过这件商品（复购）、加购 2 次、偏好「办公好物」类目、全站热销 …」这样的依据。

### 行为埋点（`公共/behavior.py`）

要算购买概率，除了订单还需要**按顾客记录的行为**。埋点存 MongoDB 集合 `user_behaviors`  
（与聊天记录同一个库，Mongo 连不上时只告警、不影响下单与浏览）：

| 行为            | 触发点        | 写入方式                                                                      |
| ------------- | ---------- | ------------------------------------------------------------------------- |
| `view` 浏览     | 顾客打开商品详情   | `前端/客户前端.html · trackProductView` → `POST /api/products/<id>/view`（带登录身份） |
| `cart` 加购     | 顾客点「加入购物袋」 | `前端/客户前端.html · reportBehavior('cart', …)` → `POST /api/behavior`         |
| `purchase` 下单 | 顾客下单成功     | 后端 `后端/routes/orders.py` 下单成功后逐个商品写入                                      |

> 未登录的顾客没有 `user_id`，不记录（无法归属到某位顾客）。

### 为什么不用参考项目里的 LSTM

参考项目用「用户历史购买序列」训练 LSTM 预测下一件商品，是**竞赛级数据量（百万行订单）**&#x4E0B;的方案。  
本商城订单量极小（当前个位数），真跑 LSTM 只会严重过拟合、结论不可信。所以：

- **线上页面**用上面这套**轻量可解释算法**（纯标准库，无需额外依赖），小数据下也稳定、每个分数都能解释；
- **序列模型脚本** `智能分析/LSTM购买序列.py` 按参考项目改写，数据够了再跑：

```bash
# 先把订单积累到每用户 >= 6 次购买（脚本会自动判断样本是否足够）
.venv/bin/pip install torch pandas numpy scikit-learn matplotlib tqdm   # 仅该脚本需要
.venv/bin/python 智能分析/LSTM购买序列.py
```

样本不足时脚本会直接提示并退出，不会给出误导性结果（当前会提示「样本太少，不进行训练」）。

## 五、接口

| 方法                  | 路径                                                    | 说明                                                   |
| ------------------- | ----------------------------------------------------- | ---------------------------------------------------- |
| GET                 | `/`                                                   | 客户前端页面                                               |
| GET                 | `/merchant`                                           | 商户后台页面（多商户登录 / 商品 / 顾客消息）                            |
| GET                 | `/images/<文件名>`                                       | 商品图片（商家上传目录优先，旧目录兜底）                                 |
| GET                 | `/api/products`                                       | 全部商家上架的商品（客户前端动态读取）                                  |
| POST                | `/api/register`                                       | 客户注册（姓名 + 密码，写入 `cs.user`）                           |
| POST                | `/api/login`                                          | 客户登录（姓名 + 密码）                                        |
| POST                | `/api/change-password`                                | 顾客改密码（`old_password` 原密码验证，或 `sex` / `address` 资料验证） |
| POST                | `/api/chat`                                           | 顾客给某商家留言（`merchant_id`）                              |
| GET                 | `/api/chat?user_id=&merchant_id=`                     | 顾客拉取商家回复                                             |
| POST                | `/api/merchant/register`                              | 商户注册（用户名 + 密码，写入 `cs.merchant`）                      |
| POST                | `/api/merchant/login`                                 | 商户登录，返回 token                                        |
| GET/POST/PUT/DELETE | `/api/merchant/products...`                           | 商户商品增删改查（仅限本人商品）                                     |
| GET                 | `/api/merchant/orders?user_id=&status=`               | 商户全部订单（可按顾客 / `pending`|`shipped` 过滤）                |
| POST                | `/api/merchant/orders/<订单号>/ship`                     | 商户发货：填 7 位快递单号 `{"waybill":"1234567"}`               |
| POST                | `/api/merchant/refunds/<售后单号>/reship`                 | 换货：商家签收后填新 7 位单号重新发货                                 |
| GET                 | `/api/merchant/chats` `/chats/thread`                 | 商户顾客会话 / 回复                                          |
| GET                 | `/api/merchant/chats/search?q=&since=&until=`         | 商户查聊天记录（关键词 + 时间范围，**仅本店**）                          |
| GET                 | `/api/platform/conversations/search?q=&since=&until=` | 平台查聊天记录（关键词 + 时间范围，全部会话）                             |
| POST                | `/api/behavior`                                       | 顾客行为埋点（浏览 / 加购，带登录身份；`event=view\|cart`）             |
| GET                 | `/api/platform/analytics/profiles`                    | 平台：全部顾客画像（RFM / 分层 / 行为 / 标签）                        |
| GET                 | `/api/platform/analytics/profile/<uid>`               | 平台：单个顾客画像（含订单明细）                                     |
| GET                 | `/api/platform/analytics/purchase`                    | 平台：全部商品购买可能性 + 潜在买家                                  |
| GET                 | `/api/merchant/analytics/customers`                   | 商户：本店相关顾客画像（**仅本店**）                                 |
| GET                 | `/api/merchant/analytics/purchase`                    | 商户：本店商品购买可能性（**仅本店**）                                |
| POST       | `/api/consult`                       | 在线客服（商品咨询工作流，可带 `product`）          |          |                    |
| POST       | `/api/after-sales`                   | 售后客服（售后工作流 + 订单增删改查，需登录）            |          |                    |
| POST       | `/api/orders`                        | 下单：写 `cs.order`（含地址），订单先进入「待发货」     |          |                    |
| GET        | `/api/orders?user_id=&user_name=`    | 我的订单（含物流状态）+ 退换货记录                  |          |                    |
| GET        | `/api/addresses?user_id=&user_name=` | 我的地址簿（默认地址在最前）                      |          |                    |
| POST       | `/api/addresses`                     | 新增地址（可 `is_default`；第一条自动成为默认）      |          |                    |
| PUT/DELETE | `/api/addresses/<id>`                | 修改 / 删除地址                           |          |                    |
| POST       | `/api/addresses/<id>/default`        | 设为默认地址                              |          |                    |
| POST       | `/api/returns`                       | 申请退货 / 换货 / 退款（\`return_type=return | exchange | refund\`，未发货提交即完成） |
| POST       | `/api/returns/<退货单号>/waybill`        | 把客服给出的快递单号填入订单信息                    |          |                    |
| POST       | `/api/returns/<退货单号>/shipped`        | 用户点「我已发出」，开始计算退换完成时间                |          |                    |
| GET        | `/api/returns?user_id=&user_name=`   | 我的退换货列表                             |          |                    |
| GET        | `/api/logistics/<运单号>`               | 按运单号查物流                             |          |                    |
| GET        | `/api/logistics?user_id=`            | 某用户物流列表                             |          |                    |
| GET        | `/api/health`                        | 建表 / 连接自检                           |          |                    |

## 六、物流规则

**运单号不再自动生成，由商家在商户后台「订单管理」中填写**（客户下单时不生成运单号，  
订单先进入「待发货」）。

发货时：商家填写 **7 位数字**快递单号并发货，`cs.order.waybill` 记录该单号，  
`cs.logistics` 记录单号、地址、发货时间、预计送达时间。同一次结算的多件商品共用同一个运单号。

预计送达 = 发货时间 + `default_delay`（秒，见 `config.json` / `工具/set_time_config.py`，默认 300 = 5 分钟）。

**待发货红点只数「还需要发货」的订单**：退货 / 退款已完成等无需再发货的订单  
（`售后/order.py · list_orders_for_owner` 里的 `can_ship=False`）不计入  
（`后端/routes/merchant.py · /api/merchant/orders` 的 `stats.pending`），  
点「待发货」筛选时这些订单也不再列出，红点与列表口径一致，不会出现「红点永远消不掉」。

状态（`物流/status.py` 与前端使用同一套规则，前端每秒实时重算）：

```
尚未发货（无运单 / 无物流）          → 0 待发货
now >= 预计送达                    → 4 已签收
剩余 <= min(1 小时, 总时长 × 25%)   → 3 派送中
已用 < 总时长 × 15%                 → 1 已发货
其余                               → 2 运输中
```

例如总时长 1 天时，最后 1 小时进入「派送中」；短时长演示时按 25% 比例缩放。

## 七、退换货流程（退货 / 换货分开）

用户登录后进入「我的订单」（顶部导航）即可查看该 ID 下的**全部订单**（含运单号与物流状态）。

```
点「申请退款 / 申请退货 / 申请换货」（也可以直接在售后对话中说“我要退款 / 换货”）
  └─ 后端确定性识别意图（售后/service.py · detect_return_intent），不依赖 Dify
       └─ 从该用户全部订单中定位订单（序号 / 订单号 / 商品名）
            └─ 校验物流状态（售后/returns.py · check_return_eligibility）
                 ├─ 未发货 → 退款 / 退货：无需理由、无需商家同意、不走仲裁，提交即完成
                 │           换货：拒绝（货还没发出，没有换货可言）
                 ├─ 已发货但顾客未确认收货（含物流按预计送达自动标为「已签收」）
                 │   → 可退/换/退款（需理由），不受时间窗限制，只能「整单退回」，
                 │     原运单号不变、无需寄回
                 └─ 已确认收货（真实签收，delivered_at 有值）
                     → 退货需在签收后 5 分钟内 / 换货 10 分钟内；可部分数量退换
                     （时间窗一律以实际签收时间为起点，不用预计送达时间）
```

已确认收货的退货 / 换货走商家确认（生成 7 位寄回单号）；未确认收货的订单在
商家同意 / 平台仲裁支持顾客时直接整单退回，原运单号不变、无需寄回。

```
商家同意（仅已确认收货订单：平台生成 7 位寄回单号，换货由顾客自己填寄回单号）
点「我已发出」
  └─ 记录寄出时间，预计到仓 = 寄出时间 + default_delay（状态【退货运输中】）
倒计时结束
  ├─ 退货 → 状态自动变为【退换完成】
  └─ 换货 → 状态变为【商家已签收，等待重新发货】
        └─ 商家在「售后处理」里填新的 7 位运单号「签收并重新发货」
             └─ 状态【退换完成】，新运单号登记进 cs.logistics，顾客可继续查新包裹物流
```

- 退货与换货分开：`cs.return_order.type = return / exchange / refund`，页面分别显示「退货」「换货」「退款」。
- **未发货**：`cs.return_order.status` 直接落 `done`（退货）/ `refunded`（退款），不进商家待办、  
  不走仲裁；该订单同时被标记为「无需再发货」，商家无法再误发货。
- **多商品订单 / 部分退换**：一次结算的多件商品共用同一个运单号，在「我的订单」里合并成一张订单卡片，  
  每件商品单独显示数量与「申请退货 / 申请换货」；退/换数量可自选（如 5 件里退 2 件），  
  系统自动校验“可退数量 = 订单数量 - 已申请退换数量”。
- 商品匹配支持**模糊识别**：说「商务笔记本电脑」也能定位到「商务办公笔记本电脑」。
- 退换货记录存放在 `cs.return_order`（换货重新发货的单号存在 `reship_waybill`）。
- **地址簿**：下单弹窗里填的地址会自动存进 `cs.address_book`，也可手动「保存到地址簿」；  
  支持选择 / 编辑 / 删除 / 设为默认地址，默认地址在下单时自动带出。

### 转人工客服

右下角「售后客服」面板输入框旁有「人工」按钮；顾客**连续说出 3 次「人工」**  
（连续判定见 `售后/chat.py · count_recent_consecutive`）即自动转接人工客服：  
会话登记到平台「全部对话」（标记为人工），人工客服在平台侧回复，  
顾客在售后面板里通过轮询即时收到。

前两次说「人工」不会暴露「还差几次」这类计数提示：  
`售后/service.py · comfort_reply` 只读取上下文（最近一句抱怨、未了结的售后单、  
在途订单、待选订单）给出对应的安抚，并把顾客在意的那笔单号和状态说出来，  
第三次才提示已经接通人工。

#### 转人工强提醒（商家 / 平台两边都有）

顾客连说 3 次「人工」后，**商家后台与平台后台都会出现顶部红色横幅 + 会话行闪动 + 提示音**，  
不会漏掉：

| 界面                   | 横幅内容                                                                | 数据来源                                                                         |
| -------------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| 商家后台（`前端/商户界面.html`） | 「⚠️ 有 N 位顾客在等你人工回复」（点一下跳到第一条待人工会话）；若有售后转人工会附一行「另有 M 条售后转人工，由平台客服处理」 | `GET /api/merchant/chats` 的 `conversations[].needs_human` + `platform_human` |
| 平台后台（`前端/平台界面.html`） | 「⚠️ 有 N 条转人工会话待处理」（点一下打开「全部对话」），并区分「商家会话 x 条 ｜ 售后转人工 y 条」           | `GET /api/platform/conversations` 的 `needs_human`                            |

- 提示音用 WebAudio 现场合成（不依赖音频文件），**新出现转人工**时才响；  
  浏览器要求先与页面交互过才允许发声，所以首次可能无声，之后正常。
- 商家侧每 6 秒（不在会话页）/ 4 秒（在会话页）刷新，平台侧每 5 秒刷新，  
  商家真人回复后 `needs_human` 置回 False，横幅自动消失。

#### 待处理仲裁强提醒（平台后台）

`GET /api/platform/arbitrations` 有待处理单时，平台后台每 5 秒轮询都会维持以下提醒：

- 顶部横幅出现红色闪烁的「🔴 有 N 条待处理仲裁，请尽快判定」（点击直达「仲裁处理」），
  有单时横幅整体切成更深的红色；「仲裁处理」导航亮红色并显示闪烁数字徽章；
- 仲裁页「待处理仲裁（N）」面板为红色边框 / 红色标题 / 淡红行高亮，总览「仲裁待处理」卡片变红；
- **声音提醒**：新仲裁单立即响三连音；只要还有未处理单，每 30 秒重复提醒一次。
  判定完成（`/api/platform/arbitrations/<rid>`）后立即撤下红色与声音状态。

停留在仲裁页时只按单据 ID 变化重绘待处理面板，不会打断「售后 / 仲裁查询」的输入与结果。

> **关于 Dify**：售后工作流只有 insert/delete/update/select/闲聊 分支，没有「退款/退货/换货」分支，  
> 所以“退款”会被 LLM 误判成 insert。这里把退/换意图改为**后端确定性处理**（可靠且能定位订单），  
> 无需改动 Dify 图。其它问句仍走 Dify。

无论哪条路径，售后都会把该用户的 **全部订单 + 退换货记录 + 最近对话历史**  
（`售后/service.py · build_dify_context`）作为 `user_orders` 上传给 Dify，以理解用户意图。

### 售后对话的分支顺序（`售后/service.py · handle_after_sales`）

```
0. 顾客回「4」这类序号 → 接上一轮列出的候选订单继续办理（待选状态见 售后/session_state.py）
1. 转人工客服（连续 3 次「人工」）→ 登记到平台「全部对话」并转人工
2. 物流问题（没收到 / 丢件 / 破损 …）
     └─ 未指明订单 → 反问“请问是哪一笔订单？”，只列简短候选，不一次展开全部详情
     └─ 已指明订单号/商品名 → 直接给出该笔订单的物流详情
3. 售后单进度 / 仲裁查询（“我的退货怎么还没处理好”）
     └─ 有售后单 → 答单笔详情或整体概览；没有 → 说明还没提交过申请
4. 退货 / 换货 / 退款 → 校验物流 → 未发货直接完成 / 已签收生成新物流单号（详见上）
5. 查询订单 → 直接返回【人能看懂的订单文字】，不返回 SQL / JSON
6. 其它（增/删/改 / 闲聊）→ 调用 Dify；Dify 的 select 结果也统一转成文字
```
