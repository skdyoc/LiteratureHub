# ========= Copyright 2025-2026 @ LiteratureHub All Rights Reserved. =========
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ========= Copyright 2025-2026 @ LiteratureHub All Rights Reserved. =========

"""
SciHub 下载器

通过智能代理选择从 SciHub 下载 PDF 文献。

独立版修改说明（相对 LiteratureHub-Refactor 原版）:
1. 镜像列表按 2026-11 实测连通性重排，删除已永久下线的 sci-hub.tw（HTTP 410），
   新增 check_mirrors() 健康检查
2. 下载成功的镜像动态置顶（_mirror_order），降低失败 DOI 的重试耗时
3. 直返 PDF 分支统一以 %PDF 魔数校验（不再仅信任 Content-Type），坏文件不落盘
4. PDF 下载改为真流式写入（修复原版先读 .content 再 iter_content 的问题），
   写入后校验魔数，校验失败立即删除残留文件
5. 所有重试失败后清理残留文件，避免被 output_path.exists() 误判为缓存命中

LiteratureHub 集成版说明（只增不删，2026-12-07）:
- 独立版的全部功能与默认行为原样保留:proxy_url / require_proxy 参数、「没给代理时
  自动检测并启动 VPN」的分支、每轮把全部镜像试一遍并重试 max_retries 轮、
  60 秒超时、默认输出目录 pdfs/all —— 直接 ``SciHubDownloader()`` 的效果与独立版相同。
- 下面这些都是**可选**的新增参数,不传时不起作用;在 LiteratureHub 页面上对应
  「获取链路 → 下载选项」里的开关,用不用由用户决定:
  * trust_env=False           请求不读环境变量 HTTP(S)_PROXY
  * auto_vpn=False            不做「自动检测并启动 VPN」
  * start_vpn=False           仍然自动检测本机代理,但检测不到时不启动 Mihomo
  * output_dir=None           不在构造时创建默认输出目录(由 download() 指定目录)
  * connect_timeout           把连接超时与读超时分开(不传 = 都是 timeout)
  * mirror_cooldown=True      连不上的镜像连续失败后冷却一阵(需要 MirrorUnreachable 分类)
  * stop_on_not_found=True    镜像答「article not found」就不再问其余镜像
  * direct_single_round=True  直连模式只试一轮
  * mirrors=[...]             换一份镜像列表
"""

import logging
import time
import re
from pathlib import Path
from typing import Dict, List, Optional, Any
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from bs4 import BeautifulSoup
from lxml import html as lxml_html
from urllib.parse import urljoin, urlsplit

#: vpn_detector 导不进来(PyYAML / psutil 没装)时 VPNDetector 为 None,这里留下原因,
#: 用到自动检测 / 启动 VPN 时如实报出来(集成版的容错,独立版是直接导入)
VPN_IMPORT_ERROR: Exception | None = None
try:
    from .vpn_detector import VPNDetector, ProxyInfo as VPNProxyInfo
except ImportError as _vpn_import_error:   # PyYAML / psutil 没装:用到自动检测 VPN 时再如实报错
    VPNDetector = None
    VPNProxyInfo = None
    VPN_IMPORT_ERROR = _vpn_import_error
from .proxy_manager import ProxyManager, create_default_proxy_manager, ProxyInfo as ManagerProxyInfo


@dataclass
class DownloadResult:
    """下载结果"""
    doi: str
    success: bool
    pdf_path: Optional[str] = None
    error: Optional[str] = None
    source: str = "scihub"


class SciHubNotFound(Exception):
    """镜像明确回答「库里没有这篇」。只在 stop_on_not_found 打开时才会被抛出。"""


class MirrorUnreachable(Exception):
    """连不上这个镜像(超时、连接被拒、5xx/403/429)。只在 mirror_cooldown 打开时才会被抛出。"""


