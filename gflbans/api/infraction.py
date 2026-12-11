import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
from typing import List, Optional, Union

import bson
from bson import ObjectId
from dateutil.tz import UTC
from fastapi import APIRouter, Depends, Header, HTTPException
from gridfs import AsyncGridFSBucket
from pymongo import DESCENDING
from starlette.background import BackgroundTasks
from starlette.requests import Request
from starlette.responses import JSONResponse

from gflbans.api.auth import AuthInfo, check_access, csrf_protect
from gflbans.api_util import (
    as_infraction,
    construct_ci_resp,
    exclude_private_comments,
    hide_ip_only_infractions,
    is_ip_only,
    obj_id,
    should_include_ip,
    should_include_vpn,
    str_id,
    user_str,
)
from gflbans.internal.config import (
    AUTO_STACK_MAX_AGE,
    AUTO_STACK_MULTIPLIER,
    AUTO_STACK_START_TIME,
    IP_INHERIT_WEBHOOK,
    MAX_UPLOAD_SIZE,
    MONGO_DB,
)
from gflbans.internal.constants import AUTHED_USER, NOT_AUTHED_USER, SERVER_KEY
from gflbans.internal.database.audit_log import (
    EVENT_COMMENT_DELETE,
    EVENT_COMMENT_EDIT,
    EVENT_COMMENT_NEW,
    EVENT_FILE_DELETE,
    EVENT_FILE_UPLOAD,
    EVENT_INFRACTION_EDIT,
    EVENT_INFRACTION_NEW,
    EVENT_INFRACTION_PURGE,
    EVENT_INFRACTION_REMOVE,
    DAuditLog,
)
from gflbans.internal.database.common import DFile
from gflbans.internal.database.infraction import DComment, DInfraction, build_query_dict
from gflbans.internal.database.ip import DIPInfo, DPlayerIP, get_vpn_states, last_known_ip, record_links
from gflbans.internal.database.server import DChatLog
from gflbans.internal.errors import SearchError
from gflbans.internal.flags import (
    INFRACTION_ADMIN_CHAT_BLOCK,
    INFRACTION_BAN,
    INFRACTION_CALL_ADMIN_BAN,
    INFRACTION_CHAT_BLOCK,
    INFRACTION_GLOBAL,
    INFRACTION_ITEM_BLOCK,
    INFRACTION_PERMANENT,
    INFRACTION_PLAYTIME_DURATION,
    INFRACTION_SESSION,
    INFRACTION_VOICE_BLOCK,
    PERMISSION_ADMIN_CHAT_BLOCK,
    PERMISSION_ASSIGN_TO_SERVER,
    PERMISSION_ATTACH_FILE,
    PERMISSION_BAN,
    PERMISSION_BLOCK_CHAT,
    PERMISSION_BLOCK_ITEMS,
    PERMISSION_BLOCK_VOICE,
    PERMISSION_CALL_ADMIN_BLOCK,
    PERMISSION_COMMENT,
    PERMISSION_CREATE_INFRACTION,
    PERMISSION_EDIT_ALL_INFRACTIONS,
    PERMISSION_PURGE_INFRACTIONS,
    PERMISSION_SCOPE_GLOBAL,
    PERMISSION_VIEW_CHAT_LOGS,
    PERMISSION_VIEW_IP_ADDR,
    PERMISSION_WEB_MODERATOR,
    scope_to_flag,
    str2pflag,
)
from gflbans.internal.infraction_utils import (
    check_immunity,
    create_dinfraction,
    discord_notify_create_infraction,
    discord_notify_ip_inherit,
    discord_notify_purge_infraction,
    ensure_ip_info,
    filter_badchars,
    get_permissions,
    get_user_data,
    modify_infraction,
    push_state_to_nodes,
)
from gflbans.internal.integrations.games import normalize_id, validate_id
from gflbans.internal.ip_links import ip_link_graph
from gflbans.internal.log import logger
from gflbans.internal.models.api import FileInfo, Infraction, Initiator
from gflbans.internal.models.protocol import (
    AddComment,
    CheckInfractions,
    CheckInfractionsReply,
    CreateInfraction,
    CreateInfractionFromChatLog,
    DeleteComment,
    DeleteFile,
    EditComment,
    GetInfractions,
    GetInfractionsReply,
    InfractionStatisticsReply,
    ModifyInfraction,
    RecursiveSearch,
    RemoveInfractionsOfPlayer,
    RemoveInfractionsOfPlayerReply,
    Search,
)
from gflbans.internal.pyapi_utils import load_admin
from gflbans.internal.search import contains_str, do_infraction_search, id64_or_none
from gflbans.internal.utils import is_valid_ipv4, slugify

infraction_router = APIRouter()


