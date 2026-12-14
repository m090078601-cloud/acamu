import asyncio
import json
import os
import re
import time
from urllib.parse import urlparse

from camoufox.async_api import AsyncCamoufox

PROXY_KEY_RE = re.compile(r"^PROXY_(\d+)$")
URL = "https://asiafilm.org/4/24edad31287f25fa4cbdc8fb4aab51a7"
SHOT_DIR = "screenshots"
RESULTS_FILE = "results.json"
WAIT_AFTER_GOTO_S = 15.0
GOTO_TIMEOUT_MS = 25000
STEP_TIMEOUT_S = 10.0
SESSION_HARD_TIMEOUT_S = 60.0
CONCURRENCY = 1
RUNNER_TAG = os.getenv("RUNNER_TAG", os.name)

os.makedirs(SHOT_DIR, exist_ok=True)


def parse_proxy_url(raw_proxy: str, scheme: str = "http") -> str:
    raw = raw_proxy.strip()
    if "://" in raw:
        return raw

    parts = raw.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"

    raise ValueError(f"Expected host:port:user:pass format, got: {raw_proxy}")


def to_playwright_proxy(proxy_url: str) -> dict[str, str]:
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Invalid proxy URL: {proxy_url}")

    cfg: dict[str, str] = {
        "server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    }
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def get_dynamic_proxies() -> list[dict[str, str]]:
    raw_map: dict[str, str] = {}

    all_secrets_raw = os.getenv("ALL_SECRETS", "").strip()
    if all_secrets_raw:
        parsed = json.loads(all_secrets_raw)
        if isinstance(parsed, dict):
            for key, val in parsed.items():
                if val is not None and str(val).strip():
                    raw_map[str(key)] = str(val).strip()

    for key, val in os.environ.items():
        if PROXY_KEY_RE.match(key) and val and val.strip():
            raw_map.setdefault(key, val.strip())

    numbered: list[tuple[int, str, str]] = []
    for key, raw_val in raw_map.items():
        match = PROXY_KEY_RE.match(key)
        if match:
            numbered.append((int(match.group(1)), key, raw_val))

    numbered.sort(key=lambda item: item[0])

    return [
        {
            "label": key,
            "url": parse_proxy_url(raw_val),
        }
        for _, key, raw_val in numbered
    ]


async def instant_scroll(page):
    total_height = await asyncio.wait_for(
        page.evaluate(
            "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
        ),
        timeout=STEP_TIMEOUT_S,
    )
    steps = 5
    for i in range(1, steps + 1):
        target_y = int((total_height * i) / steps) if total_height > 0 else i * 250
        await asyncio.wait_for(
            page.evaluate(
                "(y) => window.scrollTo({ top: y, behavior: 'instant' })",
                target_y,
            ),
            timeout=STEP_TIMEOUT_S,
        )
        await asyncio.sleep(0.25)

    await asyncio.wait_for(
        page.evaluate("() => window.scrollTo({ top: 0, behavior: 'instant' })"),
        timeout=STEP_TIMEOUT_S,
    )
    await asyncio.sleep(0.25)


async def inspect_browser(page):
    info = await asyncio.wait_for(
        page.evaluate(
            """() => ({
                userAgent: navigator.userAgent,
                platform: navigator.platform,
                language: navigator.language,
                languages: navigator.languages,
                timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                screen: `${screen.width}x${screen.height}`,
                viewport: `${innerWidth}x${innerHeight}`,
                devicePixelRatio: devicePixelRatio
            })"""
        ),
        timeout=STEP_TIMEOUT_S,
    )
    print("Browser Environment:", info, flush=True)


async def _execute_session(idx: int, total: int, p: dict[str, str]) -> dict:
    host_port = p["url"].split("@")[-1]
    safe_host = host_port.replace(":", "_")
    shot_path = os.path.join(SHOT_DIR, f"session_{idx:02d}_{safe_host}.png")
    session_start = time.monotonic()
    hops: list[str] = []
    main_status: int | str = "N/A"
    context = None

    proxy_cfg = to_playwright_proxy(p["url"])
    print(f"[{idx}/{total}] Launching AsyncCamoufox with {host_port}...", flush=True)

    async with AsyncCamoufox(
        headless=True,
        os="macos",
        geoip=True,
        proxy=proxy_cfg,
        i_know_what_im_doing=True,
    ) as browser:
        print(f"[{idx}/{total}] Browser ready; creating context...", flush=True)
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()

        def handle_response(resp):
            nonlocal main_status
            if resp.frame == page.main_frame and resp.request.resource_type == "document":
                main_status = resp.status

        page.on("response", handle_response)
        page.on(
            "framenavigated",
            lambda frame: hops.append(frame.url) if frame == page.main_frame else None,
        )

        print(f"[{idx}/{total}] Navigating to {URL}...", flush=True)
        await page.goto(URL, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)

        print(f"[{idx}/{total}] Loaded ({main_status}); waiting {WAIT_AFTER_GOTO_S}s...", flush=True)
        await asyncio.sleep(WAIT_AFTER_GOTO_S)

        print(f"[{idx}/{total}] Scrolling...", flush=True)
        await instant_scroll(page)

        print(f"[{idx}/{total}] Inspecting browser...", flush=True)
        await inspect_browser(page)

        print(f"[{idx}/{total}] Reading page HTML...", flush=True)
        html_content = await asyncio.wait_for(page.content(), timeout=STEP_TIMEOUT_S)
        title_text = (await asyncio.wait_for(page.title(), timeout=STEP_TIMEOUT_S) or "").strip()
        final_url = page.url
        duration = round(time.monotonic() - session_start, 2)
        saved = os.path.exists(shot_path)

        return {
            "session": idx,
            "runner": RUNNER_TAG,
            "proxy": host_port,
            "location": p["label"],
            "status": main_status,
            "final_url": final_url,
            "title": title_text,
            "html_len": len(html_content),
            "hops": hops,
            "screenshot": shot_path if saved else None,
            "elapsed_s": duration,
        }


async def run_one_proxy(idx: int, total: int, p: dict[str, str], sem: asyncio.Semaphore) -> dict:
    async with sem:
        host_port = p["url"].split("@")[-1]
        session_start = time.monotonic()
        print(f"\n--- Session {idx}/{total}: {host_port} ({p['label']}) ---", flush=True)

        try:
            row = await asyncio.wait_for(
                _execute_session(idx, total, p),
                timeout=SESSION_HARD_TIMEOUT_S,
            )
            print(
                f"[{idx}/{total}] Done in {row['elapsed_s']}s | "
                f"Status: {row['status']} | "
                f"Final URL: {row['final_url']} | "
                f"HTML: {row['html_len']} chars",
                flush=True,
            )
            return row

        except asyncio.TimeoutError:
            duration = round(time.monotonic() - session_start, 2)
            print(f"[{idx}/{total}] HARD TIMEOUT after {duration}s on {host_port}", flush=True)
            return {
                "session": idx,
                "runner": RUNNER_TAG,
                "proxy": host_port,
                "location": p["label"],
                "status": "TIMEOUT",
                "final_url": None,
                "title": f"Hard timeout after {SESSION_HARD_TIMEOUT_S}s",
                "html_len": 0,
                "hops": [],
                "screenshot": None,
                "elapsed_s": duration,
            }

        except Exception as exc:
            duration = round(time.monotonic() - session_start, 2)
            print(f"[{idx}/{total}] Failed in {duration}s | Error: {exc}", flush=True)
            return {
                "session": idx,
                "runner": RUNNER_TAG,
                "proxy": host_port,
                "location": p["label"],
                "status": "ERROR",
                "final_url": None,
                "title": str(exc)[:120],
                "html_len": 0,
                "hops": [],
                "screenshot": None,
                "elapsed_s": duration,
            }


async def main():
    start_all = time.monotonic()
    proxies = get_dynamic_proxies()

    print(f"\nTotal proxies: {len(proxies)} | Concurrency: {CONCURRENCY}", flush=True)
    print(f"Operating system: {os.name} ({RUNNER_TAG})", flush=True)

    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = [
        run_one_proxy(idx, len(proxies), p, sem)
        for idx, p in enumerate(proxies, start=1)
    ]
    results = await asyncio.gather(*tasks)

    with open(RESULTS_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    ok_count = sum(1 for r in results if r["status"] not in ("ERROR", "TIMEOUT"))
    total_s = round(time.monotonic() - start_all, 2)

    print(
        f"\n========== SUMMARY: {ok_count}/{len(results)} OK in {total_s}s ==========",
        flush=True,
    )
    for result in results:
        print(result, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