class SciHubDownloader:
    """SciHub 下载器

    通过 VPN 代理从 SciHub 下载 PDF 文献。

    用法：
    ```python
    downloader = SciHubDownloader(proxy_url="http://127.0.0.1:7890")

    # 下载单篇
    result = downloader.download("10.1016/j.energy.2023.123456", "pdfs/all/")

    # 批量下载
    results = downloader.download_batch(doi_list, "pdfs/all/")
    ```
    """

    # 与独立版同步。可用性取决于具体文章和网络环境。
    CHECK_DOI = "10.1038/44565"
    SCIHUB_MIRRORS = [
        "https://sci-hub.ren",
        "https://sci-hub.ee",
        "https://sci-hub.ru",        # 可达但常为反爬验证页
        "https://sci-hub.su",        # 可达但常为反爬验证页
        "https://sci-hub.wf",        # 可达，DOI 页常为验证页
        "https://sci-hub.do",        # 实测 436 空响应（反爬严格）
        "https://sci-hub.se",        # 通常需要代理
        "https://sci-hub.st",        # 通常需要代理
        "https://sci-hub.mksa.top",  # 通常需要代理
        "https://sci-hub.ms",        # 通常需要代理
    ]

    # 浏览器请求头
    BROWSER_HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Cache-Control': 'max-age=0'
    }

    # ---- 以下均为集成版新增的可选项(见模块 docstring);不打开时与独立版行为一致 ----
    # 「库里没有这篇」页面上的文字(英/俄文镜像都算)。只在「这个镜像已经取不到 PDF
    # 链接」之后才看它,用来决定还要不要等其余镜像。文案未经联网核实。
    NOT_FOUND_MARKERS = ("article not found", "article wasn't found",
                         "article was not found", "статья не найдена")
    #: 同一镜像连续连接失败这么多次 → 冷却这么久(秒)。仅 mirror_cooldown 打开时生效
    COOLDOWN_AFTER = 2
    COOLDOWN_S = 600.0

    def __init__(
        self,
        proxy_url: str = None,
        proxy_manager: ProxyManager = None,
        output_dir: str = "pdfs/all",
        timeout: int = 60,
        require_proxy: bool = False,
        proxy_switch_interval: int = 10,
        trust_env: bool = None,
        auto_vpn: bool = None,
        start_vpn: bool = None,
        connect_timeout: float = None,
        mirror_cooldown: bool = False,
        stop_on_not_found: bool = False,
        direct_single_round: bool = False,
        mirrors: list = None
    ):
        """初始化下载器

        Args:
            proxy_url: 代理 URL（如 http://127.0.0.1:7890）已弃用，建议使用 proxy_manager
            proxy_manager: 智能代理管理器（推荐使用）
            output_dir: 输出目录(不传 = 独立版的 pdfs/all;传 None = 不设默认目录,
                download() 必须显式给目录 —— 集成版可选)
            timeout: 请求超时时间（秒）
            require_proxy: 是否强制要求代理（True则没有代理时失败）
            proxy_switch_interval: 代理切换间隔（每N篇切换一次）
            trust_env: 请求是否读环境变量 HTTP(S)_PROXY。None = 独立版行为(会读);
                False = 不读。(集成版可选)
            auto_vpn: 「没给代理时自动检测并启动 VPN」这一分支。None = 独立版行为(执行);
                False = 不执行。(集成版可选)
            start_vpn: 上面那个分支里「检测不到代理就启动 Mihomo」这一步。
                None = 独立版行为(ensure_proxy_running:检测不到就启动);
                False = 只检测、不启动。(集成版可选)
            connect_timeout: 连接超时(秒),不传 = 与 timeout 相同(独立版行为)。(集成版可选)
            mirror_cooldown / stop_on_not_found / direct_single_round: 失败提速规则,
                默认都关 = 独立版行为。(集成版可选)
            mirrors: 自定义镜像列表,不传 = SCIHUB_MIRRORS。(集成版可选)
        """
        self.output_dir = Path(output_dir) if output_dir else None
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.require_proxy = require_proxy
        self.proxy_switch_interval = proxy_switch_interval
        self.mirror_cooldown = mirror_cooldown
        self.stop_on_not_found = stop_on_not_found
        self.direct_single_round = direct_single_round
        self.logger = logging.getLogger(f"{self.__class__.__name__}")

        # 创建输出目录（独立版原样;output_dir=None 时没有默认目录可建）
        if self.output_dir is not None:
            self.output_dir.mkdir(parents=True, exist_ok=True)

        # 初始化代理管理器
        if proxy_manager:
            self.proxy_manager = proxy_manager
            self.current_proxy = None
        elif proxy_url:
            # 兼容旧的 proxy_url 参数
            self.proxy_manager = create_default_proxy_manager()
            self.current_proxy = self.proxy_manager.proxies[0]
        elif auto_vpn is False:
            # 用户在「下载选项」里关掉了自动 VPN:直连
            self.proxy_manager = create_default_proxy_manager()
            self.current_proxy = None
            if self.require_proxy:
                self.logger.error("无法获取代理，下载无法进行")
                raise RuntimeError("需要代理才能下载PDF")
            self.logger.warning("无代理可用，下载可能失败")
        else:
            # 自动检测代理（独立版原样）
            self.proxy_manager = create_default_proxy_manager()
            self.current_proxy = None

            # 尝试启动 VPN。独立版是 ensure_proxy_running():检测不到就启动 Mihomo;
            # 用户在页面上关掉「检测不到时自动启动 Mihomo」时(start_vpn=False)只检测、不启动
            detector = self._vpn_detector(trust_env)
            if start_vpn is False:
                vpn_proxy = detector.detect()
            else:
                vpn_proxy = detector.ensure_proxy_running()

            if vpn_proxy:
                self.current_proxy = self.proxy_manager.proxies[0]
                self.logger.info(f"使用代理: {vpn_proxy.proxy_url}")
            else:
                if self.require_proxy:
                    self.logger.error("无法获取代理，下载无法进行")
                    raise RuntimeError("需要代理才能下载PDF")
                else:
                    self.logger.warning("无代理可用，下载可能失败")

        # 创建会话
        self.session = requests.Session()
        if trust_env is not None:
            self.session.trust_env = trust_env      # 不传 = 独立版行为,不动 requests 的默认值
        self._update_session_proxy()
        # 保留独立版常量，但仅协商本机 HTTP 栈能解码的格式。
        # 缺少 Brotli 时声明 br 会使 HTTP 200 的正文仍是压缩字节。
        self.session.headers.update(self.BROWSER_HEADERS)
        self.session.headers["Accept-Encoding"] = requests.utils.default_headers()["Accept-Encoding"]
        self.verification_hosts = set()
        self.skip_verification = False
        self._blocked_for_batch = set()
        self.skipped_verification_hosts = set()

        # 运行时镜像顺序（成功镜像动态置顶，独立版新增）
        self._mirror_order = list(mirrors) if mirrors else list(self.SCIHUB_MIRRORS)
        # 冷却(仅 mirror_cooldown 打开时使用):镜像 -> 连续连接失败次数 / 冷却到什么时候
        self._streak: Dict[str, int] = {}
        self._cooldown: Dict[str, float] = {}

        # 统计信息
        self.stats = {
            "total": 0,
            "success": 0,
            "failed": 0,
            "errors": []
        }

        # 下载计数器（用于代理切换）
        self._download_count = 0

    def _update_session_proxy(self):
        """更新会话代理配置"""
        if self.current_proxy:
            proxies = {
                "http": self.current_proxy.proxy_url,
                "https": self.current_proxy.proxy_url
            }
            self.session.proxies.update(proxies)
            self.logger.debug(f"代理已更新: {self.current_proxy.name}")
        else:
            self.session.proxies.clear()

    def _promote_mirror(self, mirror: str):
        """将成功下载的镜像移到尝试顺序的最前面（独立版新增）"""
        order = self._mirror_order
        if mirror in order and order[0] != mirror:
            order.remove(mirror)
            order.insert(0, mirror)
            self.logger.debug(f"镜像置顶: {mirror}")

    # ---- 集成版新增:下面这些只在对应的可选项打开时才起作用 ---------------------

    @staticmethod
    def _vpn_detector(trust_env):
        """独立版的 ``VPNDetector()``;trust_env 被显式指定时带上它。"""
        if VPNDetector is None:
            raise RuntimeError(
                "自动检测 / 启动 VPN 需要 PyYAML 和 psutil:"
                f"请执行 pip install -r requirements.txt({VPN_IMPORT_ERROR})")
        return VPNDetector() if trust_env is None else VPNDetector(trust_env=trust_env)

    def _note_alive(self, mirror: str):
        """这个镜像答话了:清掉它的连败计数与冷却"""
        self._streak[mirror] = 0
        self._cooldown.pop(mirror, None)

    def _note_unreachable(self, mirror: str):
        """这个镜像连不上:连败到 COOLDOWN_AFTER 次就让它冷却一阵"""
        n = self._streak.get(mirror, 0) + 1
        if n >= self.COOLDOWN_AFTER:
            self._cooldown[mirror] = time.time() + self.COOLDOWN_S
            self._streak[mirror] = 0
            self.logger.info(f"镜像 {mirror} 连续 {n} 次连不上，"
                             f"冷却 {int(self.COOLDOWN_S)} 秒")
        else:
            self._streak[mirror] = n

    def _cooldown_left(self) -> float:
        """还有多久会有镜像退出冷却"""
        return max(0.0, max(self._cooldown.values(), default=0.0) - time.time())

    def _request_timeout(self):
        """请求超时:不设 connect_timeout 时就是 timeout(独立版行为);
        设了就是 (连接超时, 读超时) —— 连不上的早点放弃,读超时仍留足(镜像首次取某篇要回源)"""
        if not self.connect_timeout:
            return self.timeout
        return (min(self.connect_timeout, self.timeout), self.timeout)

    @staticmethod
    def _cleanup(output_path: Path):
        """清掉残留文件,避免后续被误判为缓存命中"""
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass

    @classmethod
    def _not_found_marker(cls, content: bytes) -> Optional[str]:
        """页面是不是镜像的「库里没有这篇」页(解码后比较,UTF-8 / Windows-1251 都试)"""
        for enc in ("utf-8", "windows-1251"):
            text = content.decode(enc, errors="ignore").lower()
            for marker in cls.NOT_FOUND_MARKERS:
                if marker in text:
                    return marker
        return None

    def _fail(self, doi: str, output_path: Path, reason: str) -> DownloadResult:
        """独立版 download() 末尾那段收尾:记统计、清理残留、返回失败结果"""
        self.stats["failed"] += 1
        self.stats["errors"].append({"doi": doi, "error": reason})
        self.proxy_manager.record_failure(self.current_proxy)
        if output_path is not None:
            self._cleanup(output_path)
        return DownloadResult(doi=doi, success=False, error=reason)

    @classmethod
    def check_mirrors(
        cls,
        timeout: float = 10.0,
        proxies: dict = None
    ) -> List[Dict[str, Any]]:
        """并发检测所有镜像的连通性（独立版新增）

        Args:
            timeout: 单镜像检测超时时间（秒）
            proxies: 检测时使用的代理（如 {"https": "http://127.0.0.1:7890"}）

        Returns:
            检测结果列表 [{"mirror", "ok", "latency_ms", "detail"}, ...]，
            可用的排前面并按延迟升序
        """

        def _check(mirror: str) -> Dict[str, Any]:
            try:
                start = time.time()
                resp = requests.get(
                    f"{mirror}/{cls.CHECK_DOI}",
                    timeout=timeout,
                    headers={"User-Agent": cls.BROWSER_HEADERS['User-Agent']},
                    proxies=proxies,
                )
                latency_ms = round((time.time() - start) * 1000)
                if resp.status_code == 200 and b"%PDF" in resp.content[:1024]:
                    return {"mirror": mirror, "ok": True,
                            "latency_ms": latency_ms, "detail": "直接返回 PDF"}
                if cls._verification_page(resp.text):
                    return {"mirror": mirror, "ok": False, "latency_ms": None,
                            "detail": f"需要人机验证（HTTP {resp.status_code}）"}
                if resp.status_code == 200 and cls._parse_pdf_url(resp.text, mirror):
                    return {"mirror": mirror, "ok": True,
                            "latency_ms": latency_ms, "detail": "可提取 PDF 链接"}
                detail = f"HTTP {resp.status_code}"
                if resp.status_code == 200:
                    detail += "，没有找到 PDF 链接"
                if resp.status_code == 410:
                    detail += "（镜像已永久下线）"
                return {"mirror": mirror, "ok": False,
                        "latency_ms": None, "detail": detail}
            except Exception as e:
                return {"mirror": mirror, "ok": False, "latency_ms": None,
                        "detail": str(e)[:80] or type(e).__name__}

        results = []
        with ThreadPoolExecutor(max_workers=len(cls.SCIHUB_MIRRORS)) as executor:
            futures = {executor.submit(_check, m): m for m in cls.SCIHUB_MIRRORS}
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as e:  # 防御：单个检测任务异常不阻断整体
                    results.append({"mirror": futures[future], "ok": False,
                                    "latency_ms": None, "detail": str(e)[:80]})

        results.sort(key=lambda r: (not r["ok"], r["latency_ms"] or 0))
        return results

    def download(
        self,
        doi: str,
        output_dir: str = None,
        filename: str = None,
        retry_on_mirror_fail: bool = True,
        max_retries: int = 3
    ) -> DownloadResult:
        """
        下载单篇文献（智能代理选择）

        Args:
            doi: DOI
            output_dir: 输出目录（可选，覆盖默认值）
            filename: 文件名（可选，默认为 DOI.pdf）
            retry_on_mirror_fail: 镜像站失败时是否重试其他镜像
            max_retries: 最大重试次数（失败后切换代理重试）

        Returns:
            下载结果
        """
        self.stats["total"] += 1
        self.verification_hosts.clear()
        self.skipped_verification_hosts.clear()
        self.logger.info(f"开始下载: {doi}")

        # 确定输出目录
        save_dir = Path(output_dir) if output_dir else self.output_dir
        if save_dir is None:
            # 构造时 output_dir=None(集成版可选):没有默认目录,必须显式给
            raise ValueError("SciHubDownloader.download 需要 output_dir(构造时没有设默认目录)")
        save_dir.mkdir(parents=True, exist_ok=True)

        # 确定文件名
        if not filename:
            safe_doi = doi.replace("/", "_").replace("\\", "_")
            filename = f"{safe_doi}.pdf"

        output_path = save_dir / filename

        # 检查是否已存在（仅当文件以 %PDF 开头时才算缓存命中，独立版加固）
        if output_path.exists():
            try:
                with open(output_path, 'rb') as f:
                    head = f.read(1024)
                if b'%PDF' in head:
                    self.logger.info(f"文件已存在，跳过: {output_path}")
                    self.stats["success"] += 1
                    return DownloadResult(
                        doi=doi,
                        success=True,
                        pdf_path=str(output_path),
                        source="cache"
                    )
                # 非法残留文件：删除后继续正常下载
                self.logger.warning(f"已存在文件不是有效 PDF，删除残留: {output_path}")
                output_path.unlink()
            except OSError as e:
                self.logger.warning(f"读取已存在文件失败: {e}")

        # 智能代理选择：每 N 篇切换一次代理
        if self._download_count % self.proxy_switch_interval == 0:
            self.logger.info(f"下载计数: {self._download_count}，重新选择最佳代理...")
            best_proxy = self.proxy_manager.select_best_proxy()
            if best_proxy:
                self.current_proxy = best_proxy
                self._update_session_proxy()

        self._download_count += 1

        # 轮数:独立版原样是 max_retries 轮。直连模式只试一轮是集成版的可选项
        # (direct_single_round):没有代理可换,再来一轮只是把同样的镜像再等一遍
        rounds = max_retries
        if self.direct_single_round and not self.proxy_manager.proxies:
            rounds = 1
        last_error = ""          # 最后卡在哪个镜像的哪一步,附在失败原因里
        counted: set = set()     # 这一篇里已经记过连败的镜像(同一篇的重试轮不重复计)

        # 尝试下载（带代理切换重试）
        for retry in range(rounds):
            mirrors = list(self._mirror_order)
            if self.mirror_cooldown:
                # 冷却中的镜像这一篇不试;全都冷却 = 近期网络到不了 SciHub,如实快退
                mirrors = [m for m in mirrors
                           if time.time() >= self._cooldown.get(m, 0.0)]
                if not mirrors:
                    mins = max(1, round(self._cooldown_left() / 60))
                    return self._fail(doi, output_path, (
                        f"所有 SciHub 镜像都无法下载（近期都连不上，暂停尝试，"
                        f"约 {mins} 分钟后自动恢复）"))

            # 尝试所有镜像站（按运行时顺序）
            for mirror in mirrors:
                if self.skip_verification and urlsplit(mirror).hostname in self._blocked_for_batch:
                    self.skipped_verification_hosts.add(urlsplit(mirror).hostname)
                    continue
                try:
                    result = self._download_from_mirror(doi, mirror, output_path)

                    if result.success:
                        self.stats["success"] += 1
                        self.proxy_manager.record_success(self.current_proxy)
                        self._promote_mirror(mirror)
                        if self.mirror_cooldown:
                            self._note_alive(mirror)
                        return result

                except SciHubNotFound:
                    # 只在 stop_on_not_found 打开时才会走到这里
                    return self._fail(doi, output_path,
                                      "SciHub 库里没有这篇（镜像回答 article not found）")
                except MirrorUnreachable as e:
                    # 只在 mirror_cooldown 打开时才会走到这里
                    last_error = f"{mirror} {e}"
                    self.logger.warning(f"镜像 {mirror} 连不上: {e}")
                    self._cleanup(output_path)
                    if mirror not in counted:
                        counted.add(mirror)
                        self._note_unreachable(mirror)
                    continue
                except Exception as e:
                    last_error = f"{mirror}: {e}"
                    self.logger.warning(f"镜像 {mirror} 下载失败: {e}")
                    # 防御：清理本次尝试可能留下的残留文件
                    self._cleanup(output_path)
                    if self.mirror_cooldown:
                        self._note_alive(mirror)       # 答话了,只是没给 PDF
                    continue

            # 所有镜像都失败，切换代理重试
            if retry < rounds - 1:
                self.logger.warning(f"第 {retry + 1} 次尝试失败，切换代理...")
                best_proxy = self.proxy_manager.select_best_proxy()
                if best_proxy:
                    self.current_proxy = best_proxy
                    self._update_session_proxy()

        # 所有重试都失败(括号里是集成版附上的「最后卡在哪」,便于排障)
        error_msg = f"所有 SciHub 镜像都无法下载（已重试 {rounds} 次）"
        if self.verification_hosts:
            error_msg += "；部分镜像要求人机验证：" + ", ".join(sorted(self.verification_hosts))
        if last_error:
            error_msg += f"；最后: {last_error}"

        # 清理残留文件，避免后续被误判为缓存命中（独立版新增）
        return self._fail(doi, output_path, error_msg)

    def _download_from_mirror(
        self,
        doi: str,
        mirror_url: str,
        output_path: Path
    ) -> DownloadResult:
        """从指定镜像下载"""
        self.logger.debug(f"尝试镜像: {mirror_url}")

        # 构建 SciHub URL
        scihub_url = f"{mirror_url}/{doi}"

        # 获取页面(超时见 _request_timeout:不设 connect_timeout 时与独立版相同)
        try:
            response = self.session.get(
                scihub_url,
                timeout=self._request_timeout(),
                allow_redirects=True
            )
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as e:
            if self.mirror_cooldown:
                # 把「连不上」和「连上了但没给 PDF」分开,冷却才只算前者
                raise MirrorUnreachable(f"连不上 ({type(e).__name__})") from e
            raise

        if b"%PDF" not in response.content[:1024] and self._verification_page(response.text):
            self.verification_hosts.add(urlsplit(mirror_url).hostname or "unknown")
            if self.skip_verification:
                self._blocked_for_batch.update(self.verification_hosts)
            raise RuntimeError("需要人机验证")
        if response.status_code != 200:
            if self.mirror_cooldown and response.status_code != 404:
                # 403/429/5xx:按「连不上」计;404 说不清是没有这篇还是镜像坏了,按普通失败
                raise MirrorUnreachable(f"连不上 (HTTP {response.status_code})")
            raise Exception(f"HTTP 错误: {response.status_code}")

        content = response.content
        content_type = response.headers.get('Content-Type', '')

        # 检查是否直接返回 PDF
        # 独立版: 统一以 %PDF 魔数为准（Content-Type 仅作提示，不作为写盘依据）
        if b'%PDF' in content[:1024]:
            with open(output_path, 'wb') as f:
                f.write(content)
            self.logger.info(f"下载成功（直返 PDF，Content-Type={content_type or '未知'}）: {output_path}")
            return DownloadResult(
                doi=doi,
                success=True,
                pdf_path=str(output_path),
                source="scihub"
            )

        if 'application/pdf' in content_type:
            # 声称是 PDF 但内容不是 —— 视为镜像异常，进入页面解析流程兜底
            self.logger.warning(
                f"Content-Type 为 PDF 但缺少 %PDF 魔数，尝试页面解析兜底: {mirror_url}"
            )

        # 解析页面获取 PDF 链接
        pdf_url = self._extract_pdf_url(response.text, mirror_url)

        if not pdf_url:
            # 只在 stop_on_not_found 打开时,才用页面文字判断「库里没有这篇」并提前停
            marker = (self._not_found_marker(content)
                      if self.stop_on_not_found else None)
            if marker:
                raise SciHubNotFound(marker)
            raise Exception("无法从页面提取 PDF 链接")

        # 下载 PDF（独立版: 真流式写入，边下边落盘）
        pdf_response = self.session.get(
            pdf_url,
            timeout=self._request_timeout(),
            stream=True
        )

        try:
            if pdf_response.status_code != 200:
                raise Exception(f"PDF 下载失败: HTTP {pdf_response.status_code}")

            stream = getattr(type(self.session), "pdf_chunks", None)
            chunks = (stream(self.session, pdf_response) if stream else
                      pdf_response.iter_content(chunk_size=65536))
            with open(output_path, 'wb') as f:
                for chunk in chunks:
                    if chunk:
                        f.write(chunk)
        finally:
            close = getattr(pdf_response, "close", None)
            if close:
                close()

        # 写入后校验 %PDF 魔数，失败则删除残留并抛错
        with open(output_path, 'rb') as f:
            head = f.read(1024)

        if b'%PDF' not in head:
            output_path.unlink(missing_ok=True)
            raise Exception("响应不是有效的 PDF 文件（残留已清理）")

        self.logger.info(f"下载成功: {output_path}")

        return DownloadResult(
            doi=doi,
            success=True,
            pdf_path=str(output_path),
            source="scihub"
        )

    @staticmethod
    def _verification_page(html: str) -> bool:
        body = html[:50000].lower()
        return any(mark in body for mark in (
            "please complete the check to continue", "verification - sci-hub",
            "are you a robot?", "are you are robot?", "checking your browser",
            "<title>just a moment", "<altcha-widget", "cf-chl-"))

    def _extract_pdf_url(self, html: str, base_url: str) -> Optional[str]:
        return self._parse_pdf_url(html, base_url)

    @staticmethod
    def _parse_pdf_url(html: str, base_url: str) -> Optional[str]:
        """从 HTML 页面提取 PDF 链接

        使用多种方法按优先级提取：
        1. Meta 标签（2024+ 新格式优先）
        2. /storage/ 路径（2024+ 新格式）
        3. JavaScript fetch 模式（2024+ 新格式）
        4. lxml + XPath 解析（传统格式）
        5. BeautifulSoup 解析（embed/iframe 标签）
        6. 正则表达式匹配（最后备选）
        """
        soup = BeautifulSoup(html, 'html.parser')

        # ========== 方法1: Meta 标签（2024+ 新格式，优先级最高）==========
        # 新 SciHub 使用: <meta name="citation_pdf_url" content="/storage/..."/>
        meta_tag = soup.find('meta', attrs={'name': 'citation_pdf_url'})
        if meta_tag and meta_tag.get('content'):
            pdf_url = meta_tag['content']
            if not pdf_url.startswith('http'):
                pdf_url = urljoin(base_url, pdf_url)
            return pdf_url

        # ========== 方法2: /storage/ 路径（2024+ 新格式）==========
        # 查找任何包含 /storage/ 的链接或路径
        storage_pattern = r'["\'](/storage/[^"\']+\.pdf)["\']'
        storage_match = re.search(storage_pattern, html)
        if storage_match:
            pdf_url = storage_match.group(1)
            if not pdf_url.startswith('http'):
                pdf_url = urljoin(base_url, pdf_url)
            return pdf_url

        # ========== 方法3: JavaScript fetch 模式（2024+ 新格式）==========
        # 新格式: fetch('/storage/moscow/...pdf')
        fetch_pattern = r'fetch\(["\']([^"\']+\.pdf)["\']'
        fetch_match = re.search(fetch_pattern, html)
        if fetch_match:
            pdf_url = fetch_match.group(1)
            if not pdf_url.startswith('http'):
                pdf_url = urljoin(base_url, pdf_url)
            return pdf_url

        # ========== 方法4: lxml + XPath 解析（传统格式）==========
        try:
            tree = lxml_html.fromstring(html)
            pdf_links = tree.xpath("//a[contains(@href, '.pdf') or contains(@href, '/download')]")

            if pdf_links:
                pdf_url = pdf_links[0].get('href', '')
                if pdf_url:
                    if not pdf_url.startswith('http'):
                        pdf_url = urljoin(base_url, pdf_url)
                    return pdf_url
        except Exception as e:
            self.logger.debug(f"lxml 解析失败: {e}")

        # 方法 5/6：广告和域名停放页也有 iframe，不能将任意 src 当成 PDF。
        for tag in soup.select("embed[src], iframe[src]"):
            address = urljoin(base_url, tag["src"])
            parsed = urlsplit(address)
            if parsed.scheme in ("http", "https") and (
                    parsed.path.lower().endswith(".pdf") or
                    tag.get("type", "").lower() == "application/pdf" or
                    parsed.path.startswith(("/storage/", "/download/"))):
                return address

        # ========== 方法7: 正则表达式匹配（最后备选）==========
        patterns = [
            r'(https?://[^\s<>"]+?\.pdf)',
            r'src=["\']([^"\']+\.pdf[^"\']*)["\']',
            r'href=["\']([^"\']+\.pdf[^"\']*)["\']'
        ]

        for pattern in patterns:
            match = re.search(pattern, html, re.IGNORECASE)
            if match:
                pdf_url = match.group(1)
                if not pdf_url.startswith('http'):
                    pdf_url = urljoin(base_url, pdf_url)
                return pdf_url

        return None

    def download_batch(
        self,
        doi_list: List[str],
        output_dir: str = None,
        delay: float = 2.0,
        progress_callback: callable = None
    ) -> List[DownloadResult]:
        """
        批量下载文献

        Args:
            doi_list: DOI 列表
            output_dir: 输出目录
            delay: 每次下载间隔（秒）
            progress_callback: 进度回调函数 callback(current, total, result)

        Returns:
            下载结果列表
        """
        results = []
        total = len(doi_list)

        self.logger.info(f"开始批量下载: {total} 篇文献")

        for i, doi in enumerate(doi_list):
            result = self.download(doi, output_dir)
            results.append(result)

            # 进度回调
            if progress_callback:
                progress_callback(i + 1, total, result)

            # 延迟
            if i < total - 1:
                time.sleep(delay)

        # 输出统计
        self.logger.info(
            f"批量下载完成: {self.stats['success']}/{total} 成功"
        )

        return results

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        return self.stats.copy()

    def reset_stats(self):
        """重置统计信息"""
        self.stats = {
            "total": 0,
            "success": 0,
            "failed": 0,
            "errors": []
        }
