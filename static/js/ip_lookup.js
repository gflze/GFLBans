// Player <-> IP link lookup page
const VPN_STATE = Object.freeze({
    NO: 0,
    YES: 1,
    DUBIOUS: 2
});

const sprayMultipliers = {
    'm': 60,
    'h': 3600,
    'd': 3600 * 24,
    'w': 3600 * 24 * 7,
    'mo': 3600 * 24 * 30,
    'y': 3600 * 24 * 365
};

let currentTarget = null; // {gs_service, gs_id} or {ip}

function hasAllPermissions(flags) {
    return (parseInt(getMeta('active_permissions')) & flags) === flags;
}

function canSpray() {
    return hasAllPermissions(PERMISSION.BAN | PERMISSION.CREATE_INFRACTION | PERMISSION.SCOPE_GLOBAL);
}

function parseTarget(text) {
    const value = text.trim();

    if (value === '')
        return null;

    if (isValidIPv4(value))
        return {'ip': value};

    return {'gs_service': 'steam', 'gs_id': value};
}

function targetQuery(target) {
    if (target.hasOwnProperty('ip'))
        return 'ip=' + encodeURIComponent(target['ip']);

    return 'gs_service=' + encodeURIComponent(target['gs_service']) + '&gs_id=' + encodeURIComponent(target['gs_id']);
}

function formatTime(unix) {
    if (unix === undefined || unix === null)
        return 'Unknown';

    return moment.unix(unix).format('LLL');
}

function vpnTag(state) {
    if (state === VPN_STATE.YES)
        return $('<span class="tag is-primary">VPN</span>');

    if (state === VPN_STATE.DUBIOUS)
        return $('<span class="tag is-primary" title="Possibly a VPN">VPN?</span>');

    return null;
}

function ipCell(ip) {
    const cell = $('<td>');
    cell.append($('<a>').attr('href', '/ips/?ip=' + encodeURIComponent(ip['ip'])).text(ip['ip']));
    cell.append(createCopyButton(ip['ip']));
    cell.append(vpnTag(ip['vpn']));

    if (ip['banned'])
        cell.append($('<span class="tag is-danger">Banned</span>'));

    cell.append(
        $('<a class="ml-2 is-size-7">')
            .attr('href', '/infractions/?ip=' + encodeURIComponent(ip['ip']))
            .text('(infractions)')
    );

    return cell;
}

function playerCell(ply) {
    const cell = $('<td>');
    const lookupUrl = '/ips/?gs_service=' + encodeURIComponent(ply['gs_service'])
        + '&gs_id=' + encodeURIComponent(ply['gs_id']);

    if (ply.hasOwnProperty('gs_avatar_url'))
        cell.append($('<img class="ip-link-avatar" alt="">').attr('src', ply['gs_avatar_url']));

    cell.append($('<a>').attr('href', lookupUrl).text(ply.hasOwnProperty('gs_name') ? ply['gs_name'] : ply['gs_id']));

    if (ply.hasOwnProperty('gs_name'))
        cell.append($('<span class="ml-2 is-size-7">').text(ply['gs_id']));

    cell.append(createCopyButton(ply['gs_id']));

    const profileUrl = getProfileUrl(ply);
    if (profileUrl !== null)
        cell.append(
            $('<a class="ml-2 is-size-7" target="_blank" rel="noopener">').attr('href', profileUrl).text('(profile)')
        );

    cell.append(
        $('<a class="ml-2 is-size-7">')
            .attr('href', '/infractions/?gs_service=' + encodeURIComponent(ply['gs_service'])
                + '&gs_id=' + encodeURIComponent(ply['gs_id']))
            .text('(infractions)')
    );

    return cell;
}

function emptyRow(columns, text) {
    return $('<tr>').append($('<td>').attr('colspan', columns).addClass('has-text-centered').text(text));
}

async function fetchLookup(target, depth) {
    const resp = await gbRequest('GET', '/api/ips/lookup?' + targetQuery(target) + '&depth=' + depth, null);

    if (!resp.ok) {
        const errorData = await resp.json().catch(() => ({}));
        throw new Error(typeof errorData.detail === 'string' ? errorData.detail : defaultAPIError);
    }

    return await resp.json();
}