@infraction_router.post(
    '/chatlog',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def create_infraction_from_chatlog(
    request: Request,
    query: CreateInfractionFromChatLog,
    tasks: BackgroundTasks,
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization.', status_code=401)

    required_perm = PERMISSION_CREATE_INFRACTION | PERMISSION_VIEW_CHAT_LOGS

    if query.preset == 'text':
        required_perm |= PERMISSION_BLOCK_CHAT
    elif query.preset == 'silence':
        required_perm |= PERMISSION_BLOCK_CHAT | PERMISSION_BLOCK_VOICE

    if auth.admin.permissions & required_perm != required_perm or auth.permissions & required_perm != required_perm:
        raise HTTPException(detail='You do not have permission to do this!', status_code=403)

    # Fetch chat log and pull target details securely (the IP is resolved from IP links, never revealed to client)
    try:
        clog = await DChatLog.from_id(request.app.state.db[MONGO_DB], query.chatlog_id)
    except Exception:
        clog = None
    if clog is None:
        raise HTTPException(status_code=404, detail='Chat log not found')

    if clog.user is None:
        raise HTTPException(status_code=400, detail='Chat log has no associated player')

    # Build CreateInfraction object from chat log
    punishments: list[str] = []
    if query.preset == 'text':
        punishments = ['chat_block']
    elif query.preset == 'silence':
        punishments = ['chat_block', 'voice_block']

    duration = None
    auto_duration = False
    playtime_based = False
    if not query.permanent:
        if query.auto_duration:
            auto_duration = True
        else:
            duration = query.duration
            playtime_based = query.playtime_based

    # Compose CreateInfraction request manually as dict for reuse of helper
    ci_payload = {
        'duration': duration,
        'auto_duration': auto_duration,
        'player': {
            'gs_service': clog.user.gs_service if clog.user else None,
            'gs_id': clog.user.gs_id if clog.user else None,
        },
        'use_last_known_ip': query.use_last_known_ip,
        'reason': query.reason,
        'punishments': punishments,
        'scope': query.scope,
        'session': False,
        'playtime_based': playtime_based,
        'server': str(clog.server),
        'do_full_infraction': True,
        'allow_normalize': False,
    }

    # Create the infraction with existing path
    # Reuse logic in create_infraction by constructing protocol model
    created_inf = await create_infraction(
        request,
        CreateInfraction(**ci_payload),
        tasks,
        auth,
    )

    # Add a system comment with name + message content
    try:
        comment_text = f'{clog.user.gs_name if clog.user and clog.user.gs_name else "Unknown Player"}: {clog.content}'
        await add_comment(
            request,
            created_inf.id,
            AddComment(content=comment_text, set_private=False),
            auth,
            x_system_comment=True,
        )
    except Exception:
        pass

    return created_inf


@infraction_router.get(
    '/', response_model=GetInfractionsReply, response_model_exclude_unset=True, response_model_exclude_none=True
)
async def get_infractions(
    request: Request,
    query: GetInfractions = Depends(GetInfractions),
    load_fast: bool = True,
    auth: AuthInfo = Depends(check_access),
):
    incl_ip = should_include_ip(auth.type, auth.permissions)  # Check if we have perms to see IP addresses

    ip = query.ip if incl_ip else None  # If we do not have permissions, force this value to None

    q = build_query_dict(
        auth.type,
        str_id(auth.authenticator_id),
        gs_service=query.player.gs_service,
        gs_id=query.player.gs_id,
        ip=ip,
        ignore_others=(not query.include_other_servers),
        active_only=query.active_only,
    )
    q = hide_ip_only_infractions(q, incl_ip)

    exclude_priv_comments = exclude_private_comments(auth.type, auth.permissions)
    incl_vpn = should_include_vpn(auth.type, auth.permissions)

    dinfs = [
        dinf
        async for dinf in DInfraction.from_query(
            request.app.state.db[MONGO_DB], q, limit=query.limit, skip=query.skip, sort=('created', DESCENDING)
        )
    ]
    vpn_states = await get_vpn_states(request.app.state.db[MONGO_DB], [d.ip for d in dinfs]) if incl_vpn else {}

    infs = [
        await as_infraction(
            request.app,
            dinf,
            incl_ip,
            exclude_priv_comments,
            include_vpn=incl_vpn,
            load_fast=load_fast,
            vpn_state=vpn_states.get(dinf.ip),
        )
        for dinf in dinfs
    ]

    return GetInfractionsReply(results=infs, total_matched=await DInfraction.count(request.app.state.db[MONGO_DB], q))


@infraction_router.get(
    '/{infraction_id}/info',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
)
async def get_infraction(
    request: Request, infraction_id: str, tasks: BackgroundTasks, auth: AuthInfo = Depends(check_access)
):
    try:
        inf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)
    except bson.errors.InvalidId:
        raise HTTPException(detail='Invalid id', status_code=400)

    if inf is None:
        raise HTTPException(detail='No such infraction', status_code=404)

    if is_ip_only(inf) and not should_include_ip(auth.type, auth.permissions):
        raise HTTPException(detail='You do not have permission to view this infraction', status_code=403)

    # Older infractions may have IPs that were never VPN checked since VPN state moved to ip_info
    if inf.ip:
        tasks.add_task(ensure_ip_info, request.app, inf.ip)

    return await as_infraction(
        request.app,
        inf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
        include_vpn=should_include_vpn(auth.type, auth.permissions),
    )


MAX_UNIX_TIMESTAMP = int((datetime.now() + timedelta(days=365 * 100)).timestamp())


@infraction_router.get(
    '/search', response_model=GetInfractionsReply, response_model_exclude_unset=True, response_model_exclude_none=True
)
async def search_infractions(
    request: Request,
    query: Search = Depends(Search),
    load_fast: bool = True,
    auth: AuthInfo = Depends(check_access),
):
    incl_ip = should_include_ip(auth.type, auth.permissions)
    incl_vpn = should_include_vpn(auth.type, auth.permissions)

    try:
        cq = await do_infraction_search(request.app, query, include_ip=incl_ip, include_vpn=incl_vpn)
    except SearchError as e:
        raise HTTPException(detail=f'SearchError: {e.args[0]}', status_code=400)

    cq = hide_ip_only_infractions(cq, incl_ip)

    dinfs = [
        dinf
        async for dinf in DInfraction.from_query(
            request.app.state.db[MONGO_DB], cq, limit=query.limit, skip=query.skip, sort=('created', DESCENDING)
        )
    ]
    vpn_states = await get_vpn_states(request.app.state.db[MONGO_DB], [d.ip for d in dinfs]) if incl_vpn else {}
    infs = []

    for dinf in dinfs:
        # If time left is > 100 years, just say it is perma
        if dinf.expires is not None and dinf.expires > MAX_UNIX_TIMESTAMP:
            dinf.expires = None

        infs.append(
            await as_infraction(
                request.app,
                dinf,
                incl_ip,
                exclude_private_comments(auth.type, auth.permissions),
                include_vpn=incl_vpn,
                load_fast=load_fast,
                vpn_state=vpn_states.get(dinf.ip),
            )
        )

    return GetInfractionsReply(results=infs, total_matched=await DInfraction.count(request.app.state.db[MONGO_DB], cq))


ALT_SEARCH_NODE_LIMIT = 2000


@infraction_router.get(
    '/alt_search',
    response_model=GetInfractionsReply,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
)
async def search_recursive_infractions(
    request: Request,
    query: RecursiveSearch = Depends(RecursiveSearch),
    load_fast: bool = True,
    auth: AuthInfo = Depends(check_access),
):
    incl_ip = should_include_ip(auth.type, auth.permissions)

    # Alt search links accounts through shared IPs, so it requires IP permission
    if not incl_ip:
        raise HTTPException(status_code=403, detail='You do not have permission to use alt search!')

    if not query.ip and not query.gs_id:
        raise HTTPException(status_code=400, detail="At least one of 'ip' or 'gs_id' must be provided.")

    gs_service = query.gs_service or 'steam'
    seed_players = []

    if query.gs_id:
        gs_id = await id64_or_none(request.app, query.gs_id) if gs_service == 'steam' else query.gs_id

        if gs_id is None:
            raise HTTPException(status_code=400, detail='Invalid Steam ID')

        seed_players.append((gs_service, gs_id))

    db = request.app.state.db[MONGO_DB]

    # Accounts are linked through the player <-> IP links recorded from game servers, then every infraction
    # on any linked account or IP is returned
    graph = await ip_link_graph(
        db, seed_players, [query.ip] if query.ip else [], max_hops=query.depth, limit=ALT_SEARCH_NODE_LIMIT
    )

    conds = []

    if graph.ips:
        conds.append({'ip': {'$in': list(graph.ips)}})

    by_service = {}
    for svc, gid in graph.players:
        by_service.setdefault(svc, []).append(gid)

    for svc, gids in by_service.items():
        conds.append({'user.gs_service': svc, 'user.gs_id': {'$in': gids}})

    q = {'$or': conds}

    dinfs = [
        dinf
        async for dinf in DInfraction.from_query(
            db, q, limit=query.limit, skip=query.skip, sort=('created', DESCENDING)
        )
    ]

    incl_vpn = should_include_vpn(auth.type, auth.permissions)
    vpn_states = await get_vpn_states(db, [d.ip for d in dinfs]) if incl_vpn else {}
    exclude_priv_comments = exclude_private_comments(auth.type, auth.permissions)
    results = []

    for dinf in dinfs:
        # Normalize excessive expiration times
        if dinf.expires is not None and dinf.expires > MAX_UNIX_TIMESTAMP:
            dinf.expires = None

        results.append(
            await as_infraction(
                request.app,
                dinf,
                incl_ip,
                exclude_priv_comments,
                include_vpn=incl_vpn,
                load_fast=load_fast,
                vpn_state=vpn_states.get(dinf.ip),
            )
        )

    return GetInfractionsReply(results=results, total_matched=await DInfraction.count(db, q))


@infraction_router.get(
    '/check', response_model=CheckInfractionsReply, response_model_exclude_unset=True, response_model_exclude_none=True
)
async def check_infractions(
    request: Request,
    tasks: BackgroundTasks,
    query: CheckInfractions = Depends(CheckInfractions),
    auth: AuthInfo = Depends(check_access),
):
    incl_ip = should_include_ip(auth.type, auth.permissions)  # Check if we have perms to see IP addresses

    ip = query.ip if incl_ip else None  # If we do not have permissions, force this value to None

    if ip is None and query.player is None:
        raise HTTPException(detail='Cannot have both an empty ip and an empty player', status_code=401)

    # run a vpn check
    # do not check by IP if it is a VPN
    # if ip:
    #     vpn_result = await check_vpn(request.app, ip)
    #
    #     if vpn_result == VPN_YES or vpn_result == VPN_DUBIOUS:
    #         ip = None

    q = build_query_dict(
        auth.type,
        str_id(auth.authenticator_id),
        gs_service=query.player.gs_service,
        gs_id=query.player.gs_id,
        ip=ip,
        ignore_others=(not query.include_other_servers),
        active_only=True,
    )

    ci_resp = await construct_ci_resp(request.app.state.db[MONGO_DB], q)

    # Game servers call this when a player connects, which makes it a source of truth for player <-> IP links
    if auth.type == SERVER_KEY and ip and query.player.gs_service and query.player.gs_id:
        tasks.add_task(
            process_check_link, request.app, query.player.gs_service, query.player.gs_id, ip, q, auth.authenticator_id
        )

    return ci_resp


async def process_check_link(app, gs_service: str, gs_id: str, ip: str, check_query: dict, server: ObjectId):
    db = app.state.db[MONGO_DB]

    try:
        for new_ip in await record_links(db, [(gs_service, gs_id, ip, None)]):
            await ensure_ip_info(app, new_ip, known_missing=True)

        if IP_INHERIT_WEBHOOK is None:
            return

        # Work out whether the IP link actually changed anything: an infraction matched only through the IP must
        # carry a punishment type that the player's own infractions don't already cover
        all_pflags = sum(str2pflag.values())
        own_flags = 0
        ip_flags = 0
        ip_infs: List[DInfraction] = []

        async for dinf in DInfraction.from_query(db, check_query):
            pflags = dinf.flags & all_pflags

            if dinf.user is not None and dinf.user.gs_service == gs_service and dinf.user.gs_id == gs_id:
                own_flags |= pflags
            elif dinf.ip == ip:
                ip_flags |= pflags
                ip_infs.append(dinf)

        inherited = ip_flags & ~own_flags

        if not inherited:
            return

        # Atomically claim the notification so it only ever fires once per player/IP pair
        claim = await db[DPlayerIP.__collection__].update_one(
            {'gs_service': gs_service, 'gs_id': gs_id, 'ip': ip, 'inherit_notified': {'$ne': True}},
            {'$set': {'inherit_notified': True}},
        )

        if claim.modified_count != 1:
            return

        info = await db[DIPInfo.__collection__].find_one({'ip': ip}, {'vpn': 1})

        await discord_notify_ip_inherit(
            app,
            gs_service,
            gs_id,
            ip,
            inherited,
            [d for d in ip_infs if d.flags & inherited],
            info.get('vpn') if info else None,
            server,
        )
    except Exception:
        logger.error(f'Failed to process IP link for {gs_service}/{gs_id}', exc_info=True)


async def find_longest_infraction_duration(app, query) -> Optional[float]:
    longest = None
    async for dinf in DInfraction.from_query(app.state.db[MONGO_DB], query, sort=('created', DESCENDING)):
        if (
            longest == 0
            or dinf.flags & INFRACTION_PERMANENT == INFRACTION_PERMANENT
            or (dinf.expires is not None and dinf.expires > MAX_UNIX_TIMESTAMP)
        ):
            longest = 0
        elif dinf.flags & INFRACTION_SESSION == INFRACTION_SESSION and longest is None:
            longest = -1
        elif dinf.original_time is not None:
            longest = dinf.original_time if longest is None else max(dinf.original_time, longest)
        elif dinf.expires is not None and dinf.created is not None:
            total_time = dinf.expires - dinf.created
            longest = total_time if longest is None else max(total_time, longest)

    return longest


async def find_conflicting_block(app, dinf: DInfraction, exclude_id: Optional[ObjectId] = None) -> Optional[str]:
    """Return a description of an active infraction on the same player sharing a block type with dinf, if any"""
    punishment_flags = dinf.flags & sum(str2pflag.values())

    # Warnings never conflict
    if punishment_flags == 0:
        return None

    # Match on the Steam ID when present, falling back to the IP for IP-only infractions
    if dinf.user is not None:
        q = build_query_dict(AUTHED_USER, gs_service=dinf.user.gs_service, gs_id=dinf.user.gs_id, active_only=True)
    elif dinf.ip is not None:
        q = build_query_dict(AUTHED_USER, ip=dinf.ip, active_only=True)
    else:
        return None

    conds = [q, {'flags': {'$bitsAnySet': punishment_flags}}]

    # Server only infractions only overlap with global ones or ones on the same server
    if dinf.flags & INFRACTION_GLOBAL != INFRACTION_GLOBAL:
        conds.append({'$or': [{'flags': {'$bitsAllSet': INFRACTION_GLOBAL}}, {'server': dinf.server}]})

    if exclude_id is not None:
        conds.append({'_id': {'$ne': exclude_id}})

    existing = await app.state.db[MONGO_DB].infractions.find_one({'$and': conds}, {'flags': 1})

    if existing is None:
        return None

    shared = [ps.replace('_', ' ') for ps, pm in str2pflag.items() if existing['flags'] & punishment_flags & pm == pm]
    return f'Player already has an active {", ".join(shared)} (infraction {existing["_id"]})'


@infraction_router.get(
    '/stats',
    response_model=InfractionStatisticsReply,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
)
async def infraction_stats(
    request: Request,
    query: CheckInfractions = Depends(CheckInfractions),
    auth: AuthInfo = Depends(check_access),
):
    ip = query.ip if should_include_ip(auth.type, auth.permissions) else None

    if ip is None and query.player is None:
        raise HTTPException(detail='Cannot have both an empty ip and an empty player', status_code=401)

    q = build_query_dict(
        auth.type,
        str_id(auth.authenticator_id),
        gs_service=query.player.gs_service,
        gs_id=query.player.gs_id,
        ip=ip,
        ignore_others=(not query.include_other_servers),
        active_only=query.active_only,
        exclude_removed=query.exclude_removed,
        playtime_based=query.playtime_based,
    )

    if query.reason is not None:
        q['reason'] = contains_str(query.reason)

    query_voice = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_VOICE_BLOCK}}]}
    query_chat = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_CHAT_BLOCK}}]}
    query_ban = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_BAN}}]}
    query_admin_chat = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_ADMIN_CHAT_BLOCK}}]}
    query_call_admin = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_CALL_ADMIN_BAN}}]}
    query_item = {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_ITEM_BLOCK}}]}
    query_warning = {
        '$and': [
            q,
            {
                'flags': {
                    '$bitsAllClear': INFRACTION_CALL_ADMIN_BAN
                    | INFRACTION_ADMIN_CHAT_BLOCK
                    | INFRACTION_BAN
                    | INFRACTION_CHAT_BLOCK
                    | INFRACTION_VOICE_BLOCK
                    | INFRACTION_ITEM_BLOCK
                }
            },
        ]
    }

    stat_total = InfractionStatisticsReply(
        voice_block_count=0,
        text_block_count=0,
        ban_count=0,
        admin_chat_block_count=0,
        call_admin_block_count=0,
        item_block_count=0,
        warning_count=0,
    )

    tasks = [
        request.app.state.db[MONGO_DB].infractions.count_documents(query_voice),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_chat),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_ban),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_admin_chat),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_call_admin),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_item),
        request.app.state.db[MONGO_DB].infractions.count_documents(query_warning),
    ]

    if not query.count_only:
        tasks.extend(
            [
                find_longest_infraction_duration(request.app, query_voice),
                find_longest_infraction_duration(request.app, query_chat),
                find_longest_infraction_duration(request.app, query_ban),
                find_longest_infraction_duration(request.app, query_admin_chat),
                find_longest_infraction_duration(request.app, query_call_admin),
                find_longest_infraction_duration(request.app, query_item),
                find_longest_infraction_duration(request.app, query_warning),
            ]
        )

    results = await asyncio.gather(*tasks)

    (
        stat_total.voice_block_count,
        stat_total.text_block_count,
        stat_total.ban_count,
        stat_total.admin_chat_block_count,
        stat_total.call_admin_block_count,
        stat_total.item_block_count,
        stat_total.warning_count,
    ) = results[:7]

    if not query.count_only:
        (
            stat_total.voice_block_longest,
            stat_total.text_block_longest,
            stat_total.ban_longest,
            stat_total.admin_chat_block_longest,
            stat_total.call_admin_block_longest,
            stat_total.item_block_longest,
            stat_total.warning_longest,
        ) = results[7:]

    return stat_total


