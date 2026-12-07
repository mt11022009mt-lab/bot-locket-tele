import asyncio
import time
from typing import Any

import httpx

from config import LIVE_SERVICES


async def check_single_service(client: httpx.AsyncClient, svc: dict[str, str]) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        resp = await client.get(svc["url"], follow_redirects=True)
        latency_ms = round((time.perf_counter() - start) * 1000)
        code = resp.status_code
        svc_type = svc.get("type", "http")

        if svc_type == "zalo_health":
            ok = code == 200
            detail = f"HTTP {code}"
            if ok:
                try:
                    data = resp.json()
                    bot_status = data.get("botStatus", "?")
                    groups = data.get("groups", "?")
                    uptime = data.get("uptime", "?")
                    detail = f"HTTP 200 | {bot_status} | {groups} nhóm | uptime {uptime}s"
                except Exception:
                    pass
            return {
                "key": svc["key"],
                "label": svc["label"],
                "ok": ok,
                "latency_ms": latency_ms,
                "detail": detail,
            }

        if svc_type == "supabase":
            # Supabase trả 401 khi không gửi apikey là bình thường (đang thức).
            # 540 hoặc 5xx nghĩa là project đang bị pause hoặc lỗi.
            ok = code < 500
            detail = f"HTTP {code} (Đang thức)" if ok else f"HTTP {code} (Có thể đang bị Pause!)"
            return {
                "key": svc["key"],
                "label": svc["label"],
                "ok": ok,
                "latency_ms": latency_ms,
                "detail": detail,
            }

        ok = 200 <= code < 400
        return {
            "key": svc["key"],
            "label": svc["label"],
            "ok": ok,
            "latency_ms": latency_ms,
            "detail": f"HTTP {code}",
        }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000)
        return {
            "key": svc["key"],
            "label": svc["label"],
            "ok": False,
            "latency_ms": latency_ms,
            "detail": f"Lỗi: {type(exc).__name__}",
        }


async def check_all_services(timeout: float = 12.0) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        tasks = [check_single_service(client, svc) for svc in LIVE_SERVICES]
        return await asyncio.gather(*tasks)
