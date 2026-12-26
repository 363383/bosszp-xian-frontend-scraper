# BOSS 直聘西安前端岗位抓取

通过已登录的 Chrome 抓取 BOSS 直聘西安地区关键词“前端”的岗位，只保留：

- 标题明确属于前端、Web、Vue、React、UniApp、Node.js、全栈等软件开发方向；
- 招聘者状态为“在线、刚刚活跃、今日活跃、3日内活跃、本周活跃、2周内活跃、本月活跃”的近期活跃岗位。

薪资、公司、招聘者、地址、职位描述等 45 个字段会写入 MySQL 的
`spider_db.job_info` 表。完整表结构见 [schema.sql](schema.sql)。

## 1. 安装依赖

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 2. 初始化数据库

```bash
mysql -h 127.0.0.1 -P 3306 -u root -p < schema.sql
```

默认数据库连接可通过环境变量覆盖：
`DB_HOST`、`DB_PORT`、`DB_USER`、`DB_PASSWORD`、`DB_NAME`。

## 3. 启动可自动化的登录 Chrome

首次使用时启动独立资料目录的 Chrome，并扫码登录 BOSS 直聘：

```bash
open -na "Google Chrome" --args \
  --user-data-dir="$PWD/.chrome-profile" \
  --password-store=basic \
  --use-mock-keychain \
  --remote-debugging-port=9222 \
  --no-first-run \
  --no-default-browser-check \
  --disable-sync \
  --start-maximized \
  "https://www.zhipin.com/web/user/?ka=header-login"
```

登录状态会保存在 `.chrome-profile`，以后不需要重复登录。

## 4. 运行抓取

```bash
.venv/bin/python boss_selenium.py
```

脚本会自动加载搜索页全部岗位卡片（BOSS 当前最多展示 300 条），逐个打开详情页，
过滤非前端岗位和活跃度较早的岗位，再写入 MySQL。常用参数：

```bash
# 调整详情页间隔
.venv/bin/python boss_selenium.py --delay 0.45

# 使用已保存的卡片 JSON 继续抓取
.venv/bin/python boss_selenium.py --cards-file cards.json --delay 0.45
```

抓取过程中会打印每条岗位的活跃度、保留/排除结果、岗位名和薪资。

## 5. 数据字段

每条记录包含：

- 岗位：标题、状态、经验、学历、关键词、完整职位描述、福利、详情链接；
- 薪资：原始文本、上下限、单位、发薪月数、折合月薪、折合年薪；
- 活跃度：招聘者活跃状态及近期活跃标记；
- 公司：展示名称、工商全称、行业、融资阶段、规模、企业类型、经营状态、法人、成立日期、注册资金；
- 招聘者：姓名、职位、所属公司；
- 地址：城市、区县、商圈、详细工作地址、经纬度；
- 其他：完整原始结构化 JSON、抓取时间。
