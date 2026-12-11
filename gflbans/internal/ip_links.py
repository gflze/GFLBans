from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from pymongo.asynchronous.database import AsyncDatabase

from gflbans.internal.database.ip import DPlayerIP

PlayerKey = Tuple[str, str]  # (gs_service, gs_id)

_LINK_PROJECTION = {'_id': 0, 'gs_service': 1, 'gs_id': 1, 'ip': 1, 'first_seen': 1, 'last_seen': 1}


@dataclass
class LinkNode:
    distance: int  # Number of link hops from the closest seed, 0 for the seeds themselves
    via: Optional[str] = None  # The node this one was first reached through (an IP for players, a gs_id for IPs)
    first_seen: Optional[float] = None  # Timing of the link it was reached through
    last_seen: Optional[float] = None


@dataclass
class LinkGraph:
    players: Dict[PlayerKey, LinkNode] = field(default_factory=dict)
    ips: Dict[str, LinkNode] = field(default_factory=dict)
    truncated: bool = False  # Stopped early because the node limit was reached

    def player_ids(self) -> List[str]:
        return [gs_id for _, gs_id in self.players]


async def ip_link_graph(
    db: AsyncDatabase,
    players: Iterable[PlayerKey] = (),
    ips: Iterable[str] = (),
    max_hops: int = 2,
    limit: int = 500,
) -> LinkGraph:
    """
    Breadth first walk of the bipartite player <-> IP link graph, starting from the given seeds.
    One hop is a single link (player -> IP or IP -> player). At most `limit` non-seed nodes are collected.
    Each hop is a single batched query per side, so cost scales with the number of hops rather than nodes.
    """
    graph = LinkGraph()
    collection = db[DPlayerIP.__collection__]

    for key in players:
        graph.players[key] = LinkNode(distance=0)

    for ip in ips:
        graph.ips[ip] = LinkNode(distance=0)

    frontier_players = list(graph.players)
    frontier_ips = list(graph.ips)
    found = 0

    for hop in range(1, max_hops + 1):
        if not frontier_players and not frontier_ips:
            break

        new_players: List[PlayerKey] = []
        new_ips: List[str] = []
        frontier_player_set = set(frontier_players)

        # Players in the frontier -> their IPs
        if frontier_players:
            cursor = collection.find(
                {'gs_id': {'$in': list({gs_id for _, gs_id in frontier_players})}}, _LINK_PROJECTION
            ).sort('last_seen', -1)

            async for doc in cursor:
                if (doc['gs_service'], doc['gs_id']) not in frontier_player_set or doc['ip'] in graph.ips:
                    continue

                if found >= limit:
                    graph.truncated = True
                    break

                graph.ips[doc['ip']] = LinkNode(hop, doc['gs_id'], doc.get('first_seen'), doc.get('last_seen'))
                new_ips.append(doc['ip'])
                found += 1

            await cursor.close()

        # IPs in the frontier -> their players
        if frontier_ips and not graph.truncated:
            cursor = collection.find({'ip': {'$in': frontier_ips}}, _LINK_PROJECTION).sort('last_seen', -1)

            async for doc in cursor:
                key = (doc['gs_service'], doc['gs_id'])

                if key in graph.players:
                    continue

                if found >= limit:
                    graph.truncated = True
                    break

                graph.players[key] = LinkNode(hop, doc['ip'], doc.get('first_seen'), doc.get('last_seen'))
                new_players.append(key)
                found += 1

            await cursor.close()

        if graph.truncated:
            break

        frontier_players, frontier_ips = new_players, new_ips

    return graph
