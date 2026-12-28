"""One-shot child process for local, unauthenticated public-page parsing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import re
import signal
import sys
from pathlib import Path
from time import monotonic
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen


# The assistant is launched as a fresh Python process, so it must explicitly
# load the app-bundled dependencies rather than relying on the desktop shell.
BASE_DIR = Path(__file__).resolve().parent
VENDOR_DIR = BASE_DIR / "vendor"
if VENDOR_DIR.exists() and str(VENDOR_DIR) not in sys.path:
    sys.path.append(str(VENDOR_DIR))

from app_config import MAX_BATCH_LINKS
from core import (
    APP_UA,
    MediaItem,
    ParseResult,
    extract_douyin_item_id,
    fetch_url,
    make_parse_error,
    parse_share_url,
    suggest_name,
)
from public_browser import (
    PublicBrowser,
    enrich_previews_and_duplicates,
    parse_douyin_share_fallback,
)


RETRY_WITH_FRESH_BROWSER = {
    "BROWSER-READ",
    "DY-SECURITY-CHECK",
    "DY-PAGE-MISMATCH",
    "DY-PAGE-SHELL",
    "DY-NO-MEDIA",
}
PUBLIC_SHARE_FALLBACK = {
    "BROWSER-READ",
    "DY-SECURITY-CHECK",
    "DY-PAGE-MISMATCH",
    "DY-PAGE-SHELL",
    "DY-NO-MEDIA",
}
PROFILE_VIDEO_API = "https://api.s0o1.com/API/dyzy/"
PROFILE_IMAGE_API = "https://api.s0o1.com/API/dyzy/image.php"
PROFILE_TOTAL_TIMEOUT = 90
PROFILE_REQUEST_TIMEOUT = 25


def _install_termination_cleanup() -> None:
    """Turn termination into an exception so parse_payload's finally runs."""
    def terminate(signum, _frame) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    if sys.platform == "win32":
        # A console close or CTRL_BREAK is the only graceful stop Windows can
        # deliver; SIGTERM arrives as a hard terminate there.
        signal.signal(signal.SIGBREAK, terminate)


def _is_direct_douyin_work_url(link: str) -> bool:
    """Full work URLs can go straight to Edge without a redundant HTML GET."""
    parsed = urlparse(link)
    hostname = (parsed.hostname or "").lower()
    if not extract_douyin_item_id(link):
        return False
    if hostname in {"douyin.com", "www.douyin.com"}:
        return any(marker in parsed.path for marker in ("/video/", "/note/", "/slides/"))
    # iesdouyin.com/share/... is already Douyin's official server-rendered
    # work page. Resolving it first performs the same public request twice,
    # which needlessly increases security-check risk in a batch.
    if hostname in {"iesdouyin.com", "www.iesdouyin.com"}:
        return bool(re.search(r"/share/(?:video|note|slides)/\d+", parsed.path))
    return False


def _is_douyin_image_or_slides_url(*urls: str) -> bool:
    """Return True for /slides/ or /note/ routes that may contain Live Photos.

    Douyin's mobile SSR share HTML (iesdouyin.com/share/note/<id>/) strips the
    per-image Live Photo video stream and only exposes static cover JPEGs.
    """
    for candidate in urls:
        parsed = urlparse(str(candidate or ""))
        hostname = (parsed.hostname or "").lower()
        if "douyin.com" not in hostname:
            continue
        if re.search(r"/(?:slides|note)/\d+", parsed.path):
            return True
    return False


def _is_static_image_only_result(result: ParseResult | None) -> bool:
    """Return True when a fallback result contains only static image items."""
    if result is None or not result.items:
        return False
    return all(item.kind == "image" for item in result.items)


def serialise(result) -> dict[str, Any]:
    return {
        "source_url": result.source_url,
        "page_url": result.page_url,
        "title": result.title,
        "status": result.status,
        "error": result.error,
        "error_code": result.error_code,
        "error_hint": result.error_hint,
        "retryable": result.retryable,
        "content_type": result.content_type,
        "content_label": result.content_label,
        "author": result.author,
        "origin_type": result.origin_type,
        "debug": result.debug,
        "items": [asdict(item) for item in result.items],
    }


