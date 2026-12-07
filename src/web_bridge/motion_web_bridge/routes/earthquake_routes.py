"""지진 감시 길 · 받아서 넘기기만 한다 · humble 만(임시) · 수정 목록 H1

업무는 `earthquake_guard.EarthquakeGuard` 가 한다 · 설정 · 시험은 현장에서 명령(curl)으로 부른다.
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI, HTTPException, Request


def register_earthquake_routes(app: FastAPI, bridge) -> None:
    def _guard():
        guard = getattr(bridge, 'earthquake_guard', None)
        if guard is None:
            raise HTTPException(status_code=503, detail='지진 감시가 준비되지 않았습니다')
        return guard

    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 · 빈 몸통
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='request body must be an object')
        return body

    @app.get('/api/safety/earthquake')
    async def earthquake_status():
        return _guard().status()

    @app.put('/api/safety/earthquake/config')
    async def earthquake_config(request: Request):
        body = await _body(request)
        try:
            return await asyncio.to_thread(_guard().set_config, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/safety/earthquake/release')
    async def earthquake_release(request: Request):
        # 사람 해제 · 정지 유지(지진 · 매장 화면 STOP)를 풀고 재개(프로그램 재시작 → 서보 ON) · 매장 화면 RESUME 과
        # 같다 · 확인 표시가 있어야 한다
        if (await _body(request)).get('confirmed') is not True:
            raise HTTPException(status_code=400, detail='confirmed: true 가 필요합니다')
        return await asyncio.to_thread(_guard().release)

    @app.post('/api/safety/earthquake/test')
    async def earthquake_test(request: Request):
        # 현장 시험 · 가짜 지진으로 긴급 정지 → 유지(RESUME 시 재개) · 모터가 실제로 선다 · hold_sec 는 받아도 안 쓴다(H3)
        if (await _body(request)).get('confirmed') is not True:
            raise HTTPException(status_code=400, detail='confirmed: true 가 필요합니다')
        return await asyncio.to_thread(_guard().simulate)
