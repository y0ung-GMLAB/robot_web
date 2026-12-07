"""매장 화면 길 · 받아서 넘기기만 한다 · humble 만(임시) · 수정 목록 H3

업무는 `store_control.StoreControl` · 화면은 `static/store/` · 주소 `/store`(`system_routes`).
화면 잠금 · 이 PC 에 비밀번호가 있으면 상태 · STOP · RESUME 이 쿠키를 본다 · 401 이면 화면이 비밀번호 칸.
PC 끼리 부르는 `/api/store/local/*` 는 비밀번호 없이(사용자 2026-12-08 「로봇 PC 들은 비밀번호 필요 없어」).
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from motion_web_bridge.store_control import COOKIE_MAX_AGE_SEC, COOKIE_NAME, PasswordError


def register_store_routes(app: FastAPI, bridge) -> None:
    def _store():
        store = getattr(bridge, 'store_control', None)
        if store is None:
            raise HTTPException(status_code=503, detail='store control not ready')
        return store

    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 · 빈 몸통
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail='request body must be an object')
        return body

    def _token(request: Request) -> str:
        return request.cookies.get(COOKIE_NAME) or ''

    async def _run(function, *args, **kwargs):
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except PasswordError as exc:
            raise HTTPException(status_code=401, detail='password') from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get('/api/store/status')
    async def store_status(request: Request):
        return await _run(_store().status_all, _token(request))

    @app.post('/api/store/stop')
    async def store_stop(request: Request):
        target = str((await _body(request)).get('target') or 'all')
        return await _run(_store().act, 'stop', target, _token(request))

    @app.post('/api/store/resume')
    async def store_resume(request: Request):
        target = str((await _body(request)).get('target') or 'all')
        return await _run(_store().act, 'resume', target, _token(request))

    @app.post('/api/store/login')
    async def store_login(request: Request):
        token = await _run(_store().login, str((await _body(request)).get('password') or ''))
        response = JSONResponse({'success': True})
        if token:
            response.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE_SEC, httponly=True, samesite='strict')
        return response

    @app.put('/api/store/password')
    async def store_password(request: Request):
        # 현장에서 명령(curl)으로 · 화면 없음 · 지금 비밀번호가 있으면 맞아야 · target all = 같은 망 모든 로봇 PC
        body = await _body(request)
        return await _run(_store().set_password, str(body.get('password') or ''),
                          str(body.get('current_password') or ''), target=str(body.get('target') or 'self'))

    # 다른 PC 의 매장 화면 서버가 부르는 길 · 이 PC 만
    @app.get('/api/store/local/status')
    async def store_local_status():
        return await _run(_store().local_view)

    @app.post('/api/store/local/stop')
    async def store_local_stop():
        return await _run(_store().local_stop)

    @app.post('/api/store/local/resume')
    async def store_local_resume():
        return await _run(_store().local_resume)
