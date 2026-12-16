"""mcttk/publish/mcbbs/login.py — MCBBS 会话、验证码登录与登录排障落盘。"""

import contextlib
import os
import re
import tempfile
import time
from urllib.parse import quote, unquote

import requests

from mcttk.core.log_setup import current_log_path, log_debug, log_info, log_warning
from mcttk.core.utils import PROJECT_ROOT
from mcttk.publish.mcbbs.config import DEFAULT_LOGIN_RETRY, LOGIN_TIMEOUT, UA

# 验证码 idhash 在页面上的写法：标准模板是 updateseccode('hash', 'modid')，
# 部分模板只留 <input name="seccodehash">，或把 idhash 拼在验证码图片地址上。
_SECCODE_HASH_PATTERNS = (
    r"updateseccode\('([A-Za-z0-9]+)'",
    r'name="seccodehash"\s+value="([A-Za-z0-9]+)"',
    r"idhash=([A-Za-z0-9]+)",
)

# 记日志/落盘时关注的页面标记，用来区分登录表单、验证码表单和风控页
_LOGIN_MARKERS = ("formhash", "loginhash", "updateseccode", "seccodehash", "验证码", "messagetext")

# 站点明确拒绝凭证的提示：重试只会加重失败计数，遇到就立即停手。
# 注意不能把「验证码错误」放进来——那是 OCR 没认对，应该换一张继续试。
_PERMANENT_LOGIN_HINTS = (
    "密码错误", "用户名或密码", "用户名不存在", "用户不存在",
    "安全问题", "账号", "冻结", "禁止", "锁定", "尝试",
)

# 登录页里值必须打码的 input：密码框、表单令牌与会话令牌
_SENSITIVE_INPUT_NAMES = {
    "password", "passwd", "pwd", "formhash", "loginhash", "seccodehash", "auth",
}
_INPUT_TAG_RE = re.compile(r"<input\b[^>]*>", re.I)
_INPUT_NAME_ATTR_RE = re.compile(
    r'''(?<![\w-])name\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))''', re.I,
)
_INPUT_VALUE_ATTR_RE = re.compile(
    r'''(?<![\w-])value\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)''', re.I,
)


class LoginRetryable(RuntimeError):
    """登录流程里可以换新会话重试的失败。

    验证码页结构不符、风控页、会话没带上登录态都属于这一类；凭证被站点明确
    拒绝（密码错误/安全问题）不算——重试只会让失败计数继续涨，还可能触发验证码。
    """


class LoginRejected(RuntimeError):
    """站点明确拒绝凭证或账号状态（密码错误/安全问题/被限制），重试没有意义。"""


def _is_permanent_login_error(message: str) -> bool:
    """提示语是不是「重试也没用」的那一类（凭证被拒、账号被限制）。"""
    return any(hint in message for hint in _PERMANENT_LOGIN_HINTS)


def extract_formhash(html: str) -> str:
    m = re.search(r'name="formhash"\s+value="([a-f0-9]+)"', html)
    if not m:
        raise ValueError("无法提取 formhash")
    return m.group(1)


def extract_loginhash(html: str) -> str:
    m = re.search(r"loginhash=([A-Za-z0-9]+)", html)
    return m.group(1) if m else ""


def _captcha_page_hash(html: str) -> str:
    """从带验证码的登录页里取 idhash；页面不像登录表单时返回空串。

    只认 seccode 标记不够：风控页、错误页偶尔也带 idhash，但没有 formhash 提交不了。
    """
    if 'name="formhash"' not in html:
        return ""
    for pattern in _SECCODE_HASH_PATTERNS:
        m = re.search(pattern, html)
        if m:
            return m.group(1)
    return ""


def _login_debug_dir() -> str:
    """登录排查页面的落盘目录：跟日志同目录，测试里可用 MCTTK_LOG_DIR 指定。"""
    log_path = current_log_path()
    if log_path:
        return os.path.dirname(log_path)
    return os.environ.get("MCTTK_LOG_DIR") or "logs"


