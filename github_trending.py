#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
GitHub趋势项目爬虫
~~~~~~~~~~~~~~~~

这个脚本可以爬取GitHub趋势页面上的热门项目信息，
支持按日期和编程语言筛选，并可将数据导出为CSV或JSON格式。
"""

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union
from urllib.parse import urlsplit
from urllib.request import getproxies


try:
    import requests
    from bs4 import BeautifulSoup
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ModuleNotFoundError as exc:
    # PyCharm or the terminal may still invoke the system Python even when the
    # project has a working virtual environment. Retry with that interpreter so
    # `python3 github_trending.py` behaves consistently after dependencies have
    # been installed into .venv.
    project_dir = Path(__file__).resolve().parent
    venv_python = (
        project_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin") /
        ("python.exe" if os.name == "nt" else "python")
    )
    if venv_python.exists() and Path(sys.prefix) != venv_python.parent.parent:
        os.execv(str(venv_python), [str(venv_python), *sys.argv])

    missing_package = "beautifulsoup4" if exc.name == "bs4" else exc.name
    raise SystemExit(
        f"缺少依赖 {missing_package!r}。请先运行：\n"
        "python3 -m venv .venv\n"
        ".venv/bin/python -m pip install -r requirements.txt"
    ) from exc


class GitHubTrending:
    """GitHub趋势项目爬虫类"""

    BASE_URL = "https://github.com/trending"
    BLOCKLIST_FILE = "block_github.csv"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    def __init__(self) -> None:
        """初始化GitHub趋势爬虫"""
        self.base_dir = Path(__file__).resolve().parent
        self.session = self._create_session()
        self.system_socks_proxy: Optional[str] = None
        self._configure_system_proxy()

    def _create_session(
        self,
        *,
        trust_env: bool = True,
        proxy: Optional[str] = None,
    ) -> requests.Session:
        """创建带临时故障重试的请求会话。"""
        session = requests.Session()
        session.headers.update(self.HEADERS)
        session.trust_env = trust_env
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})

        # TLS EOF 在本地代理切换线路时通常是暂时故障，也需要纳入重试。
        # 403 不是临时服务错误，不能靠重复请求解决。
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            other=3,
            backoff_factor=0.5,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _configure_system_proxy(self) -> None:
        """优先使用环境/系统 HTTPS 代理，仅在缺少时补充 macOS SOCKS。"""
        explicit_proxy = any(
            os.environ.get(name) or os.environ.get(name.lower())
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        )
        if sys.platform != "darwin" or explicit_proxy:
            return

        system_proxies = getproxies()
        socks_proxy = system_proxies.get("socks")
        if not socks_proxy:
            return

        parsed_proxy = urlsplit(socks_proxy)
        if not parsed_proxy.hostname or not parsed_proxy.port:
            return

        # socks5h 让代理端解析 github.com，避免本地 DNS/直连失败。
        proxy_url = f"socks5h://{parsed_proxy.hostname}:{parsed_proxy.port}"
        self.system_socks_proxy = proxy_url

        # requests 本身支持系统 HTTPS 代理，优先尊重它；SOCKS 留作链路
        # 故障时的备用通道。如果没有 HTTP(S) 代理，则直接使用 SOCKS。
        if system_proxies.get("https") or system_proxies.get("all"):
            return

        self.session.trust_env = False
        self.session.proxies.update({"http": proxy_url, "https": proxy_url})

    @staticmethod
    def _response_text(response: requests.Response, url: str) -> str:
        """校验 GitHub 响应并返回 HTML。"""
        if response.status_code == 403:
            raise requests.HTTPError(
                f"HTTP 403：GitHub 或代理拒绝了请求（{url}）。"
                "请检查当前代理节点能否在浏览器中打开该页面；"
                "若短时间内频繁抓取，请稍后再试。",
                response=response,
            )
        response.raise_for_status()
        return response.text

    def _fetch_html(self, url: str) -> str:
        """获取页面；TLS 失败时切换代理，并用新连接再尝试一轮。"""
        using_socks = (
            self.system_socks_proxy is not None
            and self.session.proxies.get("https") == self.system_socks_proxy
        )
        primary_route_name = "系统 SOCKS 代理" if using_socks else "当前网络/HTTP代理"
        routes = [(primary_route_name, self.session, using_socks)]
        if self.system_socks_proxy and not using_socks:
            routes.append(("系统 SOCKS 代理", None, True))

        last_error: Optional[requests.RequestException] = None
        for round_number in range(2):
            for route_number, (route_name, existing_session, use_socks) in enumerate(routes):
                temporary_session: Optional[requests.Session] = None
                session = existing_session
                # 第二轮总是重建会话，清掉代理连接池中的异常连接。
                if session is None or round_number > 0:
                    temporary_session = self._create_session(
                        trust_env=not use_socks,
                        proxy=self.system_socks_proxy if use_socks else None,
                    )
                    session = temporary_session

                if round_number == 0 and route_number == 1:
                    print("当前网络/HTTP代理连接失败，正在尝试系统 SOCKS 代理...")
                elif round_number == 1 and route_number == 0:
                    print("代理链路仍不稳定，正在重建连接并重试...")

                try:
                    response = session.get(url, timeout=(10, 30))
                    return self._response_text(response, url)
                except (requests.ConnectionError, requests.Timeout) as error:
                    last_error = error
                finally:
                    if temporary_session is not None:
                        temporary_session.close()

            if round_number == 0:
                time.sleep(1)

        route_names = "和".join(name for name, _, _ in routes)
        raise requests.ConnectionError(
            f"{route_names}均无法连接 GitHub（已重建连接重试）"
        ) from last_error

    def get_trending(
        self, period: str = "daily", language: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        获取GitHub趋势项目信息

        参数:
            period: 时间范围，可选值为 'daily'(今日)、'weekly'(本周)、'monthly'(本月)，默认为'daily'
            language: 编程语言，例如'python'、'javascript'等，默认为None(所有语言)

        返回:
            包含项目信息的字典列表
        """
        # 构建URL
        url = self.BASE_URL
        if language:
            url = f"{url}/{language}"
        
        # 添加时间范围参数
        period_mapping = {"daily": "daily", "weekly": "weekly", "monthly": "monthly"}
        if period in period_mapping:
            separator = "?" if "?" not in url else "&"
            url = f"{url}{separator}since={period_mapping[period]}"

        # 从 block 列表和历史 CSV 中加载已存在的链接，避免重复
        blocklist = self._load_blocklist()

        history_urls: Set[str] = set()
        try:
            history_file = self._resolve_path("github_trending.csv")
            if history_file.exists():
                # 复用 _load_blocklist 读取简单的单列 CSV（无表头）
                history_urls = self._load_blocklist(str(history_file))
        except Exception:
            # 历史文件读取失败时，不影响本次抓取
            history_urls = set()

        existed_urls: Set[str] = blocklist | history_urls

        try:
            # 发送请求
            # 解析HTML
            repositories = self._parse_html(self._fetch_html(url))
            if not repositories:
                print(f"警告: 未能从页面解析到任何项目，URL: {url}")
                return []

            # 过滤掉已存在于 block_github.csv 和 github_trending.csv 中的链接
            filtered_repositories: List[Dict[str, Any]] = []
            seen_in_batch: Set[str] = set()
            for repo in repositories:
                url_value = repo.get('url')
                if not url_value:
                    continue
                if url_value in existed_urls:
                    continue
                if url_value in seen_in_batch:
                    continue
                seen_in_batch.add(url_value)
                filtered_repositories.append(repo)

            return filtered_repositories
        
        except requests.Timeout:
            print(f"请求超时: {url}")
            return []
        except requests.RequestException as e:
            print(f"请求出错: {e}")
            return []
        except Exception as e:
            print(f"处理过程中出错: {e}")
            return []

    def _parse_html(self, html_content: str) -> List[Dict[str, Any]]:
        """
        解析HTML内容，提取项目信息

        参数:
            html_content: HTML内容

        返回:
            包含项目信息的字典列表
        """
        soup = BeautifulSoup(html_content, 'html.parser')
        repositories: List[Dict[str, str]] = []

        # 查找所有项目块 - 尝试多种可能的选择器
        article_blocks = soup.select('article.Box-row')
        
        # 如果没找到，尝试其他可能的选择器
        if not article_blocks:
            article_blocks = soup.select('article')
        
        for article in article_blocks:
            # 尝试多种可能的选择器来找到仓库链接
            repo_name_element = (
                article.select_one('h2.h3.lh-condensed a') or
                article.select_one('h2 a') or
                article.select_one('h3 a') or
                article.select_one('a[href*="/"]')
            )
            
            if repo_name_element:
                href = repo_name_element.get('href')
                if href:
                    # 确保URL是完整的
                    if href.startswith('http'):
                        repo_url = href
                    elif href.startswith('/'):
                        repo_url = f"https://github.com{href}"
                    else:
                        repo_url = f"https://github.com/{href}"
                    repositories.append({'url': repo_url})
        
        return repositories

    def _resolve_path(self, filename: Union[str, Path]) -> Path:
        """将相对路径解析到脚本所在目录"""
        path = Path(filename)
        if path.is_absolute():
            return path
        return self.base_dir / path

    def _load_blocklist(self, block_filename: Optional[str] = None) -> Set[str]:
        """
        加载 block 列表

        参数:
            block_filename: block列表文件名

        返回:
            包含所有 block 项目的集合
        """
        block_filename = self._resolve_path(block_filename or self.BLOCKLIST_FILE)
        blocklist: Set[str] = set()
        if not block_filename.exists():
            return blocklist

        try:
            with block_filename.open(newline='', encoding='utf-8') as block_file:
                reader = csv.reader(block_file)
                for row in reader:
                    if not row:
                        continue
                    value = row[0].strip()
                    if not value:
                        continue
                    if value.lower() == 'url' and not blocklist:
                        continue
                    blocklist.add(value)
        except OSError as e:
            print(f"读取 block 文件失败: {e}")

        return blocklist

    def add_to_blocklist(self, value: str, block_filename: Optional[str] = None) -> None:
        """
        将条目写入 block 列表文件

        参数:
            value: 要写入的字符串
            block_filename: block列表文件名
        """
        block_filename = self._resolve_path(block_filename or self.BLOCKLIST_FILE)
        value = value.strip()
        if not value:
            print("无法写入空字符串到 block 列表")
            return

        blocklist = self._load_blocklist(block_filename)
        if value in blocklist:
            print(f"{value} 已存在于 block 列表中")
            return

        needs_header = True
        if block_filename.exists():
            needs_header = block_filename.stat().st_size == 0

        try:
            with block_filename.open('a', newline='', encoding='utf-8') as block_file:
                writer = csv.writer(block_file)
                if needs_header:
                    writer.writerow(['url'])
                writer.writerow([value])
            print(f"已添加到 block 列表: {value}")
        except OSError as e:
            print(f"写入 block 文件失败: {e}")

    def save_to_csv(self, data: List[Dict[str, Any]], filename: str) -> None:
        """
        将数据保存为CSV文件

        参数:
            data: 要保存的数据
            filename: 文件名
        """
        if not data:
            print("没有数据可保存")
            return
        
        try:
            output_path = self._resolve_path(filename)
            if not data:
                return

            interesting_urls: Set[str] = set()
            interesting_file = self._resolve_path("interesting.csv")
            if interesting_file.exists():
                interesting_urls = self._load_blocklist(str(interesting_file))

            unique_data: List[Dict[str, Any]] = []
            batch_seen: Set[str] = set()
            for item in data:
                url_val = item.get("url")
                if not url_val:
                    continue
                if url_val in batch_seen:
                    continue
                if url_val in interesting_urls:
                    continue
                batch_seen.add(url_val)
                unique_data.append({"url": url_val})

            if not unique_data:
                print("没有新的数据可写入")
                return

            file_exists = output_path.exists()
            file_empty = (not file_exists) or output_path.stat().st_size == 0

            mode = 'w' if file_empty else 'a'
            encoding = 'utf-8-sig' if file_empty else 'utf-8'

            with output_path.open(mode, newline='', encoding=encoding) as csvfile:
                for item in unique_data:
                    csvfile.write(f"{item['url']}\n")

            print(f"数据已保存到 {output_path}")
        except Exception as e:
            print(f"保存CSV文件时出错: {e}")

    def save_to_json(self, data: List[Dict[str, Any]], filename: str) -> None:
        """
        将数据保存为JSON文件

        参数:
            data: 要保存的数据
            filename: 文件名
        """
        if not data:
            print("没有数据可保存")
            return
        
        try:
            output_path = self._resolve_path(filename)
            with output_path.open('w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
            print(f"数据已保存到 {output_path}")
        except Exception as e:
            print(f"保存JSON文件时出错: {e}")


def main() -> None:
    """主函数，处理命令行参数并执行爬虫"""
    parser = argparse.ArgumentParser(description='GitHub趋势项目爬虫')
    parser.add_argument(
        '--period',
        type=str,
        default='all',
        choices=['daily', 'weekly', 'monthly', 'all'],
        help='时间范围：daily(今日)、weekly(本周)、monthly(本月)、all(依次抓取三种周期)'
    )
    parser.add_argument('--language', type=str, default=None,
                        help='编程语言，例如python、javascript等')
    parser.add_argument('--output', type=str, default='github_trending.csv',
                        help='输出文件名')
    parser.add_argument('--format', type=str, default='csv',
                        choices=['csv', 'json'],
                        help='输出格式：csv或json')
    
    args = parser.parse_args()
    
    # 创建爬虫实例
    scraper = GitHubTrending()
    
    # 获取趋势项目
    all_repos: List[Dict[str, Any]] = []
    periods_to_fetch = (
        ['daily', 'weekly', 'monthly'] if args.period == 'all' else [args.period]
    )

    for period in periods_to_fetch:
        print(
            f"正在获取GitHub {period} 趋势项目"
            + (f"（{args.language}）" if args.language else "...")
        )
        repos = scraper.get_trending(period=period, language=args.language)
        if not repos:
            print(f"{period} 周期未获取到任何数据")
            continue
        print(f"{period} 周期获取到 {len(repos)} 个项目")
        all_repos.extend(repos)
    
    if not all_repos:
        print("未获取到任何数据")
        return
    
    print(f"合并后共获取到 {len(all_repos)} 个项目（可能包含不同周期重复项，将在保存时再次去重）")
    
    # 保存数据
    if args.format == 'csv':
        output_file = args.output if args.output.endswith('.csv') else f"{args.output}.csv"
        scraper.save_to_csv(all_repos, output_file)
    else:
        output_file = args.output if args.output.endswith('.json') else f"{args.output}.json"
        scraper.save_to_json(all_repos, output_file)


if __name__ == '__main__':
    main()
