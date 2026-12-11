from contextlib import suppress
from typing import Dict, List, Set

from fastapi import APIRouter, Depends, HTTPException
from pymongo import DESCENDING
from pymongo.asynchronous.database import AsyncDatabase
from starlette.background import BackgroundTasks
from starlette.requests import Request

from gflbans.api.auth import AuthInfo, check_access, csrf_protect
from gflbans.api.infraction import create_infraction
from gflbans.internal.config import MONGO_DB
from gflbans.internal.constants import AUTHED_USER, NOT_AUTHED_USER
from gflbans.internal.database.infraction import build_query_dict
from gflbans.internal.database.ip import DPlayerIP, get_vpn_states
from gflbans.internal.flags import (
    INFRACTION_BAN,
    PERMISSION_BAN,
    PERMISSION_CREATE_INFRACTION,
    PERMISSION_SCOPE_GLOBAL,
    PERMISSION_VIEW_IP_LINKS,
)
from gflbans.internal.integrations.games.steam import get_steam_multiple_user_info
from gflbans.internal.ip_links import ip_link_graph
from gflbans.internal.log import logger
from gflbans.internal.models.api import PlayerObjSimple
from gflbans.internal.models.protocol import (
    CreateInfraction,
    IPBanSpray,
    IPBanSprayReply,
    IPBanSpraySkipped,
    IPLinkedAddress,
    IPLinkedPlayer,
    IPLookup,
    IPLookupReply,
)
from gflbans.internal.search import id64_or_none
from gflbans.internal.utils import is_valid_ipv4

ip_router = APIRouter()

NAME_LOOKUP_LIMIT = 300  # Max players to resolve names/avatars for in one lookup (Steam API batches of 100)
STEAM_BATCH_SIZE = 100


def _has_perms(auth: AuthInfo, required: int, check_admin: bool = False) -> bool:
    if auth.permissions & required != required:
        return False

    # Actions taken on behalf of an admin (through a server or API key) also need the admin's permission
    return not check_admin or auth.admin.permissions & required == required


async def _normalize_player(request: Request, gs_service: str, gs_id: str) -> str:
    normalized = await id64_or_none(request.app, gs_id) if gs_service == 'steam' else gs_id

    if normalized is None:
        raise HTTPException(detail='Invalid Steam ID', status_code=400)

    return normalized


async def banned_ips(db: AsyncDatabase, ips: List[str]) -> Set[str]:
    """IPs targeted by at least one active ban"""
    if not ips:
        return set()

    q = {
        '$and': [
            build_query_dict(AUTHED_USER, active_only=True),
            {'ip': {'$in': ips}, 'flags': {'$bitsAllSet': INFRACTION_BAN}},
        ]
    }

    return set(await db.infractions.distinct('ip', q))


async def _player_profiles(app, gs_ids: List[str]) -> Dict[str, dict]:
    profiles = {}

    for i in range(0, len(gs_ids), STEAM_BATCH_SIZE):
        with suppress(Exception):
            profiles.update(await get_steam_multiple_user_info(app, list(gs_ids[i : i + STEAM_BATCH_SIZE])))

    return profiles