def _scrub_login_html(html: str) -> str:
    """落盘前抹掉登录令牌和密码框内容：日志里不许出现凭据。

    auth 的值按「到分隔符为止」整体抹掉，不假设它只含 base64 字符——站点可能用
    URL-safe 的 `-`/`_` 或带 `=` 填充，漏掉就会把会话令牌留在排查文件里。
    input 按属性名脱敏，不依赖 name/value 的顺序或引号样式。
    """
    html = re.sub(r"(auth=)[^\s\"'&<>]+", r"\1***", html)
    html = re.sub(r'(formhash=)[^&\s\"\']+', r"\1***", html)
    html = re.sub(r'(loginhash=)[^&\s\"\']+', r"\1***", html)
    html = re.sub(r'(seccodehash=)[^&\s\"\']+', r"\1***", html)

    def scrub_input(match: re.Match) -> str:
        tag = match.group(0)
        name_match = _INPUT_NAME_ATTR_RE.search(tag)
        if not name_match:
            return tag
        name = next(
            (group for group in name_match.groups() if group is not None), "",
        ).strip().lower()
        if name not in _SENSITIVE_INPUT_NAMES:
            return tag
        return _INPUT_VALUE_ATTR_RE.sub('value="***"', tag)

    return _INPUT_TAG_RE.sub(scrub_input, html)


def _dump_login_html(tag: str, html: str) -> str:
    """把登录响应写到日志目录，返回路径；写不了返回空串。"""
    directory = _login_debug_dir()
    path = os.path.join(directory, f"mcbbs_login_{tag}_{time.strftime('%Y%m%d-%H%M%S')}.html")
    try:
        os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_scrub_login_html(html))
    except OSError:
        log_debug("    登录页面落盘失败", exc_info=True)
        return ""
    return path


def _log_login_evidence(tag: str, label: str, response) -> str:
    """记录一次登录响应的关键特征并把页面落盘，用于定位验证码页/风控页。"""
    html = getattr(response, "text", "") or ""
    status = getattr(response, "status_code", 0)
    marks = " ".join(f"{marker}={html.count(marker)}" for marker in _LOGIN_MARKERS)
    path = _dump_login_html(tag, html)
    log_warning("[登录排查] %s: HTTP %s，%d 字节，%s；页面已存: %s",
                label, status, len(html), marks, path or "（落盘失败）")
    return path


def _verify_login(session: requests.Session, base_url: str) -> str:
    r = session.get(f"{base_url}/forum.php", timeout=LOGIN_TIMEOUT)
    r.raise_for_status()
    uid = re.search(r"discuz_uid\s*=\s*'(\d+)'", r.text)
    if not uid or uid.group(1) == "0":
        raise LoginRetryable("登录验证失败：discuz_uid=0")
    try:
        return extract_formhash(r.text)
    except ValueError as e:
        raise LoginRetryable(f"登录后页面缺少 formhash（{e}）") from None


def _init_ocr():
    """初始化 ddddocr，失败返回 None"""
    try:
        import ddddocr
        return ddddocr.DdddOcr(show_ad=False)
    except Exception:  # noqa: BLE001
        log_debug("ddddocr 初始化失败，将跳过 OCR 识别", exc_info=True)
        return None


def _preprocess_captcha(img_bytes: bytes) -> list:
    """对验证码图片做多种预处理，返回多个候选图片 bytes"""
    candidates = [img_bytes]
    try:
        import io as _io

        from PIL import Image, ImageFilter
        img = Image.open(_io.BytesIO(img_bytes))
        gray = img.convert("L")
        bw = gray.point(lambda x: 255 if x > 128 else 0, "1")
        buf = _io.BytesIO()
        bw.save(buf, format="PNG")
        candidates.append(buf.getvalue())
        big = img.convert("L").resize((img.width * 2, img.height * 2), Image.LANCZOS)
        sharp = big.filter(ImageFilter.SHARPEN)
        buf2 = _io.BytesIO()
        sharp.save(buf2, format="PNG")
        candidates.append(buf2.getvalue())
    except Exception:  # noqa: BLE001
        log_debug("验证码图片预处理失败，使用原始图片", exc_info=True)
    return candidates


def _ocr_recognize(ocr, img_bytes: bytes) -> str:
    """用 OCR 识别验证码，返回识别结果（失败返回空字符串）"""
    if not ocr:
        return ""
    candidates = _preprocess_captcha(img_bytes)
    for idx, img_data in enumerate(candidates):
        try:
            raw = re.sub(r'[^a-zA-Z0-9]', '', ocr.classification(img_data).strip())
            if 3 <= len(raw) <= 8:
                tag = "原始" if idx == 0 else f"预处理#{idx}"
                log_debug("    OCR (%s) 识别成功（长度 %d）", tag, len(raw))
                return raw
        except Exception:  # noqa: BLE001
            log_debug("OCR 识别单张图片失败", exc_info=True)
    return ""


