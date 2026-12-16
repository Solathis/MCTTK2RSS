"""mcttk/news/scraper.py — Minecraft 官方 API、版本清单与文章页面解析。"""

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from mcttk.core.config import _get_cfg
from mcttk.core.http import _make_headers, _make_proxies
from mcttk.core.log_setup import (
    elapsed_since,
    human_size,
    log_debug,
    log_error,
    log_info,
    log_warning,
)
from mcttk.core.utils import classify_article_type, http_verify, save_json_atomic
from mcttk.news.parser import extract_blocks_in_order
from mcttk.news.translator import (
    all_translatable_blocks_failed,
    blocks_to_plaintext,
    summarize_translated,
    translate_blocks,
    translate_text,
)


def get_latest_news_list(page_size=None, config=None):
    """通过 Minecraft 官方 API 获取最新新闻列表"""
    cfg = config or _get_cfg()
    api_url = cfg["minecraft_api"]["search_url"]
    params = {
        "pageSize": page_size or cfg["minecraft_api"]["pageSize"],
        "sortType": cfg["minecraft_api"]["sortType"],
        "category": cfg["minecraft_api"]["category"]
    }
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)

    try:
        log_debug("[API] 请求新闻列表: %s (pageSize=%s, sortType=%s, category=%s)",
                  api_url, params["pageSize"], params["sortType"], params["category"])
        call_started = time.monotonic()
        response = requests.get(
            api_url, params=params, headers=headers,
            timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]), proxies=proxies
        )
        response.raise_for_status()
        result = response.json()
        items = result.get("result", {}).get("results", [])

        if not items:
            log_warning("[API] 新闻列表为空（HTTP %s，用时 %s）",
                        response.status_code, elapsed_since(call_started))
            return []

        news_list = []
        seen_urls = set()
        site_base = cfg["minecraft_api"]["site_base"]
        for item in items:
            news_url = item.get("url", "")
            if news_url and news_url.startswith("/"):
                news_url = site_base + news_url
            # API 排序不稳定时同一批结果可能返回重复 URL，按 URL 去重
            if not news_url or news_url in seen_urls:
                continue
            seen_urls.add(news_url)
            news_list.append({
                "title": item.get("title", ""),
                "author": item.get("author", ""),
                "imageAltText": item.get("imageAltText", ""),
                "description": item.get("description", ""),
                "release_date": item.get("publishDate", ""),
                "url": news_url
            })

        log_info("[API] 获取新闻列表成功: %d 条（HTTP %s，原始 %d 条，去重 %d 条，用时 %s）",
                 len(news_list), response.status_code, len(items),
                 len(items) - len(news_list), elapsed_since(call_started))
        for news in news_list:
            log_debug("[API]   - %s | %s", news.get("release_date") or "-", news["title"])
        return news_list

    except Exception as e:
        log_error("[API] 获取新闻列表失败: %s（URL: %s）", e, api_url, exc_info=True)
        return []


# ── Java 版本发现（Piston manifest） ─────────────────

def _version_id_to_url(version_id: str, news_type: str, cfg: dict):
    """把版本 ID 拼成官网文章 URL；该类型没有对应文章页时返回 None。

    官网按类型使用不同 slug（均已实测）：
      快照   minecraft-26-4-snapshot-9
      预发布 minecraft-26-4-pre-release-2
      RC     minecraft-26-3-release-candidate-3
      正式版 minecraft-java-edition-26-3
    Piston 的版本 ID 却是 26.4-pre-2 / 26.3-rc-3 / 1.21.5-pre1，
    所以要把 `-pre` / `-rc` 展开成官网的 `-pre-release` / `-release-candidate`。
    """
    templates = cfg.get("version_manifest", {}).get("url_templates", {})
    template = templates.get(news_type)
    if not template:
        return None
    slug = version_id.replace(".", "-")
    # 后面可能直接跟数字（1.21.5-pre1）也可能还有分隔符（26.4-pre-2），
    # 官网统一写成 -pre-release-N / -release-candidate-N
    if news_type == "java_prerelease":
        slug = re.sub(r"-pre-?(\d)", r"-pre-release-\1", slug)
    elif news_type == "java_rc":
        slug = re.sub(r"-rc-?(\d)", r"-release-candidate-\1", slug)
    return template.format(version_id=slug)


