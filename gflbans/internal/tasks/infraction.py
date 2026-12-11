from gflbans.internal.infraction_utils import get_user_data, get_vpn_data, refresh_ip_vpn
from gflbans.internal.tasks.task import TaskBase


async def ev_get_vpn_data(app, data):
    # Legacy per-infraction VPN check, now stored on the infraction's IP instead
    await get_vpn_data(app, data['i_id'], False)


async def ev_refresh_ip_vpn(app, data):
    await refresh_ip_vpn(app, data['ip'], False)


async def ev_get_user_data(app, data):
    await get_user_data(app, data['i_id'], False)


_BACKOFFS = [30, 60, 180, 360, 720, 3600, 3600 * 24, 3600 * 24 * 7]

GetVPNData = TaskBase(handler=ev_get_vpn_data, backoffs=_BACKOFFS)
RefreshIPVPN = TaskBase(handler=ev_refresh_ip_vpn, backoffs=_BACKOFFS)
GetUserData = TaskBase(handler=ev_get_user_data, backoffs=_BACKOFFS)
