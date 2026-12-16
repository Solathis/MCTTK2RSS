"""mcttk/core/http.py — 请求头/代理构造与全局 TLS 警告处理。"""

import urllib3

# 爬取允许按配置关闭校验（自签代理 / 杀软 TLS 解密）；统一在这里关掉 urllib3 的重复警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

def _make_proxies(cfg: dict):
    """从配置中提取代理设置，全为空时返回 None"""
    p = cfg["http"].get("proxies")
    return p if p and any(p.values()) else None


def _make_headers(cfg: dict) -> dict:
    """从配置中构建 HTTP 请求头"""
    return {"User-Agent": cfg["http"]["user_agent"], "Accept": cfg["http"]["accept"]}
