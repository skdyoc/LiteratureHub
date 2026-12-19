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
Unpaywall API 客户端

Unpaywall 是一个完全合法的开放获取论文数据库，从 50,000+ 家合法来源收集论文。
官网: https://unpaywall.org
API 文档: https://unpaywall.org/api

独立版修改说明（相对 LiteratureHub-Refactor 原版）:
1. 下载地址优先使用 url_for_pdf（直链 PDF），回退 url（落地页），提高直下成功率
2. 邮箱校验更严格: 拒绝 example.com 等占位邮箱（Unpaywall 一律返回 HTTP 422）
3. create_unpaywall_client 支持从环境变量 UNPAYWALL_EMAIL 读取邮箱，缺失时显式报错
   （原版回退 literaturehub@example.com 会导致整条 Unpaywall 通道静默失效）

LiteratureHub 集成版说明（只增不删，2026-12-07）:
- download_pdf()、download_by_doi()、create_unpaywall_client() 等独立版的全部功能
  原样保留（环境变量 UNPAYWALL_EMAIL 照旧生效）。
- 只新增可选参数 UnpaywallClient(trust_env=...):不传（None）与独立版完全一样
  （requests 默认行为，会读环境变量 HTTP(S)_PROXY）；传 False 时不读。
  在 LiteratureHub 页面上对应「下载选项 → 沿用终端的代理环境变量」开关。
- 新增一个辅助函数 candidate_urls(result):把一个结果的全部可试地址按
  「直链 PDF 优先、落地页其次」排好，供获取链路逐个尝试。
