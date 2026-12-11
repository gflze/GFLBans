import asyncio
from datetime import datetime, timedelta
from math import ceil

from dateutil.tz import UTC
from packaging.version import Version
from pymongo import ReturnDocument

from gflbans.internal import shard
from gflbans.internal.config import IPHUB_API_KEY, MONGO_DB
from gflbans.internal.constants import GB_VERSION
from gflbans.internal.database.group import DGroup
from gflbans.internal.database.infraction import DInfraction
from gflbans.internal.database.ip import DIPInfo
from gflbans.internal.database.task import DTask
from gflbans.internal.flags import INFRACTION_VPN
from gflbans.internal.log import logger


async def deprecation_cleanup(app):
    DATABASE_INFO_KEY = 'gflbans_info'
    db = app.state.db[MONGO_DB]
    info_collection = db['version_info']

    version_info = await info_collection.find_one({'_id': DATABASE_INFO_KEY})

    if version_info is None:
        old_version = '0.8.0'  # Unknown version, assume 0.8.0 (or new database)
    elif 'old_version' in version_info:
        old_version = version_info['old_version']
    elif Version(version_info['version']) < Version(GB_VERSION):
        old_version = version_info['version']
    elif Version(version_info['version']) > Version(GB_VERSION):
        # Downgraded to an older version of GFLBans.
        # Update database version so cleanup can happen again when we update in the future
        await info_collection.find_one_and_update(
            {'_id': DATABASE_INFO_KEY},
            {
                '$set': {
                    'version': GB_VERSION,
                },
            },
        )
        return
    else:
        return  # Version is current, no cleanup needed

    version_info = await info_collection.find_one_and_update(
        {'_id': DATABASE_INFO_KEY},
        {
            '$setOnInsert': {'_id': DATABASE_INFO_KEY},
            '$set': {
                'version': GB_VERSION,
                'old_version': old_version,
                'updating_shard': shard,
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )

    await asyncio.sleep(1)
    version_info = await info_collection.find_one({'_id': DATABASE_INFO_KEY})

    # To only run deprecation_cleanup once, only 1 shard should be allowed to run it
    if version_info['updating_shard'] != shard:
        return

    logger.info(f'Updating database from v{old_version} to v{GB_VERSION} on API Shard {shard}.')

    INFRACTION_DEPRECATIONS = 0
    PERMISSION_DEPRECATIONS = 0

    if Version(old_version) < Version('0.9.0'):
        PERMISSION_DEPRECATIONS |= (
            (1 << 4)  # PERMISSION_EDIT_OWN_INFRACTIONS, was added to PERMISSION_CREATE_INFRACTION
            | (1 << 10)  # PERMISSION_PRUNE_INFRACTIONS, was never implemented
            | (1 << 20)  # PERMISSION_SCOPE_SUPER_GLOBAL, was replaced with PERMISSION_SCOPE_GLOBAL
            | (1 << 11)  # PERMISSION_VIEW_AUDIT_LOG, was never implemented
        )

        INFRACTION_DEPRECATIONS |= (
            (1 << 2)  # INFRACTION_SUPER_GLOBAL, replaced with GLOBAL punishment
            | (1 << 15)  # This was from before GFLBans was open source, no idea what it was
        )

    if Version(old_version) < Version('1.0.0'):
        PERMISSION_DEPRECATIONS |= 1 << 4  # PERMISSION_MANAGE_POLICY, tiering policies were removed
        INFRACTION_DEPRECATIONS |= 1 << 16  # INFRACTION_AUTO_TIER, tiering policies were removed

    if Version(old_version) < Version('1.2.0'):
        if 'action_log' in await db.list_collection_names():
            await db.drop_collection('action_log')  # Old log format, now uses audit_log instead

        if 'audit_log' in await db.list_collection_names():
            # Also an old log format, this collection already exists with data in the original GFL database
            await db.drop_collection('audit_log')

        if 'confirmations' in await db.list_collection_names():
            await db.drop_collection('confirmations')  # Was unused

        if 'value_store' in await db.list_collection_names():
            await db.drop_collection('value_store')  # Was unused

        if 'blocks' in await db.list_collection_names():
            await db.drop_collection('blocks')  # Was unused

        if 'sessions' in await db.list_collection_names():
            await db.drop_collection('sessions')  # Was unused

    if Version(old_version) < Version('1.6.0'):
        # VPN state moved from infractions to per IP state (ip_info), and is computed for INFRACTION_VPN on output
        await db.infractions.update_many(
            {'flags': {'$bitsAnySet': INFRACTION_VPN}}, {'$bit': {'flags': {'and': ~INFRACTION_VPN}}}
        )

        # Chat logs no longer hold IPs, they are tracked as player <-> IP links instead
        await db.chat_logs.update_many({'user.ip': {'$exists': True}}, {'$unset': {'user.ip': ''}})

    if PERMISSION_DEPRECATIONS > 0:
        async for grp in DGroup.from_query(db, {'privileges': {'$bitsAnySet': PERMISSION_DEPRECATIONS}}):
            grp.privileges &= ~PERMISSION_DEPRECATIONS
            await grp.commit(db)

    if INFRACTION_DEPRECATIONS > 0:
        async for inf in DInfraction.from_query(db, {'flags': {'$bitsAnySet': INFRACTION_DEPRECATIONS}}):
            inf.flags &= ~INFRACTION_DEPRECATIONS
            await inf.commit(db)

    await info_collection.find_one_and_update(
        {'_id': DATABASE_INFO_KEY},
        {
            '$unset': {
                'updating_shard': None,
                'old_version': None,
            },
            '$set': {
                'version': GB_VERSION,
            },
        },
    )
    logger.info(f'Updated from {old_version} to {GB_VERSION} and removed deprecated features.')


async def schedule_ip_vpn_backfill(app, daily_limit: int = 500) -> int:
    """
    Schedule a VPN check for every IP in ip_info that was never checked, spread out to stay under the IPHub daily
    limit (1k/day on the free plan). Meant to be run after bulk importing player <-> IP links.
    """
    db = app.state.db[MONGO_DB]

    if not IPHUB_API_KEY or IPHUB_API_KEY == 'APIKEYHERE':
        logger.warning('Not scheduling IP VPN backfill, no IPHub API key is configured.')
        return 0

    now = datetime.now(tz=UTC)
    i = 0

    async for doc in db[DIPInfo.__collection__].find({'vpn_checked': None}, {'ip': 1}, sort=[('_id', 1)]):
        day_offset = i // daily_limit
        slot_in_day = i % daily_limit
        run_time = now + timedelta(days=day_offset, seconds=slot_in_day * 60)  # 1-min spacing

        await DTask(run_at=run_time.timestamp(), task_data={'ip': doc['ip']}, ev_handler='refresh_ip_vpn').commit(db)

        i += 1

    logger.info(f'Scheduled {i} IP VPN check tasks over {ceil(i / daily_limit)} days.')

    return i