def _submit_captcha_login(session, base_url, r_cap, idhash, auth_token,
                          username, password, answer) -> bool:
    """提交一次验证码登录，成功返回 True，失败返回 False"""
    try:
        fh_cap = extract_formhash(r_cap.text)
    except ValueError as e:
        _log_login_evidence("captcha", "验证码页", r_cap)
        raise LoginRetryable(f"验证码页缺少 formhash（{e}）") from None
    lh_cap = extract_loginhash(r_cap.text)
    seccode_field = "seccodeverify"
    if 'name="seccode"' in r_cap.text and 'name="seccodeverify"' not in r_cap.text:
        seccode_field = "seccode"
    all_modids = re.findall(r"updateseccode\('[^']+',[^,]+,\s*'([^']+)'\)", r_cap.text)
    seccodemodid = all_modids[-1] if all_modids else "member::logging"

    post_data = {
        "formhash": fh_cap,
        "referer": f"{base_url}/",
        "auth": auth_token,
        "username": username,
        "password": password,
        "questionid": "0",
        "answer": "",
        "seccodehash": idhash,
        "seccodemodid": seccodemodid,
        seccode_field: answer,
    }
    referer_url = (
        f"{base_url}/member.php?mod=logging&action=login"
        f"&auth={quote(auth_token, safe='')}&referer={base_url}/&cookietime=1"
    )
    log_debug("    提交验证码登录: 验证码长度 %d, password=%s",
              len(answer), "(set)" if password else "(EMPTY!)")
    session.headers.update({"Referer": referer_url})
    r_post = session.post(
        f"{base_url}/member.php?mod=logging&action=login"
        f"&loginsubmit=yes&loginhash={lh_cap}&inajax=1",
        data=post_data,
        timeout=LOGIN_TIMEOUT,
    )
    session.headers.pop("Referer", None)

    if "欢迎您回来" in r_post.text or "succeedhandle_" in r_post.text:
        return True

    err_match = re.search(r'id="messagetext"[^>]*>(.*?)</div>', r_post.text, re.S)
    if err_match:
        err_msg = re.sub(r'<[^>]+>', '', err_match.group(1)).strip()[:200]
        if "安全问题" not in err_msg:
            log_warning(f"    ✗ 登录被拒: {err_msg}")
        # 凭证被拒和「验证码不对」必须分开：前者再试只会加重失败计数
        if _is_permanent_login_error(err_msg):
            raise LoginRejected(f"登录失败: {err_msg}")
    else:
        log_warning(f"    ✗ 未知登录结果（HTTP {r_post.status_code}，长度 {len(r_post.text)}）")
    return False


def _fetch_captcha_page(session, base_url, auth_token) -> tuple:
    """重新取一次登录页，返回 (响应, idhash, auth_token)；idhash 可能为空。"""
    r_cap = session.get(
        f"{base_url}/member.php?mod=logging&action=login"
        f"&auth={quote(auth_token, safe='')}&referer={base_url}/&cookietime=1",
        timeout=LOGIN_TIMEOUT,
    )
    auth_m = re.search(r"auth=([A-Za-z0-9%/+]+)", r_cap.text)
    if auth_m:
        auth_token = unquote(auth_m.group(1))
    return r_cap, _captcha_page_hash(r_cap.text), auth_token


def _refresh_captcha_page(session, base_url, auth_token, attempts: int = 3) -> tuple:
    """换一张验证码页面：重取登录页并确认里面带 seccode 标记。"""
    r_cap = None
    for attempt in range(1, attempts + 1):
        time.sleep(1)
        r_cap, idhash, auth_token = _fetch_captcha_page(session, base_url, auth_token)
        if idhash:
            return r_cap, idhash, auth_token
        log_debug("    重新获取的登录页里没有 seccode 标记（第 %d/%d 次）", attempt, attempts)
    _log_login_evidence("captcha-page", "重新获取的登录页", r_cap)
    raise LoginRetryable("无法提取验证码 hash（重新获取的登录页里没有 seccode 标记）")


def _select_captcha_page(session, base_url, r, auth_token, attempts: int = 3) -> tuple:
    """定位带验证码表单的页面，返回 (响应, idhash, auth_token)。

    站点要求验证码时，刚才那次失败的 POST 响应本身就是带验证码的登录页，
    优先用它；页面里没有 seccode 标记时才重新取登录页。
    """
    idhash = _captcha_page_hash(r.text)
    if idhash:
        log_debug("    验证码 hash 取自失败的登录响应（无需重取登录页）")
        return r, idhash, auth_token
    log_debug("    失败响应里没有 seccode 标记，改为重新获取登录页")
    try:
        return _refresh_captcha_page(session, base_url, auth_token, attempts)
    except LoginRetryable:
        _log_login_evidence("captcha", "失败响应", r)
        raise