"""

import logging
import os
import requests
from typing import Dict, Optional, Any
from dataclasses import dataclass
from pathlib import Path


# Unpaywall 明确拒绝的占位邮箱域名（一律 HTTP 422）
_REJECTED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")


@dataclass
class UnpaywallLocation:
    """Unpaywall 论文位置信息"""
    url: str
    source: str
    license: Optional[str] = None
    version: Optional[str] = None
    is_oa: bool = False
    url_for_pdf: Optional[str] = None           # 直链 PDF（独立版新增）
    url_for_landing_page: Optional[str] = None  # 落地页（独立版新增）


@dataclass
class UnpaywallResult:
    """Unpaywall 查询结果"""
    doi: str
    is_oa: bool  # 是否开放获取
    oa_locations: list
    best_oa_location: Optional[UnpaywallLocation]
    title: Optional[str] = None
    year: Optional[str] = None
    journal: Optional[str] = None

    @property
    def has_pdf(self) -> bool:
        """是否有可用的 PDF"""
        return self.is_oa and self.best_oa_location is not None

    @property
    def pdf_url(self) -> Optional[str]:
        """获取最佳下载地址

        优先级: best_oa_location 的直链 PDF > best_oa_location 的 url >
        其他 oa_locations 中的直链 PDF
        """
        if self.best_oa_location:
            if self.best_oa_location.url_for_pdf:
                return self.best_oa_location.url_for_pdf
            if self.best_oa_location.url:
                return self.best_oa_location.url

        # 兜底: 在所有位置中找第一个直链 PDF
        for loc in self.oa_locations:
            if loc.url_for_pdf:
                return loc.url_for_pdf
        return None


def candidate_urls(result: UnpaywallResult) -> list:
    """一个结果的全部可试地址，直链 PDF 优先、落地页其次（集成版新增）。

    ``pdf_url`` 只给一个地址，而它常常是落地页而不是 PDF；获取链路需要把每个位置
    都试一遍，所以这里把全部 ``url_for_pdf`` 排在前面、全部 ``url`` 排在后面，去重后返回。"""
    direct, landing = [], []
    locs = ([result.best_oa_location] if result.best_oa_location else []) + \
        list(result.oa_locations or [])
    for loc in locs:
        if loc.url_for_pdf:
            direct.append(loc.url_for_pdf)
        if loc.url:
            landing.append(loc.url)
    out = []
    for url in direct + landing:
        if url not in out:
            out.append(url)
    return out


class UnpaywallClient:
    """Unpaywall API 客户端

    用法：
    ```python
    client = UnpaywallClient(email="your-email@university.edu")
    result = client.query("10.1016/j.energy.2023.128788")

    if result.has_pdf:
        pdf_content = client.download_pdf(result.pdf_url)
    ```
    """

    API_BASE = "https://api.unpaywall.org/v2"
    USER_AGENT = "LiteratureHub-Downloader/1.0 (mailto:{email})"

    def __init__(self, email: str, timeout: int = 30, trust_env: Optional[bool] = None):
        """初始化 Unpaywall 客户端

        Args:
            email: 电子邮箱（Unpaywall 强制要求，用于统计和联系，须为真实邮箱）
            timeout: 请求超时时间（秒）
            trust_env: 请求是否读环境变量 HTTP(S)_PROXY。None = 独立版行为
                （requests 默认，会读）；False = 不读。（集成版新增的可选参数）

        Raises:
            ValueError: 邮箱为空、格式非法或为 example.com 等占位邮箱
        """
        if not email or "@" not in email:
            raise ValueError(
                "请提供有效的邮箱地址（Unpaywall API 强制要求，"
                "例如 --email you@university.edu）"
            )

        domain = email.rsplit("@", 1)[-1].strip().lower()
        if domain in _REJECTED_EMAIL_DOMAINS:
            raise ValueError(
                f"Unpaywall 拒绝占位邮箱域名 “{domain}”（一律返回 HTTP 422），"
                f"请使用真实邮箱，例如 --email you@university.edu"
            )

        self.email = email
        self.timeout = timeout
        self.logger = logging.getLogger(f"{self.__class__.__name__}")

        self.session = requests.Session()
        if trust_env is not None:
            self.session.trust_env = trust_env      # 不传 = 独立版行为,不动 requests 的默认值
        self.session.headers.update({
            "User-Agent": self.USER_AGENT.format(email=email),
            "Accept": "application/json"
        })

    def query(self, doi: str) -> Optional[UnpaywallResult]:
        """查询论文的开放获取状态

        Args:
            doi: 论文 DOI

        Returns:
            UnpaywallResult 对象，如果查询失败返回 None
        """
        url = f"{self.API_BASE}/{doi}"
        params = {"email": self.email}

        try:
            self.logger.debug(f"查询 Unpaywall: {doi}")
            response = self.session.get(url, params=params, timeout=self.timeout)

            if response.status_code == 200:
                data = response.json()
                return self._parse_result(data)
            elif response.status_code == 404:
                self.logger.debug(f"Unpaywall 未找到论文: {doi}")
                return None
            elif response.status_code == 422:
                # 422 通常是邮箱非法（如 example.com 占位邮箱），单独提示
                self.logger.warning(
                    f"Unpaywall 拒绝请求（HTTP 422），通常是邮箱非法: "
                    f"请检查 email 配置（{self.email}）"
                )
                return None
            else:
                self.logger.warning(f"Unpaywall API 错误: HTTP {response.status_code}")
                return None

        except requests.exceptions.Timeout:
            self.logger.warning(f"Unpaywall 查询超时: {doi}")
            return None
        except Exception as e:
            self.logger.error(f"Unpaywall 查询失败: {e}")
            return None

    def _parse_result(self, data: Dict[str, Any]) -> Optional[UnpaywallResult]:
        """解析 Unpaywall API 响应"""
        try:
            def _parse_location(loc: Dict[str, Any]) -> UnpaywallLocation:
                """解析单个位置（独立版: 额外解析 url_for_pdf / url_for_landing_page）"""
                return UnpaywallLocation(
                    url=loc.get("url", ""),
                    source=loc.get("source", "unknown"),
                    license=loc.get("license"),
                    version=loc.get("version"),
                    is_oa=loc.get("is_oa", False),
                    url_for_pdf=loc.get("url_for_pdf"),
                    url_for_landing_page=loc.get("url_for_landing_page"),
                )

            # 解析开放获取位置
            oa_locations = [
                _parse_location(loc) for loc in data.get("oa_locations", [])
            ]

            # 解析最佳位置
            best_oa = None
            if data.get("best_oa_location"):
                best_oa = _parse_location(data["best_oa_location"])

            return UnpaywallResult(
                doi=data.get("doi", ""),
                is_oa=data.get("is_oa", False),
                oa_locations=oa_locations,
                best_oa_location=best_oa,
                title=data.get("title"),
                year=str(data.get("year", "")) if data.get("year") else None,
                journal=data.get("journal_name")
            )

        except Exception as e:
            self.logger.error(f"解析 Unpaywall 响应失败: {e}")
            return None

    def download_pdf(self, pdf_url: str, timeout: int = 60) -> Optional[bytes]:
        """下载 PDF 文件

        Args:
            pdf_url: PDF URL（可能是直链 PDF，也可能是落地页）
            timeout: 下载超时时间（秒）

        Returns:
            PDF 内容（bytes），失败返回 None
        """
        try:
            self.logger.debug(f"从 Unpaywall 下载: {pdf_url}")
            response = self.session.get(
                pdf_url, timeout=timeout, stream=True, allow_redirects=True
            )

            if response.status_code != 200:
                self.logger.warning(f"下载失败: HTTP {response.status_code}")
                return None

            content = response.content

            # 验证是否为有效 PDF（部分直链前几百字节可能有杂质，在前 1KB 内查找魔数）
            if b'%PDF' in content[:1024]:
                return content

            self.logger.warning(
                f"响应不是有效的 PDF 文件（可能是落地页 HTML）: {pdf_url}"
            )
            return None

        except requests.exceptions.Timeout:
            self.logger.warning(f"下载超时: {pdf_url}")
            return None
        except Exception as e:
            self.logger.error(f"下载失败: {e}")
            return None

    def download_by_doi(self, doi: str, output_path: str) -> bool:
        """通过 DOI 下载论文（一步完成）

        Args:
            doi: 论文 DOI
            output_path: 输出文件路径

        Returns:
            是否下载成功
        """
        # 查询论文
        result = self.query(doi)

        if not result or not result.has_pdf:
            self.logger.info(f"论文无开放获取版本: {doi}")
            return False

        # 下载 PDF
        pdf_content = self.download_pdf(result.pdf_url)

        if pdf_content:
            # 保存文件
            output_file = Path(output_path)
            output_file.parent.mkdir(parents=True, exist_ok=True)

            with open(output_file, 'wb') as f:
                f.write(pdf_content)

            self.logger.info(f"Unpaywall 下载成功: {output_path}")
            return True

        return False

    def get_oa_rate(self, doi_list: list) -> Dict[str, Any]:
        """统计 DOI 列表的开放获取率

        Args:
            doi_list: DOI 列表

        Returns:
            统计信息 {"total": int, "oa_count": int, "oa_rate": float}
        """
        total = len(doi_list)
        oa_count = 0

        for doi in doi_list:
            result = self.query(doi)
            if result and result.is_oa:
                oa_count += 1

        oa_rate = (oa_count / total * 100) if total > 0 else 0

        return {
            "total": total,
            "oa_count": oa_count,
            "oa_rate": oa_rate
        }


def create_unpaywall_client(email: str = None) -> UnpaywallClient:
    """创建 Unpaywall 客户端

    邮箱解析优先级: 显式参数 > 环境变量 UNPAYWALL_EMAIL > 显式报错。
    （原版回退 "literaturehub@example.com" 会被 API 拒绝，导致整条
    Unpaywall 通道静默失效，独立版已移除该回退）

    Args:
        email: 邮箱地址

    Returns:
        UnpaywallClient 实例

    Raises:
        ValueError: 未提供邮箱且环境变量未设置
    """
    if email is None:
        email = (os.environ.get("UNPAYWALL_EMAIL") or "").strip() or None

    if not email:
        raise ValueError(
            "未提供 Unpaywall 邮箱。请传入 email 参数，或设置环境变量 "
            "UNPAYWALL_EMAIL（Unpaywall 要求真实邮箱，不接受 example.com 占位邮箱）"
        )

    return UnpaywallClient(email=email)
