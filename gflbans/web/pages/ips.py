from fastapi import APIRouter, HTTPException
from starlette.requests import Request

from gflbans.internal.constants import GB_VERSION
from gflbans.internal.flags import PERMISSION_VIEW_IP_LINKS
from gflbans.web.pages import sctx

ips_router = APIRouter()


@ips_router.get('/')
async def ip_links(request: Request):
    sc = await sctx(request)
    if sc['user'] is None or not (sc['user'].permissions & PERMISSION_VIEW_IP_LINKS):
        raise HTTPException(detail='You do not have permission to view this page.', status_code=403)

    return request.app.state.templates.TemplateResponse(
        request,
        'pages/ip_lookup.html',
        {**sc, 'page': 'ips', 'GB_VERSION': GB_VERSION},
    )