def _classify_version_type(version_id: str, version_type: str) -> str:
    """把 Piston manifest 的版本映射为 news_types 中的类型键。"""
    vid = version_id.lower()
    if version_type == "release":
        return "java_release"
    # 版本号形如 1.21.5-rc1 / 1.21.5-pre1，也可能带分隔符（-rc-1）
    if re.search(r"-rc[-.\d]*$", vid):
        return "java_rc"
    if re.search(r"-pre[-.\d]*$", vid):
        return "java_prerelease"
    return "java_snapshot"


def _article_page_exists(url: str, cfg: dict) -> bool:
    """探测官网文章页是否已上线；只有明确的 404/410 才算不存在。

    版本清单经常比官网文章页先更新（26.4-pre-2：清单 10:00Z、文章 11:30Z），
    这时拼出来的 URL 会 404。若把它当普通失败，`max_article_attempts` 会在
    文章上线前就把 URL 记成「已处理」，这篇文章就永久丢了；另外官网偶尔会
    把文章挂到别的 slug（26.4 Snapshot 10 实际在 snapshot-9 下），盲拼出来的
    URL 永远不会成功。所以发现阶段先探测一次，不存在就不入队。

    网络异常、TLS/代理错误、其它状态码（如 403 反爬）一律按「可能存在」放行：
    探测只是过滤明显不存在的候选，不能因为探测本身失败把正常候选吞掉。
    """
    try:
        response = requests.head(
            url, headers=_make_headers(cfg),
            timeout=int(cfg["http"].get("timeout", 120)),
            verify=http_verify(cfg["http"]), proxies=_make_proxies(cfg),
            allow_redirects=True,
        )
    except requests.RequestException as e:
        log_debug("[Manifest] 文章页探测失败，按可能存在处理: %s（%s）", url, e)
        return True
    if response.status_code in (404, 410):
        log_info("[Manifest] 文章页尚未上线，跳过: %s（HTTP %s）", url, response.status_code)
        return False
    return True


def get_java_news_from_manifest(config=None):
    """通过 Mojang Piston 版本清单获取最新 Java 版本更新文章候选。

    搜索 API 的 sortType=Recent 是按索引时间而非发布日期排序的，会漏掉或错排
    新版本日志；版本清单严格按 Mojang 发布顺序返回，因此用它补充 Java 版本的
    更新日志（其余新闻仍由搜索 API 提供）。

    Returns:
        候选文章列表（含 _version_type 字段），失败或未启用时返回空列表
    """
    cfg = config or _get_cfg()
    vm_cfg = cfg.get("version_manifest", {})
    if not vm_cfg.get("enabled", True):
        return []

    manifest_url = vm_cfg.get(
        "manifest_url", "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
    )
    max_versions = max(int(vm_cfg.get("max_versions", 5)), 1)

    try:
        log_debug("[Manifest] 请求版本清单: %s（最多探测 %d 个候选）", manifest_url, max_versions)
        call_started = time.monotonic()
        response = requests.get(
            manifest_url, headers=_make_headers(cfg),
            timeout=int(cfg["http"].get("timeout", 120)),
            verify=http_verify(cfg["http"]), proxies=_make_proxies(cfg)
        )
        response.raise_for_status()
        versions = response.json().get("versions", [])
    except Exception as e:
        log_error("[Manifest] 版本清单获取失败: %s", e, exc_info=True)
        return []

    news_list = []
    probed = 0
    for version in versions:
        # max_versions 是「探测窗口」：最多 HEAD 多少次，而不是最多产出多少条。
        # 按产出计数时，模板配错或官网暂时缺页会让循环一路扫到清单尾部，发出
        # 成百上千个 HEAD；按探测计数后每轮最多 max_versions 次请求，窗口内
        # 未上线的文章页下一轮还会重新探测。
        if probed >= max_versions:
            break
        version_id = version.get("id", "")
        version_type = version.get("type", "")
        # old_beta / old_alpha 没有对应的官网文章页
        if not version_id or version_type not in ("release", "snapshot"):
            continue
        news_type = _classify_version_type(version_id, version_type)
        article_url = _version_id_to_url(version_id, news_type, cfg)
        if not article_url:
            # 未配置该类型的 URL 模板，跳过（不知道 slug 规则就拼不出文章页）
            continue
        probed += 1
        if not _article_page_exists(article_url, cfg):
            continue
        news_list.append({
            "title": f"Minecraft {version_id}",
            "author": "",
            "imageAltText": "",
            "description": "",
            "release_date": "",
            "url": article_url,
            "_version_type": news_type,
        })

    log_info("[Manifest] 版本清单 %d 个版本 → 探测 %d 个候选，得到 %d 条 Java 版本候选（探测上限 %d 个，用时 %s）",
             len(versions), probed, len(news_list), max_versions, elapsed_since(call_started))
    for news in news_list:
        log_debug("[Manifest]   - [%s] %s", news.get("_version_type"), news["url"])
    return news_list


