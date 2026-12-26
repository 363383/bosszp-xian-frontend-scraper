#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""抓取 BOSS 直聘西安“前端”岗位，只保存近期活跃的完整岗位信息。

脚本连接已经登录的专用 Chrome（默认 http://127.0.0.1:9222），
先加载搜索页的全部岗位卡片，再串行打开详情页提取完整字段并写入 MySQL。
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from urllib.request import urlopen

import websocket

from dbutils import DBUtils


DEFAULT_KEYWORD = "前端"
DEFAULT_CITY = "西安"
DEFAULT_CITY_CODE = "101110100"
DEFAULT_CATEGORY = "互联网/AI"
SEARCH_URL = "https://www.zhipin.com/web/geek/job?query={query}&city={city_code}"
JOB_BASE_URL = "https://www.zhipin.com"

# 只要近期活跃的招聘者；明确排除“3月内活跃”“半年前活跃”等几个月前的状态。
RECENT_ACTIVITY_EXACT = {
    "在线", "刚刚活跃", "今日活跃", "3日内活跃", "本周活跃",
    "2周内活跃", "本月活跃", "近一周活跃", "近3日活跃",
}

NON_FRONTEND_TITLE_TERMS = (
    "数字前端", "数字后端", "模拟前端", "数字ic", "ic前端", "ic设计",
    "集成电路", "芯片", "soc", "asic", "ucie", "硬件", "射频", "pcb",
    "版图", "嵌入式", "固件", "编译器", "验证工程师", "数字验证",
    "心理咨询", "咨询师", "分析师", "客服", "运营", "班主任", "社群",
    "产品经理", "设计师", "设计工程师", "标注", "软件测试", "测试",
    "讲师", "教师", "老师", "培训", "实训", "销售", "招生", "招募",
    "催收", "电催", "账单", "法务", "医美", "医药", "引流", "邀约",
    "集客", "顾问", "申报", "bd", "侧重后端", "后端与数据",
)
FRONTEND_TITLE_RE = re.compile(
    r"前端|front[\s-]?end|web|h5|vue|react|angular|uni[\s-]?app|"
    r"小程序|javascript|typescript|node(?:\.?js)?|next\.js|nextjs|nuxt|"
    r"full[\s-]?stack|全栈|低代码"
)
INSERT_SQL = """
INSERT IGNORE INTO job_info (
    search_keyword, category, job_id, job_url, job_title,
    province, city, district, business_area, job_location,
    work_address, longitude, latitude,
    company_name, company_full_name, company_industry, company_finance,
    company_scale, company_type, company_status, legal_representative,
    established_date, registered_capital,
    job_status, activity_status, activity_recent,
    salary_text, salary_min, salary_max, salary_unit, salary_months,
    salary_min_monthly, salary_max_monthly, salary_min_yearly, salary_max_yearly,
    job_experience, job_education, job_keywords, job_welfare, job_description,
    recruiter_name, recruiter_title, recruiter_company, raw_data, crawled_at
) VALUES (
    %s,%s,%s,%s,%s,
    %s,%s,%s,%s,%s,
    %s,%s,%s,
    %s,%s,%s,%s,
    %s,%s,%s,%s,
    %s,%s,
    %s,%s,%s,
    %s,%s,%s,%s,%s,
    %s,%s,%s,%s,
    %s,%s,%s,%s,%s,
    %s,%s,%s,%s,%s
)
"""


class ChromePage:
    """最小化 Chrome DevTools Protocol 客户端。"""

    def __init__(self, debugger_url):
        with urlopen(debugger_url.rstrip("/") + "/json/list", timeout=5) as response:
            targets = json.load(response)
        pages = [target for target in targets if target.get("type") == "page"]
        page = next((target for target in pages if "zhipin.com" in target.get("url", "")), None)
        page = page or (pages[0] if pages else None)
        if not page:
            raise RuntimeError("未找到可控制的 Chrome 标签页，请先打开并登录 BOSS 直聘")
        self.ws = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=30, suppress_origin=True
        )
        self.sequence = 0

    def call(self, method, params=None):
        self.sequence += 1
        request_id = self.sequence
        self.ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            if not raw:
                continue
            message = json.loads(raw)
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError("Chrome 调试命令失败: {}".format(message["error"]))
            return message.get("result", {})

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        })
        if "exceptionDetails" in result:
            raise RuntimeError("页面脚本执行失败: {}".format(result["exceptionDetails"]))
        return result.get("result", {}).get("value")

    def navigate(self, url):
        self.call("Page.navigate", {"url": url})

    def close(self):
        self.ws.close()


