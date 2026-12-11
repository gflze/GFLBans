import asyncio
from contextlib import suppress
from datetime import datetime
from typing import List, Optional

from bson import ObjectId
from dateutil.tz import UTC
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import PositiveInt
from pymongo import UpdateMany
from redis.exceptions import RedisError
from starlette.background import BackgroundTasks
from starlette.requests import Request

from gflbans.api.auth import AuthInfo, check_access
from gflbans.api_util import construct_ci_resp
from gflbans.internal.asn import VPN_DUBIOUS, VPN_YES, check_location, check_vpn
from gflbans.internal.avatar import process_avatar
from gflbans.internal.config import MONGO_DB
from gflbans.internal.constants import NOT_AUTHED_USER, SERVER_KEY
from gflbans.internal.database.common import DFile, DUser
from gflbans.internal.database.infraction import DInfraction, build_query_dict
from gflbans.internal.database.ip import record_links
from gflbans.internal.database.server import DCallAdmin, DChatLog, DServer, DServerInfo, DUserIP
from gflbans.internal.discord_calladmin import (
    send_call_message,
    try_claim_call,
    update_call_message,
)
from gflbans.internal.errors import NoSuchAdminError
from gflbans.internal.flags import (
    INFRACTION_CALL_ADMIN_BAN,
    INFRACTION_PLAYTIME_DURATION,
    PERMISSION_VPN_CHECK_SKIP,
)
from gflbans.internal.infraction_utils import ensure_ip_info, store_vpn_state
from gflbans.internal.integrations.games import get_user_info
from gflbans.internal.integrations.games.steam import get_steam_multiple_user_info
from gflbans.internal.log import logger
from gflbans.internal.models.api import AdminInfo, Initiator, PlayerObjIPOptional, PlayerObjNoIp
from gflbans.internal.models.protocol import (
    CheckVPN,
    CheckVPNReply,
    ClaimCallAdmin,
    ClaimCallAdminReply,
    ExecuteCallAdmin,
    ExecuteCallAdminReply,
    Heartbeat,
    HeartbeatChange,
)
from gflbans.internal.pyapi_utils import load_admin_from_initiator
from gflbans.internal.utils import validate

gs_router = APIRouter()


async def _process_heartbeat_player(app, ply: PlayerObjIPOptional) -> DUserIP:
    avatar: Optional[DFile] = None
    name: str = 'Unknown Player'

    try:
        user_info = await get_user_info(app, ply.gs_service, ply.gs_id)
        name = user_info['name']
        avatar = DFile(**await process_avatar(app, user_info['avatar_url']))
    except Exception as e:
        logger.error('Failed to download avatar image or fetch user info.', exc_info=e)

    return DUserIP(**ply.model_dump(), gs_name=name, gs_avatar=avatar)


async def _process_heartbeat_multiple_players(app, ply_list: list[PlayerObjIPOptional]) -> list[DUserIP]:
    user_list = []
    steamid_list = []
    for ply in ply_list:
        steamid_list.append(ply.gs_id)

    try:
        info_list = await get_steam_multiple_user_info(app, steamid_list)
    except Exception as e:
        logger.error('Failed to fetch user info.', exc_info=e)
        for ply in ply_list:
            user_list.append(DUserIP(**ply.model_dump(), gs_name='Unknown Player', gs_avatar=None))
        return user_list

    for ply in ply_list:
        avatar: Optional[DFile] = None
        name: str = 'Unknown Player'

        try:
            info = info_list[ply.gs_id]
            avatar = DFile(**await process_avatar(app, info['avatar_url']))
            name = info['name']
        except Exception as e:
            logger.error('Failed to fetch name or download avatar image.', exc_info=e)

        user_list.append(DUserIP(**ply.model_dump(), gs_name=name, gs_avatar=avatar))

    return user_list


async def record_heartbeat_links(app, links):
    try:
        for new_ip in await record_links(app.state.db[MONGO_DB], links):
            await ensure_ip_info(app, new_ip, known_missing=True)
    except Exception as e:
        logger.error('Failed to record player IP links from heartbeat.', exc_info=e)


