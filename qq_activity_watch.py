# -*- coding: utf-8 -*-
"""
QQ / 心悦 / WeGame 新活动监控 → PushPlus 推送到微信

监控来源：
  1. 心悦俱乐部：官网首页轮播 + 热门活动（官方接口，最准）
  2. WeGame：客户端「最新活动」列表 + 商店首页各活动推荐位（官方接口）
  3. QQ会员 / 超级会员、Q币、QQ游戏中心：用 Google 新闻按关键词搜新活动
  4. 自定义页面：config.json 的 extra_pages 里加任意活动页网址，页面上出现新的活动链接就推送

第一次运行只记录当前已有的活动，不会一下子推几十条；之后出现的新活动才推送。
某个来源连续失败会推送一次提醒；每天定时推送一条「还在运行」的心跳，避免它悄悄停掉你不知道。
"""
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
SEEN_FILE = BASE / "已推送记录.json"
LOG_FILE = BASE / "运行日志.txt"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0")

DEFAULT_CONFIG = {
    "pushplus_token": "",          # 在 pushplus.plus 微信扫码登录后复制的 token
    "interval_min": 10,            # 每隔几分钟检查一次
    "heartbeat_hour": 9,           # 每天几点推送一条「还在运行」（韩国时间 / 本机时间），填 -1 关闭
    "source_xinyue": True,
    "source_wegame": True,
    "source_news": True,
    "news_keywords": [
        "Q币 活动 领取",
        "免费领Q币",
        "QQ超级会员 活动 领取",
        "QQ会员 福利 活动",
        "QQ游戏中心 福利 活动",
        "WeGame 福利 活动",
        "心悦俱乐部 活动",
    ],
    "news_max_age_hours": 48,      # 只推送最近这么多小时内的新闻
    "news_title_must_have": ["Q币", "QQ会员", "超级会员", "QQ游戏", "心悦", "WeGame", "腾讯游戏"],  # 标题至少含其中一个词才推送
    "extra_pages": [
        # 例子：{"name": "某个活动合集页", "url": "https://......"}
    ],
}


# ---------------------------------------------------------------- 基础工具
def log(text):
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {text}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.environ.get("GITHUB_ACTIONS") and not CONFIG_FILE.exists():
        pass
    elif CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            log(f"config.json 格式有误，先用默认设置：{e}")
    else:
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.environ.get("PUSHPLUS_TOKEN"):
        cfg["pushplus_token"] = os.environ["PUSHPLUS_TOKEN"].strip()
    return cfg