@infraction_router.post(
    '/',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def create_infraction(
    request: Request,
    query: CreateInfraction,
    tasks: BackgroundTasks,
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization.', status_code=401)

    # Server
    if query.server is not None:
        if auth.permissions & PERMISSION_ASSIGN_TO_SERVER != PERMISSION_ASSIGN_TO_SERVER:
            raise HTTPException(detail='Insufficient permissions to override the server', status_code=403)

        # If infraction is issued through a server and the admin cant issue global punishments,
        # just make the infraction server only
        if (
            auth.type == SERVER_KEY
            and query.scope == 'global'
            and query.admin is not None
            and auth.admin.permissions & PERMISSION_SCOPE_GLOBAL != PERMISSION_SCOPE_GLOBAL
        ):
            query.scope = 'server'

        server = ObjectId(query.server)
    elif auth.type == SERVER_KEY and auth.authenticator_id is not None:
        server = auth.authenticator_id
    else:
        server = None

    if query.player.ip is not None and not is_valid_ipv4(query.player.ip):
        raise HTTPException(detail='Invalid IP address format', status_code=400)

    if query.player.gs_service is not None:
        try:
            if query.player.gs_id and query.allow_normalize:
                query.player.gs_id = await normalize_id(request.app, query.player.gs_service, query.player.gs_id)
            validate_id(query.player.gs_service, query.player.gs_id)
        except ValueError, TypeError:
            raise HTTPException(detail='Invalid Steam ID', status_code=400) from None

        # Attach the player's most recently seen IP without revealing it to the caller
        if query.use_last_known_ip and query.player.ip is None:
            query.player.ip = await last_known_ip(
                request.app.state.db[MONGO_DB], query.player.gs_service, query.player.gs_id
            )

    duration_to_use = query.duration

    # Possible future TODO: Make auto-stacking smarter and re-enable this check
    # if query.auto_duration:
    if False:
        # Base query
        q = build_query_dict(
            auth.type,
            str_id(auth.authenticator_id),
            gs_service=query.player.gs_service,
            gs_id=query.player.gs_id,
            ip=query.player.ip,
            ignore_others=False,
            active_only=False,
            exclude_removed=True,
            playtime_based=query.playtime_based,
        )

        if not query.playtime_based:
            q['flags']['$bitsAllClear'] = q['flags'].get('$bitsAllClear', 0) | INFRACTION_PLAYTIME_DURATION

        q['created'] = {'$gte': datetime.now(tz=UTC).timestamp() - AUTO_STACK_MAX_AGE}

        # Determine the combined punishment flag
        punishment_flag = 0
        for punishment in query.punishments:
            punishment_flag |= str2pflag.get(punishment, 0)

        q.setdefault('flags', {})

        if punishment_flag == 0:
            # Warning
            q['flags']['$bitsAllClear'] = q['flags'].get('$bitsAllClear', 0) | sum(str2pflag.values())
        else:
            q['flags']['$bitsAnySet'] = q['flags'].get('$bitsAnySet', 0) | punishment_flag

        # Get the previous longest duration
        longest = await find_longest_infraction_duration(request.app, q)

        # Decide the new duration
        if longest is None and query.duration:
            duration_to_use = query.duration
        elif longest is None or longest < 0:
            duration_to_use = AUTO_STACK_START_TIME
        elif longest == 0:
            duration_to_use = None  # Permanent
        else:
            duration_to_use = int(longest * AUTO_STACK_MULTIPLIER)

    ten_years = 60 * 60 * 24 * 365 * 10
    if duration_to_use and duration_to_use > ten_years:
        duration_to_use = None  # Permanent

    dinf = create_dinfraction(
        player=query.player,
        reason=query.reason,
        scope=query.scope,
        punishments=query.punishments,
        session=query.session,
        created=query.created,
        duration=duration_to_use,
        admin=auth.admin.mongo_admin_id,
        playtime_based=query.playtime_based,
        server=server,
    )

    rp = get_permissions(dinf)

    if (auth.admin.permissions & rp != rp and not query.import_mode) or auth.permissions & rp != rp:
        raise HTTPException(detail='Insufficient privileges', status_code=403)

    aa = auth.admin if auth.admin.mongo_admin_id is not None else None

    if await check_immunity(request.app, dinf, aa):
        raise HTTPException(detail='Your target is immune', status_code=403)

    if not query.import_mode:
        conflict = await find_conflicting_block(request.app, dinf)
        if conflict is not None:
            raise HTTPException(detail=conflict, status_code=409)

    # Write the dinfraction
    await dinf.commit(request.app.state.db[MONGO_DB])

    if aa is not None:
        logger.info(
            f'{aa.name} ({aa.ips_id}) created an infraction {dinf.id} with flags {dinf.flags}'
            f' on {user_str(dinf)}, import_mode = {query.import_mode}'
        )
    else:
        logger.info(
            f'{auth.type}/{auth.authenticator_id} created an infraction {dinf.id} with flags {dinf.flags}'
            f' on {user_str(dinf)}, import_mode = {query.import_mode}'
        )

    # Create audit log entry
    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_INFRACTION_NEW,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        new_item=dinf.model_dump(),
    ).commit(request.app.state.db[MONGO_DB])

    # Notify all servers that new state is available (uwu)
    tasks.add_task(push_state_to_nodes, request.app, dinf)

    # For the front end, we want to make sure we have all the information before returning
    if query.do_full_infraction:
        # The infraction is already committed, so lookup failures (logged and rescheduled by the
        # helpers) must not turn this into an error response that invites a duplicate submission
        with suppress(Exception):
            if dinf.user is not None:
                await get_user_data(request.app, dinf.id, True, auth.type == SERVER_KEY)
            else:
                await discord_notify_create_infraction(request.app, dinf, auth.type == SERVER_KEY)
        if dinf.ip is not None:
            with suppress(Exception):
                await ensure_ip_info(request.app, dinf.ip, immediate=True)

        # Refetch this!
        dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], dinf.id)
    else:
        # Schedule a background task to add in missing details (like VPN check + profile / name)
        if dinf.user is not None:
            tasks.add_task(get_user_data, request.app, dinf.id, True, auth.type == SERVER_KEY)
        else:
            tasks.add_task(discord_notify_create_infraction, request.app, dinf, auth.type == SERVER_KEY)
        if dinf.ip is not None:
            tasks.add_task(ensure_ip_info, request.app, dinf.ip)

    return await as_infraction(
        request.app,
        dinf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
    )