def classify_news_type(title: str) -> str:
    """根据标题判断新闻类型"""
    return classify_article_type(title, fallback="other")


# ── 文章解析 ─────────────────────────────────────────

def parse_article_page(article_url, config=None):
    """解析 Minecraft 新闻文章页面"""
    if not article_url:
        return None
    cfg = config or _get_cfg()
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)

    try:
        log_debug("[解析] 请求文章页面: %s", article_url)
        call_started = time.monotonic()
        response = requests.get(
            article_url, headers=headers,
            timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]), proxies=proxies
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        title_tag = soup.find("h1")
        title = title_tag.get_text(strip=True) if title_tag else ""

        date_tag = soup.find("meta", {"property": "article:published_time"})
        release_date = date_tag.get("content", "") if date_tag else ""

        # 提取头图
        header_image_url = ""
        og_image = soup.find("meta", {"property": "og:image"})
        if og_image and og_image.get("content"):
            header_image_url = og_image["content"]
        if not header_image_url:
            article_head = soup.find("div", class_="article-head")
            if article_head:
                img_tag = article_head.find("img")
                if img_tag and img_tag.get("src"):
                    header_image_url = img_tag["src"]
        if header_image_url and header_image_url.startswith("/"):
            header_image_url = urljoin(article_url, header_image_url)

        # 提取内容块
        blocks = []
        seen_containers = set()

        def _container_signature(tag):
            if not tag:
                return None
            text = tag.get_text("\n", strip=True)
            text = re.sub(r"\s+", " ", text or "").strip()
            if not text:
                return None
            # 文字相同但链接/图片目标不同的容器不是重复内容，签名必须带上 URL。
            links = []
            for node in tag.find_all(True):
                for attr in ("href", "src", "data-src"):
                    value = str(node.get(attr) or "").strip()
                    if value:
                        links.append(f"{node.name}:{attr}={value}")
            payload = "\n".join([text, *links])
            return hashlib.sha1(payload.encode("utf-8")).hexdigest()  # noqa: S324

        candidates = []
        intro = soup.find("div", class_="article-text")
        if intro:
            candidates.append(intro)
        candidates.extend(soup.find_all("div", class_="article-section"))

        # 只提取 MC_AEM_Wrapper 中的 blockquote
        for wrapper in soup.find_all("div", class_="MC_AEM_Wrapper"):
            blockquotes = wrapper.find_all("blockquote")
            for bq in blockquotes:
                candidates.append(bq)

        for container in candidates:
            signature = _container_signature(container)
            if signature and signature in seen_containers:
                continue
            if signature:
                seen_containers.add(signature)
            extract_blocks_in_order(container, blocks, base_url=article_url)

        # 智能去重：去除连续重复 + 检测大段重复
        # 第一步：去除连续重复
        deduplicated = []
        prev_key = None
        for block in blocks:
            key = (
                block.get("type"),
                (block.get("source_text") or "").strip(),
                json.dumps(block.get("meta") or {}, sort_keys=True, ensure_ascii=False),
            )
            if key == prev_key:
                continue
            prev_key = key
            deduplicated.append(block)

        # 第二步：检测并移除大段重复（连续5个以上block重复）
        def find_duplicate_sequences(blocks, min_length=5):
            """查找重复的连续序列"""
            n = len(blocks)
            duplicates = []

            for i in range(n - min_length + 1):
                # 生成当前位置开始的序列签名
                seq_keys = []
                for j in range(i, min(i + 20, n)):  # 最多检查20个连续block
                    key = (
                        blocks[j].get("type"),
                        (blocks[j].get("source_text") or "").strip(),
                        json.dumps(blocks[j].get("meta") or {}, sort_keys=True, ensure_ascii=False),
                    )
                    seq_keys.append(key)

                # 在后续位置查找相同序列
                for k in range(i + min_length, n - min_length + 1):
                    match_length = 0
                    for offset in range(min(len(seq_keys), n - k)):
                        key_k = (
                            blocks[k + offset].get("type"),
                            (blocks[k + offset].get("source_text") or "").strip(),
                            json.dumps(blocks[k + offset].get("meta") or {}, sort_keys=True, ensure_ascii=False),
                        )
                        if seq_keys[offset] == key_k:
                            match_length += 1
                        else:
                            break

                    if match_length >= min_length:
                        duplicates.append((k, k + match_length))

            return duplicates

        # 查找重复序列
        duplicate_ranges = find_duplicate_sequences(deduplicated, min_length=5)

        # 标记要删除的索引
        indices_to_remove = set()
        for start, end in duplicate_ranges:
            for idx in range(start, end):
                indices_to_remove.add(idx)

        # 移除重复序列
        if indices_to_remove:
            log_info(f"[去重] 检测到大段重复，移除 {len(indices_to_remove)} 个block")
            deduplicated = [block for idx, block in enumerate(deduplicated) if idx not in indices_to_remove]

        # 第三步：去除长文本的非连续重复（可能是容器级重复导致的单个block重复）
        final_blocks = []
        seen_long_texts = {}  # {text_hash: first_index}

        for idx, block in enumerate(deduplicated):
            source_text = (block.get("source_text") or "").strip()
            block_type = block.get("type")

            # 只对长文本（>80字符）且非列表项的block进行去重
            if len(source_text) > 80 and block_type not in ("li",):
                text_key = (
                    block_type,
                    source_text,
                    json.dumps(block.get("meta") or {}, sort_keys=True, ensure_ascii=False),
                )

                if text_key in seen_long_texts:
                    first_idx = seen_long_texts[text_key]
                    # 如果两次出现间隔较近（<15个block），认为是异常重复，跳过
                    if idx - first_idx < 15:
                        log_warning(f"[去重] 跳过长文本重复 (间隔{idx - first_idx}): {source_text[:50]}...")
                        continue
                else:
                    seen_long_texts[text_key] = idx

            final_blocks.append(block)

        deduplicated = final_blocks

        if not (title or "").strip() or not deduplicated:
            log_error("[解析] 页面缺少标题或正文内容，按解析失败处理: %s（标题=%r，正文块=%d）",
                      article_url, title, len(deduplicated))
            return None

        for i, block in enumerate(deduplicated):
            block["id"] = f"b{i+1:04d}"

        type_counts = {}
        for block in deduplicated:
            block_type = block.get("type") or "?"
            type_counts[block_type] = type_counts.get(block_type, 0) + 1
        detail = "，".join(f"{k} {v}" for k, v in sorted(type_counts.items(), key=lambda kv: -kv[1]))
        log_info("[解析] 成功: 「%s」共 %d 个内容块（%s），发布日期 %s，用时 %s",
                 title or "(无标题)", len(deduplicated), detail or "空",
                 release_date or "-", elapsed_since(call_started))
        return {
            "title": title,
            "release_date": release_date,
            "header_image_url": header_image_url,
            "blocks": deduplicated
        }

    except Exception as e:
        log_error("[解析] 文章解析失败: %s（URL: %s）", e, article_url, exc_info=True)
        return None