@gs_router.post(
    '/heartbeat',
    response_model=List[HeartbeatChange],
    response_model_exclude_unset=True,
    response_model_exclude_none=True,
)
async def heartbeat(request: Request, beat: Heartbeat, tasks: BackgroundTasks, auth: AuthInfo = Depends(check_access)):
    if auth.type != SERVER_KEY:
        raise HTTPException(detail='You must be authed as a server to use this route', status_code=403)

    srv = await DServer.from_id(request.app.state.db[MONGO_DB], auth.authenticator_id)

    if srv is None:
        raise HTTPException(status_code=500, detail='This should not happen')

    dsi: DServerInfo = DServerInfo.model_construct()

    dsi.last_updated = datetime.now(tz=UTC).replace(tzinfo=None)

    users = await asyncio.gather(*[_process_heartbeat_player(request.app, ply) for ply in beat.players])

    lup = {}
    i = 0

    for ply in beat.players:
        lup[ply] = users[i]

        # assert ply.gs_service == users[i].gs_service and ply.gs_id == users[i].gs_id

        i += 1

    dsi.players = []

    for user in users:
        dsi.players.append(user)

    dsi.hostname = beat.hostname
    dsi.os = beat.operating_system
    dsi.mod = beat.mod
    dsi.map = beat.map
    dsi.slot_count = beat.max_slots
    dsi.locked = beat.locked

    validate(dsi)

    changes = []

    # Anybody who is present in both the last beat and this new beat should have any time sensitive infractions
    # decremented by the difference between now and then
    if srv.server_info is not None:
        pc = []

        for ply in beat.players:
            if lup[ply] in srv.server_info.players:
                pc.append(ply)

        conds = []

        for p in pc:
            conds.append(
                build_query_dict(
                    auth.type,
                    auth.authenticator_id,
                    gs_service=p.gs_service,
                    gs_id=p.gs_id,
                    ip=p.ip,
                    ignore_others=not beat.include_other_servers,
                    active_only=True,
                )
            )

        if conds:
            await request.app.state.db[MONGO_DB].infractions.bulk_write(
                [
                    UpdateMany(
                        {
                            '$or': conds,
                            'flags': {'$bitsAllSet': INFRACTION_PLAYTIME_DURATION},
                            'time_left': {'$exists': True, '$ne': 0},
                        },
                        {
                            '$inc': {
                                'time_left': -1 * int((dsi.last_updated - srv.server_info.last_updated).total_seconds())
                            },
                            '$set': {'last_heartbeat': datetime.now(tz=UTC).timestamp()},
                        },
                    ),
                    UpdateMany({'time_left': {'$lt': 0}}, {'$set': {'time_left': 0}}),
                ],
                ordered=True,
            )

            for p in pc:
                changes.append(
                    HeartbeatChange(
                        player=PlayerObjNoIp(**p.model_dump(by_alias=True)),
                        check=await construct_ci_resp(
                            request.app.state.db[MONGO_DB],
                            build_query_dict(
                                auth.type,
                                auth.authenticator_id,
                                gs_service=p.gs_service,
                                gs_id=p.gs_id,
                                ip=p.ip,
                                ignore_others=not beat.include_other_servers,
                                active_only=True,
                            ),
                        ),
                    )
                )

    # Save the changes
    srv.server_info = dsi
    await srv.commit(request.app.state.db[MONGO_DB])

    # Every player the server reports with an IP is a player <-> IP link sighting
    links = [(ply.gs_service, ply.gs_id, ply.ip, None) for ply in beat.players if ply.ip]
    if links:
        tasks.add_task(record_heartbeat_links, request.app, links)

    # Log chat messages if provided
    if beat.messages:
        try:
            # Extract unique players from the messages and get their info
            unique_users = {}
            for message in beat.messages:
                if message.user and message.user.gs_id:
                    unique_users[message.user.gs_id] = message.user

            processed_users = await asyncio.gather(
                *[
                    _process_heartbeat_player(request.app, PlayerObjIPOptional(**user.model_dump()))
                    for user in unique_users.values()
                ]
            )

            # Create a map of gs_id to DUser. IPs are not kept in chat logs, they are tracked as IP links instead
            user_map = {
                u.gs_id: DUser(**pu.model_dump(exclude={'ip'})) for u, pu in zip(unique_users.values(), processed_users)
            }

            # Prepare chat log documents
            for message in beat.messages:
                if not message.user or not message.user.gs_id:
                    continue
                await DChatLog(
                    created=message.created,
                    server=ObjectId(auth.authenticator_id),
                    user=user_map.get(message.user.gs_id),
                    content=message.content,
                ).commit(request.app.state.db[MONGO_DB])
        except Exception as e:
            logger.error('Failed to log chat messages.', exc_info=e)

    return changes


