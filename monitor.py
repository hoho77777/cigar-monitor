# -*- coding: utf-8 -*-
"""库存监控引擎：抓取层 + 站点适配器 + 通用兜底判断。"""
import re
import json
import time
import threading
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from config import REQUEST_TIMEOUT, CF_RETRIES, CF_RETRY_WAIT, NETWORK_RETRIES

try:
    from curl_cffi import requests as cffi_requests
except Exception:  # pragma: no cover
    cffi_requests = None

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,de;q=0.8,fr;q=0.7,zh-CN;q=0.6",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
}

# 通用兜底关键词（仅用于未知站点，且在页面可见文本上匹配）
OUT_KEYWORDS = [
    "out of stock", "sold out", "out-of-stock", "notify me", "back in stock soon",
    "email when stock available", "notify when available",
    "ausverkauft", "demnächst verfügbar", "nicht vorrätig",
    "rupture de stock", "agotado", "sin stock", "esaurito",
    # 中文站点缺货词（WooCommerce 汉化店常见）
    "无货", "缺货", "已售罄", "售罄", "暂时缺货", "补货通知", "到货通知",
]
IN_KEYWORDS = [
    "add to cart", "in stock", "in-stock", "buy now",
    "in den warenkorb", "ajouter au panier", "en stock", "añadir al carrito", "disponibile",
]

# 已知域名 -> 适配器
DOMAIN_ADAPTERS = {
    "cigars-of-cuba.com": "coc",
    "cigarone.com": "cigarone",
    "c-cigars.de": "shopify",
    "alpscigar.com": "woocommerce",
    "thecigar.com": "prestashop",
    "tecon-gmbh.de": "tecon",
    "zacigars.com": "woocommerce",
}


