const PERMISSION = Object.freeze({
    LOGIN: 1 << 0, // Login to the website
    COMMENT: 1 << 1,
    VIEW_IP_ADDR: 1 << 2,
    CREATE_INFRACTION: 1 << 3,
    VIEW_CHAT_LOGS: 1 << 4,
    EDIT_ALL_INFRACTIONS: 1 << 5,
    ATTACH_FILE: 1 << 6,
    WEB_MODERATOR: 1 << 7, // Can edit or delete comments/files on infractions
    MANAGE_SERVERS: 1 << 8,
    MANAGE_VPNS: 1 << 9,
    PURGE_INFRACTIONS: 1 << 10,
    VIEW_AUDIT_LOGS: 1 << 11,
    MANAGE_GROUPS_AND_ADMINS: 1 << 12,
    MANAGE_API_KEYS: 1 << 13,
    BLOCK_ITEMS: 1 << 14, // Add item blocks to infractions
    BLOCK_VOICE: 1 << 15,  // Add voice blocks to infractions
    BLOCK_CHAT: 1 << 16,  // Add chat blocks to infractions
    BAN: 1 << 17,  // Add bans to infractions
    ADMIN_CHAT_BLOCK: 1 << 18,  // Block admin chat
    CALL_ADMIN_BLOCK: 1 << 19,  // Block call admin usage
    SCOPE_GLOBAL: 1 << 21,  // Admins can use GLOBAL infractions
    VPN_CHECK_SKIP: 1 << 22,  // Users with this permission are immune to VPN kicks
    IMMUNE: 1 << 24,  // Immune from infractions
    SKIP_IMMUNITY: 1 << 25,  // Overrides immunity
    RPC_KICK: 1 << 26,
    ASSIGN_TO_SERVER: 1 << 27,  // Assign an infraction to a specific server
    MANAGE_MAP_ICONS: 1 << 28,  // Upload and delete map icons
    VIEW_IP_LINKS: 1 << 29  // View player <-> IP links
});

const INFRACTION = Object.freeze({
    SYSTEM: 1 << 0, // Created by SYSTEM
    GLOBAL: 1 << 1, // The ban applies to all servers except those ignoring globals
    PERMANENT: 1 << 3, // The ban does not expire
    VPN: 1 << 4, // The infraction's IP is likely a VPN (computed from the IP's VPN state, never stored)
    WEB: 1 << 5, // The infraction was created via the web panel (thus has no server associated with it)
    REMOVED: 1 << 6, // The ban was removed by an admin. It still appears, but is not active
    VOICE_BLOCK: 1 << 7, // The player may not speak in game
    CHAT_BLOCK: 1 << 8, // The player may not type in game
    BAN: 1 << 9, // The player may not join the server
    ADMIN_CHAT_BLOCK: 1 << 10, // The player may not use admin chat
    CALL_ADMIN_BAN: 1 << 11, // The player may not call an admin (using !calladmin)
    SESSION: 1 << 12,
    PLAYTIME_DURATION: 1 << 13, // Only reduces duration when player is online. Invalid for bans and web infractions
    ITEM_BLOCK: 1 << 14, // The player may not use map spawned items
});

const searchParams = [
    'created',
    'created_comparison_mode',
    'expires',
    'expires_comparison_mode',
    'time_left',
    'time_left_comparison_mode',
    'duration',
    'duration_comparison_mode',

    'gs_service',
    'gs_id',
    'gs_name',
    'ip',
    'admin_id',
    'server',
    'reason',
    'ureason',

    'search',
    'admin',
    'is_expired',
    'is_active',

    'is_system',
    'is_global',
    'is_permanent',
    'is_vpn',
    'is_web',
    'is_removed',
    'is_voice',
    'is_text',
    'is_ban',
    'is_admin_chat',
    'is_call_admin',
    'is_item',
    'is_session',
    'is_playtime_duration'
];

/* eslint-disable-next-line max-len */
const defaultError = 'An error occurred while loading this page. Try again in a few minutes or contact the host if the problem persists.';
const defaultAPIError = 'Received not OK response from the API.';

// Request helper function

async function gbRequest(method='GET', url='', data={}, send_token=false) {
    let q = {
        method: method,
        mode: 'cors',
        cache: 'no-cache',
        credentials: 'same-origin',
        headers: {
            'Content-Type': 'application/json'
        },
        redirect: 'follow'
    };

    if (data != null && (method !== 'GET' && method !== 'HEAD')) {
        q.body = JSON.stringify(data);
    }

    if (send_token) {
        q['headers']['X-CSRF-TOKEN'] = getMeta('csrf_token');
    }

    return await fetch(url, q);
}