# Lists are filled in after construction, so only None values are excluded (not unset ones)
@ip_router.get('/lookup', response_model=IPLookupReply, response_model_exclude_none=True)
async def ip_lookup(request: Request, query: IPLookup = Depends(IPLookup), auth: AuthInfo = Depends(check_access)):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization.', status_code=401)

    if not _has_perms(auth, PERMISSION_VIEW_IP_LINKS):
        raise HTTPException(detail='You do not have permission to view IP links!', status_code=403)

    if bool(query.gs_id) == bool(query.ip):
        raise HTTPException(detail="Exactly one of 'gs_id' or 'ip' must be provided.", status_code=400)

    db = request.app.state.db[MONGO_DB]

    if query.gs_id:
        target = await _normalize_player(request, query.gs_service, query.gs_id)
        graph = await ip_link_graph(
            db, players=[(query.gs_service, target)], max_hops=1 + query.depth, limit=query.limit
        )
        reply = IPLookupReply(target_type='player', target=target)
    else:
        if not is_valid_ipv4(query.ip):
            raise HTTPException(detail='Invalid IP address format', status_code=400)

        target = query.ip
        graph = await ip_link_graph(db, ips=[target], max_hops=1 + query.depth, limit=query.limit)
        reply = IPLookupReply(target_type='ip', target=target)

    reply.truncated = graph.truncated

    all_ips = list(graph.ips)
    vpn_states = await get_vpn_states(db, all_ips)
    banned = await banned_ips(db, all_ips)

    if reply.target_type == 'ip':
        reply.target_vpn = vpn_states.get(target)

    # Resolve names for the closest players first
    players = sorted(
        ((key, node) for key, node in graph.players.items() if node.distance > 0),
        key=lambda kv: (kv[1].distance, -(kv[1].last_seen or 0)),
    )
    steam_ids = [gs_id for (svc, gs_id), _ in players if svc == 'steam'][:NAME_LOOKUP_LIMIT]
    profiles = await _player_profiles(request.app, steam_ids)

    for (svc, gs_id), node in players:
        profile = profiles.get(gs_id) if svc == 'steam' else None
        lp = IPLinkedPlayer(
            gs_service=svc,
            gs_id=gs_id,
            gs_name=profile['name'] if profile else None,
            gs_avatar_url=profile['avatar_url'] if profile else None,
            first_seen=node.first_seen,
            last_seen=node.last_seen,
            distance=node.distance,
            via=node.via if node.distance > 1 else None,
        )

        (reply.direct_players if node.distance == 1 else reply.transitive_players).append(lp)

    ips = sorted(
        ((ip, node) for ip, node in graph.ips.items() if node.distance > 0),
        key=lambda kv: (kv[1].distance, -(kv[1].last_seen or 0)),
    )

    for ip, node in ips:
        la = IPLinkedAddress(
            ip=ip,
            vpn=vpn_states.get(ip),
            banned=ip in banned,
            first_seen=node.first_seen,
            last_seen=node.last_seen,
            distance=node.distance,
            via=node.via if node.distance > 1 else None,
        )

        (reply.direct_ips if node.distance == 1 else reply.transitive_ips).append(la)

    return reply


@ip_router.post(
    '/spray',
    response_model=IPBanSprayReply,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def ip_ban_spray(
    request: Request, query: IPBanSpray, tasks: BackgroundTasks, auth: AuthInfo = Depends(check_access)
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization.', status_code=401)

    required = PERMISSION_VIEW_IP_LINKS | PERMISSION_CREATE_INFRACTION | PERMISSION_BAN | PERMISSION_SCOPE_GLOBAL

    if not _has_perms(auth, required, check_admin=True):
        raise HTTPException(detail='You do not have permission to do this!', status_code=403)

    db = request.app.state.db[MONGO_DB]
    gs_id = await _normalize_player(request, query.player.gs_service, query.player.gs_id)

    links = await (
        db[DPlayerIP.__collection__]
        .find({'gs_service': query.player.gs_service, 'gs_id': gs_id}, {'ip': 1})
        .sort('last_seen', DESCENDING)
        .to_list(None)
    )
    ips = [link['ip'] for link in links]
    already_banned = await banned_ips(db, ips)
    reply = IPBanSprayReply()

    for ip in ips:
        if ip in already_banned:
            reply.skipped.append(IPBanSpraySkipped(ip=ip, reason='Already banned'))
            continue

        # Reuse the normal creation path for permissions, conflict checks, audit logging and notifications
        try:
            await create_infraction(
                request,
                CreateInfraction(
                    player=PlayerObjSimple(ip=ip),
                    reason=query.reason,
                    punishments=['ban'],
                    scope='global',
                    duration=None if query.permanent else query.duration,
                ),
                tasks,
                auth,
            )
        except HTTPException as e:
            reply.skipped.append(IPBanSpraySkipped(ip=ip, reason=str(e.detail)))
            continue
        except Exception:
            logger.error(f'IP ban spray failed to ban {ip}', exc_info=True)
            reply.skipped.append(IPBanSpraySkipped(ip=ip, reason='Internal error'))
            continue

        reply.banned.append(ip)

    logger.info(
        f'{auth.type}/{auth.authenticator_id} IP ban sprayed {query.player.gs_service}/{gs_id}:'
        f' {len(reply.banned)} banned, {len(reply.skipped)} skipped'
    )

    return reply
