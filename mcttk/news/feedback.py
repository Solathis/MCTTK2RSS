"""mcttk/news/feedback.py — Feedback 站点抓取、文章正文缓存与处理。"""

import contextlib
import re
import time
from datetime import datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from mcttk.core.config import config_int
from mcttk.core.log_setup import (
    elapsed_since,
    log_debug,
    log_error,
    log_info,
    log_warning,
)
from mcttk.core.utils import http_verify
from mcttk.news.parser import extract_blocks_in_order
from mcttk.news.translator import (
    all_translatable_blocks_failed,
    blocks_to_plaintext,
    summarize_translated,
    translate_blocks,
    translate_text,
)

try:
    from curl_cffi import requests as cffi_requests
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False
    cffi_requests = None

_TLS_ERROR_MARKERS = (
    "certificate",
    "cert verify",
    "curl: (51)",
    "curl: (58)",
    "curl: (60)",
    "handshake",
    "ssl connect",
    "sslcertverificationerror",
    "unable to get local issuer",
)

_SAFE_RESPONSE_HEADERS = {
    "content-type", "content-length", "content-encoding",
    "date", "server", "cf-mitigated", "retry-after",
}


def _safe_response_headers(headers) -> dict:
    """只记录排障需要的响应头，绝不把 Set-Cookie 等会话信息写进日志。"""
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {
        str(name): value for name, value in items
        if str(name).lower() in _SAFE_RESPONSE_HEADERS
    }