$(document).ready(function () {
    // Toggle the burger for mobile mode
    const navbarMenu = $('.navbar-menu');

    $('.navbar-burger').on('click', function () {
        setNavbarMenuOpen(!navbarMenu.hasClass('is-active'));
    }).on('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            setNavbarMenuOpen(!navbarMenu.hasClass('is-active'));
        }
    });

    $('.navbar-backdrop, .navbar-drawer-close').on('click', function () {
        setNavbarMenuOpen(false);
    });

    $(document).on('keydown', function (e) {
        if (e.key === 'Escape' && navbarMenu.hasClass('is-active'))
            setNavbarMenuOpen(false);
    });

    const closeNavbarMenuIfOpen = function () {
        if (navbarMenu.hasClass('is-active'))
            setNavbarMenuOpen(false);
    };
    const desktopQuery = window.matchMedia('(min-width: 1024px)');
    const onDesktopChange = function (e) {
        if (e.matches)
            closeNavbarMenuIfOpen();
    };

    if (typeof desktopQuery.addEventListener === 'function')
        desktopQuery.addEventListener('change', onDesktopChange);
    else
        desktopQuery.addListener(onDesktopChange);

    $(window).on('pageshow', closeNavbarMenuIfOpen);

    setupNavbarDrawerSwipe();

    // Switch between light and dark mode
    $('#dark-mode-toggle').click(function () {
        themeTarget = !themeTarget;
        switchThemeAnimated(this);
        saveTheme(this);
    });

    $('.modal-close').click(function () {
        closeModals();
    });

    $('.modal-background').click(function () {
        if (this.hasAttribute('no-click')) {
            return;
        }
        closeModals();
    });

    setupFormSheetDrag();
});

function setNavbarMenuOpen(open) {
    const menu = $('.navbar-menu');
    const burger = $('.navbar-burger');
    const wasOpen = menu.hasClass('is-active');

    burger.toggleClass('is-active', open).attr('aria-expanded', open);
    menu.toggleClass('is-active', open);
    updateScrollLock();

    if (open && !wasOpen)
        $('.navbar-drawer-close').trigger('focus');
    else if (!open && wasOpen && $.contains(menu[0], document.activeElement))
        burger.trigger('focus');
}

function setupNavbarDrawerSwipe() {
    const drawer = $('.navbar-menu');
    let startX = null;
    let startY = 0;
    let dx = 0;
    let dragging = false;

    drawer.on('touchstart', function (e) {
        if (!drawer.hasClass('is-active') || e.originalEvent.touches.length > 1 || $(e.target).is('input')) {
            return;
        }

        startX = e.originalEvent.touches[0].clientX;
        startY = e.originalEvent.touches[0].clientY;
        dx = 0;
        dragging = false;
    });

    drawer.on('touchmove', function (e) {
        if (startX === null) {
            return;
        }

        const touch = e.originalEvent.touches[0];
        const dy = Math.abs(touch.clientY - startY);
        dx = touch.clientX - startX;

        if (!dragging) {
            if (Math.abs(dx) < 8 && dy < 8) {
                return;
            }

            if (dx <= 0 || dy > Math.abs(dx)) {
                startX = null;
                return;
            }

            dragging = true;
            drawer.css('transition', 'none');
        }

        e.preventDefault();
        drawer.css('transform', 'translateX(' + Math.max(0, dx) + 'px)');
    });

    drawer.on('touchend touchcancel', function (e) {
        if (startX === null) {
            return;
        }

        startX = null;

        if (!dragging) {
            return;
        }

        drawer.css({transition: '', transform: ''});

        if (e.type === 'touchend' && dx > 80) {
            setNavbarMenuOpen(false);
        }
    });
}

const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

