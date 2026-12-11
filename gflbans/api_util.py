import html
from contextlib import suppress
from datetime import datetime
from typing import List, Optional

import bbcode
from bson import ObjectId
from dateutil.tz import UTC
from fastapi import HTTPException
from pydantic import NonNegativeInt
from pymongo.asynchronous.database import AsyncDatabase
from redis.exceptions import RedisError

from gflbans.internal.asn import VPN_DUBIOUS, VPN_YES
from gflbans.internal.config import MONGO_DB, ROOT_USER
from gflbans.internal.constants import NOT_AUTHED_USER
from gflbans.internal.database.common import DFile
from gflbans.internal.database.dadmin import DAdmin
from gflbans.internal.database.infraction import DComment, DInfraction, DUser
from gflbans.internal.database.ip import get_vpn_state
from gflbans.internal.flags import (
    ALL_PERMISSIONS,
    INFRACTION_PERMANENT,
    INFRACTION_PLAYTIME_DURATION,
    INFRACTION_SESSION,
    INFRACTION_VPN,
    PERMISSION_COMMENT,
    PERMISSION_VIEW_IP_ADDR,
    str2pflag,
)
from gflbans.internal.models.api import (
    AdminInfo,
    CInfractionSummary,
    Comment,
    FileInfo,
    Group,
    Infraction,
    PlayerObj,
    PlayerObjSimple,
)
from gflbans.internal.models.protocol import CheckInfractionsReply
from gflbans.internal.utils import validate


async def admin_as_int(app, a: Optional[ObjectId]):
    if a is None:
        return None

    with suppress(RedisError):
        admin = await app.state.cache.get(str(a), 'admin_id_cache')

        if admin:
            return admin['ips_user']

    admin = await app.state.db[MONGO_DB].admin_cache.find_one({'_id': a})

    if admin is not None:
        with suppress(RedisError):
            await app.state.cache.set(str(a), {'ips_user': admin['ips_user']}, 'admin_id_cache', expire_time=3600)

        return admin['ips_user']

    return None


async def find_admin_name(db_ref: AsyncDatabase, a: Optional[ObjectId]):
    if a is None:
        return 'SYSTEM'

    admin = await db_ref.admin_cache.find_one({'_id': a})

    if admin is None:
        return 'SYSTEM'

    an = admin['name'] if 'name' in admin else 'SYSTEM'
    return an


async def as_edict(app, ed):
    a = {}

    if 'time' in ed:
        a = {'time': to_unix(ed['time'])}

    if 'admin' in ed:
        a['admin'] = await admin_as_int(app, ed['admin'])

    return a


def render_comment(comment: str):
    bbparser = bbcode.Parser()

    # I only really want urls atm until i can unfuck the formatting

    with suppress(KeyError):
        ttk = set()

        for tag in bbparser.recognized_tags:
            if tag != 'url':
                ttk.add(tag)

        for tag in ttk:
            del bbparser.recognized_tags[tag]

    return bbparser.format(comment)


def to_unix(dt: datetime):
    if dt is not None:
        return int(dt.replace(tzinfo=UTC).timestamp())
    else:
        return 0


async def as_comment(app, c: DComment) -> Comment:
    return Comment(
        edit_data=await as_edict(app, c.edit_data),
        author=await admin_as_int(app, c.author),
        content=c.content,
        private=c.private,
        rendered=render_comment(c.content),
        created=to_unix(c.created),
    )


async def as_comments(app, c: List[DComment], exclude_priv=True) -> List[Comment]:
    c2 = []

    for com in c:
        if exclude_priv and com.private:
            continue

        c2.append(await as_comment(app, com))

    return c2


async def as_files(app, f: List[DFile], exclude_priv=True) -> List[FileInfo]:
    e = []

    for df in f:
        if exclude_priv and df.private:
            continue

        fi = FileInfo(
            file_id=df.gridfs_file,
            name=df.file_name,
            uploaded_by=await admin_as_int(app, df.uploaded_by),
            private=df.private,
        )

        if df.created:
            fi.created = int(df.created.replace(tzinfo=UTC).timestamp())

        fi.rendered = '<em>Attached a file: <a href="%s" target="_blank" rel="noopener">%s</a></em>' % (
            html.escape(f'/file/uploads/{df.gridfs_file}/{df.file_name}', True),
            html.escape(f'{df.file_name}', True),
        )

        e.append(fi)

    return e