def _login_with_captcha(session, base_url, username, password, captcha_answer, r):
    """处理「需要验证码」的登录，返回登录后的 formhash。

    站点是概率性要求验证码的，所以这里不轻易放弃：取不到验证码页先把响应落盘
    留证据，再抛可重试错误交给外层换会话重试。
    """
    log_warning("    ⚠ 需要验证码")
    auth_m = re.search(r"auth=([A-Za-z0-9%/+]+)", r.text)
    if not auth_m:
        _log_login_evidence("captcha", "失败响应（没有 auth token）", r)
        raise LoginRetryable("无法提取 auth token")
    auth_token = unquote(auth_m.group(1))

    r_cap, idhash, auth_token = _select_captcha_page(session, base_url, r, auth_token)
    ocr = _init_ocr()

    for attempt in range(1, 6):
        referer_url = (
            f"{base_url}/member.php?mod=logging&action=login"
            f"&auth={auth_token}&referer={base_url}/&cookietime=1"
        )
        session.headers.update({"Referer": referer_url})
        update_seed = str(int(time.time() * 1000))[-6:]
        r_img = session.get(f"{base_url}/misc.php?mod=seccode&update={update_seed}&idhash={idhash}",
                            timeout=LOGIN_TIMEOUT)
        session.headers.pop("Referer", None)

        if len(r_img.content) < 100:
            log_warning("    验证码图片为空（第%d次），换一张", attempt)
            r_cap, idhash, auth_token = _refresh_captcha_page(session, base_url, auth_token)
            continue

        captcha_path = _save_captcha_image(r_img.content, attempt)
        try:
            answer = _ocr_recognize(ocr, r_img.content)
        finally:
            if captcha_path:
                with contextlib.suppress(OSError):
                    os.remove(captcha_path)
        if not answer:
            if captcha_answer:
                answer = captcha_answer
                log_warning("    OCR 失败，使用配置的手动验证码（长度 %d）", len(answer))
            else:
                log_warning("    OCR 失败，无手动验证码，跳过第%d次", attempt)
                r_cap, idhash, auth_token = _refresh_captcha_page(session, base_url, auth_token)
                continue

        if _submit_captcha_login(session, base_url, r_cap, idhash, auth_token,
                                 username, password, answer):
            log_info("    ✓ 验证码登录成功！（第%d次）", attempt)
            return _verify_login(session, base_url)

        if attempt < 5:
            log_debug("    重新获取验证码页面（第%d次尝试后）...", attempt)
            r_cap, idhash, auth_token = _refresh_captcha_page(session, base_url, auth_token)

    _log_login_evidence("captcha", "验证码循环结束时的页面", r_cap)
    raise LoginRetryable("验证码识别率过低，请检查 OCR 环境或配置 captcha_answer 后重试")


def _save_captcha_image(img_bytes: bytes, attempt: int) -> str:
    """把当前尝试的验证码图片写到日志目录的临时文件；调用方用完即删。"""
    directory = _login_debug_dir()
    try:
        os.makedirs(directory, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix=f"captcha_{attempt}_", suffix=".png", dir=directory,
        )
        with os.fdopen(fd, "wb") as f:
            f.write(img_bytes)
    except OSError:
        log_debug("    验证码图片落盘失败", exc_info=True)
        return ""
    log_debug("    验证码图片已保存: %s（%d 字节）", path, len(img_bytes))
    return path