# ---------------- 抓取层 ----------------
def _fetch_normal(url):
    r = requests.get(url, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
    return r.text, r.status_code


def _is_cloudflare_block(status, text):
    low = (text or "").lower()
    if "just a moment" in low or "cf-challenge" in low or "challenge-platform" in low:
        return True
    # Cloudflare 速率限制（429，正文 local_rate_limited）：浏览器指纹可绕过，需降级
    if "local_rate_limited" in low:
        return True
    if status in (403, 503) and "cloudflare" in low:
        return True
    return False


def _fetch_cloudflare(url):
    if cffi_requests is None:
        raise RuntimeError("curl_cffi 未安装，无法访问带 Cloudflare 防护的站点")
    # macOS 的 WKWebView 用透明窗口渲染，能过 Cloudflare；但先用 curl_cffi
    # 打一次会触发站点风控，导致紧接着的 WebView 也一直停在挑战页。
    # 因此 Mac 上对已知兜底域名直接用浏览器，不再先发直连请求。
    if browser_first and browser_fetch_hook is not None and _is_browser_fallback_domain(url):
        try:
            html = browser_fetch_hook(url, timeout=BROWSER_FETCH_TIMEOUT)
        except Exception:
            html = None
        if html:
            return html, 200
        raise RuntimeError(
            "站点启用了 Cloudflare 人机验证，浏览器兜底未通过，"
            "建议稍后重试或手动查看"
        )
    session = cffi_requests.Session(impersonate="safari17_0")
    last_status = None
    last_text = ""
    challenge = False
    for i in range(CF_RETRIES):
        r = session.get(url, timeout=REQUEST_TIMEOUT)
        last_status = r.status_code
        last_text = r.text or ""
        if r.status_code == 200 and "just a moment" not in last_text.lower():
            return r.text, r.status_code
        # 429 是限流，不归浏览器兜底管；交给 app 层 5→10→20 分钟退避
        if last_status != 429 and _is_cloudflare_block(last_status, last_text):
            challenge = True
            # 已知需要浏览器兜底的域名：第一次确认是 challenge 就交给 WebView，
            # 不再空等 6 轮指纹重试
            if browser_fetch_hook is not None and _is_browser_fallback_domain(url):
                break
        time.sleep(CF_RETRY_WAIT)

    if challenge and browser_fetch_hook is not None and _is_browser_fallback_domain(url):
        try:
            html = browser_fetch_hook(url, timeout=BROWSER_FETCH_TIMEOUT)
        except Exception:
            html = None
        if html:
            return html, 200
        raise RuntimeError(
            "站点启用了 Cloudflare 人机验证，浏览器兜底未通过，"
            "建议稍后重试或手动查看"
        )

    raise RuntimeError(
        f"站点启用了 Cloudflare 人机验证（需浏览器执行 JS，最后 HTTP {last_status}），"
        "程序无法抓取，建议换用其他站点或手动查看"
    )


# 已知稳定拦截/指纹限流的站点，直接走浏览器指纹，省去一次失败请求
CF_DIRECT_DOMAINS = ("alpscigar.com", "c-cigars.de")

# Cloudflare 人机验证无法靠指纹通过时，仅这些域名允许用隐藏 WebView 兜底
BROWSER_FALLBACK_DOMAINS = ("alpscigar.com",)
BROWSER_FETCH_TIMEOUT = 60
browser_fetch_hook = None       # desktop.py 注册：用 WebView 取渲染后的 HTML
browser_first = False           # macOS：已知兜底域名直接走 WebView，避免直连触发风控
browser_gui_ready = threading.Event()


def _is_browser_fallback_domain(url):
    domain = urlparse(url).netloc.lower().replace("www.", "")
    return any(domain.endswith(d) for d in BROWSER_FALLBACK_DOMAINS)

# 网络异常退避（429 不在此重试：单轮零重试，由 app 层站点级退避统一处理）
TRANSIENT_BACKOFF = 4


def _fetch_normal_retry(url):
    """普通抓取。任何 HTTP 响应（含 429）立即返回、单轮只发一次；仅对网络异常少量重试。"""
    last_err = None
    for attempt in range(NETWORK_RETRIES):
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
            return r.text, r.status_code
        except requests.RequestException as e:
            last_err = e
            if attempt < NETWORK_RETRIES - 1:
                time.sleep(TRANSIENT_BACKOFF)
    raise last_err


def fetch(url):
    domain = urlparse(url).netloc.lower()
    if any(d in domain for d in CF_DIRECT_DOMAINS):
        return _fetch_cloudflare(url)
    try:
        text, code = _fetch_normal_retry(url)
        if not _is_cloudflare_block(code, text):
            return text, code
    except requests.RequestException:
        pass
    # 普通抓取被 Cloudflare 拦截或网络异常，自动降级浏览器指纹
    return _fetch_cloudflare(url)


def fetch_page_title(url):
    """添加监控项时用于自动获取商品名称。"""
    try:
        text, _ = fetch(url)
        soup = BeautifulSoup(text, "html.parser")
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            return re.sub(r"\s+", " ", og["content"]).strip()
        if soup.title and soup.title.get_text(strip=True):
            return re.sub(r"\s+", " ", soup.title.get_text(strip=True)).strip()
    except Exception:
        pass
    return ""


# ---------------- 结构化数据 ----------------
def _map_schema(value):
    v = str(value).lower()
    if "outofstock" in v or "soldout" in v:
        return "out_of_stock"
    if "instock" in v:
        return "in_stock"
    if "preorder" in v or "presale" in v:
        return "out_of_stock"
    return None


def _walk_for_availability(node):
    """递归遍历 JSON-LD，返回第一个 availability 映射结果。"""
    if isinstance(node, dict):
        if "availability" in node:
            mapped = _map_schema(node["availability"])
            if mapped:
                return mapped
        for v in node.values():
            found = _walk_for_availability(v)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _walk_for_availability(item)
            if found:
                return found
    return None


def _loads_lenient(raw):
    """宽松解析 JSON-LD：允许字符串内控制字符；仍失败则转义控制字符兜底。"""
    try:
        return json.loads(raw, strict=False)
    except Exception:
        cleaned = re.sub(r"[\x00-\x1f]", lambda m: "\\u%04x" % ord(m.group()), raw)
        return json.loads(cleaned, strict=False)


def check_jsonld(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = _loads_lenient(tag.string or "")
        except Exception:
            continue
        mapped = _walk_for_availability(data)
        if mapped:
            return mapped
    return None


def _kw_hit(keyword, text):
    """关键词命中判断：英文按词边界匹配，避免 en stock 误中 when stock 这类子串。"""
    if re.search(r"[a-z]", keyword):
        return re.search(
            r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])", text
        ) is not None
    return keyword in text


# 页面货币符号 -> ISO 代码（WooCommerce 价格块兜底用）
_CURRENCY_SYMBOLS = {
    "€": "EUR", "£": "GBP", "$": "USD", "US$": "USD", "HK$": "HKD",
    "S$": "SGD", "¥": "CNY", "Fr": "CHF", "CHF": "CHF", "kr": "DKK",
}


