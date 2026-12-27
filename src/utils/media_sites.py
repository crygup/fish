"""Shared media routes. Only explicit post pages are handed to extractors."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

# A site key is also its statistics label. Match a single public item, not
# feeds, profile pages, folders, broadcasts, or arbitrary embed URLs.
_ROUTES = {
    "youtube": (
        "youtube.com www.youtube.com m.youtube.com music.youtube.com",
        r"/(?:watch\?(?:[^#]*&)?v=[\w-]{11}|(?:clip|shorts|embed)/[\w-]+)",
    ),
    "instagram": (
        "instagram.com www.instagram.com kkinstagram.com www.kkinstagram.com",
        r"/(?:(?:p|tv|reels?)/[\w-]{5,}|share/(?:reels?/|p/)?[\w-]{5,64}/?(?:\?|$))",
    ),
    "twitter": (
        "twitter.com www.twitter.com mobile.twitter.com x.com www.x.com fxtwitter.com www.fxtwitter.com vxtwitter.com www.vxtwitter.com fixupx.com www.fixupx.com girlcockx.com www.girlcockx.com",
        r"/(?:[\w-]+|i/web)/status(?:es)?/\d+",
    ),
    "tiktok": (
        "tiktok.com www.tiktok.com m.tiktok.com kktiktok.com www.kktiktok.com",
        r"/(?:@[^/]+/(?:video|photo)/\d+|t/[\w-]+|v/\d+|share/video/\d+)",
    ),
    "soundcloud": (
        "soundcloud.com www.soundcloud.com m.soundcloud.com",
        r"/[\w-]+/(?!sets/|tracks/?$|likes/?$)[\w-]+",
    ),
    "twitch": (
        "twitch.tv www.twitch.tv m.twitch.tv",
        r"/(?:(?:\w+/)?clip/[\w-]+|videos/\d+)",
    ),
    "reddit": (
        "reddit.com www.reddit.com old.reddit.com new.reddit.com np.reddit.com sh.reddit.com nm.reddit.com redditmedia.com www.redditmedia.com",
        r"/(?:(?:r|user)/[^/]+/(?:comments|s)/|comments/|gallery/|media\?url=)",
    ),
    "threads": (
        "threads.net www.threads.net threads.com www.threads.com",
        r"/(?:@[^/]+/post/|t/|share/|post/)[\w-]+",
    ),
    "facebook": (
        "facebook.com www.facebook.com m.facebook.com web.facebook.com",
        r"/(?:watch(?:/|\?)|(?:reel|reels|share|videos|story.php|permalink.php|photo.php|photo|groups|shorts)(?:/|\?)|[^/]+/(?:videos|posts|reels)/)",
    ),
    "bluesky": ("bsky.app www.bsky.app", r"/profile/[^/]+/post/[\w-]+"),
    "newgrounds": (
        "newgrounds.com www.newgrounds.com",
        r"/(?:(?:portal/view|audio/listen)/\d+|art/view/[^/]+/[^/?]+)",
    ),
    "pixiv": (
        "pixiv.net www.pixiv.net",
        r"/(?:\w{2}/)?(?:artworks/\d+|member_illust\.php\?|novel/show\.php\?)",
    ),
    "tumblr": ("tumblr.com www.tumblr.com", r"/(?:blog/view/)?[^/]+/\d+"),
    "pinterest": ("pinterest.com www.pinterest.com", r"/pin/[^/?]+"),
    "tenor": ("tenor.com www.tenor.com tenor.co", r"/(?:view/|[\w-]+$)"),
    "klipy": ("klipy.com www.klipy.com", r"/gifs/[\w-]+"),
    "medal": ("medal.tv www.medal.tv", r"/(?:games/[^/]+/)?clips?/[\w-]+"),
    "streamable": ("streamable.com www.streamable.com", r"/(?:[es]/)?\w+"),
    "kick": (
        "kick.com www.kick.com",
        r"/[\w-]+(?:(?:/clips/|/?\?(?:[^#]+&)?clip=)clip_[\w-]+|/videos/[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})(?:[?&/]|$)",
    ),
    "imgur": ("imgur.com www.imgur.com", r"/(?:(?:a|gallery)/)?[\w-]+/?(?:\?|$)"),
    "giphy": ("giphy.com www.giphy.com", r"/(?:gifs|stickers|embed|clips)/[\w-]+"),
    "bilibili": (
        "bilibili.com www.bilibili.com m.bilibili.com bilibili.tv www.bilibili.tv",
        r"/(?:\w{2}/)?(?:video/[\w-]+|bangumi/play/(?:ep|ss)\d+|audio/au\d+)",
    ),
    "vimeo": (
        "vimeo.com www.vimeo.com player.vimeo.com",
        r"/(?:video/|channels/[^/]+/|groups/[^/]+/videos/)?\d+",
    ),
    "dailymotion": (
        "dailymotion.com www.dailymotion.com geo.dailymotion.com touch.dailymotion.com",
        r"/(?:(?:embed/|crawler/|swf/)?video/|player(?:/\w+)?\.html\?video=)\w+",
    ),
    "snapchat": ("snapchat.com www.snapchat.com", r"/spotlight/[\w-]+"),
    "9gag": ("9gag.com www.9gag.com", r"/gag/[\w-]+"),
    "xboxclips": (
        "xboxclips.com www.xboxclips.com gameclips.io www.gameclips.io",
        r"/(?:[^/]+/[\da-f-]{36}|video\.php\?)",
    ),
    "steam": (
        "store.steampowered.com steamcommunity.com www.steamcommunity.com",
        r"/(?:(?:agecheck/)?app/\d+|sharedfiles/filedetails(?:/?\?(?:[^#]+&)?id=|/)\d+)",
    ),
    "outplayed": ("outplayed.tv www.outplayed.tv", r"/(?:media|video)/[\w-]+"),
    "gyazo": ("gyazo.com www.gyazo.com", r"/[a-f0-9]{32}"),
    "streamja": ("streamja.com www.streamja.com", r"/(?:embed/)?[\w-]+"),
    "clippy": ("clippy.gg www.clippy.gg", r"/(?:c|clip)/[\w-]+"),
    "niconico": (
        "nicovideo.jp www.nicovideo.jp sp.nicovideo.jp embed.nicovideo.jp",
        r"/(?:watch|shorts)/(?:[a-z]{2})?\d+",
    ),
    "coub": ("coub.com www.coub.com", r"/(?:view|embed|coubs)/[\w-]+"),
    "deviantart": (
        "deviantart.com www.deviantart.com",
        r"/(?:[\w-]+/art/[\w-]+|deviation/\d+)",
    ),
    "flickr": ("flickr.com www.flickr.com", r"/photos/[^/]+/\d+"),
    "weibo": (
        "weibo.com www.weibo.com m.weibo.cn weibo.cn tv.weibo.com video.weibo.com",
        r"/(?:(?:\d+|detail|status|tv/show|show)/[\w:-]+|show/?\?(?:[^#]+&)?fid=\d+:[\da-f]+)",
    ),
    "douyin": (
        "www.douyin.com douyin.com iesdouyin.com www.iesdouyin.com",
        r"/(?:share/)?(?:video|note)/\d+",
    ),
    "xiaohongshu": (
        "xiaohongshu.com www.xiaohongshu.com",
        r"/(?:explore|discovery/item)/[\w-]+",
    ),
    "danbooru": ("danbooru.donmai.us safebooru.donmai.us", r"/posts/\d+"),
    "safebooru": (
        "safebooru.org www.safebooru.org",
        r"/index\.php\?(?=[^#]*\bid=\d+)(?=[^#]*\bs=view)",
    ),
    "bandcamp": ("bandcamp.com", r"/track/[\w-]+"),
    "vocaroo": ("vocaroo.com www.vocaroo.com voca.ro", r"/(?:embed/)?\w+"),
    "clyp": ("clyp.it www.clyp.it", r"/\w+"),
    "audiomack": (
        "audiomack.com www.audiomack.com",
        r"/(?:[^/]+/song|song/[^/]+)/[\w-]+",
    ),
    "mixcloud": ("mixcloud.com www.mixcloud.com beta.mixcloud.com", r"/[^/]+/[\w-]+"),
    "jamendo": (
        "jamendo.com www.jamendo.com licensing.jamendo.com",
        r"/(?:\w{2}/)?track/\d+",
    ),
    "archive": ("archive.org www.archive.org", r"/(?:details|embed|download)/[^/?]+"),
    "rumble": ("rumble.com www.rumble.com", r"/(?:v(?!ideos)[\w.-]{5,}|embed/[\w-]+)"),
    "odysee": (
        "odysee.com www.odysee.com",
        r"/(?:\$/(?:download|embed)/)?(?:@[^/]+/)?[^@/?]+(?:[:/][\da-f]{1,40})(?:[/?]|$)",
    ),
    "loom": ("loom.com www.loom.com", r"/(?:share|embed)/[\da-f]{32}"),
    "google_drive": (
        "drive.google.com docs.google.com drive.usercontent.google.com",
        r"/(?:file/(?:u/\d+/)?d/[\w-]+|(?:open|uc|download)\?(?:[^#]*&)?id=[\w-]+)",
    ),
    "dropbox": (
        "dropbox.com www.dropbox.com dl.dropboxusercontent.com",
        r"/(?:s/|scl/fi/)[^/]+/[^/]+",
    ),
    "onedrive": (
        "onedrive.live.com",
        r"/(?:\?|download\?|redir\?|embed\?|personal/|:[a-z]:/)",
    ),
}

# These forms already have a dedicated extractor; other short links must
# resolve to another supported URL before an extractor may see them.
_SHORT_FORMS = {
    "youtu.be": "youtube",
    "clips.twitch.tv": "twitch",
    "redd.it": "reddit",
    "v.redd.it": "reddit",
    "on.soundcloud.com": "soundcloud",
    "fb.watch": "facebook",
    "vm.tiktok.com": "tiktok",
    "vt.tiktok.com": "tiktok",
    "vk.tiktok.com": "tiktok",
    "pin.it": "pinterest",
    "dai.ly": "dailymotion",
}
SHORTENERS = frozenset(
    {
        "t.co",
        "bit.ly",
        "tinyurl.com",
        "www.tinyurl.com",
        "is.gd",
        "ow.ly",
        "buff.ly",
        "rebrand.ly",
        "shorturl.at",
        "www.shorturl.at",
        "b23.tv",
        "bili2233.cn",
        "flic.kr",
        "xhslink.com",
        "www.xhslink.com",
        "gph.is",
        "fav.me",
        "medal.gg",
        "lnk.to",
        "v.douyin.com",
        "1drv.ms",
        "surl.li",
        "nico.ms",
    }
)
DIRECT_SITES = {
    "media.tenor.com": "tenor",
    "media1.tenor.com": "tenor",
    "c.tenor.com": "tenor",
    "static.klipy.com": "klipy",
    "i.imgur.com": "imgur",
    "i.gyazo.com": "gyazo",
    "files.catbox.moe": "catbox",
    "litter.catbox.moe": "litterbox",
    "i.redd.it": "reddit",
    "preview.redd.it": "reddit",
    "external-preview.redd.it": "reddit",
    **{f"media{n}.giphy.com": "giphy" for n in ("", "0", "1", "2", "3", "4", "5")},
}
DIRECT_MEDIA_HOSTS = frozenset(DIRECT_SITES)
DISCORD_MEDIA_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
AUDIO_SITES = frozenset(
    {"soundcloud", "bandcamp", "vocaroo", "clyp", "audiomack", "mixcloud", "jamendo"}
)
AUDIO_SUFFIXES = frozenset(
    {".mp3", ".ogg", ".opus", ".wav", ".m4a", ".aac", ".flac", ".oga"}
)
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".avif"})
VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"})
MEDIA_SUFFIXES = AUDIO_SUFFIXES | IMAGE_SUFFIXES | VIDEO_SUFFIXES | {".gif"}


def build_routes(
    routes: dict[str, tuple[str, str]],
) -> tuple[dict[str, re.Pattern[str]], dict[str, str]]:
    patterns = {
        name: re.compile(pattern, re.I | re.ASCII)
        for name, (_, pattern) in routes.items()
    }
    hosts = {
        host: site for site, (names, _) in routes.items() for host in names.split()
    }
    return patterns, hosts | _SHORT_FORMS | DIRECT_SITES


_PAGE_PATTERNS, _BY_HOST = build_routes(_ROUTES)
_PEERTUBE = re.compile(
    r"/(?:w|videos/(?:watch|embed))/(?:[A-Za-z0-9]{22}|[a-fA-F0-9-]{36})/?$"
)
# Services where a file-looking path is still an HTML share page.
SHARE_SITES = frozenset({"dropbox", "google_drive", "onedrive"})


def site_for_host(host: str) -> str | None:
    if host in _BY_HOST:
        return _BY_HOST[host]
    if host.count(".") == 2:
        if host.endswith(".tumblr.com"):
            return "tumblr"
        if host.endswith(".bandcamp.com"):
            return "bandcamp"
    return None


def page_hosts(host: str) -> frozenset[str]:
    site = site_for_host(host)
    return frozenset(
        {host} | {key for key, value in _BY_HOST.items() if site and site == value}
    )


def media_site(url: str) -> str | None:
    """Recognize the original URL, never a site embedded inside an unrelated query."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (
            not host
            or parts.username is not None
            or parts.scheme not in {"https", "http"}
            or parts.port not in (None, 443 if parts.scheme == "https" else 80)
            or "\\" in parts.netloc
        ):
            return None
    except (ValueError, TypeError):
        return None
    if host in DISCORD_MEDIA_HOSTS or host.endswith(".discordapp.net"):
        return None
    path = parts.path
    site = site_for_host(host)
    if host in SHORTENERS and path.strip("/"):
        return "short"
    if host == "clips.twitch.tv" and re.fullmatch(r"/[\w-]+/[\w-]+/?", path):
        return "twitch"
    if host in _SHORT_FORMS and re.fullmatch(r"/[\w-]+/?", path):
        return site
    if (
        site
        and site in _PAGE_PATTERNS
        and _PAGE_PATTERNS[site].match(
            path + ("?" + parts.query if parts.query else "")
        )
    ):
        return site
    if site == "tumblr" and re.match(r"/(?:post|video)/\d+", path):
        return site
    if host in DIRECT_SITES and path.strip("/"):
        return site
    if parts.scheme == "https" and PurePosixPath(path).suffix.lower() in MEDIA_SUFFIXES:
        return site or "direct"
    if parts.scheme == "https" and _PEERTUBE.fullmatch(path):
        return "peertube"
    return None


def is_direct_media(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if site_for_host(host) in SHARE_SITES or host in SHORTENERS:
        return False
    return (
        host in DIRECT_SITES
        or PurePosixPath(parts.path).suffix.lower() in MEDIA_SUFFIXES
    )


def is_audio_source(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        media_site(url) in AUDIO_SITES
        or PurePosixPath(parts.path).suffix.lower() in AUDIO_SUFFIXES
        or parts.path.startswith(("/audio/listen/", "/audio/au"))
    )


def is_downloadable_media_page(url: str) -> bool:
    """True for resolved post pages; raw files have their own bounded HTTP path."""
    return bool(media_site(url)) and not is_direct_media(url)