def _looks_like_cert_error(exc) -> bool:
    """判断异常是否属于 TLS/证书校验失败（用于给出可操作的提示）。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _TLS_ERROR_MARKERS)


# 文章正文里的发布日期：Zendesk 的正文把「Posted:」和首段塞在同一个 <p> 里，
# 直接 get_text() 会把整段正文拼进来，所以只取符合日期格式的那一段。
_POSTED_DATE_RE = re.compile(r'(\d{1,2}\s+[A-Za-z]+\s+\d{4})')


def _extract_posted_date(body_div):
    """从 article-body 中提取「25 September 2026」形式的发布日期。"""
    if not body_div:
        return ''
    posted = body_div.find('strong', string='Posted:')
    if not posted or not posted.parent:
        return ''
    raw = posted.parent.get_text(' ', strip=True)
    match = _POSTED_DATE_RE.search(raw)
    return match.group(1) if match else ''


# Feedback 文章正文缓存（URL → {title, content, posted_date, url}）。
# process_feedback_news 每篇文章都会新建 FeedbackScraper 实例，
# 用模块级缓存才能让"列表 API 已带正文"这件事真正省掉文章页请求。
_FEEDBACK_ARTICLE_CACHE = {}
_FEEDBACK_ARTICLE_CACHE_LIMIT = 50


def _cache_feedback_article(url, article):
    """缓存文章正文，容量满时丢弃最早的一条（插入顺序即抓取顺序）。"""
    if not url:
        return
    if url not in _FEEDBACK_ARTICLE_CACHE and len(_FEEDBACK_ARTICLE_CACHE) >= _FEEDBACK_ARTICLE_CACHE_LIMIT:
        _FEEDBACK_ARTICLE_CACHE.pop(next(iter(_FEEDBACK_ARTICLE_CACHE)))
    _FEEDBACK_ARTICLE_CACHE[url] = article


class FeedbackScraper:
    """
    Minecraft Feedback 网站爬虫类
    使用 curl_cffi 模拟真实浏览器，绕过 Cloudflare Bot Management 防护
    """

    def __init__(self, config):
        if not CURL_CFFI_AVAILABLE:
            raise ImportError(
                "curl_cffi 未安装。Feedback 爬虫需要 curl_cffi 来绕过 Cloudflare 防护。\n"
                "请运行: pip install curl_cffi"
            )
        self.config = config
        self.feedback_config = config.get('feedback_site', {})
        self.base_url = self.feedback_config.get('base_url', 'https://feedback.minecraft.net')
        self.timeout = self.feedback_config.get('timeout', 30)
        # 页面层（HTML / RSS）带 Cloudflare Bot Management，会被挑战；
        # 站方提供的 Zendesk Help Center 公开 API 不受影响，因此默认优先走 API。
        self.use_api = self.feedback_config.get('use_api', True)
        self.api_locale = self.feedback_config.get('api_locale', 'en-us')
        self.headers = {
            'Accept': (
                'text/html,application/xhtml+xml,application/xml;q=0.9,'
                'image/avif,image/webp,image/apng,*/*;q=0.8'
            ),
            'Accept-Language': 'zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'DNT': '1',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-User': '?1',
            'Sec-Fetch-Dest': 'document',
        }
        self.session = cffi_requests.Session()
        # curl_cffi 自带 certifi 信任库，不走系统证书存储。
        # 代理 / VPN / 杀毒软件做 TLS 解密时，其根证书不在 certifi 里，
        # 就会报 curl: (60) unable to get local issuer certificate。
        # 判定与 requests 那几条路径共用 utils.http_verify：ca_bundle 优先，否则看 verify_ssl。
        http_config = config.get('http', {})
        self.ca_bundle = http_config.get('ca_bundle') or ''
        self.verify_ssl = http_config.get('verify_ssl', True)
        self.verify = http_verify(http_config)
        self.proxies = {
            key: value for key, value in (http_config.get("proxies") or {}).items() if value
        } or None

    def close(self) -> None:
        """关闭 curl_cffi 会话，长驻进程按篇创建 scraper 时不能累积句柄。"""
        close = getattr(self.session, "close", None)
        if callable(close):
            close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def fetch_page(self, url, referer=None, max_retries=3):
        full_url = urljoin(self.base_url, url)
        headers = self.headers.copy()
        if referer:
            headers['Referer'] = referer

        log_debug(f"[Feedback] 请求 URL: {full_url}")
        log_debug(f"[Feedback] 请求头: {headers}")

        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    wait = attempt * 5
                    log_warning(f"[Feedback] 第 {attempt} 次重试，等待 {wait} 秒...")
                    time.sleep(wait)

                log_debug(f"[Feedback] 发送请求 (尝试 {attempt + 1}/{max_retries})")
                response = self.session.get(
                    full_url, headers=headers,
                    timeout=self.timeout, impersonate="chrome",
                    verify=self.verify, proxies=self.proxies
                )

                # 记录响应详情
                log_debug(f"[Feedback] 响应状态码: {response.status_code}")
                log_debug(f"[Feedback] 响应头: {_safe_response_headers(response.headers)}")

                # 检查是否为 Cloudflare 挑战页面
                if response.status_code == 403:
                    log_error("[Feedback] 403 Forbidden - 可能触发 Cloudflare 防护")
                    log_debug(f"[Feedback] 响应内容前500字符: {response.text[:500]}")
                    # 检查是否是 Cloudflare 挑战
                    if 'cf-mitigated' in response.headers or 'cloudflare' in response.text.lower():
                        log_error("[Feedback] 检测到 Cloudflare 挑战页面")
                    if attempt < max_retries - 1:
                        continue
                    return None

                if response.status_code == 429:
                    log_error("[Feedback] 429 Too Many Requests - 请求过于频繁")
                    if attempt < max_retries - 1:
                        continue
                    return None

                response.raise_for_status()
                response.encoding = 'utf-8'
                log_info(f"[Feedback] 页面获取成功: {full_url}")
                return BeautifulSoup(response.text, 'html.parser')

            except Exception as e:
                if _looks_like_cert_error(e):
                    log_error(f"[Feedback] TLS 证书校验失败 {full_url}: {type(e).__name__}: {e}")
                    if self.verify:
                        log_error(
                            "[Feedback] curl_cffi 使用自带的 certifi 信任库，代理/VPN 或杀毒软件"
                            "做 TLS 解密时其根证书不在库中。请在 config.json 的 http 段设置 "
                            '"verify_ssl": false 跳过校验，或用 "ca_bundle" 指向本单位/杀毒软件的 '
                            "CA 证书（.pem 文件）"
                        )
                    else:
                        log_error(
                            "[Feedback] 已跳过证书校验（http.verify_ssl=false），TLS 仍在握手阶段失败，"
                            "通常是代理未启动/端口不对、网络被拦截或 DNS 被污染，请检查代理与网络设置"
                        )
                else:
                    log_error(f"[Feedback] 获取页面失败 {full_url}: {type(e).__name__}: {e}")
                if hasattr(e, 'response') and e.response is not None:
                    log_debug(f"[Feedback] 错误响应状态码: {e.response.status_code}")
                    log_debug(
                        f"[Feedback] 错误响应头: {_safe_response_headers(e.response.headers)}"
                    )
                if attempt < max_retries - 1:
                    continue
        return None

    def parse_knowledge_base(self, soup):
        sections_data = {}
        for section in soup.find_all('section', class_='section category-section'):
            title_link = section.find('h3', class_='section-tree-title')
            if not title_link:
                continue
            section_link = title_link.find('a', class_='section-tree-title-link')
            if not section_link:
                continue
            section_name = section_link.get_text(strip=True).replace(' →', '')
            section_url = section_link.get('href', '')
            articles = []
            article_list = section.find('ul', class_='article-list')
            if article_list:
                for li in article_list.find_all('li', class_='article-list-item'):
                    article_link = li.find('a', class_='article-list-link')
                    if article_link:
                        articles.append({
                            'title': article_link.get_text(strip=True),
                            'url': article_link.get('href', '')
                        })
            sections_data[section_name] = {
                'section_url': section_url,
                'articles': articles
            }
        return sections_data

    def parse_article(self, soup):
        result = {'title': '', 'content': '', 'posted_date': ''}
        title_elem = soup.find('h1', class_='article-title')
        if title_elem:
            result['title'] = title_elem.get_text(strip=True)
        article_body = soup.find('div', class_='article-body')
        if article_body:
            result['posted_date'] = _extract_posted_date(article_body)
            result['content'] = str(article_body)
        return result

    # ── Zendesk Help Center 公开 API ──────────────────
    # feedback.minecraft.net 的页面 / RSS 走 Cloudflare Bot Management（403 + cf-mitigated:
    # challenge），但站方给 Help Center 提供的 JSON API 可以直接访问，而且列表接口
    # 已包含正文 HTML。因此优先走官方 API：请求更少、更稳定，也不需要和反爬对抗。

    @staticmethod
    def _retry_after(response):
        """读取 429 的 Retry-After（秒），限制在 1~60 秒。"""
        with contextlib.suppress(AttributeError, TypeError, ValueError):
            value = response.headers.get('retry-after')
            if value:
                return max(1, min(int(float(value)), 60))
        return None

    @staticmethod
    def _article_id_from_url(url):
        """从 /hc/en-us/articles/49175370527501-xxx 里取出文章 ID。"""
        match = re.search(r'/articles/(\d+)', url or '')
        return match.group(1) if match else None

    def _api_get(self, path, params=None, max_retries=2):
        """请求 Help Center API，返回解析后的 JSON；失败返回 None。"""
        url = f"{self.base_url}/api/v2/help_center/{self.api_locale}/{path.lstrip('/')}"
        headers = {**self.headers, 'Accept': 'application/json'}
        for attempt in range(max_retries + 1):
            try:
                kwargs = {} if params is None else {'params': params}
                response = self.session.get(
                    url, headers=headers, timeout=self.timeout,
                    impersonate="chrome", verify=self.verify, **kwargs
                )
                if response.status_code == 429:
                    wait = self._retry_after(response) or 5 * (attempt + 1)
                    log_warning(f"[Feedback] API 限流（429），{wait} 秒后重试: {url}")
                    time.sleep(wait)
                    continue
                if response.status_code == 403:
                    log_warning(f"[Feedback] API 被 Cloudflare 挑战（403），改用页面解析: {url}")
                    return None
                if response.status_code >= 400:
                    log_warning(f"[Feedback] API 返回 {response.status_code}: {url}")
                    return None
                return response.json()
            except Exception as e:
                log_warning(f"[Feedback] API 请求失败 {url}: {type(e).__name__}: {e}")
                if attempt < max_retries:
                    time.sleep(2 * (attempt + 1))
        return None

    @staticmethod
    def _format_posted_date(value):
        """把 API 的 created_at（ISO8601）转成页面上的「25 September 2026」风格。"""
        months = ('January', 'February', 'March', 'April', 'May', 'June',
                  'July', 'August', 'September', 'October', 'November', 'December')
        try:
            parsed = datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
        except (TypeError, ValueError):
            return ''
        return f"{parsed.day} {months[parsed.month - 1]} {parsed.year}"

    def _article_from_api(self, article):
        """把 API 文章对象转成与页面解析一致的 {title, content, posted_date, url}。

        API 的 body 是 article-body 内部的 HTML，这里补一层 div.article-body，
        让 convert_feedback_html_to_blocks 与页面解析逻辑完全复用。
        """
        body = article.get('body') or ''
        soup = BeautifulSoup(f'<div class="article-body">{body}</div>', 'html.parser')
        body_div = soup.find('div', class_='article-body')
        posted_date = _extract_posted_date(body_div)
        return {
            'title': article.get('title') or article.get('name') or '',
            'content': str(body_div) if body_div else body,
            'posted_date': posted_date or self._format_posted_date(article.get('created_at', '')),
            'url': article.get('html_url') or article.get('url') or '',
            'id': article.get('id'),
        }

    def _get_latest_articles_via_api(self, limit_per_section):
        """按 section_id 调 API 取每个栏目的最新文章（正文一并缓存）。"""
        result = {}
        for section_config in self.feedback_config.get('sections', []):
            if not section_config.get('enabled', True):
                continue
            section_name = section_config.get('name')
            section_id = section_config.get('section_id')
            if not section_name or not section_id:
                continue
            articles_count = config_int(
                section_config.get('articles_count', limit_per_section), limit_per_section,
                name=f"feedback_site.sections[{section_name}].articles_count", minimum=1,
            )
            data = self._api_get(
                f"sections/{section_id}/articles.json",
                params={
                    'per_page': max(1, min(articles_count, 100)),
                    # 按发布时间倒序：updated_at 会因为旧文章被补改而被顶到前面
                    'sort_by': 'created_at',
                    'sort_order': 'desc',
                },
            )
            if not data:
                continue
            articles = []
            for raw in data.get('articles', []):
                if raw.get('draft'):
                    continue
                parsed = self._article_from_api(raw)
                if not parsed['url'] or not parsed['content']:
                    continue
                _cache_feedback_article(parsed['url'], parsed)
                articles.append({
                    'title': parsed['title'],
                    'url': parsed['url'],
                    'release_date': parsed['posted_date'],
                })
            if not articles:
                continue
            log_info(f"[Feedback] API 获取栏目「{section_name}」{len(articles)} 篇")
            result[section_name] = {
                'name_cn': section_config.get('name_cn', section_name),
                'section_url': section_config.get('url', ''),
                'articles': articles,
            }
        return result

    def get_latest_articles(self, limit_per_section=6):
        """优先走 Help Center API，缺栏目或失败时才回退页面解析。"""
        result = self._get_latest_articles_via_api(limit_per_section) if self.use_api else {}

        missing = [
            section_config.get('name')
            for section_config in self.feedback_config.get('sections', [])
            if section_config.get('enabled', True)
            and section_config.get('name')
            and section_config.get('name') not in result
        ]
        if missing:
            log_warning(f"[Feedback] API 未覆盖 {len(missing)} 个栏目，回退页面解析: {', '.join(missing)}")
            html_result = self._get_latest_articles_via_html(limit_per_section)
            for name in missing:
                if name in html_result:
                    result[name] = html_result[name]

        if not result:
            log_error("[Feedback] 未能获取任何栏目（API 与页面解析均失败）")
        return result

    def _get_latest_articles_via_html(self, limit_per_section=6):
        knowledge_base_url = self.feedback_config.get('knowledge_base_url')
        if not knowledge_base_url:
            log_error("[Feedback] 未配置 knowledge_base_url")
            return {}
        log_info(f"[Feedback] 获取 Knowledge Base: {knowledge_base_url}")
        soup = self.fetch_page(knowledge_base_url)
        if not soup:
            return {}
        sections_data = self.parse_knowledge_base(soup)
        configured_sections = self.feedback_config.get('sections', [])
        result = {}
        for section_config in configured_sections:
            if not section_config.get('enabled', True):
                continue
            section_name = section_config.get('name')
            if not section_name:
                log_warning("[Feedback] 配置栏目缺少 name，跳过")
                continue
            section_name_cn = section_config.get('name_cn', section_name)
            articles_count = config_int(
                section_config.get('articles_count', limit_per_section), limit_per_section,
                name=f"feedback_site.sections[{section_name}].articles_count", minimum=1,
            )
            if section_name in sections_data:
                section_info = sections_data[section_name]
                articles = section_info['articles'][:articles_count]
                result[section_name] = {
                    'name_cn': section_name_cn,
                    'section_url': section_info['section_url'],
                    'articles': articles
                }
        return result

    def fetch_article_content(self, article_url):
        # 列表 API 已把正文带回来并缓存，这里直接命中，不再请求文章页
        cached = _FEEDBACK_ARTICLE_CACHE.get(article_url)
        if cached:
            log_debug(f"[Feedback] 命中 API 缓存: {article_url}")
            return cached

        if self.use_api:
            article_id = self._article_id_from_url(article_url)
            if article_id:
                data = self._api_get(f"articles/{article_id}.json")
                raw = (data or {}).get('article')
                if raw:
                    parsed = self._article_from_api(raw)
                    parsed['url'] = parsed['url'] or article_url
                    _cache_feedback_article(article_url, parsed)
                    return parsed

        log_info(f"[Feedback] 获取文章: {article_url}")
        referer = self.feedback_config.get('knowledge_base_url', self.base_url)
        soup = self.fetch_page(article_url, referer=referer)
        if not soup:
            return None
        article_data = self.parse_article(soup)
        article_data['url'] = article_url
        return article_data


def convert_feedback_html_to_blocks(html_content, base_url=""):
    """将 Feedback 文章的 HTML 内容转换为结构化 blocks"""
    soup = BeautifulSoup(html_content, 'html.parser')
    article_body = soup.find('div', class_='article-body')
    if not article_body:
        article_body = soup
    blocks = []
    extract_blocks_in_order(article_body, blocks, base_url=base_url)
    return blocks


def process_feedback_news(news_item: dict, config: dict) -> dict:
    """完整处理单篇 Feedback 文章"""
    article_started = time.monotonic()
    log_info("[Feedback] 开始处理文章: %s", news_item.get('title', ''))
    scraper = FeedbackScraper(config)
    try:
        article_content = scraper.fetch_article_content(news_item['url'])
    finally:
        close = getattr(scraper, "close", None)
        if callable(close):
            close()
    if not article_content:
        log_error("[Feedback] 无法获取文章内容: %s", news_item.get('url', ''))
        return None

    title_to_translate = (article_content.get('title') or '').strip()
    content_html = article_content.get('content') or ''
    if not title_to_translate or not content_html.strip():
        log_error("[Feedback] 文章缺少标题或正文，跳过: %s", news_item.get('url', ''))
        return None
    translated_title = translate_text(
        title_to_translate,
        system_prompt=config["prompts"]["translate_title_system"],
        config=config,
    ) or ""
    if translated_title:
        log_info("[翻译] 标题: 原文「%s」→ 译文「%s」", title_to_translate, translated_title)
    else:
        log_warning("[翻译] 标题翻译失败，将使用原文: %s", title_to_translate)

    feedback_base_url = config.get('feedback_site', {}).get('base_url', 'https://feedback.minecraft.net')
    full_url = urljoin(feedback_base_url, news_item['url'])
    blocks = convert_feedback_html_to_blocks(content_html, base_url=full_url)
    log_info("[Feedback] 正文解析: %d 个内容块（发布日期 %s）",
             len(blocks), article_content.get("posted_date") or "-")
    if not blocks:
        log_error("[Feedback] 文章没有正文内容块，跳过: %s", news_item.get('url', ''))
        return None
    translate_blocks(blocks, config=config)
    if all_translatable_blocks_failed(blocks):
        log_error("[Feedback] 正文全部翻译失败，保留原文但本次不保存，等待重试: %s",
                  news_item.get('url', ''))
        return None
    summary = summarize_translated(blocks, title=translated_title, config=config)
    log_info("[Feedback] 单篇处理完成，用时 %s", elapsed_since(article_started))

    return {
        "title": title_to_translate,
        "translated_title": translated_title,
        "translated_summary": summary,
        "release_date": article_content.get("posted_date", ""),
        "url": full_url,
        "section": news_item.get('section', ''),
        "section_cn": news_item.get('section_cn', ''),
        "blocks": blocks,
        "content": blocks_to_plaintext(blocks, field="source_text"),
        "translated_content": blocks_to_plaintext(blocks, field="translated_text"),
        "source": "feedback"
    }
