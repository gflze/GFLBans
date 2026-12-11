import json
from datetime import datetime, timedelta
from typing import ClassVar, List, Optional

from bson import ObjectId
from dateutil.tz import UTC
from pydantic import BaseModel, model_validator
from pymongo.asynchronous.database import AsyncDatabase

from gflbans.internal.config import SERVER_CACHE_STALE_AFTER
from gflbans.internal.database.base import DBase
from gflbans.internal.database.common import DUser
from gflbans.internal.log import logger
from gflbans.internal.models.protocol import ExecuteCallAdmin


class DUserIP(DUser):
    ip: Optional[str] = None


class DChatLog(DBase):
    __collection__: ClassVar[str] = 'chat_logs'

    created: float
    server: ObjectId
    user: Optional[DUser] = None  # IPs are tracked as player <-> IP links instead (player_ips)
    content: str


class DServerInfo(BaseModel):
    last_updated: datetime
    players: List[DUserIP] = []
    slot_count: int
    hostname: str
    os: str
    mod: str
    map: str
    locked: bool = False


class DCallAdmin(DBase):
    __collection__: ClassVar[str] = 'call_admins'

    server: ObjectId
    created: float
    call_info: ExecuteCallAdmin

    message_id: Optional[str] = None
    channel_id: Optional[str] = None  # Only set when the message was sent by the bot (and so has a claim button)

    claimed_by: Optional[str] = None
    claimed_at: Optional[float] = None


class DServer(DBase):
    __collection__: ClassVar[str] = 'servers'
    enabled: bool = True
    ip: str
    game_port: int
    friendly_name: Optional[str] = None
    allow_unknown: bool = False
    discord_webhook: Optional[str] = None
    infract_webhook: Optional[str] = None
    discord_staff_tag: Optional[str] = None
    server_key: Optional[str] = None
    server_key_salt: Optional[str] = None

    last_calladmin: float = 0

    server_info: Optional[DServerInfo] = None

    @model_validator(mode='before')
    @classmethod
    def check_discord(cls, values):
        if not isinstance(values, dict):
            return values

        if ('discord_webhook' in values and 'discord_staff_tag' not in values) or (
            'discord_staff_tag' in values and 'discord_webhook' not in values
        ):
            raise ValueError('Missing discord fields!')
        return values

    @classmethod
    async def find_player(cls, db_ref: AsyncDatabase, gs_service: str, gs_id: str):
        ds = await db_ref[cls.__collection__].find_one(
            {
                'server_info.last_updated': {'$lt': datetime.now(tz=UTC) + timedelta(seconds=SERVER_CACHE_STALE_AFTER)},
                'server_info.players.gs_service': gs_service,
                'server_info.players.gs_id': gs_id,
            }
        )

        if ds is None:
            return None

        return cls.load_document(ds)

    @classmethod
    async def from_query_ex(cls, db_ref: AsyncDatabase, query: dict):
        logger.debug(f'DB: running query {json.dumps(query, default=lambda o: str(o))}')

        async for document in db_ref[cls.__collection__].find(query):
            logger.debug(f'DB: load {str(document["_id"])}')
            yield cls.load_document(document)

    def censor(self) -> dict:
        censored_self = self.model_dump()
        censored_self['discord_webhook'] = None
        censored_self['infract_webhook'] = None
        censored_self['server_key'] = None
        censored_self['server_key_salt'] = None
        censored_self['server_info'] = None

        return censored_self
