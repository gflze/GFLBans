from datetime import datetime
from typing import ClassVar, Dict, Iterable, List, Optional, Set, Tuple

from dateutil.tz import UTC
from pymongo import DESCENDING, UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

from gflbans.internal.database.base import DBase
from gflbans.internal.utils import is_valid_ipv4


class DPlayerIP(DBase):
    """A link between a player (game service + ID) and an IP address they have connected from"""

    __collection__: ClassVar[str] = 'player_ips'

    gs_service: str
    gs_id: str
    ip: str
    first_seen: float  # UNIX
    last_seen: float  # UNIX
    inherit_notified: bool = False  # Whether the IP inheritance webhook already fired for this link


class DIPInfo(DBase):
    """Per IP address state, currently just its VPN status"""

    __collection__: ClassVar[str] = 'ip_info'

    ip: str
    vpn: Optional[int] = None  # VPN_NO, VPN_YES or VPN_DUBIOUS from gflbans.internal.asn, None if never checked
    vpn_checked: Optional[float] = None  # UNIX time of the last VPN check


# (gs_service, gs_id, ip, seen) where seen is a UNIX timestamp, or None for now
LinkTuple = Tuple[str, str, str, Optional[float]]


async def record_links(db: AsyncDatabase, links: Iterable[LinkTuple]) -> Set[str]:
    """
    Upsert player <-> IP links and a bare ip_info document for each IP.
    Returns the set of IPs that did not have an ip_info document before, so VPN checks can be scheduled for them.
    """
    now = datetime.now(tz=UTC).timestamp()
    link_ops = []
    ips: Dict[str, None] = {}

    for gs_service, gs_id, ip, seen in links:
        if not gs_service or not gs_id or not ip or not is_valid_ipv4(ip):
            continue

        seen = now if seen is None else seen
        ips[ip] = None
        link_ops.append(
            UpdateOne(
                {'gs_service': gs_service, 'gs_id': gs_id, 'ip': ip},
                {
                    '$min': {'first_seen': seen},
                    '$max': {'last_seen': seen},
                    '$setOnInsert': {'inherit_notified': False},
                },
                upsert=True,
            )
        )

    if not link_ops:
        return set()

    await db[DPlayerIP.__collection__].bulk_write(link_ops, ordered=False)

    info_result = await db[DIPInfo.__collection__].bulk_write(
        [UpdateOne({'ip': ip}, {'$setOnInsert': {'ip': ip, 'vpn_checked': None}}, upsert=True) for ip in ips],
        ordered=False,
    )

    ip_list = list(ips)
    return {ip_list[idx] for idx in info_result.upserted_ids}


async def last_known_ip(db: AsyncDatabase, gs_service: str, gs_id: str) -> Optional[str]:
    doc = await db[DPlayerIP.__collection__].find_one(
        {'gs_service': gs_service, 'gs_id': gs_id}, {'ip': 1}, sort=[('last_seen', DESCENDING)]
    )

    return doc['ip'] if doc is not None else None


async def get_vpn_states(db: AsyncDatabase, ips: Iterable[Optional[str]]) -> Dict[str, int]:
    """Batched lookup of VPN state for a set of IPs. IPs that were never checked are left out."""
    wanted = list({ip for ip in ips if ip})

    if not wanted:
        return {}

    states = {}

    async for doc in db[DIPInfo.__collection__].find(
        {'ip': {'$in': wanted}, 'vpn': {'$ne': None}}, {'ip': 1, 'vpn': 1}
    ):
        states[doc['ip']] = doc['vpn']

    return states


async def get_vpn_state(db: AsyncDatabase, ip: Optional[str]) -> Optional[int]:
    if not ip:
        return None

    return (await get_vpn_states(db, [ip])).get(ip)


async def links_for_players(db: AsyncDatabase, gs_ids: List[str]) -> List[dict]:
    return await db[DPlayerIP.__collection__].find({'gs_id': {'$in': gs_ids}}).to_list(None)


async def links_for_ips(db: AsyncDatabase, ips: List[str]) -> List[dict]:
    return await db[DPlayerIP.__collection__].find({'ip': {'$in': ips}}).to_list(None)