def download_header_image(image_url, save_path, config=None):
    """下载文章头图"""
    if not image_url:
        return False
    cfg = config or _get_cfg()
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)
    max_retries = int(cfg.get("retry", {}).get("download", {}).get("max_retries", 3))
    download_started = time.monotonic()
    for attempt in range(max_retries + 1):
        response = None
        tmp_path = None
        try:
            if attempt > 0:
                log_warning("[下载] 头图第 %d/%d 次重试...", attempt, max_retries)
            log_debug("[下载] 头图请求: %s", image_url)
            response = requests.get(
                image_url, headers=headers,
                timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]),
                proxies=proxies, stream=True
            )
            response.raise_for_status()
            directory = os.path.dirname(os.path.abspath(save_path))
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".header-", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            os.replace(tmp_path, save_path)
            tmp_path = None
            log_info("[下载] 头图已保存: %s（%s，用时 %s）",
                     save_path, human_size(os.path.getsize(save_path)), elapsed_since(download_started))
            return True
        except Exception as e:
            log_warning("[下载] 头图下载失败（第 %d/%d 次）: %s",
                        attempt + 1, max_retries + 1, e)
            if attempt < max_retries:
                time.sleep(attempt * 2 + 2)
        finally:
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.remove(tmp_path)
    log_error("[下载] 头图下载放弃（共尝试 %d 次）: %s", max_retries + 1, image_url)
    return False