function renderDirect(data) {
    const head = $('#directHead').empty();
    const body = $('#directBody').empty();
    let count;

    if (data['target_type'] === 'player') {
        head.append($('<tr>').append(
            $('<th>').text('IP Address'), $('<th>').text('First Seen'), $('<th>').text('Last Seen')
        ));

        const ips = data['direct_ips'] || [];
        count = ips.length;

        for (const ip of ips)
            body.append($('<tr>').append(ipCell(ip), $('<td>').text(formatTime(ip['first_seen'])),
                $('<td>').text(formatTime(ip['last_seen']))));

        if (count === 0)
            body.append(emptyRow(3, 'No IP addresses have been seen for this account.'));
    } else {
        head.append($('<tr>').append(
            $('<th>').text('Account'), $('<th>').text('First Seen'), $('<th>').text('Last Seen')
        ));

        const players = data['direct_players'] || [];
        count = players.length;

        for (const ply of players)
            body.append($('<tr>').append(playerCell(ply), $('<td>').text(formatTime(ply['first_seen'])),
                $('<td>').text(formatTime(ply['last_seen']))));

        if (count === 0)
            body.append(emptyRow(3, 'No accounts have been seen on this IP address.'));
    }

    $('#directCount').text(count);
    $('#directSection').removeClass('is-hidden');
}

function renderTransitive(data) {
    const playersBody = $('#transitivePlayersBody').empty();
    const ipsBody = $('#transitiveIpsBody').empty();
    const players = data['transitive_players'] || [];
    const ips = data['transitive_ips'] || [];

    for (const ply of players) {
        playersBody.append($('<tr>').append(
            playerCell(ply),
            $('<td>').text(ply['distance']),
            $('<td>').text(ply['via'] || ''),
            $('<td>').text(formatTime(ply['last_seen']))
        ));
    }

    for (const ip of ips) {
        ipsBody.append($('<tr>').append(
            ipCell(ip),
            $('<td>').text(ip['distance']),
            $('<td>').append(ip.hasOwnProperty('via')
                ? $('<a>').attr('href', '/ips/?gs_id=' + encodeURIComponent(ip['via'])).text(ip['via'])
                : ''),
            $('<td>').text(formatTime(ip['last_seen']))
        ));
    }

    if (players.length === 0)
        playersBody.append(emptyRow(4, 'No transitively linked accounts.'));

    if (ips.length === 0)
        ipsBody.append(emptyRow(4, 'No transitively linked IP addresses.'));

    $('#transitivePlayerCount').text(players.length);
    $('#transitiveIpCount').text(ips.length);
    $('#transitiveTruncated').toggleClass('is-hidden', !data['truncated']);
    $('#transitiveResults').removeClass('is-hidden');
}

function renderTarget(data) {
    const isPlayer = data['target_type'] === 'player';

    $('#lookupTargetText').text((isPlayer ? 'Steam ID ' : 'IP address ') + data['target']);
    $('#lookupTargetVpn').toggleClass('is-hidden', isPlayer || data['target_vpn'] === undefined
        || data['target_vpn'] === VPN_STATE.NO);
    $('#lookupTargetInfractions').attr('href', '/infractions/?' + targetQuery(currentTarget));
    $('#sprayOpen').toggleClass('is-hidden', !(isPlayer && canSpray()));
    $('#lookupTarget').removeClass('is-hidden');
}

function selectedDepth() {
    return parseInt($('#depthSelector').val());
}

// Direct and transitive links come back in one request, so both are rendered together
async function doLookup(target) {
    setLoading();

    try {
        const data = await fetchLookup(target, selectedDepth());

        // Use the normalized ID from here on
        if (data['target_type'] === 'player')
            currentTarget = {'gs_service': target['gs_service'], 'gs_id': data['target']};
        else
            currentTarget = {'ip': data['target']};

        window.history.replaceState(null, '', '/ips/?' + targetQuery(currentTarget));

        renderTarget(data);
        renderDirect(data);
        renderTransitive(data);
        $('#transitiveSection').removeClass('is-hidden');
    } catch (e) {
        showError(e.message);
    } finally {
        unsetLoading();
    }
}