def _i2p(dinf: DInfraction):
    puns = []

    for ps, pm in str2pflag.items():
        if dinf.flags & pm == pm:
            puns.append(ps)

    return puns


@infraction_router.post(
    '/remove',
    response_model=RemoveInfractionsOfPlayerReply,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def remove_infraction(
    request: Request,
    query: RemoveInfractionsOfPlayer,
    tasks: BackgroundTasks,
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization', status_code=401)

    if (
        auth.admin.permissions & PERMISSION_CREATE_INFRACTION != PERMISSION_CREATE_INFRACTION
        and auth.admin.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
    ) or (
        auth.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
        and auth.permissions & PERMISSION_CREATE_INFRACTION != PERMISSION_CREATE_INFRACTION
    ):
        raise HTTPException(detail='You do not have permission to do this!', status_code=403)

    q = build_query_dict(
        auth.type,
        auth.authenticator_id,
        gs_service=query.player.gs_service,
        gs_id=query.player.gs_id,
        ip=query.player.ip,
        ignore_others=not query.include_other_servers,
        active_only=True,
    )

    n_considered, n_skipped, n_removed, m = 0, 0, 0, 0

    async for dinf in DInfraction.from_query(request.app.state.db[MONGO_DB], q):
        # They might not have permission to remove others here...
        n_considered += 1
        if dinf.admin != auth.admin.mongo_admin_id and (
            auth.admin.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
            or auth.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
        ):
            n_skipped += 1
            continue
        n_removed += 1

        # If none of the types that we want are present in the infraction, we can just skip w/o db updates
        if query.restrict_types:
            found = False
            for t in query.restrict_types:
                if dinf.flags & str2pflag[t] == str2pflag[t]:
                    found = True
                    m += 1

            if not found:
                n_removed -= 1
                n_skipped += 1
                continue

        try:
            punishments = _i2p(dinf)
            # If there are less matches than there are punishments, we must instead remove punishments
            if query.restrict_types and m < len(punishments):
                for t in query.restrict_types:
                    punishments.remove(t)

                await modify_infraction(
                    request.app, dinf.id, reuse_dinf=dinf, punishments=punishments, actor=auth.admin.mongo_admin_id
                )
            else:
                await modify_infraction(
                    request.app,
                    dinf.id,
                    set_removal_state=True,
                    removal_reason=query.remove_reason,
                    removed_by=auth.admin.mongo_admin_id,
                    reuse_dinf=dinf,
                    actor=auth.admin.mongo_admin_id,
                )

            # Notify all servers that new state is available (uwu)
            tasks.add_task(push_state_to_nodes, request.app, dinf)
        except ValueError:
            logger.error(f'Generated modify of {dinf.id} was invalid', exc_info=True)
            n_removed -= 1
            n_skipped += 1
            continue

        except Exception as e:
            logger.error(f'Removal of {dinf.id} failed', exc_info=e)
            n_removed -= 1
            n_skipped += 1
            continue

        if auth.admin.mongo_admin_id is not None:
            logger.info(
                f'{auth.admin.name} ({auth.admin.ips_id}) removed an infraction {dinf.id} for {query.remove_reason}'
            )
        else:
            logger.info(
                f'{auth.type}/{auth.authenticator_id} removed an infraction {dinf.id} for {query.remove_reason}'
            )

        await DAuditLog(
            time=datetime.now(tz=UTC).timestamp(),
            event_type=EVENT_INFRACTION_REMOVE,
            authentication_type=auth.type,
            authenticator=auth.authenticator_id,
            admin=auth.admin.mongo_admin_id,
            old_item=dinf.model_dump(),
        ).commit(request.app.state.db[MONGO_DB])

    return RemoveInfractionsOfPlayerReply(num_removed=n_removed, num_considered=n_considered, num_not_removed=n_skipped)


@infraction_router.delete(
    '/{infraction_id}',
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def purge_infraction(
    request: Request,
    infraction_id: str,
    auth: AuthInfo = Depends(check_access),
    tasks: BackgroundTasks = None,
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization', status_code=401)

    if auth.admin.permissions & PERMISSION_PURGE_INFRACTIONS != PERMISSION_PURGE_INFRACTIONS and (
        auth.permissions & PERMISSION_PURGE_INFRACTIONS != PERMISSION_PURGE_INFRACTIONS
    ):
        raise HTTPException(detail='You do not have permission to purge infractions', status_code=403)

    try:
        dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)
    except bson.errors.InvalidId:
        raise HTTPException(detail='Invalid id', status_code=400)

    if dinf is None:
        raise HTTPException(detail='No such infraction', status_code=404)

    if dinf.admin != auth.admin.mongo_admin_id and (
        auth.admin.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
        or auth.permissions & PERMISSION_EDIT_ALL_INFRACTIONS != PERMISSION_EDIT_ALL_INFRACTIONS
    ):
        raise HTTPException(detail="You do not have permission to edit other admins' infractions", status_code=403)

    # Delete any GridFS files linked to the infraction
    try:
        if dinf.files:
            gfs = AsyncGridFSBucket(request.app.state.db[MONGO_DB])
            for df in dinf.files:
                try:
                    await gfs.delete(ObjectId(df.gridfs_file))
                except Exception:
                    # Continue even if a file is already missing
                    pass
    except Exception:
        pass

    # Notify servers first so they can evict cached state
    if tasks is not None:
        try:
            tasks.add_task(push_state_to_nodes, request.app, dinf)
        except Exception:
            pass

    # Audit log
    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_INFRACTION_PURGE,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        old_item=dinf.model_dump(),
    ).commit(request.app.state.db[MONGO_DB])

    try:
        await discord_notify_purge_infraction(request.app, dinf, auth.admin.mongo_admin_id)
    except Exception:
        pass

    await request.app.state.db[MONGO_DB].infractions.delete_one({'_id': dinf.id})

    return JSONResponse({'status': 'ok'}, status_code=200)


@infraction_router.patch(
    '/{infraction_id}',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def edit_infraction(
    request: Request,
    infraction_id: str,
    query: ModifyInfraction,
    tasks: BackgroundTasks,
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authorization', status_code=401)

    # Load the DInfraction
    dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)

    if dinf is None:
        raise HTTPException(detail=f'Infraction {infraction_id} does not exist.', status_code=404)

    original_dinf_info = dinf.model_dump()  # For Audit logging purposes

    if not (
        auth.admin.permissions & PERMISSION_EDIT_ALL_INFRACTIONS == PERMISSION_EDIT_ALL_INFRACTIONS
        or (
            dinf.admin == auth.admin.mongo_admin_id
            and auth.admin.permissions & PERMISSION_CREATE_INFRACTION == PERMISSION_CREATE_INFRACTION
        )
    ):
        raise HTTPException(detail='You do not have permission to edit this infraction.', status_code=403)

    if query.punishments is not None:
        # Changing a punishment type they dont have access to. Just ignore and keep as status already saved in database
        if auth.admin.permissions & PERMISSION_BLOCK_VOICE != PERMISSION_BLOCK_VOICE:
            adding_punishment = 'voice_block' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_VOICE_BLOCK != INFRACTION_VOICE_BLOCK:
                query.punishments.remove('voice_block')
            elif not adding_punishment and dinf.flags & INFRACTION_VOICE_BLOCK == INFRACTION_VOICE_BLOCK:
                query.punishments.append('voice_block')

        if auth.admin.permissions & PERMISSION_BLOCK_CHAT != PERMISSION_BLOCK_CHAT:
            adding_punishment = 'chat_block' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_CHAT_BLOCK != INFRACTION_CHAT_BLOCK:
                query.punishments.remove('chat_block')
            elif not adding_punishment and dinf.flags & INFRACTION_CHAT_BLOCK == INFRACTION_CHAT_BLOCK:
                query.punishments.append('chat_block')

        if auth.admin.permissions & PERMISSION_BAN != PERMISSION_BAN:
            adding_punishment = 'ban' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_BAN != INFRACTION_BAN:
                query.punishments.remove('ban')
            elif not adding_punishment and dinf.flags & INFRACTION_BAN == INFRACTION_BAN:
                query.punishments.append('ban')

        if auth.admin.permissions & PERMISSION_ADMIN_CHAT_BLOCK != PERMISSION_ADMIN_CHAT_BLOCK:
            adding_punishment = 'admin_chat_block' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_ADMIN_CHAT_BLOCK != INFRACTION_ADMIN_CHAT_BLOCK:
                query.punishments.remove('admin_chat_block')
            elif not adding_punishment and dinf.flags & INFRACTION_ADMIN_CHAT_BLOCK == INFRACTION_ADMIN_CHAT_BLOCK:
                query.punishments.append('admin_chat_block')

        if auth.admin.permissions & PERMISSION_CALL_ADMIN_BLOCK != PERMISSION_CALL_ADMIN_BLOCK:
            adding_punishment = 'call_admin_block' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_CALL_ADMIN_BAN != INFRACTION_CALL_ADMIN_BAN:
                query.punishments.remove('call_admin_block')
            elif not adding_punishment and dinf.flags & INFRACTION_CALL_ADMIN_BAN == INFRACTION_CALL_ADMIN_BAN:
                query.punishments.append('call_admin_block')

        if auth.admin.permissions & PERMISSION_BLOCK_ITEMS != PERMISSION_BLOCK_ITEMS:
            adding_punishment = 'item_block' in query.punishments
            if adding_punishment and dinf.flags & INFRACTION_ITEM_BLOCK != INFRACTION_ITEM_BLOCK:
                query.punishments.remove('item_block')
            elif not adding_punishment and dinf.flags & INFRACTION_ITEM_BLOCK == INFRACTION_ITEM_BLOCK:
                query.punishments.append('item_block')

    # Adding block types or widening to global scope on an active infraction must not duplicate another active block
    all_pflags = sum(str2pflag.values())
    old_pflags = dinf.flags & all_pflags
    new_pflags = old_pflags
    if query.punishments is not None:
        new_pflags = 0
        for punishment in query.punishments:
            new_pflags |= str2pflag[punishment]

    widened = query.scope is not None and query.scope.lower() == 'global' and dinf.flags & INFRACTION_GLOBAL == 0
    check_pflags = new_pflags if widened else new_pflags & ~old_pflags

    if check_pflags and await DInfraction.count(
        request.app.state.db[MONGO_DB],
        {'$and': [{'_id': dinf.id}, build_query_dict(AUTHED_USER, active_only=True)]},
    ):
        new_scope_flag = (
            scope_to_flag[query.scope.lower()] if query.scope is not None else dinf.flags & INFRACTION_GLOBAL
        )
        prospective = dinf.model_copy(
            update={
                'flags': (dinf.flags & ~all_pflags & ~INFRACTION_GLOBAL) | check_pflags | new_scope_flag,
                'server': obj_id(query.server) if query.server is not None else dinf.server,
            }
        )
        conflict = await find_conflicting_block(request.app, prospective, exclude_id=dinf.id)
        if conflict is not None:
            raise HTTPException(detail=conflict, status_code=409)

    if query.ip is not None:
        if auth.permissions & PERMISSION_VIEW_IP_ADDR != PERMISSION_VIEW_IP_ADDR:
            raise HTTPException(detail='You do not have permission to edit IP addresses', status_code=403)

        # An empty string clears the IP
        if query.ip == '':
            if dinf.user is None:
                raise HTTPException(
                    detail='Cannot clear the IP address of an infraction without a Steam ID', status_code=400
                )
        elif not is_valid_ipv4(query.ip):
            raise HTTPException(detail='Invalid IP address format', status_code=400)

        if query.ip == (dinf.ip or ''):
            query.ip = None

    old_ip = dinf.ip

    a = query.admin

    if query.admin is not None and isinstance(query.admin, Initiator):
        adm = await load_admin(request, query.admin)
        a = adm.mongo_admin_id

    c = query.removed_by

    if c is not None and isinstance(c, Initiator):
        adm = await load_admin(request, query.removed_by)
        c = adm.mongo_admin_id
    elif query.set_removal_state and c is None and auth.type == AUTHED_USER:
        c = auth.authenticator_id

    try:
        await modify_infraction(
            app=request.app,
            target=dinf.id,
            author=a,
            make_session=query.make_session,
            make_permanent=query.make_permanent,
            expiration=query.expiration,
            time_left=query.time_left,
            make_web=query.make_web,
            server=obj_id(query.server),
            reason=query.reason,
            ip=query.ip,
            set_removal_state=query.set_removal_state,
            removed_by=c,
            removal_reason=query.removal_reason,
            punishments=query.punishments,
            scope=query.scope,
            reuse_dinf=dinf,
            actor=auth.admin.mongo_admin_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e

    if auth.admin.mongo_admin_id:
        logger.info(f'{auth.admin.name} ({auth.admin.ips_id}) edited an infraction {dinf.id}')
    else:
        logger.info(f'{auth.type}/{auth.authenticator_id} edited an infraction {dinf.id}')

    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_INFRACTION_REMOVE if query.set_removal_state else EVENT_INFRACTION_EDIT,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        new_item=dinf.model_dump(),
        old_item=original_dinf_info,
    ).commit(request.app.state.db[MONGO_DB])

    # Notify all servers that new state is available (uwu)
    tasks.add_task(push_state_to_nodes, request.app, dinf)

    if query.ip is not None:
        # Servers holding state for the old IP need to drop this infraction
        if old_ip:
            tasks.add_task(push_state_to_nodes, request.app, dinf.model_copy(update={'ip': old_ip, 'user': None}))

        if query.ip:
            tasks.add_task(ensure_ip_info, request.app, query.ip)

    return await as_infraction(
        request.app,
        dinf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
    )


@infraction_router.post(
    '/{infraction_id}/comment',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def add_comment(
    request: Request,
    infraction_id: str,
    query: AddComment,
    auth: AuthInfo = Depends(check_access),
    x_system_comment: bool = Header(False),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='You must be logged in to do this!', status_code=401)

    if (
        auth.admin.permissions & PERMISSION_COMMENT != PERMISSION_COMMENT
        or auth.permissions & PERMISSION_COMMENT != PERMISSION_COMMENT
    ):
        raise HTTPException(detail='You do not have permission to do this!', status_code=403)

    dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)

    if dinf is None:
        raise HTTPException(detail='No such infraction exists!', status_code=404)

    query.content = filter_badchars(query.content)

    dc = DComment(
        content=query.content,
        author=None if x_system_comment else auth.admin.mongo_admin_id,
        private=query.set_private,
        created=datetime.now(tz=UTC),
    )

    await dinf.append_to_array_field(request.app.state.db[MONGO_DB], 'comments', dc)

    if auth.admin.mongo_admin_id is not None:
        logger.info(
            f'{auth.admin.name} ({auth.admin.ips_id}) added a comment to {str_id(dinf.id)} with content {query.content}'
        )
    else:
        logger.info(
            f'{auth.type}/{auth.authenticator_id} added a comment to {str_id(dinf.id)} with content {query.content}'
        )

    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_COMMENT_NEW,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        new_item=dc.model_dump(),
    ).commit(request.app.state.db[MONGO_DB])

    return await as_infraction(
        request.app,
        dinf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
    )


# Same function since they're so similar
async def _update_or_delete_comment(
    request: Request,
    infraction_id: str,
    query: Union[EditComment, DeleteComment],
    auth: AuthInfo,
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='You must be logged in to do this!', status_code=401)

    dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)

    if dinf is None:
        raise HTTPException(detail='No such infraction exists!', status_code=404)

    try:
        if (
            auth.admin.permissions & PERMISSION_COMMENT != PERMISSION_COMMENT
            or dinf.comments[query.comment_index].author != auth.admin.mongo_admin_id
            or auth.permissions & PERMISSION_COMMENT != PERMISSION_COMMENT
        ) and (
            auth.admin.permissions & PERMISSION_WEB_MODERATOR != PERMISSION_WEB_MODERATOR
            or auth.permissions & PERMISSION_WEB_MODERATOR != PERMISSION_WEB_MODERATOR
        ):
            raise HTTPException(detail='You do not have permission to do that!', status_code=403)

        original_comment_info = dinf.comments[query.comment_index].model_dump()  # For Audit logging purposes

        if isinstance(query, DeleteComment):
            das = (
                f'{auth.admin.name} deleted a comment from {dinf.id}. The content was'
                f' {dinf.comments[query.comment_index].content}'
            )
            del dinf.comments[query.comment_index]
        else:
            query.content = filter_badchars(query.content)
            das = (
                f'{auth.admin.name} edited a comment from {dinf.id}. The content was changed from '
                f' {dinf.comments[query.comment_index].content} to {query.content}'
            )
            dinf.comments[query.comment_index].content = query.content
            dinf.comments[query.comment_index].edit_data = {'time': datetime.now(tz=UTC)}

            if auth.admin.mongo_admin_id is not None:
                dinf.comments[query.comment_index].edit_data['admin'] = auth.admin.mongo_admin_id

            new_comment_info = dinf.comments[query.comment_index].model_dump()  # For Audit logging purposes
    except IndexError:
        raise HTTPException(detail='There is no comment at that index', status_code=404)

    dc = dinf.comments

    await dinf.update_field(request.app.state.db[MONGO_DB], 'comments', dc)

    logger.info(das)

    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_COMMENT_EDIT if isinstance(query, EditComment) else EVENT_COMMENT_DELETE,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        new_item=new_comment_info if 'new_comment_info' in locals() else None,
        old_item=original_comment_info,
    ).commit(request.app.state.db[MONGO_DB])

    return await as_infraction(
        request.app,
        dinf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
    )