def _parse_price_number(raw):
    """解析 1,234.56 / 1.234,56 / 293.34 等价格写法。"""
    s = re.sub(r"[^0-9,.]", "", raw or "")
    if not s:
        return None
    if "," in s and "." in s:
        dec = max(s.rfind(","), s.rfind("."))
        head = s[:dec].replace(",", "").replace(".", "")
        tail = re.sub(r"[^0-9]", "", s[dec + 1:])
        s = head + "." + tail
    elif "," in s:
        parts = s.split(",")
        s = (parts[0] + "." + parts[1]) if len(parts) == 2 and len(parts[1]) <= 2 \
            else s.replace(",", "")
    elif s.count(".") > 1:
        parts = s.split(".")
        s = "".join(parts[:-1]) + "." + parts[-1]
    try:
        return float(s)
    except ValueError:
        return None


def _extract_woo_price(soup):
    """从 WooCommerce 价格块取 (price, currency)，供无 JSON-LD 的站点兜底。"""
    el = soup.select_one("p.price .woocommerce-Price-amount, "
                         ".summary .price .woocommerce-Price-amount")
    if not el:
        return None
    price = _parse_price_number(el.get_text(" ", strip=True))
    if price is None:
        return None
    cur = ""
    sym = el.select_one(".woocommerce-Price-currencySymbol")
    if sym:
        cur = _CURRENCY_SYMBOLS.get(sym.get_text(strip=True), "")
    return price, cur


def _woo_variation_stock(soup):
    """WooCommerce 变量商品：库存写在 data-product_variations JSON，页面可能没有 p.stock。"""
    form = soup.select_one("form.variations_form")
    if not form:
        return None, ""
    raw = form.get("data-product_variations")
    if not raw:
        return None, ""
    try:
        variations = json.loads(raw)
    except Exception:
        return None, ""
    if not isinstance(variations, list) or not variations:
        return None, ""

    total = len(variations)
    in_stock = [v for v in variations if v.get("is_in_stock")]
    sample = ""
    if not in_stock:
        for v in variations:
            html = v.get("availability_html") or ""
            if not html:
                continue
            node = BeautifulSoup(html, "html.parser")
            stock = node.select_one("p.stock")
            text = (stock or node).get_text(" ", strip=True)
            text = re.sub(r"\s+", " ", text)
            if text:
                sample = text[:60]
                break
        detail = f"WooCommerce 变量商品：全部 {total} 个规格无货"
        if sample:
            detail += f"（{sample}）"
        return "out_of_stock", detail
    if len(in_stock) == total:
        return "in_stock", f"WooCommerce 变量商品：全部 {total} 个规格有货"
    return "in_stock", f"WooCommerce 变量商品：{len(in_stock)}/{total} 个规格有货"


def _check_woo_stock(soup):
    """WooCommerce 标准库存标记 p.stock：结构信号优先于页面文案。"""
    stock = soup.select_one("p.stock")
    if stock:
        classes = stock.get("class", [])
        text = re.sub(r"\s+", " ", stock.get_text(" ", strip=True)) or "p.stock"
        if "out-of-stock" in classes:
            return "out_of_stock", f"WooCommerce 库存标记：{text}"
        if "in-stock" in classes:
            return "in_stock", f"WooCommerce 库存标记：{text}"

    # 变量商品没有可见 p.stock 时，读 variations JSON
    status, detail = _woo_variation_stock(soup)
    if status:
        return status, detail

    # 最后用商品容器 class 兜底（WooCommerce 会在全缺货/有货时加 class）
    product = soup.select_one("div.product.type-product")
    if product:
        classes = product.get("class", [])
        if "outofstock" in classes:
            return "out_of_stock", "WooCommerce 商品状态：outofstock"
        if "instock" in classes:
            return "in_stock", "WooCommerce 商品状态：instock"
    return None, ""


def _walk_for_price(node):
    """递归遍历 JSON-LD，返回第一个有效 (price, currency)。"""
    if isinstance(node, dict):
        raw_price = node.get("price")
        if raw_price is not None:
            try:
                price = float(str(raw_price).replace(",", "").strip())
                cur = node.get("priceCurrency") or node.get("currency") or ""
                return price, str(cur).upper()
            except (ValueError, TypeError):
                pass
        for v in node.values():
            found = _walk_for_price(v)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _walk_for_price(item)
            if found:
                return found
    return None