// Re-run the current lookup when the number of hops changes
async function reloadLookup() {
    if (currentTarget === null)
        return;

    setLoading();

    try {
        const data = await fetchLookup(currentTarget, selectedDepth());
        renderDirect(data);
        renderTransitive(data);
    } catch (e) {
        showError(e.message);
    } finally {
        unsetLoading();
    }
}

function lookupFromInput() {
    const target = parseTarget($('#lookupInput').val());

    if (target === null)
        return;

    doLookup(target).catch(logException);
}

// IP ban spray
function showSprayError(msg) {
    $('#sprayErrorMsg').text(msg);
    $('#sprayError').removeClass('is-hidden');
}

function openSprayModal() {
    $('#sprayTarget').text(currentTarget['gs_id']);
    $('#sprayReason').val('');
    $('#sprayDuration').val('');
    $('#sprayPermanent').prop('checked', false);
    $('#sprayDurationField').removeClass('is-hidden');
    $('#sprayError').addClass('is-hidden');
    $('#sprayResult').addClass('is-hidden');
    $('#sprayForm').removeClass('is-hidden');
    $('#spraySubmit').removeClass('is-hidden').prop('disabled', false);
    $('#sprayModal').addClass('is-active');
    updateScrollLock();
}

async function submitSpray() {
    const reason = $('#sprayReason').val().trim();

    if (reason === '') {
        showSprayError('You must enter a reason!');
        return;
    }

    const payload = {
        'player': {'gs_service': currentTarget['gs_service'], 'gs_id': currentTarget['gs_id']},
        'reason': reason,
        'permanent': $('#sprayPermanent').prop('checked')
    };

    if (!payload['permanent']) {
        const n = parseInt($('#sprayDuration').val());

        if (Number.isNaN(n) || n <= 0) {
            showSprayError('Duration must be a positive number!');
            return;
        }

        payload['duration'] = n * sprayMultipliers[$('#sprayUnit').val()];
    }

    $('#spraySubmit').prop('disabled', true);

    const resp = await gbRequest('POST', '/api/ips/spray', payload, true);
    const data = await resp.json().catch(() => ({}));

    if (!resp.ok) {
        $('#spraySubmit').prop('disabled', false);
        showSprayError(typeof data.detail === 'string' ? data.detail : defaultAPIError);
        return;
    }

    const banned = $('#sprayBanned').empty();
    const skipped = $('#spraySkipped').empty();

    for (const ip of data['banned'] || [])
        banned.append($('<li>').text(ip));

    for (const skip of data['skipped'] || [])
        skipped.append($('<li>').text(skip['ip'] + ': ' + skip['reason']));

    if (banned.children().length === 0)
        banned.append($('<li>').text('None'));

    if (skipped.children().length === 0)
        skipped.append($('<li>').text('None'));

    $('#sprayError').addClass('is-hidden');
    $('#sprayForm').addClass('is-hidden');
    $('#spraySubmit').addClass('is-hidden');
    $('#sprayResult').removeClass('is-hidden');

    // Refresh the banned tags
    if (currentTarget !== null) {
        const data = await fetchLookup(currentTarget, selectedDepth());
        renderDirect(data);
        renderTransitive(data);
    }
}

$(document).ready(function () {
    $('#lookupSubmit').click(lookupFromInput);
    $('#lookupInput').on('keydown', function (e) {
        if (e.key === 'Enter')
            lookupFromInput();
    });
    $('#depthSelector').change(function () {
        reloadLookup().catch(logException);
    });

    $('#sprayOpen').click(openSprayModal);
    $('#spraySubmit').click(function () {
        submitSpray().catch(logException);
    });
    $('.sprayDismiss').click(closeModals);
    $('#sprayPermanent').change(function () {
        $('#sprayDurationField').toggleClass('is-hidden', $(this).prop('checked'));
    });

    const urlParams = new URLSearchParams(window.location.search);
    let target = null;

    if (urlParams.has('ip')) {
        target = {'ip': urlParams.get('ip')};
        $('#lookupInput').val(target['ip']);
    } else if (urlParams.has('gs_id')) {
        target = {'gs_service': urlParams.get('gs_service') || 'steam', 'gs_id': urlParams.get('gs_id')};
        $('#lookupInput').val(target['gs_id']);
    }

    if (target !== null)
        doLookup(target).catch(logException);
});