@gs_router.get(
    '/vpn', response_model=CheckVPNReply, response_model_exclude_none=True, response_model_exclude_unset=True
)
async def vpn_check(request: Request, q: CheckVPN = Depends(CheckVPN), auth: AuthInfo = Depends(check_access)):
    if auth.type == NOT_AUTHED_USER:
        raise HTTPException(detail='This route requires authentication', status_code=401)
    cvpn_r = CheckVPNReply(is_vpn=False, is_dubious=False, is_immune=False)

    vpn_result = await check_vpn(request.app, q.player.ip)

    # Game servers call this on every connect, so it doubles as the main source of per IP VPN state
    try:
        await store_vpn_state(request.app, q.player.ip, vpn_result)
    except Exception as e:
        logger.error('Failed to store VPN state.', exc_info=e)

    if vpn_result == VPN_YES:
        cvpn_r.is_vpn = True
    elif vpn_result == VPN_DUBIOUS:
        cvpn_r.is_dubious = True

    location = await check_location(request.app, q.player.ip)
    if location:
        cvpn_r.countryName = location

    try:
        if q.player.gs_service is not None and q.player.gs_id is not None:
            adm = await load_admin_from_initiator(
                request.app, Initiator(gs_admin=PlayerObjNoIp(gs_service=q.player.gs_service, gs_id=q.player.gs_id))
            )

            if adm.permissions & PERMISSION_VPN_CHECK_SKIP == PERMISSION_VPN_CHECK_SKIP:
                cvpn_r.is_immune = True
    except NoSuchAdminError:
        pass

    return cvpn_r


@gs_router.post(
    '/calladmin',
    response_model=ExecuteCallAdminReply,
    response_model_exclude_none=True,
    response_model_exclude_unset=True,
)
async def call_admin(request: Request, exe: ExecuteCallAdmin, auth: AuthInfo = Depends(check_access)):
    if auth.type != SERVER_KEY:
        raise HTTPException(detail='Only servers can use this route', status_code=403)

    srv = await DServer.from_id(request.app.state.db[MONGO_DB], auth.authenticator_id)

    if srv is None:
        raise HTTPException(status_code=500, detail='This should not happen lol')

    if not srv.discord_staff_tag or not srv.discord_webhook:
        raise HTTPException(status_code=405, detail='Call Admin is not configured on this server')

    # Check if the target is banned
    q = build_query_dict(
        auth.type,
        auth.authenticator_id,
        gs_service=exe.caller.gs_service,
        gs_id=exe.caller.gs_id,
        ignore_others=not exe.include_other_servers,
        active_only=True,
    )

    c = await DInfraction.count(
        request.app.state.db[MONGO_DB], {'$and': [q, {'flags': {'$bitsAllSet': INFRACTION_CALL_ADMIN_BAN}}]}
    )

    if c > 0:
        return ExecuteCallAdminReply(sent=False, is_banned=True)

    if srv.last_calladmin + exe.cooldown > datetime.now(tz=UTC).timestamp():
        return ExecuteCallAdminReply(
            sent=False,
            is_banned=False,
            cooldown=((srv.last_calladmin + exe.cooldown) - datetime.now(tz=UTC).timestamp()),
        )

    db = request.app.state.db[MONGO_DB]

    call = DCallAdmin(
        server=srv.id,
        created=datetime.now(tz=UTC).timestamp(),
        call_info=exe,
    )

    # Insert first so the call has an id for the claim button to reference
    await call.commit(db)

    try:
        await send_call_message(request.app, srv, call)
    except Exception:
        await db[DCallAdmin.__collection__].delete_one({'_id': call.id})
        raise

    # Only set the message fields, as the call may already have been claimed through its button
    await db[DCallAdmin.__collection__].update_one(
        {'_id': call.id},
        {'$set': {k: v for k, v in (('message_id', call.message_id), ('channel_id', call.channel_id)) if v}},
    )

    srv.last_calladmin = call.created
    await srv.commit(db)

    return ExecuteCallAdminReply(sent=True, is_banned=False, cooldown=exe.cooldown)


