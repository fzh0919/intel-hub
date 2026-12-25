"""Check every setting and connection and say how to fix what is wrong: python -m src.doctor (L5)."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from pydantic import ValidationError

from src.collectors.http_safe import FetchError, SSRFError
from src.collectors.manager import CollectorManager
from src.config import AppConfig, EnvSettings, load_app_config, load_settings
from src.pipeline.font_subsetter import BODY_FONT, DISPLAY_FONT
from src.pipeline.llm_endpoints import Endpoint, endpoints_from
from src.redaction import redact_text

_MARKS = {"ok": "✓", "warn": "!", "bad": "✗"}
_MIN_FREE_MB = 1024
_LLM_HINTS = {
    401: "密钥不对，检查 {key}。", 403: "密钥没有权限，检查 {key} 和账户状态。",
    404: "地址或模型名不对：{base} 要以 /v1 这类前缀结尾，不带 /chat/completions；再核对模型名。",
    402: "账户余额不足。", 429: "被限流或额度用完，稍后再试，或检查账户余额。"}


@dataclass(frozen=True, slots=True)
class Finding:
    """The result of one check: ``fix`` says what to change when it is not ok."""

    level: Literal["ok", "warn", "bad"]
    what: str
    fix: str = ""

    def __str__(self) -> str:
        return f"{_MARKS[self.level]} {self.what}" + (f"\n    → {self.fix}" if self.fix else "")


def _validation_findings(source: str, exc: ValidationError) -> list[Finding]:
    """One finding for each wrong field. Values stay out of it: they may be secrets."""
    found = []
    for error in exc.errors(include_input=False, include_url=False):
        name = ".".join(str(part) for part in error["loc"]) or "组合检查"
        reason = "没有填" if error["type"] == "missing" else error["msg"].removeprefix("Value error, ")
        found.append(Finding("bad", f"{source} 的 {name}：{reason}", f"改 {source} 里的这一项，再运行一次。"))
    return found


def check_config() -> tuple[EnvSettings | None, AppConfig | None, list[Finding]]:
    """Load both configuration files."""
    findings: list[Finding] = []
    settings: EnvSettings | None = None
    app_config: AppConfig | None = None
    try:
        settings = load_settings()
        findings.append(Finding("ok", "环境变量完整"))
    except ValidationError as exc:
        findings += _validation_findings(".env", exc)
    path = settings.INTEL_CONFIG_PATH if settings else Path("config.yaml")
    try:
        app_config = load_app_config(path)
        app_config.activate()
        findings.append(Finding("ok", f"{path} 有效，时区 {app_config.pipeline.time_zone}"))
    except ValidationError as exc:
        findings += _validation_findings(str(path), exc)
    except yaml.YAMLError as exc:
        findings.append(Finding("bad", f"{path} 不是有效的 YAML", " ".join(str(exc).split())[:300]))
    except OSError as exc:
        findings.append(Finding("bad", f"{path} 打不开", str(exc)))
    return settings, app_config, findings


async def _check_model(
    client: httpx.AsyncClient, endpoint: Endpoint, model: str, secrets: tuple[str, ...], session_header: str
) -> Finding:
    names = ("LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_API_KEY") if endpoint.name == "备用端点" else ("LLM_BASE_URL", "LLM_API_KEY")
    what = f"{endpoint.name}的模型 {model}"
    session = {session_header: f"intel-hub-doctor-{uuid.uuid4().hex[:12]}"} if session_header else {}
    try:
        resp = await client.post(
            endpoint.url, headers={"Authorization": f"Bearer {endpoint.api_key}"} | session,
            json={"model": model, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 16})
    except httpx.HTTPError as exc:
        return Finding("bad", f"{what} 连不上（{type(exc).__name__}）", f"检查 {names[0]} 和这台机器的网络。")
    if resp.status_code == 200:
        return Finding("ok", f"{what} 可用")
    hint = _LLM_HINTS.get(resp.status_code, "").format(base=names[0], key=names[1])
    detail = redact_text(" ".join(resp.text.split())[:200], secrets)
    return Finding("bad", f"{what} 返回 HTTP {resp.status_code}", f"{hint} 对方说：{detail}".strip())


async def check_models(settings: EnvSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> list[Finding]:
    """Send one tiny request to every configured model."""
    pairs = [
        (endpoint, model) for endpoint in endpoints_from(settings)
        for model in dict.fromkeys(filter(None, (endpoint.model, endpoint.synthesis_model)))]
    async with httpx.AsyncClient(timeout=60.0, transport=transport) as client:
        found = await asyncio.gather(*(
            _check_model(client, endpoint, model, settings.secret_values(), settings.LLM_SESSION_HEADER) for endpoint, model in pairs))
    if not settings.LLM_FALLBACK_BASE_URL:
        found.append(Finding("warn", "没有备用端点", "可选：填 LLM_FALLBACK_*，主端点出故障时简报仍能准时。"))
    return list(found)


async def check_telegram(settings: EnvSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> list[Finding]:
    """Check the bot token and that the bot may write to the chat, without sending anything."""
    base = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}"
    async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
        try:
            me = await client.post(f"{base}/getMe")
            if me.status_code != 200:
                return [Finding("bad", f"Telegram 不认这个机器人（HTTP {me.status_code}）", "向 @BotFather 重新要 token，填到 TELEGRAM_BOT_TOKEN。")]
            chat = await client.post(f"{base}/getChat", json={"chat_id": settings.TELEGRAM_CHAT_ID})
        except httpx.HTTPError as exc:
            return [Finding("bad", f"连不上 Telegram（{type(exc).__name__}）", "检查这台机器能否访问 api.telegram.org。")]
    name = str((me.json().get("result") or {}).get("username") or "")
    if chat.status_code != 200:
        return [Finding(
            "bad", f"机器人 @{name} 找不到聊天 {settings.TELEGRAM_CHAT_ID}",
            f"先在 Telegram 打开 https://t.me/{name} 点“开始”，再核对 TELEGRAM_CHAT_ID。")]
    return [Finding("ok", f"Telegram 机器人 @{name} 可用")]


def _writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def check_storage(settings: EnvSettings) -> list[Finding]:
    """Check write access, free space and fonts."""
    findings: list[Finding] = []
    for name, folder in (("数据库", settings.INTEL_DB_PATH.parent), ("归档", settings.INTEL_ARCHIVE_DIR)):
        if _writable(folder):
            findings.append(Finding("ok", f"{name}目录 {folder} 可写"))
        else:
            findings.append(Finding("bad", f"{name}目录 {folder} 不可写", "Docker 部署时在宿主机运行：sudo chown -R 10001:10001 data"))
    folder = settings.INTEL_DB_PATH.parent
    if folder.is_dir():
        free_mb = shutil.disk_usage(folder).free // 1_048_576
        findings.append(
            Finding("ok", f"磁盘剩余 {free_mb / 1024:.1f} GB") if free_mb >= _MIN_FREE_MB
            else Finding("warn", f"磁盘只剩 {free_mb} MB", "清理磁盘，或调小 RAW_TEXT_RETENTION_DAYS。"))
    missing = [name for name in (DISPLAY_FONT, BODY_FONT) if not (settings.INTEL_FONTS_DIR / name).is_file()]
    findings.append(
        Finding("warn", f"缺字体 {'、'.join(missing)}，网页版会用系统字体", f"运行 python scripts/prepare_fonts.py {settings.INTEL_FONTS_DIR}")
        if missing else Finding("ok", "网页版字体齐全"))
    return findings


async def check_sources(manager: Any, app_config: AppConfig) -> list[Finding]:
    """Fetch one item from every enabled source, six at a time."""
    enabled = [source for source in app_config.sources if source.enabled]
    slots = asyncio.Semaphore(6)

    async def _check(source: Any) -> Finding | None:
        async with slots:
            try:
                await manager.preview(source, limit=1)
            except (FetchError, SSRFError, TimeoutError, httpx.HTTPError) as exc:
                return Finding(
                    "warn", f"信源 {source.source_id} 抓不到：{(str(exc) or '超时')[:160]}",
                    f"发送 /sources off {source.source_id} 停用，或在 config.yaml 里换地址。")
        return None

    failed = [finding for finding in await asyncio.gather(*map(_check, enabled)) if finding]
    return [Finding("ok", f"信源 {len(enabled) - len(failed)}/{len(enabled)} 个能抓到"), *failed]


async def _source_findings(settings: EnvSettings, app_config: AppConfig) -> list[Finding]:
    manager = CollectorManager(
        app_config.sources, raw_repo=None, ingest_fn=None,  # type: ignore[arg-type]
        reddit_user_agent=settings.REDDIT_USER_AGENT, reddit_client_id=settings.REDDIT_CLIENT_ID,
        reddit_client_secret=settings.REDDIT_CLIENT_SECRET, github_token=settings.GITHUB_TOKEN)
    try:
        return await check_sources(manager, app_config)
    finally:
        await manager.close()


async def examine(*, sources: bool, report: Callable[[Finding], None]) -> bool:
    """Run every check, report each finding as it comes and return True when nothing is broken."""
    healthy = True

    def _add(findings: list[Finding]) -> None:
        nonlocal healthy
        for finding in findings:
            healthy = healthy and finding.level != "bad"
            report(finding)

    settings, app_config, findings = check_config()
    _add(findings)
    if settings is None:
        return False
    _add(check_storage(settings))
    checks: list[Awaitable[list[Finding]]] = [check_models(settings), check_telegram(settings)]
    if app_config is not None and sources:
        checks.append(_source_findings(settings, app_config))
    for check in checks:
        _add(await check)
    if not settings.tavily_api_keys():
        _add([Finding("warn", "没有 Tavily 密钥，简报和问答不会联网核对", "可选：填 TAVILY_API_KEYS。")])
    return healthy


def main(argv: Sequence[str] | None = None) -> int:
    """Print the findings; the exit code is 1 when something has to be fixed."""
    parser = argparse.ArgumentParser(description="检查配置和连接，说明哪一项要改、怎么改")
    parser.add_argument("--no-sources", action="store_true", help="跳过逐个抓取信源")
    args = parser.parse_args(argv)
    healthy = asyncio.run(examine(sources=not args.no_sources, report=lambda finding: print(finding, flush=True)))
    print("\n可以启动。" if healthy else "\n先改好标 ✗ 的项。")
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
