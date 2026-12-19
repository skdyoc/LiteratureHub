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
literature_downloader —— 学术论文下载模块

来源:用户自己的独立模块 ``literature_downloader``(从 LiteratureHub-Refactor 抽取),
Apache License 2.0,文件头原样保留。独立版的导出一个不少:

- Unpaywall 客户端: 合法开放获取查询与下载（优先通道，不需要 VPN）
- SciHub 下载器: 多镜像 + 智能代理（备用通道）
- MultiSourceDownloader: 多源策略（Unpaywall 优先 + SciHub 兜底）
- ProxyManager: 代理延迟测试与智能选择（含 from_yaml、create_default_proxy_manager）
- VPNDetector: 本机 VPN/代理自动检测与启动（Mihomo/Clash/V2Ray 等）

快速开始（与独立版相同的 Python API）:
    from literature_downloader import MultiSourceDownloader

    downloader = MultiSourceDownloader(
        email="you@university.edu",
        output_dir="pdfs",
    )
    result = downloader.download("10.1038/s41586-020-2649-2")
    print(result.success, result.source.value, result.pdf_path)

在 LiteratureHub 里的位置(2026-12-07):
- 命令行:``python scripts/downloader_cli.py …``(独立版的 CLI 原样保留);
- 页面上有两条链路会用到它:「多源下载」(逐个来源可开关)和
  「多源下载(原模块 MultiSourceDownloader)」(直接用下面的 MultiSourceDownloader);
- 用哪些来源、用不用代理 / VPN,全部由用户在页面「获取链路 → 下载选项」里决定。
  本包自身只是加了几个**可选**参数(见各文件 docstring 的「集成版说明」),不传时
  行为与独立版一致。

注意: ProxyInfo 在 proxy_manager 与 vpn_detector 中各有一份（结构不同），
包级别导出的是 proxy_manager 版本；vpn_detector 版本以 VPNProxyInfo 别名提供。
"""

__version__ = "1.0.0"

from .proxy_manager import ProxyManager, ProxyInfo, create_default_proxy_manager
try:
    from .vpn_detector import VPNDetector
    from .vpn_detector import ProxyInfo as VPNProxyInfo
except ImportError as _vpn_import_error:   # PyYAML / psutil 没装:用到时再如实报错
    VPNDetector = None
    VPNProxyInfo = None
    VPN_IMPORT_ERROR = _vpn_import_error
from .unpaywall_client import (
    UnpaywallClient,
    UnpaywallResult,
    UnpaywallLocation,
    create_unpaywall_client,
    candidate_urls,
)
from .scihub_downloader import (
    SciHubDownloader,
    DownloadResult,
    SciHubNotFound,
    MirrorUnreachable,
)
from .multi_source_downloader import (
    MultiSourceDownloader,
    MultiSourceResult,
    DownloadSource,
    create_multi_source_downloader,
)

__all__ = [
    # 多源下载（独立版的推荐入口）
    "MultiSourceDownloader",
    "MultiSourceResult",
    "DownloadSource",
    "create_multi_source_downloader",
    # Unpaywall
    "UnpaywallClient",
    "UnpaywallResult",
    "UnpaywallLocation",
    "create_unpaywall_client",
    "candidate_urls",
    # SciHub
    "SciHubDownloader",
    "DownloadResult",
    "SciHubNotFound",
    "MirrorUnreachable",
    # 代理
    "ProxyManager",
    "ProxyInfo",
    "create_default_proxy_manager",
    "VPNDetector",
    "VPNProxyInfo",
    "__version__",
]