@infraction_router.patch(
    '/{infraction_id}/comment',
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def edit_comment(
    request: Request,
    infraction_id: str,
    query: EditComment,
    auth: AuthInfo = Depends(check_access),
):
    return await _update_or_delete_comment(request, infraction_id, query, auth)


@infraction_router.delete(
    '/{infraction_id}/comment',
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def delete_comment(
    request: Request,
    infraction_id: str,
    query: DeleteComment,
    auth: AuthInfo = Depends(check_access),
):
    return await _update_or_delete_comment(request, infraction_id, query, auth)


@infraction_router.post(
    '/{infraction_id}/attachment/{filename}',
    response_model=FileInfo,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def add_attachment(
    request: Request,
    infraction_id: str,
    filename: str,
    x_set_private: bool = Header(False),
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='You must be logged in to do this!', status_code=401)

    if (
        auth.admin.permissions & PERMISSION_ATTACH_FILE != PERMISSION_ATTACH_FILE
        or auth.permissions & PERMISSION_ATTACH_FILE != PERMISSION_ATTACH_FILE
    ):
        raise HTTPException(detail='You do not have permission to do this!', status_code=403)

    if 'Content-Length' not in request.headers or int(request.headers['Content-Length']) > MAX_UPLOAD_SIZE:
        raise HTTPException(detail="File is too large or request doesn't specify content length", status_code=413)

    dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)

    if dinf is None:
        raise HTTPException(detail='There is no such infraction.', status_code=404)

    gfs = AsyncGridFSBucket(request.app.state.db[MONGO_DB])

    fis = request.stream()

    grid_in = gfs.open_upload_stream(slugify(filename), metadata={'content-type': 'application/octet-stream'})

    async for chk in fis:
        await grid_in.write(chk)

    await grid_in.close()

    file_id = grid_in._id

    dfile = DFile(
        gridfs_file=str(file_id),
        file_name=slugify(filename),
        uploaded_by=auth.admin.mongo_admin_id,
        private=x_set_private,
        created=datetime.now(tz=UTC),
    )

    await dinf.append_to_array_field(request.app.state.db[MONGO_DB], 'files', dfile)

    if auth.admin.mongo_admin_id:
        logger.info(
            f'{auth.admin.name} ({auth.admin.ips_id}) uploaded a new file {slugify(filename)} ({file_id}) to infraction'
            f' {dinf.id} with size {request.headers["Content-Length"]}'
        )
    else:
        logger.info(
            f'{auth.type}/{auth.authenticator_id} uploaded a new file {slugify(filename)} ({file_id})'
            f' to infraction {dinf.id} with size {request.headers["Content-Length"]}'
        )

    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_FILE_UPLOAD,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        new_item=dfile.model_dump(),
    ).commit(request.app.state.db[MONGO_DB])

    return FileInfo(name=slugify(filename), file_id=str(file_id), uploaded_by=auth.admin.ips_id, private=x_set_private)


@infraction_router.delete(
    '/{infraction_id}/attachment',
    response_model=Infraction,
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
    dependencies=[Depends(csrf_protect)],
)
async def delete_attachment(
    request: Request,
    infraction_id: str,
    query: DeleteFile,
    auth: AuthInfo = Depends(check_access),
):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='You must be logged in to do this!', status_code=401)

    dinf = await DInfraction.from_id(request.app.state.db[MONGO_DB], infraction_id)

    if dinf is None:
        raise HTTPException(detail='No such infraction was found in the database', status_code=404)

    try:
        dinf.files[query.file_idx]
    except IndexError:
        raise HTTPException(detail='No such file in the specified infraction exists', status_code=404)

    old_item = dinf.files[query.file_idx].model_dump()  # For Audit logging purposes

    if (
        auth.admin.permissions & PERMISSION_ATTACH_FILE != PERMISSION_ATTACH_FILE
        or dinf.files[query.file_idx].uploaded_by != auth.admin.mongo_admin_id
        or auth.permissions & PERMISSION_ATTACH_FILE != PERMISSION_ATTACH_FILE
    ) and (
        auth.admin.permissions & PERMISSION_WEB_MODERATOR != PERMISSION_WEB_MODERATOR
        or auth.permissions & PERMISSION_WEB_MODERATOR != PERMISSION_WEB_MODERATOR
    ):
        raise HTTPException(detail='You do not have permission to do that!', status_code=403)

    # Delete backend file object
    await AsyncGridFSBucket(request.app.state.db[MONGO_DB]).delete(ObjectId(dinf.files[query.file_idx].gridfs_file))

    # Unlink from dinf
    dfiles = dinf.files
    del dfiles[query.file_idx]
    await dinf.update_field(request.app.state.db[MONGO_DB], 'files', dfiles)

    if auth.admin.mongo_admin_id:
        logger.info(f'{auth.admin.name} ({auth.admin.ips_id}) deleted file from infraction {dinf.id}')
    else:
        logger.info(f'{auth.type}/{auth.authenticator_id} deleted file from infraction {dinf.id}')

    await DAuditLog(
        time=datetime.now(tz=UTC).timestamp(),
        event_type=EVENT_FILE_DELETE,
        authentication_type=auth.type,
        authenticator=auth.authenticator_id,
        admin=auth.admin.mongo_admin_id,
        old_item=old_item,
    ).commit(request.app.state.db[MONGO_DB])

    return await as_infraction(
        request.app,
        dinf,
        should_include_ip(auth.type, auth.permissions),
        exclude_private_comments(auth.type, auth.permissions),
    )