def as_player_simple(user: Optional[DUser], ip: Optional[str], include_ip: bool = True):
    if user is not None and ip is None:
        return PlayerObjSimple(gs_service=user.gs_service, gs_id=user.gs_id)
    elif user is None and ip is not None:
        if include_ip:
            return PlayerObjSimple(ip=ip)
        else:
            return PlayerObjSimple(ip='MISSING_PERMISSIONS')
    elif user is not None and ip is not None:
        pobj = PlayerObjSimple(gs_service=user.gs_service, gs_id=user.gs_id)

        if include_ip:
            pobj.ip = ip

        return pobj
    else:
        raise ValueError('Bad database object! Missing both an ip and a user')


def as_file_info(df: Optional[DFile]):
    if df is None:
        return None

    return FileInfo(file_id=df.gridfs_file, name=df.file_name)


def as_player(user: Optional[DUser], ip: Optional[str], include_ip: bool = True):
    pos = as_player_simple(user, ip, include_ip)
    pf = {}

    if user is not None:
        if user.gs_name is not None:
            pf['gs_name'] = user.gs_name

        if user.gs_avatar is not None:
            pf['gs_avatar'] = as_file_info(user.gs_avatar).model_dump()

    return PlayerObj(**pos.model_dump(), **pf)


_LOOKUP_VPN = object()


def vpn_flag(vpn_state: Optional[int]) -> int:
    return INFRACTION_VPN if vpn_state in (VPN_YES, VPN_DUBIOUS) else 0


async def as_infraction(
    app,
    infraction: DInfraction,
    include_ip=True,
    exclude_private=False,
    include_vpn=True,
    load_fast=False,
    vpn_state=_LOOKUP_VPN,
) -> Infraction:
    # VPN state belongs to the IP rather than the infraction. List endpoints prefetch it with get_vpn_states and pass
    # it in, otherwise it is looked up here
    flags = infraction.flags & ~INFRACTION_VPN

    if include_vpn and infraction.ip:
        if vpn_state is _LOOKUP_VPN:
            vpn_state = await get_vpn_state(app.state.db[MONGO_DB], infraction.ip)

        flags |= vpn_flag(vpn_state)

    # Counts are always included, but load_fast skips rendering the full comments and files
    visible_comments = [c for c in infraction.comments if not (exclude_private and c.private)]
    visible_files = [f for f in infraction.files if not (exclude_private and f.private)]

    return Infraction(
        id=str_id(infraction.id),
        flags=flags,
        comments=[] if load_fast else await as_comments(app, visible_comments, exclude_priv=False),
        files=[] if load_fast else await as_files(app, visible_files, exclude_priv=False),
        comment_count=len(visible_comments),
        file_count=len(visible_files),
        server=str_id(infraction.server),
        created=infraction.created,
        expires=infraction.expires,
        player=as_player(infraction.user, infraction.ip, include_ip),
        admin=await admin_as_int(app, infraction.admin),
        reason=infraction.reason,
        removed_on=infraction.removed,
        removed_by=await admin_as_int(app, infraction.remover),
        removal_reason=infraction.ureason,
        time_left=infraction.time_left,
        orig_length=infraction.original_time,
        last_heartbeat=infraction.last_heartbeat,
    )


async def as_groups(app, groups: List[int]) -> List[Group]:
    group_list = []
    for ips_group in groups:
        g = await app.state.db[MONGO_DB].groups.find_one({'ips_group': ips_group})
        group_list.append(Group(group_name=g['name'], group_id=ips_group, permissions=g['privileges']))
    return group_list


async def as_admin(app, admin: DAdmin) -> AdminInfo:
    admin_info = AdminInfo(admin_id=NonNegativeInt(admin.ips_user), admin_name=admin.name, permissions=0)
    if admin.avatar is not None and admin.avatar.gridfs_file is not None:
        admin_info.avatar_id = admin.avatar.gridfs_file
    admin_info.groups = await as_groups(app, admin.groups)
    if admin.ips_user == ROOT_USER:
        admin_info.permissions = ALL_PERMISSIONS
    else:
        for grp in admin_info.groups:
            admin_info.permissions |= grp.permissions
    return admin_info