def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_seen(seen):
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def http_get(url, timeout=15, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def push(cfg, title, html):
    token = cfg.get("pushplus_token", "").strip()
    if not token:
        log("（没填 pushplus_token，只记在日志里，不推送微信）")
        return False
    body = json.dumps({"token": token, "title": title[:100], "content": html,
                       "template": "html"}).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request("https://www.pushplus.plus/send", data=body,
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
            if res.get("code") == 200:
                return True
            log(f"微信推送被拒绝：{res.get('code')} {res.get('msg')}")
            if res.get("code") in (900, 903, 905, 999):   # token 错误 / 次数用完之类，重试无用
                return False
        except Exception as e:
            log(f"微信推送失败（第 {attempt + 1} 次）：{e}")
        time.sleep(3)
    return False


def norm_url(u):
    """去掉 via/ADTAG 之类的跟踪参数，同一个活动换个入口参数不算新活动"""
    try:
        p = urllib.parse.urlsplit(u.strip())
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if k.lower() not in ("via", "adtag", "closetgclubtopbar", "from", "wg_ad_from", "_wv", "enteranceid", "e_code")]
        return urllib.parse.urlunsplit((p.scheme.replace("http", "https") if p.scheme == "http" else p.scheme,
                                        p.netloc.lower(), p.path, urllib.parse.urlencode(q), ""))
    except Exception:
        return u.strip()


# ---------------------------------------------------------------- 来源 1：心悦俱乐部
def fetch_xinyue(cfg, ctx):
    items = []
    j = json.loads(http_get("https://bgw.xinyue.qq.com/website/website/home/banners",
                            headers={"Referer": "https://xinyue.qq.com/"}))
    for b in (j.get("data") or {}).get("list") or []:
        url = b.get("navigate_url") or ""
        title = (b.get("title") or "").strip()
        if title:
            items.append({"id": "xy|" + (norm_url(url) if url else title), "title": title,
                          "desc": (b.get("desc") or "").strip(), "url": url, "src": "心悦俱乐部"})
    j = json.loads(http_get("https://bgw.xinyue.qq.com/website/website/home/modules",
                            headers={"Referer": "https://xinyue.qq.com/"}))
    for m in (j.get("data") or {}).get("list") or []:
        if m.get("type") != 2:          # type 2 = 热门活动
            continue
        for a in m.get("data") or []:
            url = a.get("navigate_url") or ""
            title = (a.get("text_title") or "").strip()
            if title:
                items.append({"id": "xy|" + (norm_url(url) if url else title), "title": title,
                              "desc": (a.get("text_desc") or "").strip(), "url": url, "src": "心悦俱乐部"})
    if not items:
        raise RuntimeError("心悦接口没有返回任何活动，可能接口变了")
    return items


# ---------------------------------------------------------------- 浏览器（WeGame / 自定义页面）
class Browser:
    def __init__(self):
        self.pw = None
        self.browser = None

    def get(self):
        if self.browser and self.browser.is_connected():
            return self.browser
        from playwright.sync_api import sync_playwright
        if not self.pw:
            self.pw = sync_playwright().start()
        last = None
        for ch in ("msedge", "chrome", None):
            try:
                kw = {"headless": True}
                if ch:
                    kw["channel"] = ch
                self.browser = self.pw.chromium.launch(**kw)
                return self.browser
            except Exception as e:
                last = e
        raise RuntimeError(f"打不开浏览器（Edge/Chrome 都没成功）：{last}")

    def page_cards(self, url, wait_text=None, scroll=True, js=None, capture=None):
        b = self.get()
        page = b.new_page(user_agent=UA, viewport={"width": 1440, "height": 900}, locale="zh-CN")
        if capture is not None:
            page.on("request", lambda r: capture.append(r.url) if "bt_get_watch_status" in r.url else None)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if wait_text:
                try:
                    page.wait_for_selector(f"text={wait_text}", timeout=20000)
                except Exception:
                    pass
            page.wait_for_timeout(2500)
            if scroll:
                for _ in range(6):
                    page.mouse.wheel(0, 1600)
                    page.wait_for_timeout(500)
            if js:
                return page.evaluate(js)
            return page.evaluate(r"""() => {
                const out = [];
                for (const a of document.querySelectorAll('a[href]')) {
                    const href = a.href || '';
                    if (!/^https?:/.test(href)) continue;
                    const t = (a.innerText || a.title || a.getAttribute('aria-label') || '')
                                .replace(/\s+\n/g, '\n').trim();
                    let sec = '';
                    let el = a;
                    for (let i = 0; i < 6 && el; i++) {
                        el = el.parentElement;
                        const h = el && el.querySelector && el.querySelector('h1,h2,h3,h4,[class*=title]');
                        if (h && h.innerText && h.innerText.length < 20) { sec = h.innerText.trim(); break; }
                    }
                    out.push({href, text: t.slice(0, 200), sec});
                }
                return out;
            }""")
        finally:
            page.close()

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self.pw:
                self.pw.stop()
        except Exception:
            pass
        self.browser = None
        self.pw = None


ACT_HREF = re.compile(r"/act/|/cp-act/|/cp/a20|/events/|huodong|/activity|/campaign", re.I)
ACT_TEXT = re.compile(r"活动|福利|领取|免费|预约|赢|抽|礼包|Q币|限时|签到|送", re.I)


# ---------------------------------------------------------------- 来源 2：WeGame
# WeGame 商店背后的推荐位接口：17000 是客户端里的「最新活动」列表，其余是首页各个轮播 / 活动推荐位。
# 不用登录、不用开浏览器，每条都带活动页链接和一句话介绍。
WEGAME_API = "https://www.wegame.com.cn/api/v1/wegame.rail.game.PromptMarket/QueryPromptMarket"
WEGAME_LATEST_POS = 17000
WEGAME_SKIP_POS = {16000, 25000, 52000}      # 16000=新游日历，25000/52000=顶部导航图，不是活动


def _j(s):
    try:
        return json.loads(s) if isinstance(s, str) and s else (s or {})
    except Exception:
        return {}


def fetch_wegame(cfg, ctx):
    pos = list(range(1000, 100001, 1000))
    body = json.dumps({"from_src": "front", "channel_id": 0, "pos_id_list": pos,
                       "netbar_installed_game_list": []}).encode("utf-8")
    req = urllib.request.Request(WEGAME_API, data=body, headers={
        "Content-Type": "application/json", "User-Agent": UA,
        "Referer": "https://www.wegame.com.cn/store", "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    items = []
    for pl in d.get("prompt_list") or []:
        pid = pl.get("position_id")
        if pid in WEGAME_SKIP_POS:
            continue
        for x in pl.get("prompts") or []:
            t = x.get("task") or {}
            game = x.get("game") or {}
            link = _j(t.get("link"))
            mat = _j(t.get("material_json_info"))
            desc = re.sub(r"\s+", " ", (mat.get("ad_description") or mat.get("title") or "")).strip()
            gname = (game.get("game_name") or "").strip()
            tname = (t.get("title") or "").strip()
            if not gname or gname.isdigit():
                gname = tname if tname and not tname.isdigit() and tname not in ("新用户", "D") else gname
            url = link.get("url") or ""
            gid = link.get("game_id") or game.get("game_id") or ""
            if not url and gid and str(gid) != "0":
                url = f"https://www.wegame.com.cn/store/{gid}"
            if not desc:
                continue                         # 没有文案的是纯游戏推荐，不是活动
            name = gname if gname and not gname.isdigit() else ""
            title = f"{name}：{desc}" if name else desc
            tag = "最新活动" if pid == WEGAME_LATEST_POS else "首页推荐"
            when = (t.get("begin_time") or "")[:10]
            key = (norm_url(link.get("url")) if link.get("url") else f"game{gid}") + "|" + re.sub(r"\s+", "", desc)[:40]
            items.append({"id": "wg2|" + key, "title": f"【{tag}】{title}"[:120],
                          "desc": (f"上架：{when}" if tag == "最新活动" and when else ""),
                          "url": url or "https://www.wegame.com.cn/store", "src": "WeGame"})
    if not items:
        raise RuntimeError("WeGame 活动接口没有返回任何活动，可能接口变了")
    return items


# ---------------------------------------------------------------- 来源 3：新闻关键词（QQ会员 / Q币 / QQ游戏中心）
def fetch_news(cfg, ctx):
    items, ok = [], 0
    max_age = float(cfg.get("news_max_age_hours", 48)) * 3600
    for kw in cfg.get("news_keywords") or []:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": kw + " when:3d", "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"})
        try:
            root = ET.fromstring(http_get(url, timeout=20))
            ok += 1
        except Exception as e:
            log(f"新闻搜索「{kw}」失败：{e}")
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = it.findtext("pubDate") or ""
            try:
                age = time.time() - parsedate_to_datetime(pub).timestamp()
            except Exception:
                age = 0
            if not title or age > max_age:
                continue
            title = re.sub(r"\s+-\s+[^-]{1,30}$", "", title)   # 去掉末尾的「 - 来源网站」
            must = cfg.get("news_title_must_have") or []
            if must and not any(w.lower() in title.lower() for w in must):
                continue
            real = link
            items.append({"id": "news|" + re.sub(r"\s+", "", title)[:60], "title": title,
                          "desc": f"关键词：{kw}", "url": real, "src": "新闻"})
        time.sleep(1.5)
    if ok == 0:
        raise RuntimeError("新闻搜索全部失败（可能网络问题）")
    return items


# ---------------------------------------------------------------- 来源 4：自定义页面
def fetch_extra(page_cfg):
    def f(cfg, ctx):
        cards = ctx["browser"].page_cards(page_cfg["url"])
        items = []
        for c in cards:
            text = " ".join(x.strip() for x in c["text"].split("\n") if x.strip())
            if not (ACT_HREF.search(c["href"]) or (4 <= len(text) <= 80 and ACT_TEXT.search(text))):
                continue
            if not text:
                text = "（无标题活动链接）"
            items.append({"id": "pg|" + norm_url(c["href"]), "title": text[:80], "desc": "",
                          "url": c["href"], "src": page_cfg.get("name") or "自定义页面"})
        if not items:
            raise RuntimeError("页面上没找到活动链接")
        return items
    return f


# ---------------------------------------------------------------- 主循环
def build_sources(cfg):
    s = []
    if cfg.get("source_xinyue", True):
        s.append(("心悦俱乐部", fetch_xinyue))
    if cfg.get("source_wegame", True):
        s.append(("WeGame活动", fetch_wegame))
    if cfg.get("source_news", True):
        s.append(("新闻(QQ会员/Q币/QQ游戏中心)", fetch_news))
    for p in cfg.get("extra_pages") or []:
        if isinstance(p, dict) and p.get("url"):
            s.append((p.get("name") or p["url"][:40], fetch_extra(p)))
    return s


def run_once(cfg, seen, ctx, fails):
    new_items = []
    for name, fn in build_sources(cfg):
        try:
            items = fn(cfg, ctx)
        except Exception as e:
            fails[name] = fails.get(name, 0) + 1
            log(f"✗ {name} 检查失败（连续 {fails[name]} 次）：{e}")
            if name not in ("心悦俱乐部", "WeGame活动", "新闻(QQ会员/Q币/QQ游戏中心)"):
                ctx["browser"].close()          # 浏览器出问题就下次重开
            if fails[name] == 3:
                push(cfg, f"⚠ 活动监控：{name} 连续失败",
                     f"<p>{esc(name)} 已经连续 3 次检查失败，最后一次的错误：</p><p>{esc(e)}</p>"
                     f"<p>其他来源照常监控。如果一直这样，把运行日志发给 Claude 看看。</p>")
            continue
        if fails.get(name, 0) >= 3:
            log(f"✓ {name} 恢复正常")
        fails[name] = 0

        bucket = seen.setdefault(name, {})
        first = not bucket
        cnt_new = 0
        uniq = {}
        for it in items:
            uniq.setdefault(it["id"], it)
        for iid, it in uniq.items():
            if iid in bucket:
                continue
            bucket[iid] = int(time.time())
            if not first:
                new_items.append(it)
                cnt_new += 1
        # 记录太多就清理 60 天前的
        if len(bucket) > 3000:
            cutoff = time.time() - 60 * 86400
            for k in [k for k, v in bucket.items() if v < cutoff]:
                bucket.pop(k, None)
        if first:
            log(f"{name}：首次运行，记录下当前已有的 {len(uniq)} 个活动（不推送），之后出现的新活动会推送")
        else:
            log(f"{name}：共 {len(uniq)} 个，新活动 {cnt_new} 个")
        save_seen(seen)

    if new_items:
        for it in new_items:
            log(f"★ 新活动 [{it['src']}] {it['title']}  {it['url']}")
        rows = "".join(
            f"<p><b>[{esc(it['src'])}]</b> {esc(it['title'])}"
            + (f"<br><span style='color:#888'>{esc(it['desc'])}</span>" if it['desc'] else "")
            + (f"<br><a href=\"{esc(it['url'])}\">打开活动</a>" if it['url'] else "") + "</p>"
            for it in new_items[:30])
        if len(new_items) > 30:
            rows += f"<p>……还有 {len(new_items) - 30} 个，见运行日志</p>"
        first_title = new_items[0]["title"][:30]
        title = (f"新活动：{first_title}" if len(new_items) == 1
                 else f"{len(new_items)} 个新活动：{first_title}…")
        push(cfg, title, rows)


def main():
    log("=" * 50)
    log("QQ / 心悦 / WeGame 活动监控 启动")
    cfg = load_config()
    if not cfg.get("pushplus_token"):
        log("★ 还没填 PushPlus token：用记事本打开 config.json，把 token 填进 \"pushplus_token\" 的引号里，保存后重新启动")
    seen = load_seen()
    ctx = {"browser": Browser()}
    ci = "--ci" in sys.argv
    fails = seen.get("_meta", {}).get("fails", {}) if ci else {}
    last_beat = None
    test = "--once" in sys.argv or ci
    if not test and cfg.get("pushplus_token"):
        push(cfg, "活动监控已启动",
             f"<p>每 {cfg.get('interval_min', 10)} 分钟检查一次：</p><p>"
             + "<br>".join(esc(n) for n, _ in build_sources(cfg)) + "</p>")
    while True:
        cfg = load_config()      # 运行中改 config.json 下一轮就生效
        start = time.time()
        log("—— 开始检查 ——")
        try:
            run_once(cfg, seen, ctx, fails)
        except Exception:
            log("本轮出错：" + traceback.format_exc())
        if ci:
            ctx["browser"].close()
            meta = seen.setdefault("_meta", {})
            meta["fails"] = fails
            kst = datetime.now(timezone(timedelta(hours=9)))
            hb = int(cfg.get("heartbeat_hour", 9))
            if hb >= 0 and kst.hour == hb and meta.get("beat") != kst.strftime("%Y-%m-%d"):
                meta["beat"] = kst.strftime("%Y-%m-%d")
                bad = [n for n, c in fails.items() if c >= 3]
                push(cfg, "云端活动监控：今天也在运行 ✓",
                     "<p>GitHub 云端版运行正常（关机也在监控）。</p>"
                     + (f"<p>⚠ 这些来源目前有问题：{esc('、'.join(bad))}</p>" if bad else ""))
            save_seen(seen)
            log("云端单轮检查完成")
            return
        if test:
            ctx["browser"].close()
            log("测试完成（--once 模式，只跑一轮）")
            return
        hb = int(cfg.get("heartbeat_hour", 9))
        now = datetime.now()
        if hb >= 0 and now.hour == hb and last_beat != now.date():
            last_beat = now.date()
            bad = [n for n, c in fails.items() if c >= 3]
            push(cfg, "活动监控：今天也在运行 ✓",
                 "<p>程序运行正常。</p>" + (f"<p>⚠ 这些来源目前有问题：{esc('、'.join(bad))}</p>" if bad else ""))
        wait = max(60, float(cfg.get("interval_min", 10)) * 60 - (time.time() - start))
        log(f"下次检查：{datetime.fromtimestamp(time.time() + wait):%H:%M:%S}")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("已手动停止")
# -*- coding: utf-8 -*-
"""
QQ / 心悦 / WeGame 新活动监控 → PushPlus 推送到微信

监控来源：
  1. 心悦俱乐部：官网首页轮播 + 热门活动（官方接口，最准）
  2. WeGame：商店页「福利活动」「预约活动」等活动卡片（用 Edge 无界面打开页面读取）
  3. QQ会员 / 超级会员、Q币、QQ游戏中心：用 Google 新闻按关键词搜新活动
  4. 自定义页面：config.json 的 extra_pages 里加任意活动页网址，页面上出现新的活动链接就推送

第一次运行只记录当前已有的活动，不会一下子推几十条；之后出现的新活动才推送。
某个来源连续失败会推送一次提醒；每天定时推送一条「还在运行」的心跳，避免它悄悄停掉你不知道。
"""
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
SEEN_FILE = BASE / "已推送记录.json"
LOG_FILE = BASE / "运行日志.txt"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0")

DEFAULT_CONFIG = {
    "pushplus_token": "",          # 在 pushplus.plus 微信扫码登录后复制的 token
    "interval_min": 10,            # 每隔几分钟检查一次
    "heartbeat_hour": 9,           # 每天几点推送一条「还在运行」（韩国时间 / 本机时间），填 -1 关闭
    "source_xinyue": True,
    "source_wegame": True,
    "source_news": True,
    "news_keywords": [
        "Q币 活动 领取",
        "免费领Q币",
        "QQ超级会员 活动 领取",
        "QQ会员 福利 活动",
        "QQ游戏中心 福利 活动",
        "WeGame 福利 活动",
        "心悦俱乐部 活动",
    ],
    "news_max_age_hours": 48,      # 只推送最近这么多小时内的新闻
    "news_title_must_have": ["Q币", "QQ会员", "超级会员", "QQ游戏", "心悦", "WeGame", "腾讯游戏"],  # 标题至少含其中一个词才推送
    "extra_pages": [
        # 例子：{"name": "某个活动合集页", "url": "https://......"}
    ],
}


# ---------------------------------------------------------------- 基础工具
def log(text):
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {text}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.environ.get("GITHUB_ACTIONS") and not CONFIG_FILE.exists():
        pass
    elif CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            log(f"config.json 格式有误，先用默认设置：{e}")
    else:
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.environ.get("PUSHPLUS_TOKEN"):
        cfg["pushplus_token"] = os.environ["PUSHPLUS_TOKEN"].strip()
    return cfg


def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_seen(seen):
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def http_get(url, timeout=15, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def push(cfg, title, html):
    token = cfg.get("pushplus_token", "").strip()
    if not token:
        log("（没填 pushplus_token，只记在日志里，不推送微信）")
        return False
    body = json.dumps({"token": token, "title": title[:100], "content": html,
                       "template": "html"}).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request("https://www.pushplus.plus/send", data=body,
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read().decode("utf-8", "replace"))
            if res.get("code") == 200:
                return True
            log(f"微信推送被拒绝：{res.get('code')} {res.get('msg')}")
            if res.get("code") in (900, 903, 905, 999):   # token 错误 / 次数用完之类，重试无用
                return False
        except Exception as e:
            log(f"微信推送失败（第 {attempt + 1} 次）：{e}")
        time.sleep(3)
    return False


def norm_url(u):
    """去掉 via/ADTAG 之类的跟踪参数，同一个活动换个入口参数不算新活动"""
    try:
        p = urllib.parse.urlsplit(u.strip())
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if k.lower() not in ("via", "adtag", "closetgclubtopbar", "from", "_wv", "enteranceid", "e_code")]
        return urllib.parse.urlunsplit((p.scheme.replace("http", "https") if p.scheme == "http" else p.scheme,
                                        p.netloc.lower(), p.path, urllib.parse.urlencode(q), ""))
    except Exception:
        return u.strip()


# ---------------------------------------------------------------- 来源 1：心悦俱乐部
def fetch_xinyue(cfg, ctx):
    items = []
    j = json.loads(http_get("https://bgw.xinyue.qq.com/website/website/home/banners",
                            headers={"Referer": "https://xinyue.qq.com/"}))
    for b in (j.get("data") or {}).get("list") or []:
        url = b.get("navigate_url") or ""
        title = (b.get("title") or "").strip()
        if title:
            items.append({"id": "xy|" + (norm_url(url) if url else title), "title": title,
                          "desc": (b.get("desc") or "").strip(), "url": url, "src": "心悦俱乐部"})
    j = json.loads(http_get("https://bgw.xinyue.qq.com/website/website/home/modules",
                            headers={"Referer": "https://xinyue.qq.com/"}))
    for m in (j.get("data") or {}).get("list") or []:
        if m.get("type") != 2:          # type 2 = 热门活动
            continue
        for a in m.get("data") or []:
            url = a.get("navigate_url") or ""
            title = (a.get("text_title") or "").strip()
            if title:
                items.append({"id": "xy|" + (norm_url(url) if url else title), "title": title,
                              "desc": (a.get("text_desc") or "").strip(), "url": url, "src": "心悦俱乐部"})
    if not items:
        raise RuntimeError("心悦接口没有返回任何活动，可能接口变了")
    return items


# ---------------------------------------------------------------- 浏览器（WeGame / 自定义页面）
class Browser:
    def __init__(self):
        self.pw = None
        self.browser = None

    def get(self):
        if self.browser and self.browser.is_connected():
            return self.browser
        from playwright.sync_api import sync_playwright
        if not self.pw:
            self.pw = sync_playwright().start()
        last = None
        for ch in ("msedge", "chrome", None):
            try:
                kw = {"headless": True}
                if ch:
                    kw["channel"] = ch
                self.browser = self.pw.chromium.launch(**kw)
                return self.browser
            except Exception as e:
                last = e
        raise RuntimeError(f"打不开浏览器（Edge/Chrome 都没成功）：{last}")

    def page_cards(self, url, wait_text=None, scroll=True, js=None, capture=None):
        b = self.get()
        page = b.new_page(user_agent=UA, viewport={"width": 1440, "height": 900}, locale="zh-CN")
        if capture is not None:
            page.on("request", lambda r: capture.append(r.url) if "bt_get_watch_status" in r.url else None)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if wait_text:
                try:
                    page.wait_for_selector(f"text={wait_text}", timeout=20000)
                except Exception:
                    pass
            page.wait_for_timeout(2500)
            if scroll:
                for _ in range(6):
                    page.mouse.wheel(0, 1600)
                    page.wait_for_timeout(500)
            if js:
                return page.evaluate(js)
            return page.evaluate(r"""() => {
                const out = [];
                for (const a of document.querySelectorAll('a[href]')) {
                    const href = a.href || '';
                    if (!/^https?:/.test(href)) continue;
                    const t = (a.innerText || a.title || a.getAttribute('aria-label') || '')
                                .replace(/\s+\n/g, '\n').trim();
                    let sec = '';
                    let el = a;
                    for (let i = 0; i < 6 && el; i++) {
                        el = el.parentElement;
                        const h = el && el.querySelector && el.querySelector('h1,h2,h3,h4,[class*=title]');
                        if (h && h.innerText && h.innerText.length < 20) { sec = h.innerText.trim(); break; }
                    }
                    out.push({href, text: t.slice(0, 200), sec});
                }
                return out;
            }""")
        finally:
            page.close()

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self.pw:
                self.pw.stop()
        except Exception:
            pass
        self.browser = None
        self.pw = None


ACT_HREF = re.compile(r"/act/|/cp-act/|/cp/a20|/events/|huodong|/activity|/campaign", re.I)
ACT_TEXT = re.compile(r"活动|福利|领取|免费|预约|赢|抽|礼包|Q币|限时|签到|送", re.I)


# ---------------------------------------------------------------- 来源 2：WeGame
WEGAME_JS = r"""() => {
  const NOISE = /^(热度榜|TOP|免费开玩|预约|立即预约|购买|现已上线|新游前瞻|重大测试|敬请期待|时长付费)$|^热度榜|^[\d.]+$|万人已预约|^¥|^折$/;
  const leaves = el => [...el.querySelectorAll('*')].filter(x => !x.childElementCount)
                        .map(x => (x.textContent || '').trim()).filter(Boolean);
  const out = [], seen = new Set();
  for (const e of document.querySelectorAll('div,span,i,em,p,b')) {
    if (e.childElementCount) continue;
    const tag = (e.textContent || '').trim();
    if (!/^(福利活动|预约活动|限时活动|限时福利)$/.test(tag)) continue;
    let box = e, L = [];
    for (let i = 0; i < 7 && box.parentElement; i++) {
      box = box.parentElement;
      L = leaves(box).filter(x => x !== tag && !NOISE.test(x));
      if (L.length >= 1 && i >= 1) break;
    }
    const title = L.slice(0, 2).join(' ').slice(0, 80);
    let a = e.closest('a') || box.querySelector('a[href]');
    let p = box;
    for (let i = 0; !a && i < 3 && p.parentElement; i++) { p = p.parentElement; a = p.closest('a'); }
    const k = tag + title;
    if (!title || seen.has(k)) continue;
    seen.add(k);
    const grp = e.closest('.gbanner-info-group');
    const gi = grp ? [...document.querySelectorAll('.gbanner-info-group')].indexOf(grp) : -1;
    out.push({tag, title, href: a ? a.href : '', gi});
  }
  for (const a of document.querySelectorAll('a[href*="wegame.com.cn/act/"]')) {
    const k = 'act' + a.href;
    if (seen.has(k)) continue;
    seen.add(k);
    out.push({tag: '活动页', title: (a.innerText || a.title || '').trim().slice(0, 60), href: a.href, gi: -1});
  }
  return out;
}"""


def fetch_wegame(cfg, ctx):
    store = "https://www.wegame.com.cn/store/"
    reqs = []
    cards = ctx["browser"].page_cards(store, wait_text="预约活动", js=WEGAME_JS, capture=reqs)
    banner_ids = []   # 顶部轮播图对应的游戏 id（按轮播顺序），轮播图本身没有链接
    for u in reqs:
        try:
            p = json.loads(urllib.parse.unquote(urllib.parse.urlsplit(u).query.split("p=", 1)[1]))
            if "uid" not in p:
                banner_ids = [str(x) for x in p.get("dst_list") or []]
                break
        except Exception:
            pass
    items = []
    for c in cards:
        gi = c.get("gi", -1)
        if not c["href"] and 0 <= gi < len(banner_ids):
            c["href"] = f"https://www.wegame.com.cn/store/{banner_ids[gi]}"
        title = c["title"] or c["href"].rstrip("/").rsplit("/", 1)[-1]
        key = (norm_url(c["href"]) + "|" if c["tag"] == "活动页" else "") + c["tag"] + "|" + title
        items.append({"id": "wg|" + key, "title": f"【{c['tag']}】{title}",
                      "desc": "", "url": c["href"] or store, "src": "WeGame"})
    if not items:
        raise RuntimeError("WeGame 商店页没读到活动卡片，可能页面改版了")
    return items


# ---------------------------------------------------------------- 来源 3：新闻关键词（QQ会员 / Q币 / QQ游戏中心）
def fetch_news(cfg, ctx):
    items, ok = [], 0
    max_age = float(cfg.get("news_max_age_hours", 48)) * 3600
    for kw in cfg.get("news_keywords") or []:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": kw + " when:3d", "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"})
        try:
            root = ET.fromstring(http_get(url, timeout=20))
            ok += 1
        except Exception as e:
            log(f"新闻搜索「{kw}」失败：{e}")
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = it.findtext("pubDate") or ""
            try:
                age = time.time() - parsedate_to_datetime(pub).timestamp()
            except Exception:
                age = 0
            if not title or age > max_age:
                continue
            title = re.sub(r"\s+-\s+[^-]{1,30}$", "", title)   # 去掉末尾的「 - 来源网站」
            must = cfg.get("news_title_must_have") or []
            if must and not any(w.lower() in title.lower() for w in must):
                continue
            real = link
            items.append({"id": "news|" + re.sub(r"\s+", "", title)[:60], "title": title,
                          "desc": f"关键词：{kw}", "url": real, "src": "新闻"})
        time.sleep(1.5)
    if ok == 0:
        raise RuntimeError("新闻搜索全部失败（可能网络问题）")
    return items


# ---------------------------------------------------------------- 来源 4：自定义页面
def fetch_extra(page_cfg):
    def f(cfg, ctx):
        cards = ctx["browser"].page_cards(page_cfg["url"])
        items = []
        for c in cards:
            text = " ".join(x.strip() for x in c["text"].split("\n") if x.strip())
            if not (ACT_HREF.search(c["href"]) or (4 <= len(text) <= 80 and ACT_TEXT.search(text))):
                continue
            if not text:
                text = "（无标题活动链接）"
            items.append({"id": "pg|" + norm_url(c["href"]), "title": text[:80], "desc": "",
                          "url": c["href"], "src": page_cfg.get("name") or "自定义页面"})
        if not items:
            raise RuntimeError("页面上没找到活动链接")
        return items
    return f


# ---------------------------------------------------------------- 主循环
def build_sources(cfg):
    s = []
    if cfg.get("source_xinyue", True):
        s.append(("心悦俱乐部", fetch_xinyue))
    if cfg.get("source_wegame", True):
        s.append(("WeGame", fetch_wegame))
    if cfg.get("source_news", True):
        s.append(("新闻(QQ会员/Q币/QQ游戏中心)", fetch_news))
    for p in cfg.get("extra_pages") or []:
        if isinstance(p, dict) and p.get("url"):
            s.append((p.get("name") or p["url"][:40], fetch_extra(p)))
    return s


def run_once(cfg, seen, ctx, fails):
    new_items = []
    for name, fn in build_sources(cfg):
        try:
            items = fn(cfg, ctx)
        except Exception as e:
            fails[name] = fails.get(name, 0) + 1
            log(f"✗ {name} 检查失败（连续 {fails[name]} 次）：{e}")
            if name == "WeGame" or name not in ("心悦俱乐部", "新闻(QQ会员/Q币/QQ游戏中心)"):
                ctx["browser"].close()          # 浏览器出问题就下次重开
            if fails[name] == 3:
                push(cfg, f"⚠ 活动监控：{name} 连续失败",
                     f"<p>{esc(name)} 已经连续 3 次检查失败，最后一次的错误：</p><p>{esc(e)}</p>"
                     f"<p>其他来源照常监控。如果一直这样，把运行日志发给 Claude 看看。</p>")
            continue
        if fails.get(name, 0) >= 3:
            log(f"✓ {name} 恢复正常")
        fails[name] = 0

        bucket = seen.setdefault(name, {})
        first = not bucket
        cnt_new = 0
        uniq = {}
        for it in items:
            uniq.setdefault(it["id"], it)
        for iid, it in uniq.items():
            if iid in bucket:
                continue
            bucket[iid] = int(time.time())
            if not first:
                new_items.append(it)
                cnt_new += 1
        # 记录太多就清理 60 天前的
        if len(bucket) > 3000:
            cutoff = time.time() - 60 * 86400
            for k in [k for k, v in bucket.items() if v < cutoff]:
                bucket.pop(k, None)
        if first:
            log(f"{name}：首次运行，记录下当前已有的 {len(uniq)} 个活动（不推送），之后出现的新活动会推送")
        else:
            log(f"{name}：共 {len(uniq)} 个，新活动 {cnt_new} 个")
        save_seen(seen)

    if new_items:
        for it in new_items:
            log(f"★ 新活动 [{it['src']}] {it['title']}  {it['url']}")
        rows = "".join(
            f"<p><b>[{esc(it['src'])}]</b> {esc(it['title'])}"
            + (f"<br><span style='color:#888'>{esc(it['desc'])}</span>" if it['desc'] else "")
            + (f"<br><a href=\"{esc(it['url'])}\">打开活动</a>" if it['url'] else "") + "</p>"
            for it in new_items[:30])
        if len(new_items) > 30:
            rows += f"<p>……还有 {len(new_items) - 30} 个，见运行日志</p>"
        first_title = new_items[0]["title"][:30]
        title = (f"新活动：{first_title}" if len(new_items) == 1
                 else f"{len(new_items)} 个新活动：{first_title}…")
        push(cfg, title, rows)


def main():
    log("=" * 50)
    log("QQ / 心悦 / WeGame 活动监控 启动")
    cfg = load_config()
    if not cfg.get("pushplus_token"):
        log("★ 还没填 PushPlus token：用记事本打开 config.json，把 token 填进 \"pushplus_token\" 的引号里，保存后重新启动")
    seen = load_seen()
    ctx = {"browser": Browser()}
    ci = "--ci" in sys.argv
    fails = seen.get("_meta", {}).get("fails", {}) if ci else {}
    last_beat = None
    test = "--once" in sys.argv or ci
    if not test and cfg.get("pushplus_token"):
        push(cfg, "活动监控已启动",
             f"<p>每 {cfg.get('interval_min', 10)} 分钟检查一次：</p><p>"
             + "<br>".join(esc(n) for n, _ in build_sources(cfg)) + "</p>")
    while True:
        cfg = load_config()      # 运行中改 config.json 下一轮就生效
        start = time.time()
        log("—— 开始检查 ——")
        try:
            run_once(cfg, seen, ctx, fails)
        except Exception:
            log("本轮出错：" + traceback.format_exc())
        if ci:
            ctx["browser"].close()
            meta = seen.setdefault("_meta", {})
            meta["fails"] = fails
            kst = datetime.now(timezone(timedelta(hours=9)))
            hb = int(cfg.get("heartbeat_hour", 9))
            if hb >= 0 and kst.hour == hb and meta.get("beat") != kst.strftime("%Y-%m-%d"):
                meta["beat"] = kst.strftime("%Y-%m-%d")
                bad = [n for n, c in fails.items() if c >= 3]
                push(cfg, "云端活动监控：今天也在运行 ✓",
                     "<p>GitHub 云端版运行正常（关机也在监控）。</p>"
                     + (f"<p>⚠ 这些来源目前有问题：{esc('、'.join(bad))}</p>" if bad else ""))
            save_seen(seen)
            log("云端单轮检查完成")
            return
        if test:
            ctx["browser"].close()
            log("测试完成（--once 模式，只跑一轮）")
            return
        hb = int(cfg.get("heartbeat_hour", 9))
        now = datetime.now()
        if hb >= 0 and now.hour == hb and last_beat != now.date():
            last_beat = now.date()
            bad = [n for n, c in fails.items() if c >= 3]
            push(cfg, "活动监控：今天也在运行 ✓",
                 "<p>程序运行正常。</p>" + (f"<p>⚠ 这些来源目前有问题：{esc('、'.join(bad))}</p>" if bad else ""))
        wait = max(60, float(cfg.get("interval_min", 10)) * 60 - (time.time() - start))
        log(f"下次检查：{datetime.fromtimestamp(time.time() + wait):%H:%M:%S}")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("已手动停止")