@gs_router.post(
    '/calladmin/claim',
    response_model=ClaimCallAdminReply,
    response_model_exclude_none=True,
    response_model_exclude_unset=True,
)
async def claim_call(request: Request, claim: ClaimCallAdmin, auth: AuthInfo = Depends(check_access)):
    if auth.type != SERVER_KEY:
        raise HTTPException(detail='Only servers can use this route', status_code=403)

    srv = await DServer.from_id(request.app.state.db[MONGO_DB], auth.authenticator_id)

    if srv is None:
        raise HTTPException(status_code=500, detail='This should not happen lol')

    if not srv.discord_staff_tag or not srv.discord_webhook:
        raise HTTPException(status_code=405, detail='Call Admin is not configured on this server')

    db = request.app.state.db[MONGO_DB]

    # Only the most recent call can be claimed in-game, older ones can only be claimed through their Discord button.
    # Look up the latest call regardless of state, so this doesn't fall back to an older call once it's claimed
    latest_calls = await DCallAdmin.list_from_query(
        db, {'server': srv.id, 'message_id': {'$ne': None}}, limit=1, sort=('created', -1)
    )
    call = await try_claim_call(db, latest_calls[0].id, claim.admin_name) if latest_calls else None

    if call is None:
        return ClaimCallAdminReply(success=False, msg='There is no admin call to claim. Was it already claimed?')

    try:
        await update_call_message(request.app, srv, call)
    except Exception:
        # The claim itself has gone through, so don't fail the request over the message edit
        logger.error(f'Failed to update call admin message for {call.id}', exc_info=True)

    return ClaimCallAdminReply(success=True)


@gs_router.get('/calladmin/connect')
async def connect(server: str):
    return RedirectResponse(f'steam://connect/{server}')


def init_str(i: Initiator):
    if i.ips_id:
        return str(i.ips_id)
    elif i.mongo_id:
        return str(i.mongo_id)
    elif i.gs_admin:
        return f'{i.gs_admin.gs_service}/{i.gs_admin.gs_id}'


@gs_router.get(
    '/admininfo', response_model=AdminInfo, response_model_exclude_none=True, response_model_exclude_unset=True
)
async def get_admin_info(
    request: Request,
    ips_id: Optional[PositiveInt] = None,
    gs_service: Optional[str] = None,
    gs_id: Optional[str] = None,
    mongo_id: Optional[str] = None,
):
    # Setup objects
    p = None

    if gs_service is not None and gs_id is not None:
        p = PlayerObjNoIp(gs_service=gs_service, gs_id=gs_id)

    init = Initiator(ips_id=ips_id, mongo_id=mongo_id, gs_admin=p)

    with suppress(RedisError):
        ai = await request.app.state.cache.get(f'admin_info:{init_str(init)}', 'get_admin_info_cache')

        if ai is not None:
            return AdminInfo(**ai)

    try:
        adm = await load_admin_from_initiator(request.app, init)
    except NoSuchAdminError:
        raise HTTPException(detail='No Such admin', status_code=404)

    av = None if adm.avatar is None else str(adm.avatar.gridfs_file)

    ai = AdminInfo(admin_name=adm.name, admin_id=adm.ips_id, avatar_id=av, permissions=adm.permissions)

    with suppress(RedisError):
        await request.app.state.cache.set(
            f'admin_info:{init_str(init)}', ai.model_dump(), 'get_admin_info_cache', expire_time=300
        )

    return ai
