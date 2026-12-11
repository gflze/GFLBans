from fastapi import APIRouter, Depends
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response

from gflbans.web.csrf import csrf_prepare
from gflbans.web.login import login_router
from gflbans.web.pages.chatlogs import chatlogs_router
from gflbans.web.pages.index import index_router
from gflbans.web.pages.infractions import infractions_router
from gflbans.web.pages.ips import ips_router
from gflbans.web.pages.logs import logs_router
from gflbans.web.pages.manage import management_router
from gflbans.web.pages.servers import servers_router

web_router = APIRouter(dependencies=[Depends(csrf_prepare)])

web_router.include_router(index_router, prefix='')
web_router.include_router(servers_router, prefix='/servers')
web_router.include_router(infractions_router, prefix='/infractions')
web_router.include_router(login_router, prefix='/login')
web_router.include_router(management_router, prefix='/manage')
web_router.include_router(logs_router, prefix='/logs')
web_router.include_router(chatlogs_router, prefix='/chatlogs')
web_router.include_router(ips_router, prefix='/ips')


class SetDark(BaseModel):
    enabled: bool


@web_router.get('/toggle_theme')
async def toggle_theme(request: Request, opposite: bool | None = None):
    if opposite is None:
        opposite = not request.session.get('opposite_theme', False)
    request.session['opposite_theme'] = opposite
    return Response(status_code=204)
