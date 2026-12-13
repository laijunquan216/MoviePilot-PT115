"""Loopback-only preflight UI, inside MP network namespace without external routes."""
import os
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout

PUBLIC=Path("/public")
BASE="http://127.0.0.1:3001"
ORIGIN="http://127.0.0.1:19115"


async def handle(request):
    if request.host!="127.0.0.1:19115" or request.headers.get("Origin",ORIGIN)!=ORIGIN:
        raise web.HTTPForbidden()
    path=request.path
    if path.startswith("/api/"):
        if (request.method not in ("GET","HEAD") and
                (request.method,path)!=("POST","/api/v1/login/access-token")):
            raise web.HTTPForbidden()
        if path.startswith(("/api/v1/storage/manage","/api/v1/filemanager/")):
            raise web.HTTPForbidden()
        headers={k:v for k,v in request.headers.items() if k.lower() in
                 ("authorization","content-type","accept","accept-language","x-api-key","x-device-id")}
        async with ClientSession(timeout=ClientTimeout(total=25),trust_env=False) as client:
            async with client.request(request.method,BASE+request.raw_path,headers=headers,
                                      data=await request.read(),allow_redirects=False) as response:
                return web.Response(body=await response.read(),status=response.status,
                                    headers={"Content-Type":response.headers.get("Content-Type","application/octet-stream"),
                                             "Cache-Control":"no-store"})
    if request.method not in ("GET","HEAD"):
        raise web.HTTPForbidden()
    if path=="/PT115-Test.zip":
        return web.FileResponse("/sample/fixture.zip",headers={"Content-Disposition":"attachment; filename=PT115-Test.zip"})
    file=(PUBLIC/(path.lstrip("/") or "index.html")).resolve()
    if not file.is_relative_to(PUBLIC) or not file.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(file,headers={"Content-Security-Policy":
        "default-src 'self' data: blob:; connect-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; frame-ancestors 'none'; form-action 'self'; base-uri 'self'",
        "Referrer-Policy":"no-referrer","Cache-Control":"no-store"})


if __name__=="__main__":
    os.umask(0o077)
    app=web.Application(client_max_size=65536)
    app.router.add_route("*","/{tail:.*}",handle)
    web.run_app(app,path="/bridge/ui.sock",access_log=None,print=None)