def normalize(value):
    if value is None:
        return ""
    return unicodedata.normalize("NFKC", str(value)).replace("\u00a0", " ").strip()


def clip(value, limit):
    return normalize(value)[:limit]


def clean_inline(value):
    return re.sub(r"\s+", " ", normalize(value)).strip()


def is_recent_activity(status):
    status = clean_inline(status)
    if status in RECENT_ACTIVITY_EXACT:
        return True
    recent_tokens = ("在线", "刚刚", "今日", "3日内", "3天内", "近3天", "本周", "2周内", "本月", "近一周")
    return any(token in status for token in recent_tokens)


def is_frontend_related(detail):
    title = clean_inline(detail.get("job_title")).lower()
    if not title:
        return False
    if any(term in title for term in NON_FRONTEND_TITLE_TERMS):
        return False
    if "后端" in title and not re.search(r"前端|全栈|front|web", title):
        return False
    return bool(FRONTEND_TITLE_RE.search(title))


def search_state(page):
    return page.evaluate("""(() => ({
        href: location.href,
        title: document.title,
        ready: document.readyState,
        cards: document.querySelectorAll('.job-card-box').length,
        loading: (() => {
            const node = document.querySelector('.loading-wait');
            return node ? getComputedStyle(node).display : 'none';
        })(),
        body: document.body ? document.body.innerText.slice(0, 1200) : ''
    }))()""")


def wait_for_search(page, timeout=25):
    deadline = time.time() + timeout
    current = {"cards": 0, "href": "", "body": ""}
    while time.time() < deadline:
        current = search_state(page)
        if "/web/user" in current.get("href", "") or "登录/注册" in current.get("body", ""):
            raise RuntimeError("登录状态已失效，请在专用 Chrome 中重新登录 BOSS")
        if current.get("ready") == "complete" and current.get("cards", 0) >= 15:
            return current
        time.sleep(0.4)
    return current


def scroll_to_exhaustion(page, max_rounds=60):
    stable_rounds = 0
    last_count = search_state(page).get("cards", 0)
    print("搜索页首批岗位: {} 个".format(last_count), flush=True)
    for _ in range(max_rounds):
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight); true")
        deadline = time.time() + 7
        current_count = last_count
        while time.time() < deadline:
            time.sleep(0.4)
            current_count = search_state(page).get("cards", 0)
            if current_count > last_count:
                break
        if current_count > last_count:
            stable_rounds = 0
            last_count = current_count
            print("已加载岗位: {} 个".format(last_count), flush=True)
        else:
            stable_rounds += 1
            if stable_rounds >= 2:
                break
    return last_count


def extract_cards(page):
    cards = page.evaluate("""(() => Array.from(document.querySelectorAll('.job-card-box')).map(card => {
        const text = selector => {
            const node = card.querySelector(selector);
            return node ? node.innerText.replace(/\\s+/g, ' ').trim() : '';
        };
        const link = card.querySelector('.job-name');
        return {
            href: link ? link.getAttribute('href') || '' : '',
            job_title: text('.job-name'),
            salary_encoded: text('.job-salary'),
            company: text('.boss-name'),
            location: text('.company-location'),
            tags: Array.from(card.querySelectorAll('.tag-list li'))
                .map(node => node.innerText.replace(/\\s+/g, ' ').trim()).filter(Boolean)
        };
    }))()""") or []
    unique = []
    seen = set()
    for card in cards:
        href = card.get("href", "")
        if href and href not in seen:
            seen.add(href)
            unique.append(card)
    return unique


def wait_for_detail(page, job_id, timeout=12):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            info = page.evaluate("""({
                href: location.href,
                title: document.title,
                ready: !!document.querySelector('.job-banner .name h1')
            })""")
        except Exception:
            time.sleep(0.35)
            continue
        href = info.get("href", "") if info else ""
        if "/web/user" in href:
            raise RuntimeError("登录状态已失效，请在专用 Chrome 中重新登录 BOSS")
        if info and info.get("ready") and job_id in href and "请稍候" not in info.get("title", ""):
            time.sleep(0.25)
            return True
        time.sleep(0.35)
    return False