def _profile_media_key(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    for param in ("video_id", "vid", "item_id", "aweme_id", "uri"):
        values = query.get(param)
        if values and values[0].strip():
            return f"{param}:{values[0].strip()}"
    path = parsed.path or ""
    # Generic endpoints (e.g. /play, /video) distinguish assets via query params.
    if parsed.query and (not path or path.rstrip("/").split("/")[-1].lower() in {"play", "video", "download", "media"}):
        return f"{path}?{parsed.query}"
    return path or url


def _extract_profile_cover(value: dict[str, Any]) -> str:
    for key in ("cover", "cover_url", "origin_cover", "dynamic_cover", "poster", "thumb"):
        candidate = value.get(key)
        if isinstance(candidate, str) and urlparse(candidate.strip()).scheme == "https":
            return candidate.strip()
        if isinstance(candidate, dict):
            url_list = candidate.get("url_list") or candidate.get("urlList")
            if isinstance(url_list, list):
                for entry in url_list:
                    if isinstance(entry, str) and urlparse(entry.strip()).scheme == "https":
                        return entry.strip()
    return ""


def _request_profile_endpoint(endpoint: str, source_url: str, timeout: float) -> dict[str, Any]:
    request = Request(
        f"{endpoint}?{urlencode({'msg': source_url})}",
        headers={"User-Agent": APP_UA, "Accept": "application/json"},
    )
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("接口返回格式无法识别")
    if payload.get("error"):
        raise RuntimeError(str(payload["error"])[:160])
    return payload


def _collect_profile_media(
    endpoint: str,
    source_url: str,
    array_key: str,
    url_key: str,
    attempts: int,
    deadline: float,
) -> tuple[list[dict[str, Any]], str, list[int], list[str]]:
    collected: dict[str, dict[str, Any]] = {}
    author = ""
    counts: list[int] = []
    errors: list[str] = []
    stale_rounds = 0
    for _ in range(attempts):
        remaining = deadline - monotonic()
        if remaining <= 0:
            errors.append("总等待时间已到")
            break
        try:
            payload = _request_profile_endpoint(
                endpoint,
                source_url,
                min(PROFILE_REQUEST_TIMEOUT, max(1, remaining)),
            )
            values = payload.get(array_key) or []
            if not isinstance(values, list):
                raise ValueError("资源列表格式无法识别")
            round_author = str((payload.get("author") or {}).get("name") or "").strip()
            if author and round_author and round_author != author:
                errors.append(f"忽略不一致作者返回：{round_author}")
                continue
            counts.append(len(values))
            author = author or round_author
            before = len(collected)
            for value in values:
                if not isinstance(value, dict):
                    continue
                media_url = str(value.get(url_key) or "").strip()
                if urlparse(media_url).scheme != "https":
                    continue
                collected.setdefault(_profile_media_key(media_url), value)
            if values and len(collected) == before:
                stale_rounds += 1
                if stale_rounds >= 2:
                    break
            else:
                stale_rounds = 0
        except Exception as exc:  # noqa: BLE001 - partial third-party results remain useful.
            detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else str(exc)[:120]
            errors.append(detail or type(exc).__name__)
    return list(collected.values()), author, counts, errors


def parse_third_party_profile(source_url: str) -> ParseResult:
    deadline = monotonic() + PROFILE_TOTAL_TIMEOUT
    videos, author, video_counts, video_errors = _collect_profile_media(
        PROFILE_VIDEO_API, source_url, "video", "video_url", 5, deadline
    )
    images, image_author, image_counts, image_errors = _collect_profile_media(
        PROFILE_IMAGE_API, source_url, "image_list", "url", 2, deadline
    )
    author = author or image_author or "抖音用户"
    headers = {"User-Agent": APP_UA, "Referer": "https://www.douyin.com/", "Accept": "*/*"}
    items: list[MediaItem] = []
    for index, value in enumerate(videos, start=1):
        media_url = str(value["video_url"])
        title = str(value.get("desc") or "").strip() or f"{author}的主页视频"
        cover_url = _extract_profile_cover(value)
        items.append(
            MediaItem(
                source_url,
                source_url,
                media_url,
                "video",
                title=title,
                suggested_name=suggest_name(title, media_url, "video", index, source_url=source_url),
                headers=headers,
                preview_url=cover_url,
            )
        )
    for index, value in enumerate(images, start=1):
        media_url = str(value["url"])
        title = f"{author}的主页图片"
        items.append(
            MediaItem(
                source_url,
                source_url,
                media_url,
                "image",
                title=title,
                suggested_name=suggest_name(title, media_url, "image", index, source_url=source_url),
                headers=headers,
                preview_url=media_url,
            )
        )
    debug = [
        "已显式使用第三方 XiaoT API；仅发送主页链接，未发送 Cookie。",
        f"视频接口多轮返回：{video_counts or '全部失败'}；累计 {len(videos)} 个视频。",
        f"图集接口多轮返回：{image_counts or '全部失败'}；累计 {len(images)} 张图片。",
        "第三方接口不返回主页作品总数或图集分组，因此不能证明已覆盖主页全部作品。",
    ]
    errors = video_errors + image_errors
    if not items:
        result = make_parse_error(
            source_url,
            source_url,
            "PROFILE-API-FAILED",
            title=f"{author} · 第三方主页",
            status="empty",
            debug=debug + ([f"请求异常：{'; '.join(errors)}"] if errors else []),
        )
        result.origin_type = "profile"
        return result
    return ParseResult(
        source_url,
        source_url,
        f"{author} · 主页批量（{len(videos)} 视频 / {len(images)} 图片）",
        items,
        status="partial" if errors else "ok",
        error="部分第三方请求失败，当前展示多轮累计结果。" if errors else "",
        debug=debug + ([f"部分请求异常：{'; '.join(errors)}"] if errors else []),
        retryable=bool(errors),
        content_type="profile",
        content_label="第三方主页",
        author=author,
        origin_type="profile",
    )


def parse_payload(
    payload: dict,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict:
    links = payload.get("links", [])
    truncated = len(links) > MAX_BATCH_LINKS
    if truncated:
        links = links[:MAX_BATCH_LINKS]

    parsed_entries: list[ParseResult] = []

    def report_progress(input_index: int, link: str, entry_start: int) -> None:
        if progress_callback is None:
            return
        progress_callback(
            {
                "completed": input_index,
                "total": len(links),
                "current": link,
                "results": [serialise(result) for result in parsed_entries[entry_start:]],
            }
        )

    if payload.get("profile_mode"):
        for input_index, link in enumerate(links, start=1):
            entry_start = len(parsed_entries)
            parsed_entries.append(parse_third_party_profile(link))
            report_progress(input_index, link, entry_start)
        results = [serialise(result) for result in parsed_entries]
        total = sum(len(result["items"]) for result in results)
        return {
            "ok": total > 0,
            "message": f"主页第三方解析完成，累计发现 {total} 个资源；接口未提供完整性证明",
            "results": results,
        }

    browser: PublicBrowser | None = None
    preview_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview-pipeline")
    preview_jobs = []

    def ensure_browser() -> PublicBrowser:
        nonlocal browser
        if browser is None:
            candidate = PublicBrowser()
            try:
                candidate.start()
            # SIGTERM/SIGINT are converted to SystemExit so parse_payload's
            # outer finally can run. They may arrive while start() is still
            # booting, before ``browser = candidate``. Catch BaseException
            # only for resource cleanup, then immediately re-raise it.
            except BaseException:
                candidate.close()
                raise
            browser = candidate
        return browser

    def reset_browser() -> PublicBrowser:
        nonlocal browser
        if browser is not None:
            browser.close()
            browser = None
        return ensure_browser()

    def resolve_link(link: str) -> str:
        if _is_direct_douyin_work_url(link):
            return link
        try:
            page_url, _body, _headers, _trace = fetch_url(link)
            return page_url
        except OSError:
            return link

    def queue_preview(result) -> None:
        if not result.items:
            return
        future = preview_pool.submit(
            enrich_previews_and_duplicates,
            result.items,
            result.debug,
        )
        preview_jobs.append((result, future))

    def parse_work(link: str, page_url: str):
        nonlocal browser
        share_image_fallback: ParseResult | None = None
        try:
            if extract_douyin_item_id(f"{link} {page_url}"):
                # Prefer Douyin's official SSR share route for regular /video/
                # links. However, /slides/ and /note/ routes may contain Live
                # Photos whose video streams are stripped from the mobile SSR
                # HTML (iesdouyin.com/share/note/<id>/), so let Edge read the
                # full embedded payload first and keep the SSR route as fallback.
                if not _is_douyin_image_or_slides_url(link, page_url):
                    public_result = parse_douyin_share_fallback(link, page_url)
                    if public_result is not None:
                        if _is_static_image_only_result(public_result):
                            share_image_fallback = public_result
                        else:
                            queue_preview(public_result)
                            return public_result
                result = ensure_browser().parse_douyin(link, page_url)
                if result.error_code in RETRY_WITH_FRESH_BROWSER:
                    first_code = result.error_code
                    result = reset_browser().parse_douyin(link, page_url)
                    result.debug.insert(0, f"首次解析返回 {first_code}，已使用全新临时会话自动重试一次。")
                    if result.error_code in PUBLIC_SHARE_FALLBACK:
                        second_result = result
                        fallback = share_image_fallback or parse_douyin_share_fallback(link, page_url)
                        if fallback is not None:
                            result = fallback
                            result.debug.insert(
                                0,
                                f"新会话仍返回 {second_result.error_code}，官方公开分享页复查成功。",
                            )
                elif not result.items and share_image_fallback is not None:
                    result = share_image_fallback
                # A confirmed unavailable page can leave the anonymous session
                # in a stalled/loading state. Do not let that state contaminate
                # the next valid work in the batch. Successful works still reuse
                # one session, preserving the anti-challenge reliability fix.
                if result.error_code == "DY-WORK-UNAVAILABLE":
                    browser.close()
                    browser = None
                queue_preview(result)
            else:
                result = parse_share_url(link, use_browser_session=False)
            return result
        except Exception as exc:  # noqa: BLE001 - one bad link must not block a batch.
            text = str(exc)
            if extract_douyin_item_id(f"{link} {page_url}"):
                fallback = share_image_fallback or parse_douyin_share_fallback(link, page_url)
                if fallback is not None:
                    fallback.debug.insert(
                        0,
                        "系统内置 WebView 解析器未能启动或连接，已自动改用抖音官方公开分享页。",
                    )
                    queue_preview(fallback)
                    return fallback
            if "未找到独立的 Edge" in text or "不支持系统内置 WebView" in text:
                code = "BROWSER-NOT-FOUND"
            elif "浏览器启动" in text or "浏览器提前退出" in text or "WebView2 启动超时" in text or "WebView" in text:
                code = "BROWSER-START"
            else:
                code = "PARSE-UNEXPECTED"
            return make_parse_error(link, page_url, code, detail=text)

    # Douyin's public pages can present a short-lived browser check to every
    # fresh session. Reuse one isolated Edge session for the whole batch so its
    # public-page cookies survive between links, and navigate serially rather
    # than opening several simultaneous anonymous pages that are more likely to
    # remain on the empty verification shell.
    try:
        for input_index, link in enumerate(links, start=1):
            entry_start = len(parsed_entries)
            page_url = resolve_link(link)
            parsed_entries.append(parse_work(link, page_url))
            report_progress(input_index, link, entry_start)
    finally:
        if browser is not None:
            browser.close()
        preview_pool.shutdown(wait=True)
    for result, future in preview_jobs:
        try:
            future.result()
        except Exception as exc:  # noqa: BLE001 - previews are optional.
            result.debug.append(f"缩略图后台生成失败：{exc}")
    results = [serialise(result) for result in parsed_entries]
    total = sum(len(result["items"]) for result in results)
    errors = sum(1 for result in results if not result["items"])
    message = f"已处理 {len(links)} 个输入链接，解析 {len(results)} 个作品，发现 {total} 个资源"
    if truncated:
        message += f"，输入链接最多 {MAX_BATCH_LINKS} 条，剩余链接未执行"
    if errors:
        message += f"，{errors} 个链接需要处理"
    return {"ok": total > 0, "message": message, "results": results}


def main() -> int:
    _install_termination_cleanup()
    payload = json.loads(sys.stdin.read() or "{}")
    if "--stream" in sys.argv[1:]:
        def emit_progress(event: dict[str, Any]) -> None:
            print(json.dumps({"event": "progress", **event}, ensure_ascii=False), flush=True)

        result = parse_payload(payload, progress_callback=emit_progress)
        print(json.dumps({"event": "complete", "result": result}, ensure_ascii=False), flush=True)
    else:
        print(json.dumps(parse_payload(payload), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