# ── 保存 ─────────────────────────────────────────────

def reindex_blocks(blocks: list) -> list:
    for i, block in enumerate(blocks):
        block["id"] = f"b{i+1:04d}"
    return blocks


def save_article_json(data: dict, save_dir: str = None, config=None) -> str:
    """
    将文章数据保存为 JSON 文件，返回保存路径。
    文件名使用安全的标题+时间戳，避免冲突。
    """
    if not data:
        return None
    cfg = config or _get_cfg()
    save_dir = save_dir or cfg["output"]["save_dir"]
    os.makedirs(save_dir, exist_ok=True)

    # 重新编号 blocks
    if "blocks" in data and isinstance(data["blocks"], list):
        data["blocks"] = reindex_blocks(data["blocks"])
        for block in data["blocks"]:
            if "translated_text" in block and block["translated_text"]:
                block["translated_text"] = block["translated_text"].replace('\\\\"', '"')

    title = data.get("title", "untitled")
    release_date = data.get("release_date", "")

    # 生成时间戳
    try:
        if 'T' in release_date:
            date_part, time_part = release_date.split('T')
            time_part = time_part.replace(':', '_').replace('Z', '')
            timestamp = f"{date_part}_{time_part}"
        else:
            timestamp = release_date.replace(':', '_').replace(' ', '_')
    except (ValueError, AttributeError):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    # 清理非法字符并限制长度：release_date 来自外部页面，必须和标题一样净化，
    # 否则 `/`、`\`、`..` 可以逃出输出目录；超长中文标题也会超过文件系统 255 字节限制。
    safe_title = _sanitize_filename_part(title, max_bytes=180)
    timestamp = _sanitize_filename_part(timestamp, max_bytes=40)

    file_path = os.path.join(save_dir, f"news_{safe_title}_{timestamp}.json")
    root = os.path.realpath(save_dir)
    if os.path.commonpath([root, os.path.realpath(file_path)]) != root:
        log_error("[保存] 生成的文件路径逃出输出目录，拒绝写入: %s", file_path)
        return None

    # 避免文件冲突：已经存在的同名文件如果是同一篇文章（URL 相同），说明上次处理
    # 在转换/写状态前失败，重试应复用同一个 stem，而不是再生成 _2 导致双发；
    # 只有不同文章才加序号。
    if os.path.exists(file_path) and not _same_article_url(file_path, data.get("url")):
        base, ext = os.path.splitext(file_path)
        counter = 2
        while os.path.exists(f"{base}_{counter}{ext}"):
            counter += 1
        file_path = f"{base}_{counter}{ext}"

    try:
        save_json_atomic(file_path, data, ".article-json-")
        log_info("[保存] JSON 已写入: %s（%s，%d 块）",
                 file_path, human_size(os.path.getsize(file_path)), len(data.get("blocks") or []))
    except OSError as e:
        log_error("[保存] JSON 写入失败: %s（目标: %s）", e, file_path, exc_info=True)
        return None

    return file_path