DETAIL_EXPRESSION = r"""(() => {
    const inline = value => (value || '').replace(/\s+/g, ' ').trim();
    const text = selector => {
        const node = document.querySelector(selector);
        return node ? inline(node.innerText) : '';
    };
    const rawText = selector => {
        const node = document.querySelector(selector);
        return node ? (node.innerText || '').trim() : '';
    };
    const unique = values => Array.from(new Set(values.filter(Boolean)));

    const sider = document.querySelector('.sider-company');
    const companyLink = sider ? sider.querySelector('.company-info a:last-child') : null;
    const companyName = inline(
        (companyLink && (companyLink.getAttribute('title') || companyLink.innerText)) || ''
    );
    const company = {finance: '', scale: '', industry: ''};
    if (sider) {
        sider.querySelectorAll('p').forEach(node => {
            const icon = node.querySelector('i');
            if (!icon) return;
            const cls = typeof icon.className === 'string' ? icon.className : '';
            const value = inline(node.innerText);
            if (cls.indexOf('icon-stage') >= 0) company.finance = value;
            if (cls.indexOf('icon-scale') >= 0) company.scale = value;
            if (cls.indexOf('icon-industry') >= 0) company.industry = value;
        });
    }

    const business = {};
    document.querySelectorAll('.job-detail-company .level-list li').forEach(node => {
        const key = typeof node.className === 'string' ? node.className.trim() : '';
        const labelNode = node.querySelector('span');
        const label = labelNode ? inline(labelNode.innerText) : '';
        const full = inline(node.innerText);
        const value = label && full.indexOf(label) === 0 ? full.slice(label.length).trim() : full;
        if (key) business[key] = value;
    });

    const recruiterNode = document.querySelector('.job-boss-info h2.name');
    let recruiterName = '';
    if (recruiterNode) {
        const clone = recruiterNode.cloneNode(true);
        clone.querySelectorAll('i, span').forEach(child => child.remove());
        recruiterName = inline(clone.textContent);
    }
    const recruiterAttr = text('.job-boss-info .boss-info-attr');
    const attrParts = recruiterAttr.split(/\s*·\s*/);
    const recruiterTitle = attrParts.length > 1 ? attrParts.slice(1).join(' · ') : '';
    const recruiterCompany = attrParts.length > 1 ? attrParts[0] : '';

    const activeOnline = text('.job-boss-info .boss-online-tag');
    const activeTime = text('.job-boss-info .boss-active-time');
    const mapNode = document.querySelector('.job-location-map');

    return {
        job_title: text('.job-banner .name h1'),
        salary_text: text('.job-banner .salary'),
        city: text('.job-banner .text-city'),
        job_experience: text('.job-banner .text-experiece'),
        job_education: text('.job-banner .text-degree'),
        job_status: text('.job-status'),
        welfare: unique(Array.from(document.querySelectorAll('.job-banner .job-tags span'))
            .map(node => inline(node.innerText))),
        keywords: unique(Array.from(document.querySelectorAll('.job-keyword-list li'))
            .map(node => inline(node.innerText))),
        job_description: rawText('.job-sec-text'),
        company_name: companyName,
        company_finance: company.finance,
        company_scale: company.scale,
        company_industry: company.industry,
        business: business,
        recruiter_name: recruiterName,
        recruiter_title: recruiterTitle,
        recruiter_company: recruiterCompany,
        activity_status: activeOnline || activeTime,
        work_address: text('.job-detail-company .location-address'),
        map_content: mapNode ? mapNode.getAttribute('data-content') || '' : '',
        coordinates: mapNode ? mapNode.getAttribute('data-lat') || '' : ''
    };
})()"""


def load_detail(page, url, job_id):
    for attempt in range(3):
        page.navigate(url)
        if wait_for_detail(page, job_id, timeout=12):
            return page.evaluate(DETAIL_EXPRESSION)
        time.sleep(3 * (attempt + 1))
    return None


