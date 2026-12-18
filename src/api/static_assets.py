import json
import re
from pathlib import Path, PurePath

from fastapi.responses import HTMLResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.staticfiles import StaticFiles

from src.api.frontend_assets import resolve_frontend_static_dirs

_HASHED_ASSET = re.compile(
    r"(?:/static/js/(?:vendor/)?[^/]+[.][a-f0-9]{16}[.](?:js|json)|/static-vue/viewjs/[^/]+[.][a-f0-9]{16}[.]js|"
    r"/static-vue/assets/(?:[^/]+-[A-Za-z0-9_-]{8}[.](?:js|css)|(?:css|viewcss)/[^/]+[.][a-f0-9]{16}[.]css))"
)
_SCRIPT_LINK = re.compile(r'(src|content)="(/static/js/|/static-vue/viewjs/)([^"?]+[.]js)(?:[?][^"]*)?"')


def _manifest(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


_STYLE_LINK = re.compile(r'href="/static-vue/assets/((?:css|viewcss)/[^"?]+[.]css)(?:[?][^"]*)?"')


def mount_frontend_assets(app, api_dir):
    shell, js = resolve_frontend_static_dirs(api_dir)
    dist = Path(api_dir) / "frontend" / "static-dist"
    mounted = {route.name for route in app.routes if hasattr(route, "name")}
    if js and "static_js" not in mounted:
        app.mount("/static/js", StaticFiles(directory=js), name="static_js")
    if Path(shell).is_dir() and "static" not in mounted:
        app.mount("/static", StaticFiles(directory=shell), name="static")
    if dist.is_dir() and "static_vue" not in mounted:
        app.mount("/static-vue", VueStaticFiles(directory=dist, html=True), name="static_vue")
    if not any(m.cls is StaticCacheMiddleware for m in app.user_middleware):
        app.add_middleware(StaticCacheMiddleware)

    manifest = dist / "assets" / "styles.json"

    def read_shell(filename):
        html = (Path(shell) / filename).read_text(encoding="utf-8")
        # Vue scope IDs change with rebuilt scripts even while the server stays up.
        styles = _manifest(manifest)
        scripts = {
            "/static/js/": _manifest(Path(js) / "scripts.json") if js else {},
            "/static-vue/viewjs/": _manifest(dist / "viewjs" / "scripts.json"),
        }

        def script(match):
            attr, prefix, name = match.groups()
            asset = scripts[prefix].get(name)
            return f'{attr}="{prefix}{asset}"' if asset else match[0]

        html = _SCRIPT_LINK.sub(script, html)

        def version(match):
            asset = styles.get(match[1])
            return f'href="/static-vue/assets/{asset}"' if asset else match[0]

        return _STYLE_LINK.sub(version, html)

    return shell, read_shell


def admin_response(read_shell):
    return HTMLResponse(read_shell("admin.html"), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


class VueStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            headers = Headers(scope=scope)
            route = PurePath(path)
            if (
                exc.status_code != 404
                or route.suffix
                or route.parts[:1] in (("assets",), ("viewjs",))
                or "text/html" not in headers.get("accept", "")
                or headers.get("sec-fetch-mode", "navigate") != "navigate"
            ):
                raise
            return await super().get_response("index.html", scope)


class StaticCacheMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith(("/static/", "/static-vue/")):
            if response.status_code in (200, 206, 304) and _HASHED_ASSET.fullmatch(path):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