def _make_session(http_config: dict | None = None) -> requests.Session:
    http_config = http_config or {}
    s = requests.Session()
    s.headers.update({
        "User-Agent": http_config.get("user_agent") or UA,
        "Accept": http_config.get("accept")
        or "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    # 论坛登录与发帖提交账号密码：不能因为抓取端关掉 verify_ssl 就静默关闭证书校验。
    # 自定义信任根仍可通过 ca_bundle 指定（校验照旧保留）。
    ca_bundle = str(http_config.get("ca_bundle") or "")
    if ca_bundle:
        s.verify = ca_bundle
    else:
        if http_config.get("verify_ssl") is False:
            log_warning("    ⚠ http.verify_ssl=false 不作用于 MCBBS 登录/发帖，仍校验证书；"
                        "TLS 解密环境请配置 http.ca_bundle")
        s.verify = True
    proxies = {key: value for key, value in (http_config.get("proxies") or {}).items() if value}
    if proxies:
        s.proxies.update(proxies)
    return s


def _login_config_hint(config: dict) -> str:
    """账号密码缺失时的排查提示：只说有没有，不输出任何值。"""
    missing = [name for name, key in (("MCBBS_USERNAME", "username"),
                                      ("MCBBS_PASSWORD", "password"))
               if not config.get(key)]
    env_path = os.path.join(PROJECT_ROOT, ".env")
    env_loaded = bool(os.environ.get("MCBBS_USERNAME") or os.environ.get("MCBBS_PASSWORD"))
    return (
        f"缺 {' / '.join(missing) or '（无）'}；.env={env_path}"
        f"（{'存在' if os.path.isfile(env_path) else '不存在'}），"
        f"环境变量{'已读到' if env_loaded else '未读到'}；"
        f"也可以写进 config/config.json 的 mcbbs.username / mcbbs.password"
    )


class LoginMixin:
    """MCBBS 登录方法；由 MCBBSPoster 继承，实例需要 username/password/base_url 等属性。"""

    def _login_retry_policy(self) -> tuple[int, int]:
        """登录重试次数与间隔（秒），默认值来自 DEFAULT_LOGIN_RETRY。"""
        attempts, wait = DEFAULT_LOGIN_RETRY["max_attempts"], DEFAULT_LOGIN_RETRY["wait_seconds"]
        with contextlib.suppress(TypeError, ValueError):
            attempts = int(self.login_retry.get("max_attempts", attempts))
        with contextlib.suppress(TypeError, ValueError):
            wait = int(self.login_retry.get("wait_seconds", wait))
        return max(attempts, 1), max(wait, 0)

    def login(self) -> bool:
        """登录 MCBBS，返回是否成功。

        站点会概率性地要求验证码，验证码页的结构也不一定符合标准模板。一次失败
        就整轮不发布代价太大，所以登录失败（含网络抖动）时换一个新会话重试；
        凭证被站点明确拒绝则立即抛出，不再加重失败计数。重试参数见 retry.login。
        """
        if not self.username or not self.password:
            raise RuntimeError("未配置 MCBBS 账号密码")

        # 补高亮可能已经登录过了（它只在真要动手时才登录），这里别再跑一遍验证码
        if self.session is not None and self.formhash:
            log_info("[*] 复用已有的 MCBBS 会话")
            return True

        max_attempts, wait_seconds = self._login_retry_policy()
        attempt = 0
        while True:
            attempt += 1
            suffix = "" if attempt == 1 else f"（第 {attempt}/{max_attempts} 次）"
            log_info(f"[*] 登录 MCBBS: {self.username}{suffix}")
            try:
                return self._login_once()
            except (LoginRetryable, requests.RequestException) as e:
                if attempt >= max_attempts:
                    raise
                log_warning(f"    ⚠ 登录未完成: {e}；{wait_seconds} 秒后换新会话重试")
                time.sleep(wait_seconds)

    def _login_once(self) -> bool:
        """走一遍完整登录流程（新建会话）；失败时抛可重试/不可重试的登录错误。"""
        self.session = _make_session(getattr(self, "http_config", None))

        r = self.session.get(f"{self.base_url}/member.php?mod=logging&action=login",
                             timeout=LOGIN_TIMEOUT)
        r.raise_for_status()
        try:
            formhash = extract_formhash(r.text)
        except ValueError as e:
            _log_login_evidence("login", "登录页", r)
            raise LoginRetryable(f"登录页缺少 formhash（{e}），可能是风控页或站点改版") from None
        loginhash = extract_loginhash(r.text)

        login_url = (
            f"{self.base_url}/member.php?mod=logging&action=login"
            f"&loginsubmit=yes&loginhash={loginhash}"
        )
        data = {
            "formhash": formhash, "referer": "./",
            "username": self.username, "password": self.password,
            "questionid": "0", "answer": "", "cookietime": "2592000",
        }
        r = self.session.post(login_url, data=data, timeout=LOGIN_TIMEOUT)

        if "欢迎您回来" in r.text:
            self.formhash = _verify_login(self.session, self.base_url)
            log_info("    ✓ 登录成功！")
            return True

        if "验证码" in r.text:
            self.formhash = _login_with_captcha(
                self.session, self.base_url,
                self.username, self.password, self.captcha_answer, r
            )
            return True

        err = re.search(r'id="messagetext"[^>]*>(.*?)</div>', r.text, re.S)
        if not err:
            _log_login_evidence("login", "登录结果", r)
            raise LoginRetryable("登录结果无法识别（页面里没有提示信息），可能命中风控页")
        err_msg = re.sub(r"<[^>]+>", "", err.group(1)).strip()[:200]
        # 凭证被拒就停手；其余提示（来路不正确、表单验证串不符等）多是临时状态，值得重试
        if _is_permanent_login_error(err_msg):
            raise LoginRejected(f"登录失败: {err_msg}")
        _log_login_evidence("login", "登录结果", r)
        raise LoginRetryable(f"登录失败（可重试）: {err_msg}")