def extract_quantity(name):
    """从商品名称推断一盒支数；无法识别时按单支 1。"""
    text = (name or "").lower()
    for pat in (r"box of\s+(\d+)", r"pack of\s+(\d+)", r"(\d+)\s*sticks?",
                r"(\d+)\s*cigars?", r"(\d+)\s*count"):
        m = re.search(pat, text)
        if m:
            return int(m.group(1))
    return 1


def extract_product_info(soup, name):
    """提取价格（总价）/货币/支数，供到手价计算。"""
    price, currency = None, ""
    # 1. JSON-LD
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = _loads_lenient(tag.string or "")
        except Exception:
            continue
        found = _walk_for_price(data)
        if found:
            price, currency = found
            break
    # 2. meta 标记兜底
    if price is None:
        m = (soup.find("meta", attrs={"itemprop": "price"})
             or soup.find("meta", attrs={"property": "product:price:amount"}))
        if m and m.get("content"):
            try:
                price = float(m["content"].replace(",", "").strip())
            except (ValueError, TypeError):
                pass
        cm = (soup.find("meta", attrs={"itemprop": "priceCurrency"})
              or soup.find("meta", attrs={"property": "product:price:currency"}))
        if cm and cm.get("content"):
            currency = cm["content"]
    # 3. WooCommerce 价格块兜底（无 JSON-LD / meta 的站点，如 za-cigars）
    if price is None:
        found = _extract_woo_price(soup)
        if found:
            price, currency = found
    return {"price": price, "currency": (currency or "").upper(),
            "quantity": extract_quantity(name)}


# ---------------- 站点适配器 ----------------
def _check_coc(soup):
    block = soup.select_one("li.stock-availability")
    if block:
        text = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
        low = text.lower()
        if "out of stock" in low:
            return "out_of_stock", text
        if "in stock" in low:
            return "in_stock", text
    meta = soup.select_one('meta[itemprop="availability"]')
    if meta and meta.get("content"):
        mapped = _map_schema(meta["content"])
        if mapped:
            return mapped, meta["content"].strip()
    return None, "未找到库存标记"


def _check_cigarone(soup):
    btns = soup.select("button.add-to-cart")
    if not btns:
        return None, "未找到加购按钮"
    if all(b.has_attr("disabled") for b in btns):
        return "out_of_stock", f"{len(btns)} 个加购按钮均为禁用状态"
    return "in_stock", "加购按钮可点击"


def _check_woocommerce(soup):
    status, detail = _check_woo_stock(soup)
    if status:
        return status, detail
    mapped = check_jsonld(soup)
    if mapped:
        return mapped, "JSON-LD 结构化数据"
    return None, "未找到库存标记"


def _check_prestashop(soup):
    # 该类站点 JSON-LD 可能不准，以缺货元素和加购按钮为准
    if soup.select_one(".product-out-of-stock"):
        return "out_of_stock", "商品缺货标记（product-out-of-stock）"
    btn = soup.select_one("button.add-to-cart")
    if btn:
        btn_text = re.sub(r"\s+", " ", btn.get_text(" ", strip=True)).lower()
        if btn.has_attr("disabled") or "out of stock" in btn_text:
            return "out_of_stock", "加购按钮禁用 / 显示 Out of stock"
        return "in_stock", "加购按钮可点击"
    if soup.select_one(".product-add-to-cart"):
        return "in_stock", "商品可加购"
    return None, "未找到库存标记"


def _check_shopify(soup):
    """Shopify 站点（如 c-cigars.de）：JSON-LD 优先，加购按钮兜底。"""
    # 1. JSON-LD 结构化数据
    mapped = check_jsonld(soup)
    if mapped:
        return mapped, "JSON-LD 结构化数据"

    # 2. 产品表单的加购按钮：disabled / Ausverkauft 即缺货
    form = soup.select_one('form[action*="/cart/add"]')
    if form:
        btn = form.select_one("button, input[type=submit]")
        if btn is not None:
            btxt = re.sub(r"\s+", " ", btn.get_text(" ", strip=True)).lower()
            if btn.has_attr("disabled") or "ausverkauft" in btxt or "sold out" in btxt:
                label = btxt.strip() or "禁用"
                return "out_of_stock", f"加购按钮禁用/缺货（{label}）"
            return "in_stock", "加购按钮可点击"

    # 3. 可见文本兜底（多语言缺货词）
    visible = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).lower()
    for kw in ("ausverkauft", "nicht vorrätig", "sold out", "out of stock",
               "无货", "缺货", "已售罄", "售罄"):
        if _kw_hit(kw, visible):
            return "out_of_stock", f"关键词“{kw}”"
    return None, "未找到库存标记"