def _same_article_url(file_path: str, url) -> bool:
    """已存在的 JSON 是否是同一篇（同一来源 URL）；读不出来按「不是」处理。"""
    wanted = str(url or "").strip()
    if not wanted:
        return False
    try:
        with open(file_path, encoding="utf-8") as f:
            existing = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    return isinstance(existing, dict) and str(existing.get("url") or "").strip() == wanted


def _sanitize_filename_part(text, *, max_bytes: int) -> str:
    """去掉路径分隔符/控制字符，并按 UTF-8 字节数截断文件名片段。"""
    value = str(text or "").replace(" ", "_")
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", value)
    value = re.sub(r"_+", "_", value).strip("_")
    encoded = value.encode("utf-8")
    if len(encoded) > max_bytes:
        value = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip("_")
    return value


# ── 高级处理 ─────────────────────────────────────────

def process_article(news_item: dict, config=None) -> dict:
    """
    完整处理单篇文章：解析 → 翻��� → 组装数据

    Args:
        news_item: 新闻列表项，包含 url, title 等字段
        config: 配置字典，None 时使用模块级 CFG

    Returns:
        完整的文章数据字典，失败返回 None
    """
    cfg = config or _get_cfg()
    article_started = time.monotonic()

    log_info("[处理] 开始处理文章: %s", news_item.get('title', ''))

    # 解析
    article_data = parse_article_page(news_item['url'], config=cfg)
    if not article_data:
        log_error("[处理] 文章页面解析失败，跳过: %s", news_item.get('url', ''))
        return None

    # 翻译标题
    title_to_translate = article_data["title"] or news_item['title']
    translated_title = translate_text(
        title_to_translate,
        system_prompt=cfg["prompts"]["translate_title_system"],
        config=cfg,
    ) or ""

    if translated_title:
        log_info("[翻译] 标题: 原文「%s」→ 译文「%s」", title_to_translate, translated_title)
    else:
        log_warning("[翻译] 标题翻译失败，将使用原文: %s", title_to_translate)

    # 翻译内容
    blocks = article_data.get("blocks") or []
    if not blocks:
        log_error("[处理] 文章没有正文内容，跳过: %s", news_item.get('url', ''))
        return None
    translate_blocks(blocks, config=cfg)
    if all_translatable_blocks_failed(blocks):
        log_error("[处理] 正文全部翻译失败，保留原文但本次不保存，等待重试: %s",
                  news_item.get('url', ''))
        return None
    summary = summarize_translated(blocks, title=translated_title, config=cfg)

    source_content = blocks_to_plaintext(blocks, field="source_text")
    translated_content = blocks_to_plaintext(blocks, field="translated_text")
    log_info("[处理] 单篇处理完成: 原文 %d 字符 / 译文 %d 字符，用时 %s",
             len(source_content), len(translated_content), elapsed_since(article_started))

    return {
        "title": title_to_translate,
        "translated_title": translated_title,
        "translated_summary": summary,
        "release_date": article_data.get("release_date") or news_item.get("release_date", ""),
        "url": news_item.get("url", ""),
        "author": news_item.get("author", ""),
        "imageAltText": news_item.get("imageAltText", ""),
        "description": news_item.get("description", ""),
        "header_image_url": article_data.get("header_image_url", ""),
        "blocks": blocks,
        "content": source_content,
        "translated_content": translated_content,
        "source": news_item.get("_source") or "minecraft_api"
    }