def str_id(o: Optional[ObjectId]) -> Optional[str]:
    if o is None:
        return None

    return str(o)


def obj_id(o: Optional[str]) -> Optional[ObjectId]:
    if o is None:
        return None

    return ObjectId(o)


def should_include_ip(actor_type: int, actor_perms: int):
    return actor_type != NOT_AUTHED_USER and actor_perms & PERMISSION_VIEW_IP_ADDR == PERMISSION_VIEW_IP_ADDR


def is_ip_only(infraction: DInfraction) -> bool:
    return infraction.user is None and infraction.ip is not None


def hide_ip_only_infractions(query: dict, include_ip: bool) -> dict:
    # IP only infractions are hidden entirely from those who can't see IP addresses
    if include_ip:
        return query

    has_user = {'user': {'$ne': None}}
    return {'$and': [query, has_user]} if query else has_user


def should_include_vpn(actor_type: int, actor_perms: int):
    return should_include_ip(actor_type, actor_perms)


def exclude_private_comments(actor_type: int, actor_perms: int):
    return actor_type == NOT_AUTHED_USER or actor_perms & PERMISSION_COMMENT != PERMISSION_COMMENT


def cinfsum_cmp(c1: Optional[CInfractionSummary], c2: Optional[CInfractionSummary]) -> CInfractionSummary:
    if c1.expiration is None:
        return c1

    if c2.expiration is None:
        return c2

    if c1.expiration > c2.expiration:
        return c1
    else:
        return c2


def cinfsum_cmp_sef(c1: Optional[CInfractionSummary], c2: Optional[CInfractionSummary]) -> bool:
    if c1 is None and c2 is not None:
        return True

    if c2 is None:
        return False

    if c1.expiration is None:
        return False

    if c2.expiration is None:
        return True

    if c1.expiration > c2.expiration:
        return False
    else:
        return True


async def cinfsum_inf(db_ref: AsyncDatabase, inf: DInfraction) -> CInfractionSummary:
    c = CInfractionSummary(reason=inf.reason, admin_name=await find_admin_name(db_ref, inf.admin))

    if inf.flags & INFRACTION_PERMANENT == INFRACTION_PERMANENT:
        pass
    elif inf.flags & INFRACTION_PLAYTIME_DURATION == INFRACTION_PLAYTIME_DURATION:
        c.expiration = datetime.now(tz=UTC).timestamp() + inf.time_left
    elif inf.flags & INFRACTION_SESSION == INFRACTION_SESSION:
        c.expiration = 0
    else:
        c.expiration = inf.expires

    return c


def user_str(dinf: DInfraction) -> str:
    if dinf.user is not None:
        return f'{dinf.user.gs_service} {dinf.user.gs_id}'
    elif dinf.ip is not None:
        return dinf.ip
    else:
        raise HTTPException(detail='DB bad infraction format', status_code=500)


async def construct_ci_resp(db_ref, mongo_query: dict) -> CheckInfractionsReply:
    ci_resp = CheckInfractionsReply()

    async for infraction in DInfraction.from_query(db_ref, mongo_query):
        for fn, fi in str2pflag.items():
            if infraction.flags & fi == fi:
                a = getattr(ci_resp, fn)
                x = await cinfsum_inf(db_ref, infraction)

                if a is None:
                    setattr(ci_resp, fn, x)
                else:
                    setattr(ci_resp, fn, cinfsum_cmp(a, x))

    validate(ci_resp)

    return ci_resp


def cim(c1: CheckInfractionsReply, c2: CheckInfractionsReply) -> CheckInfractionsReply:
    return CheckInfractionsReply(
        voice_block=cinfsum_cmp(c1.voice_block, c2.voice_block),
        chat_block=cinfsum_cmp(c1.chat_block, c2.chat_block),
        ban=cinfsum_cmp(c1.ban, c2.ban),
        admin_chat_block=cinfsum_cmp(c1.admin_chat_block, c2.admin_chat_block),
        call_admin_block=cinfsum_cmp(c1.call_admin_block, c2.call_admin_block),
        item_block=cinfsum_cmp(c1.item_block, c2.item_block),
    )