def _check_tecon(soup):
    """tecon-gmbh.de（Estervals Pipe House）：库存写在 "Delivery time:" 行。"""
    for b in soup.find_all(["b", "strong"]):
        label = re.sub(r"\s+", " ", b.get_text(" ", strip=True)).lower()
        if "delivery time" not in label:
            continue
        row = b.find_parent("div", class_="details_row") or b.parent
        cells = row.select("div.details_cell") if row is not None else []
        if len(cells) < 2:
            return None, "配送状态行结构异常"
        val = re.sub(r"\s+", " ", cells[1].get_text(" ", strip=True))
        low = val.lower()
        if any(k in low for k in ("not available", "not in stock", "sold out",
                                  "ausverkauft", "vergriffen", "nicht verfügbar")):
            return "out_of_stock", f"配送状态：{val}"
        if any(k in low for k in ("available", "in stock", "auf lager", "verfügbar")):
            return "in_stock", f"配送状态：{val}"
        if val:
            return None, f"配送状态未识别：{val}"
        return None, "配送状态为空"
    # 兜底：整页可见文本里找配送状态
    visible = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).lower()
    if "delivery time: available" in visible:
        return "in_stock", "配送状态：available"
    return None, "未找到配送状态字段"


def _split_keywords(raw):
    return [x.strip().lower() for x in re.split(r"[;,，；\n]+", raw or "") if x.strip()]


def _check_generic(soup, product):
    # 0. 结构信号优先：WooCommerce 的 p.stock 才是真实库存状态
    status, detail = _check_woo_stock(soup)
    if status:
        return status, detail

    # 1. 优先 JSON-LD
    mapped = check_jsonld(soup)
    if mapped:
        return mapped, "JSON-LD 结构化数据"

    visible = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).lower()

    # 2. 自定义关键词
    for kw in _split_keywords(product.get("out_keywords")):
        if _kw_hit(kw, visible):
            return "out_of_stock", f"自定义缺货词“{kw}”"
    for kw in _split_keywords(product.get("in_keywords")):
        if _kw_hit(kw, visible):
            return "in_stock", f"自定义有货词“{kw}”"

    # 3. 内置多语言关键词（缺货词优先）
    for kw in OUT_KEYWORDS:
        if _kw_hit(kw, visible):
            return "out_of_stock", f"关键词“{kw}”"
    for kw in IN_KEYWORDS:
        if _kw_hit(kw, visible):
            return "in_stock", f"关键词“{kw}”"
    return None, "页面无可用库存标记，建议配置自定义关键词"


def pick_adapter(product):
    adapter = product.get("adapter") or "auto"
    if adapter != "auto":
        return adapter
    domain = urlparse(product["url"]).netloc.lower().replace("www.", "")
    for d, a in DOMAIN_ADAPTERS.items():
        if domain.endswith(d):
            return a
    return "generic"


def check_product(product):
    """返回 (status, detail, http_code, info)；status: in_stock/out_of_stock/unknown。"""
    text, code = fetch(product["url"])
    soup = BeautifulSoup(text, "html.parser")
    adapter = pick_adapter(product)

    if adapter == "coc":
        status, detail = _check_coc(soup)
    elif adapter == "cigarone":
        status, detail = _check_cigarone(soup)
    elif adapter == "woocommerce":
        status, detail = _check_woocommerce(soup)
    elif adapter == "prestashop":
        status, detail = _check_prestashop(soup)
    elif adapter == "shopify":
        status, detail = _check_shopify(soup)
    elif adapter == "tecon":
        status, detail = _check_tecon(soup)
    elif adapter == "jsonld":
        status = check_jsonld(soup)
        detail = "JSON-LD 结构化数据" if status else "JSON-LD 中无库存信息"
    else:
        status, detail = _check_generic(soup, product)

    info = extract_product_info(soup, product.get("name", ""))
    return status or "unknown", detail, code, info
