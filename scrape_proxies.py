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
WAIT_AFTER_GOTO_MS = 15000
GOTO_TIMEOUT_MS = 30000
CONCURRENCY = 3
RUNNER_TAG = os.getenv("RUNNER_TAG", os.name)

os.makedirs(SHOT_DIR, exist_ok=True)


def parse_proxy_url(raw_proxy: str, scheme: str = "http") -> str:
    """Convert host:port:user:pass (or a ready URL) into a proxy URL."""
    raw = raw_proxy.strip()
    if "://" in raw:
        return raw

    parts = raw.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"

    raise ValueError(f"Expected host:port:user:pass format, got: {raw_proxy}")


def to_playwright_proxy(proxy_url: str) -> dict[str, str]:
    """Convert a proxy URL into Playwright/Camoufox proxy dict."""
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


async def smooth_scroll(page):
    """Scroll down and back up smoothly after the initial wait."""
    total_height = await page.evaluate(
        "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
    )
    steps = 5
    for i in range(1, steps + 1):
        target_y = int((total_height * i) / steps) if total_height > 0 else i * 250
        await page.evaluate(
            "(y) => window.scrollTo({ top: y, behavior: 'smooth' })",
            target_y,
        )
        await page.wait_for_timeout(400)

    await page.evaluate("() => window.scrollTo({ top: 0, behavior: 'smooth' })")
    await page.wait_for_timeout(500)


async def inspect_browser(page):
    info = await page.evaluate(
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
    )

    fingerprint = await page.evaluate(
        """async () => {
            const gl = document.createElement('canvas').getContext('webgl');
            const debug = gl?.getExtension('WEBGL_debug_renderer_info');

            let uaData = null;
            if (navigator.userAgentData) {
                uaData = await navigator.userAgentData.getHighEntropyValues([
                    'platform',
                    'platformVersion',
                    'architecture',
                    'bitness',
                    'model',
                    'fullVersionList'
                ]);
            }

            return {
                userAgent: navigator.userAgent,
                platform: navigator.platform,
                userAgentData: uaData,
                language: navigator.language,
                languages: navigator.languages,
                timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                hardwareConcurrency: navigator.hardwareConcurrency,
                deviceMemory: navigator.deviceMemory,
                maxTouchPoints: navigator.maxTouchPoints,
                webglVendor: debug ? gl.getParameter(debug.UNMASKED_VENDOR_WEBGL) : null,
                webglRenderer: debug ? gl.getParameter(debug.UNMASKED_RENDERER_WEBGL) : null
            };
        }"""
    )

    print("Browser Environment:", info, flush=True)
    print("Browser Fingerprint:", fingerprint, flush=True)


async def run_one_proxy(
    idx: int,
    total: int,
    p: dict[str, str],
    sem: asyncio.Semaphore,
) -> dict:
    async with sem:
        host_port = p["url"].split("@")[-1]
        safe_host = host_port.replace(":", "_")
        shot_path = os.path.join(SHOT_DIR, f"session_{idx:02d}_{safe_host}.png")
        session_start = time.monotonic()
        hops: list[str] = []
        main_status: int | str = "N/A"
        context = None

        print(
            f"\n--- Session {idx}/{total}: {host_port} ({p['label']}) ---",
            flush=True,
        )

        try:
            proxy_cfg = to_playwright_proxy(p["url"])

            async with AsyncCamoufox(
                headless=True,
                os="macos",
                geoip=True,
                proxy=proxy_cfg,
                i_know_what_im_doing=True,
            ) as browser:
                context = await browser.new_context(ignore_https_errors=True)
                page = await context.new_page()

                def handle_response(resp):
                    nonlocal main_status
                    if (
                        resp.frame == page.main_frame
                        and resp.request.resource_type == "document"
                    ):
                        main_status = resp.status

                page.on("response", handle_response)
                page.on(
                    "framenavigated",
                    lambda frame: hops.append(frame.url)
                    if frame == page.main_frame
                    else None,
                )

                await page.goto(
                    URL,
                    wait_until="domcontentloaded",
                    timeout=GOTO_TIMEOUT_MS,
                )
                await page.wait_for_timeout(WAIT_AFTER_GOTO_MS)
                await smooth_scroll(page)
                await inspect_browser(page)

                # Uncomment if you want screenshots saved:
                # await page.screenshot(path=shot_path, full_page=True)
                # print("Screenshot saved:", shot_path, flush=True)

                html_content = await page.content()
                title_text = (await page.title() or "").strip()
                final_url = page.url
                duration = round(time.monotonic() - session_start, 2)
                saved = os.path.exists(shot_path)

                row = {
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

                print(
                    f"Done in {duration}s | "
                    f"Status: {row['status']} | "
                    f"Final URL: {row['final_url']} | "
                    f"HTML: {row['html_len']} chars",
                    flush=True,
                )
                return row

        except Exception as exc:
            duration = round(time.monotonic() - session_start, 2)
            row = {
                "session": idx,
                "runner": RUNNER_TAG,
                "proxy": host_port,
                "location": p["label"],
                "status": "ERROR",
                "final_url": None,
                "title": str(exc)[:120],
                "html_len": 0,
                "hops": hops,
                "screenshot": None,
                "elapsed_s": duration,
            }
            print(
                f"Failed in {duration}s | Error: {exc}",
                flush=True,
            )
            return row

        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass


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

    ok_count = sum(1 for r in results if r["status"] != "ERROR")
    total_s = round(time.monotonic() - start_all, 2)

    print(
        f"\n========== SUMMARY: {ok_count}/{len(results)} OK in {total_s}s ==========",
        flush=True,
    )
    print("\n========== FINAL RESULTS ==========", flush=True)
    for result in results:
        print(result, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