function animateLayoutChange(containers, change) {
    if (reducedMotion.matches) {
        change();
        return;
    }

    const items = $(containers).children().toArray().map(el => ({
        el,
        before: el.getBoundingClientRect(),
        wasHidden: el.classList.contains('is-hidden'),
    }));

    change();

    const parentRects = new Map();
    for (const item of items) {
        item.hidden = item.el.classList.contains('is-hidden');
        if (item.hidden) {
            const parent = item.el.parentElement;
            if (!parentRects.has(parent))
                parentRects.set(parent, parent.getBoundingClientRect());
        } else {
            item.after = item.el.getBoundingClientRect();
        }
    }

    const timing = {duration: 180, easing: 'ease-out'};

    for (const {el, before, wasHidden, hidden, after} of items) {
        if (hidden && !wasHidden) {
            const parentRect = parentRects.get(el.parentElement);
            const ghost = el.cloneNode(true);

            ghost.querySelectorAll('input').forEach(i => i.remove());
            ghost.removeAttribute('id');
            ghost.classList.remove('is-hidden', 'restriction-button');
            ghost.setAttribute('aria-hidden', 'true');
            Object.assign(ghost.style, {
                position: 'absolute',
                left: (before.left - parentRect.left) + 'px',
                top: (before.top - parentRect.top) + 'px',
                width: before.width + 'px',
                height: before.height + 'px',
                margin: '0',
                pointerEvents: 'none',
            });
            el.parentElement.appendChild(ghost);

            const fade = ghost.animate(
                [{opacity: 1, transform: 'none'}, {opacity: 0, transform: 'scale(0.9)'}],
                timing
            );
            fade.onfinish = fade.oncancel = () => ghost.remove();
        } else if (!hidden && wasHidden) {
            el.animate([{opacity: 0, transform: 'scale(0.9)'}, {opacity: 1, transform: 'none'}], timing);
        } else if (!hidden) {
            const dx = before.left - after.left;
            const dy = before.top - after.top;

            if (dx || dy)
                el.animate([{transform: `translate(${dx}px, ${dy}px)`}, {transform: 'none'}], timing);
        }
    }
}

function setupFormSheetDrag() {
    const sheets = $('.form-sheet');
    if (!sheets.length)
        return;

    const isPhone = window.matchMedia('(max-width: 600px)');

    sheets.each(function () {
        const card = $(this).find('.modal-card');
        const head = $(this).find('.modal-card-head');
        let startY = null;
        let dy = 0;

        function endDrag() {
            startY = null;
            card.css({transition: '', transform: ''});
        }

        head.on('touchstart', function (e) {
            if (!isPhone.matches || e.originalEvent.touches.length > 1 || $(e.target).is('button')) {
                return;
            }

            startY = e.originalEvent.touches[0].clientY;
            dy = 0;
            card.css('transition', 'none');
        });

        head.on('touchmove', function (e) {
            if (startY === null) {
                return;
            }

            if (e.originalEvent.touches.length > 1) {
                dy = 0;
                endDrag();
                return;
            }

            dy = Math.max(0, e.originalEvent.touches[0].clientY - startY);
            e.preventDefault();
            card.css('transform', 'translateY(' + dy + 'px)');
        });

        head.on('touchend touchcancel', function () {
            if (startY === null) {
                return;
            }

            endDrag();

            if (dy > 100) {
                head.find('.delete').click();
            }
        });
    });
}

let themeTarget = isOppositeTheme();
let themeSaved = themeTarget;
let themeSaving = false;

function isOppositeTheme() {
    return document.documentElement.classList.contains('theme-opposite');
}

function isDarkTheme() {
    return window.matchMedia('(prefers-color-scheme: dark)').matches !== isOppositeTheme();
}

function setOppositeTheme(opposite) {
    document.documentElement.classList.toggle('theme-opposite', opposite);
    $('#dark-mode-toggle').attr('data-modeset', opposite ? 'opposite' : '');
    $(document).trigger('gb:themechange');
}

async function saveTheme(toggle) {
    if (themeSaving)
        return;

    themeSaving = true;
    try {
        while (themeSaved !== themeTarget) {
            const opposite = themeTarget;
            const resp = await gbRequest('GET', '/toggle_theme?opposite=' + opposite);
            if (!resp.ok)
                throw new Error(defaultAPIError);
            themeSaved = opposite;
        }
    } catch (e) {
        themeTarget = themeSaved;
        switchThemeAnimated(toggle);
        logException(e);
    } finally {
        themeSaving = false;
    }
}