def parse_salary(value):
    text = clean_inline(value)
    result = {
        "salary_text": text or None,
        "salary_min": None, "salary_max": None, "salary_unit": None,
        "salary_months": None, "salary_min_monthly": None,
        "salary_max_monthly": None, "salary_min_yearly": None,
        "salary_max_yearly": None,
    }
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)\s*(.+?)\s*$", text)
    if not match:
        return result
    try:
        low = Decimal(match.group(1))
        high = Decimal(match.group(2))
    except InvalidOperation:
        return result
    rest = match.group(3).strip()
    months = None
    month_match = re.search(r"[·•]\s*(\d+)\s*薪", rest)
    if month_match:
        months = int(month_match.group(1))
        rest = (rest[:month_match.start()] + rest[month_match.end():]).strip(" ·•")
    unit = rest.strip()
    result.update({
        "salary_min": low, "salary_max": high,
        "salary_unit": unit or None, "salary_months": months,
    })

    upper = unit.upper()
    if upper in ("K", "K/月", "千/月"):
        monthly_low, monthly_high = low * 1000, high * 1000
    elif unit == "万/月":
        monthly_low, monthly_high = low * 10000, high * 10000
    elif unit in ("元/月", "元"):
        monthly_low, monthly_high = low, high
    else:
        monthly_low = monthly_high = None

    if monthly_low is not None:
        factor = Decimal(months if months else 12)
        result.update({
            "salary_min_monthly": monthly_low.quantize(Decimal("0.01")),
            "salary_max_monthly": monthly_high.quantize(Decimal("0.01")),
            "salary_min_yearly": (monthly_low * factor).quantize(Decimal("0.01")),
            "salary_max_yearly": (monthly_high * factor).quantize(Decimal("0.01")),
        })
    return result


def parse_coordinates(value):
    parts = clean_inline(value).split(",")
    if len(parts) != 2:
        return None, None
    try:
        return (
            Decimal(parts[0]).quantize(Decimal("0.00000001")),
            Decimal(parts[1]).quantize(Decimal("0.00000001")),
        )
    except InvalidOperation:
        return None, None


def job_id_from_href(href):
    filename = href.rstrip("/").split("/")[-1]
    return filename[:-5] if filename.endswith(".html") else filename


def collect_cards(page, keyword, city_code):
    url = SEARCH_URL.format(query=quote(keyword, safe=""), city_code=city_code)
    page.navigate(url)
    current = wait_for_search(page)
    if current.get("cards", 0) == 0:
        raise RuntimeError("搜索页没有加载到岗位: {}".format(current.get("href", "")))
    scroll_to_exhaustion(page)
    cards = extract_cards(page)
    print("最终收集到 {} 个去重岗位链接".format(len(cards)), flush=True)
    return cards


def build_row(card, detail, keyword, category, city_default):
    location = clean_inline(card.get("location"))
    parts = [part.strip() for part in location.split("·") if part.strip()]
    city = clean_inline(detail.get("city")) or (parts[0] if parts else city_default)
    district = parts[1] if len(parts) > 1 else None
    business_area = "·".join(parts[2:]) if len(parts) > 2 else None
    province = "陕西" if city == "西安" else None
    href = card.get("href", "")
    job_id = job_id_from_href(href)
    business = detail.get("business") or {}
    salary = parse_salary(detail.get("salary_text"))
    longitude, latitude = parse_coordinates(detail.get("coordinates"))
    established = clean_inline(business.get("res-time"))
    established = established if re.match(r"^\d{4}-\d{2}-\d{2}$", established) else None
    activity = clean_inline(detail.get("activity_status"))
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    raw_data = json.dumps({
        "card": card,
        "detail": detail,
        "salary": {key: str(value) if isinstance(value, Decimal) else value
                   for key, value in salary.items()},
    }, ensure_ascii=False)

    row = (
        clip(keyword, 100), clip(category, 100), clip(job_id, 100),
        JOB_BASE_URL + href, clip(detail.get("job_title"), 255),
        clip(province, 50), clip(city, 100), clip(district, 100),
        clip(business_area, 255), clip(location, 255),
        clip(detail.get("work_address"), 500), longitude, latitude,
        clip(detail.get("company_name") or card.get("company"), 255),
        clip(business.get("company-name"), 255),
        clip(detail.get("company_industry"), 255),
        clip(detail.get("company_finance"), 100),
        clip(detail.get("company_scale"), 100),
        clip(business.get("company-type"), 255),
        clip(business.get("manage-state"), 100),
        clip(business.get("company-user"), 100),
        established, clip(business.get("company-fund"), 100),
        clip(detail.get("job_status"), 50), clip(activity, 50),
        1 if is_recent_activity(activity) else 0,
        clip(salary["salary_text"], 100), salary["salary_min"],
        salary["salary_max"], clip(salary["salary_unit"], 50),
        salary["salary_months"], salary["salary_min_monthly"],
        salary["salary_max_monthly"], salary["salary_min_yearly"],
        salary["salary_max_yearly"],
        clip(detail.get("job_experience"), 100),
        clip(detail.get("job_education"), 100),
        ", ".join(detail.get("keywords") or []),
        ", ".join(detail.get("welfare") or []),
        normalize(detail.get("job_description")),
        clip(detail.get("recruiter_name"), 100),
        clip(detail.get("recruiter_title"), 255),
        clip(detail.get("recruiter_company"), 255),
        raw_data, now,
    )
    assert len(row) == 45
    return row, activity


def main():
    parser = argparse.ArgumentParser(description="抓取 BOSS 直聘西安前端近期活跃岗位")
    parser.add_argument("--keyword", default=DEFAULT_KEYWORD)
    parser.add_argument("--city", default=DEFAULT_CITY)
    parser.add_argument("--city-code", default=DEFAULT_CITY_CODE)
    parser.add_argument("--category", default=DEFAULT_CATEGORY)
    parser.add_argument("--cards-file", help="从已保存的岗位卡片 JSON 继续，避免重新加载搜索页")
    parser.add_argument("--delay", type=float, default=0.45, help="详情页之间的间隔秒数")
    parser.add_argument("--debugger", default=os.getenv("CHROME_DEBUGGER_URL", "http://127.0.0.1:9222"))
    args = parser.parse_args()

    page = ChromePage(args.debugger)
    db = DBUtils(
        os.getenv("DB_HOST", "localhost"),
        os.getenv("DB_USER", "root"),
        os.getenv("DB_PASSWORD", "123456"),
        os.getenv("DB_NAME", "spider_db"),
        int(os.getenv("DB_PORT", "3306")),
        "utf8mb4",
    )
    stats = {
        "processed": 0, "inserted": 0, "inactive": 0,
        "irrelevant": 0, "failed": 0, "duplicate": 0,
    }
    activity_counts = {}
    try:
        if args.cards_file:
            with open(args.cards_file, "r", encoding="utf-8") as handle:
                cards = json.load(handle)
            cards = [card for card in cards if card.get("href")]
            print("从文件读取 {} 个岗位卡片".format(len(cards)), flush=True)
        else:
            cards = collect_cards(page, args.keyword, args.city_code)

        total = len(cards)
        for index, card in enumerate(cards, start=1):
            href = card.get("href", "")
            job_id = job_id_from_href(href)
            url = href if href.startswith("http") else JOB_BASE_URL + href
            detail = load_detail(page, url, job_id)
            stats["processed"] += 1
            if not detail or not detail.get("job_title"):
                stats["failed"] += 1
                print("[{:03d}/{}] 详情加载失败 | {}".format(index, total, href), flush=True)
                time.sleep(1)
                continue

            if not is_frontend_related(detail):
                stats["irrelevant"] += 1
                print("[{:03d}/{}] {} | {} | 非前端岗位 | {}".format(
                    index, total,
                    clean_inline(detail.get("activity_status")) or "无活跃标签",
                    "排除", clip(detail.get("job_title"), 60)
                ), flush=True)
                time.sleep(max(0, args.delay))
                continue

            row, activity = build_row(card, detail, args.keyword, args.category, args.city)
            activity_label = activity or "无活跃标签"
            activity_counts[activity_label] = activity_counts.get(activity_label, 0) + 1
            if not is_recent_activity(activity):
                stats["inactive"] += 1
                result = "排除"
            else:
                changed = db.insert_data(INSERT_SQL, row)
                if changed:
                    stats["inserted"] += 1
                    result = "写入"
                else:
                    stats["duplicate"] += 1
                    result = "已存在"
            print("[{:03d}/{}] {} | {} | {} | {}".format(
                index, total, activity_label, result,
                clip(detail.get("job_title"), 60), clip(detail.get("salary_text"), 40)
            ), flush=True)
            time.sleep(max(0, args.delay))
    finally:
        db.close()
        page.close()

    print("\n抓取完成: {}".format(json.dumps(stats, ensure_ascii=False)), flush=True)
    print("活跃度分布: {}".format(json.dumps(activity_counts, ensure_ascii=False, sort_keys=True)), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已手动停止抓取。", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print("运行失败: {}".format(exc), file=sys.stderr)
        sys.exit(1)