function switchThemeAnimated(toggle) {
    const apply = () => setOppositeTheme(themeTarget);

    if (reducedMotion.matches) {
        apply();
        return;
    }

    $(toggle).removeClass('is-switching');
    void toggle.offsetWidth;
    $(toggle).addClass('is-switching');
    clearTimeout(toggle.switchingTimer);
    toggle.switchingTimer = setTimeout(() => $(toggle).removeClass('is-switching'), 400);

    if (typeof document.startViewTransition === 'function') {
        document.startViewTransition(apply);
        return;
    }

    const root = document.documentElement;
    root.classList.add('theme-transition');
    apply();
    clearTimeout(toggle.fadeTimer);
    toggle.fadeTimer = setTimeout(() => root.classList.remove('theme-transition'), 350);
}

function closeModals() {
    $('.modal').removeClass('is-active');
    updateScrollLock();
}

// Keep the page scroll locked while the mobile navbar drawer or any modal is open
function updateScrollLock() {
    const locked = $('.navbar-menu.is-active').length > 0 || $('.modal.is-active').length > 0;
    $('#htmlRoot').toggleClass('is-clipped', locked);
}

// Utility function to get a meta attribute
function getMeta(metaName) {
    const metas = document.getElementsByTagName('meta');

    for (let i = 0; i < metas.length; i++) {
        if (metas[i].getAttribute('name') === metaName) {
            return metas[i].getAttribute('content');
        }
    }

    return '';
}

function showError(error_message=defaultError) {
    closeModals();

    // Setup and show the error modal
    $('#errorMessage').text(error_message);
    $('#errorModal').addClass('is-active');

    $('#htmlRoot').addClass('is-clipped');
}

function getProfileUrl(ply) {
    switch (ply['gs_service']) {
    case 'steam': return '//steamcommunity.com/profiles/' + ply['gs_id'];
    default: return null;
    }
}

// Small icon button that copies text to the clipboard, briefly showing a check mark on success
function createCopyButton(text) {
    return $('<a class="fas fa-copy copy-btn text-primary" title="Copy to clipboard"></a>').click(function (e) {
        e.preventDefault();
        const btn = $(this);
        navigator.clipboard.writeText(text).then(function () {
            btn.removeClass('fa-copy').addClass('fa-check');
            setTimeout(function () {
                btn.removeClass('fa-check').addClass('fa-copy');
            }, 1500);
        }).catch(logException);
    });
}

// The API omits the address of password protected servers for viewers who can't see them
function serverAddress(server, with_port = true) {
    if (!server.hasOwnProperty('ip')) {
        return 'Password Protected';
    }

    if (with_port && server.hasOwnProperty('game_port')) {
        return `${server['ip']}:${server['game_port']}`;
    }

    return server['ip'];
}

function openLinkInNewTab(url) {
    window.open(url, '_blank');
}

// Cache admin data to speed up loading and reduce load on the server
let admin_cache = new Map();

async function get_admin(admin_id) {
    if (admin_cache.has(admin_id)) {
        return admin_cache.get(admin_id);
    }

    let resp = await gbRequest('GET', '/api/gs/admininfo?ips_id=' + admin_id, null);

    if (!resp.ok) {
        throw 'Received Not-OK from API';
    }

    let data = await resp.json();

    admin_cache.set(admin_id, data);

    return data;
}

function insertParam(key, value) {
    let url = new URL(document.URL);

    let sp = url.searchParams;

    sp.set(key, value);

    document.location.search = sp.toString();
}

async function uploadAttachment(infraction, filename, fi, notPublic=false) {
    let hdrs = {'Content-Type': 'application/octet-stream', 'X-CSRF-TOKEN': getMeta('csrf_token')};

    if (notPublic) {
        hdrs['X-Set-Private'] = 'true';
    }

    let resp = await fetch('/api/infractions/' + infraction + '/attachment/' + filename, {
        method: 'POST',
        headers: hdrs,
        body: fi,
        mode: 'cors',
        cache: 'no-cache',
        credentials: 'same-origin',
        redirect: 'follow'
    });

    if (!resp.ok) {
        const errorData = await resp.json();
        throw new Error(errorData.detail || defaultAPIError);
    }

    return resp;
}

document.addEventListener('load', function () {
    $('.set-default-on-error').on('error', function () {
        this.setAttribute('src', '/static/images/fallback_av.png');
        this.classList.remove('set-default-on-error');
    });
});

function logException(e) {
    console.log(e);
    showError(e);
}

// Four dot-separated octets 0-255, no leading zeros (matches Python's ipaddress.IPv4Address)
const ipv4Regex = /^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;

function isValidIPv4(ip) {
    return ipv4Regex.test(ip);
}
