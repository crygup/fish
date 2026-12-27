"""Examples and fallback descriptions for the public command directory."""

from __future__ import annotations

import re
from typing import Any

_USER = "@gup"
_USER_ID = "766953372309127168"
_BOT = "@fishie#7732"
_SERVER = "123456789012345678"
_TEXT = "did you know rawr means i love you in dinosaur"
_SONG = "bladee - Be Nice 2 Me"
_ALBUM = "bladee - 333"
_IMAGE = "https://example.com/image.png"
_VIDEO = "https://example.com/clip.mp4"
_AUDIO = "https://example.com/song.mp3"
_YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

# Only fill gaps in the bot's help. Avoid replacing descriptions that explain
# what a particular command does with a value, especially defaults and bounds.
_FIELDS = {
    "user": (_USER, "A Discord user mention, username or ID."),
    "member": (_USER, "A member of this server, by mention, name or ID."),
    "channel": ("#general", "The channel name, mention or ID."),
    "role": ("@Members", "The server role name, mention or ID."),
    "guild": (_SERVER, "Server name or ID."),
    "server": (_SERVER, "The server whose data to restore."),
    "target": (_USER, "A member of this server."),
    "emoji": ("🐟", "A Unicode or custom Discord emoji."),
    "emojis": (":fishie:", "One or more custom emojis separated by spaces."),
    "id": ("67", "The saved record ID, not your Discord user ID."),
    "number": ("22", "Burger number. Leave blank for a random burger."),
    "amount": ("67", "Number of Coins to wager."),
    "reason": ("Spamming", "Reason to record in the audit log."),
    "text": ("hello world", "The text to send."),
    "words": ("i love portal 2", "The text to transform."),
    "word": ("dinosaur", "Word or phrase to look up."),
    "description": (_TEXT, "Profile bio. Leave blank to clear it."),
    "badge_order": ("fish fox", "Badge names, emojis or IDs in display order."),
    "color": ("purple", "A preset color name or custom color."),
    "value": ("#6767ff", "Hex or RGB value for your custom color."),
    "title": ("fishie", "The title to equip from your inventory."),
    "ring": ("singularity", "Ring ID, name or emoji."),
    "name": ("gup", "Name for the new item."),
    "new_name": ("Portal2", "The new name for this role."),
    "colour": ("#6767ff", "New role color in hex or RGB."),
    "booster": ("true", "Whether this role is for server boosters."),
    "allowed": ("false", "Allow posts from age-restricted channels."),
    "count": ("22", "Number of reactions needed to feature a post."),
    "edit": ("true", "Show controls to remove saved entries."),
    "hidden": ("true", "Include hidden reviews."),
    "arg": ("1537535633038381190", "Discord object to inspect by ID or mention."),
    "time": ("June 22", "Birth month and day, optionally followed by a year."),
    "when": ("22m", "How long the timeout should last."),
    "pet_type": ("fox", "A pet type or a custom name. Leave blank to choose from the menu."),
    "identifier": ("67", "Approved library ID or personal alias."),
    "media": (_IMAGE, "A public media URL. You can also attach a file or reply to one."),
    "url": (_IMAGE, "Direct URL of the image to use."),
    "attachment": ("image.png", "A file uploaded with the command."),
    "filters": ("images", "Filter uploads by media type or by user."),
    "artist": ("oaf1", "Artist name. Leave blank for the current artist."),
    "time_period": ("weekly", "Listening period, such as weekly, monthly or overall."),
    "character": ("Spike Spiegel", "Character name as it appears in Mudae."),
    "series": ("Cowboy Bebop", "Series name as it appears in Mudae."),
    "bundle": ("Anime", "Name of a saved Mudae bundle."),
    "command": ("download", "Command or subcommand to show help for."),
    "announcement_channel": ("#streams", "Discord channel for live notifications."),
    "channel_name": ("gup", "Twitch channel name or link."),
    "mention": ("@Members", "Role to mention, or @everyone. Leave blank to clear it."),
    "anime": ("One Piece", "Anime name or AniList link."),
    "twitch": ("gup", "The Twitch channel to update."),
    "category": ("avatars", "The type of saved history to remove."),
    "feature": ("snipe", "Server feature to manage. Leave blank for the settings menu."),
    "arguments": ("enable", "Options for the selected feature."),
    "alias": ("hi", "Alternate name for the tag."),
    "tag_name": ("hello", "The tag's current name."),
    "content": (_TEXT, "Message to send when the tag is used."),
    "new_content": ("hello world", "Text to replace the current tag content."),
    "old_name": ("hello", "Current name of the tag."),
    "tag_id": ("67", "The numeric tag ID."),
    "mode": ("queue", "Use queue to loop the queue, off to stop looping or a repeat count."),
    "volume": ("67", "Playback volume from 0 to 150. Leave blank to check it."),
    "destination": ("#welcome", "Channel to move the honeypot to."),
}

# Values for parameters whose descriptions already come from Discord.
_VALUES = {
    "badge": "fish", "hex_value": "#6767ff", "symbol": "⭐", "reward": "walk",
    "cost": "22", "video": _VIDEO, "onlyme": "true", "question": "Should I play Portal 2?",
    "difficulty": "normal", "bombs": "2", "sides": "22", "rolls": "2", "size": "3x3",
    "username": "gup", "command_name": "download", "event": "message",
    "trigger": "mass_bans", "serverid": _SERVER, "guild_id": _SERVER,
    "game": "Portal 2", "group": "Roblox", "item": "Valkyrie Helm",
    "asset_id": "1029025", "website": "https://crygup.com", "players": _USER,
    "level": "67", "service": "anime", "prefix": "gup", "action": "enable",
    "choices": "Portal 2 | Half-Life 2", "expression": "67 * 22 + 333", "source": _SERVER,
    "start": "0:22", "end": "0:44", "last": "22", "format": "mp4", "compress": "8mb",
    "limit": "22", "tz": "America/New_York", "effect": "echo", "pitch": "2",
    "settings": "pitch 2 speed 1.22 volume 67", "speed": "1.22", "tone": "-2",
    "seconds": "22", "position": "2", "track": _SONG,
    "kbps": "67", "status": "i love portal 2", "nickname": "gup",
    "created": "22m", "joined": "22m", "username_contains": "gup", "display_contains": "gup",
    "nick_contains": "gup", "before": _USER_ID, "after": _USER_ID, "users": _USER,
    "contains": "rawr", "starts": "hello", "ends": "world", "reaction": "🐟", "require": "all",
}

_QUERIES = {
    "game": "Portal 2", "activity": "Portal 2", "user activity": "Portal 2",
    "artist": "bladee", "artistplays": "oaf1", "artisttracks": "yung lean",
    "album": _ALBUM, "albumplays": _ALBUM, "albumtracks": "bladee - Icedancer",
    "track": _SONG, "trackplays": _SONG, "lyrics": _SONG, "cover": "Icedancer",
    "spalbum": _ALBUM, "spartist": "emorave", "spotify": _SONG,
    "spotify album": _ALBUM, "spotify artist": "ecco2k",
    "mudae serieslist": "Cowboy Bebop", "serieslist": "Cowboy Bebop",
    "google": "Portal 2 co-op", "image": "Portal 2 -large", "movie": "Knives Out",
    "show": "Severance", "wherewatch": "Dune 2021 US", "youtube": _SONG,
    "youtube channel": "yung lean", "youtube playlist": "bladee Icedancer",
    "steam": _USER, "steam game": "Portal 2", "steam group": "valve",
    "steam library": _USER, "backlog": _USER, "timezone": "New York",
    "music play": _SONG, "play": _SONG, "music queue": _SONG, "queue": _SONG,
    "music search": _SONG,
}

_CONTEXT = {
    "avatar server": ("true", ""), "icon history": ("true", ""),
    "emoji create name": ("fishie", "The new custom emoji's name."),
    "emoji rename name": ("fishie2", "New custom emoji name."),
    "emoji rename emoji": (":fishie:", "Custom emoji to rename."),
    "emojis name": ("true", ""), "server emojis name": ("true", ""),
    "actor name": ("Ryan Gosling", ""), "pokemon add name": ("Pikachu", ""),
    "pet reward add name": ("walk", ""), "pet award reason": ("Daily walk", ""),
    "pet deduct reason": ("Stole my burger", ""), "purchase title name": ("Portal fan", ""),
    "equip color color": ("custom", "The profile color to equip."), "profile equip color color": ("custom", ""),
    "purchase color color": ("custom", ""), "custom-role create name": ("Portal", "Name of the new role."),
    "post upload media": (_IMAGE, ""), "video upload video": (_VIDEO, ""),
    "video upload attachment": ("clip.mp4", ""), "trace attachment": ("scene.png", ""),
    "shazam media": (_AUDIO, ""), "shazam attachment": ("song.mp3", ""),
    "raw user user": ("1537535633038381190", "Discord user ID, name or mention to inspect."),
    "user user": (_BOT, ""),
    "uptime user": (_USER, "Check a user's last seen status. Leave blank for Fishie's uptime."),
    "youtube thumbnail video": (_YOUTUBE, ""),
    "lock target": ("#general", ""), "unlock target": ("#general", ""),
    "stats emoji global target": ("🐟", "A user or an emoji to look up across servers."),
    "emoji stats global target": ("🐟", "A user or an emoji to look up across servers."),
    "game slots count": ("2", ""),
    "corn target": ("global", "A user, server ID or global for the overall leaderboard."),
    "unban user": (_USER_ID, "The banned user's ID."),
    "mute member": (_USER, "Member to time out."), "unmute member": (_USER, "Member to unmute or unlock."),
    "softban member": (_USER, "Member to ban and immediately unban."),
    "protection action mode": ("both", ""), "protection role set role": ("@Moderators", ""),
    "logger set event": ("message", ""), "remind when": ("22m play Portal 2", "A delay or date, then the reminder text."),
    "remind set when": ("22m", ""), "remind set text": ("play Portal 2", ""),
    "screenshot flags": ("-delay 2", "Optional delay in seconds or full-page capture."),
    "qr text": ("https://crygup.com", "Text or URL to encode in the QR code."),
    "qr generate text": ("https://crygup.com", "Text or URL to encode in the QR code."),
    "tenor url": ("https://tenor.com/view/12345667", "Link to a GIF on Tenor."),
    "roblox game game": ("Doors", ""), "steam badge target": (_USER, ""),
    "settings server honeypot action": ("add", ""), "settings server delete category": ("avatars", ""),
    "settings delete entry category": ("avatar", ""), "settings delete log category": ("avatar", ""),
    "streak history arguments": ("bladee", "Filter streaks by artist or use lfm:username for another listener."),
    "tag rename new_name": ("greeting", "The tag's new name."),
    "music playlists action": ("add", ""), "music playlists name": ("favorites", ""),
    "music queue move destination": ("3", ""), "music search source": ("spotify", ""),
    "voicemaster name name": ("Portal 2", ""),
    "download url": (_YOUTUBE, ""), "download title": ("Portal 2", ""),
    "download hidden": ("true", ""), "purge emoji": ("true", ""),
    "purge reactions emoji": ("true", ""),
}

_MEDIA_VALUES = {
    "strength": "22", "speed": "1.22", "start": "2", "stop": "22", "duration": "2",
    "at": "2", "volume": "0.67", "pitch": "2", "second": _BOT, "semitones": "2",
    "room": "0.67", "sound": "random", "fade-in": "2", "fade-out": "2",
    "count": "6", "gain": "12", "radius": "22", "position": "center", "size": "672x336",
    "text": "hello world", "target": "6.7mb", "output_format": "gif",
    "x": "22", "y": "22", "width": "333", "height": "333", "rotation": "67",
    "background": "#6767ff", "foreground": "🐟", "stops": "1", "plays": "2",
    "degrees": "67", "quality": "67", "scale": "0.67", "bottom-scale": "2",
    "language": "japanese", "from": "auto", "to": "english", "opacity": "67",
    "flag": "pride", "tiles": "3", "effects": "shake blur", "tilt": "22",
    "zoom": "1.22", "font": "Roboto", "color": "white", "stroke-color": "black",
    "stroke-width": "2", "shadow-color": "black", "background-opacity": "67",
    "padding": "22", "font-size": "22", "outline": "black", "outline-width": "2",
    "intensity": "2", "type": "gaussian", "shape": "square", "mode": "resize",
    "audio": "mix", "axis": "y", "corners": "all", "direction": "left",
    "style": "outline", "method": "freeze", "align": "center",
}

_MEDIA_ARGS = {
    "amagik": "@gup -strength 22 -speed 1.22", "shake": "@gup -amount 22 -speed 1.22",
    "audio overlay": f"{_VIDEO} -audio {_AUDIO} -at 2", "audio replace": f"{_VIDEO} -audio {_AUDIO}",
    "audio sound-effect": f"{_VIDEO} random", "average-colors": "@gup -count 6",
    "blur": "@gup -radius 22 -type gaussian", "combine": f"@gup -second {_BOT}",
    "compress": "6.7mb",
    "crop ratio": "@gup 16:9", "crop rectangle": "@gup 22,22,67,67",
    "dvd": "@gup -allcorners -spin", "emojify": "🐟 ⭐ 22", "frame": f"{_VIDEO} #22",
    "gifloop": "https://example.com/loop.gif 2", "morph": f"@gup {_BOT} -speed 1.22",
    "overlay": f"@gup {_BOT} -opacity 67", "overlay flag": "@gup -flag pride -opacity 67",
    "resize": "@gup -scale 0.67", "run": "@gup shake blur", "slideshow": f"@gup {_BOT}",
    "speed": f"{_VIDEO} 1.22", "text-effect": '@gup -text "hello world" -size 22',
    "typewriter": f"{_TEXT} -color white -outline black",
    "wordcloud": "-channel #general -days 22", "wordcloud user": "-global",
}
_CLIPS = {
    "audio extract", "audio overlay", "audio replace", "audio sound-effect", "boomerang", "compress",
    "datamosh", "frame", "frames", "freeze", "ghost", "lag", "normalize",
    "remove bars", "removebars", "remove outro reels", "remove outro tiktok",
    "reverse", "shuffle", "speed", "stabilize", "togif", "trails", "transcribe", "unfreeze",
}


def _media_argument(
    name: str, field: str, syntax: str, usage: str, text_syntax: str,
) -> tuple[str | None, str]:
    source = _USER
    if name in _CLIPS:
        source = _VIDEO
    elif name.startswith(("audio ", "bass ")):
        source = _AUDIO
    elif name == "gifloop":
        source = "https://example.com/loop.gif"
    if syntax:
        if syntax.startswith(("[text]", "<text>")):
            return "i love portal 2", "The text to display."
        sample = _MEDIA_ARGS.get(name)
        if not sample:
            # Use the effect's own valid flag value, not one universal amount.
            first = re.search(r"\[(-[\w-]+ (?:-?\d+(?:\.\d+)?|#[\da-fA-F]{6}))(?=[ \]])", syntax)
            sample = source
            if first and not first[1].startswith("-start "):
                sample += " " + first[1]
            elif "[text]" in syntax:
                sample += " hello world"
        if name == "typewriter":
            return sample, "Text to animate, optionally over an image, GIF or video."
        if name == "emojify":
            return sample, "Use the first emoji for the background and the second for the letters."
        if name in {"wordcloud", "wordcloud user"}:
            return sample, "Uses your own messages in this server. Use -channel #general #chat or -global across servers."
        if name == "compress":
            return sample, "Reply to a file and set a target size, or omit it to use the server limit."
        if source == _USER:
            return sample, "Use a member's avatar, emoji, media link or attachment."
        return sample, "Attach a clip, reply to it or provide a direct link."
    if field == "media":
        return source, "A user, emoji or media link." if source == _USER else "Direct media link."
    if name in {"audio overlay", "audio replace"} and field in {"second", "file2"}:
        return (_AUDIO if field == "second" else "song.mp3"), ""
    if field == "attachment" or field.startswith(("file", "attachment_")):
        return {_USER: "image.png", _VIDEO: "clip.mp4", _AUDIO: "song.mp3"}.get(source, "loop.gif"), ""
    # Grouped effects can select a preset via the slash route itself.
    selected = re.search(rf"\s{re.escape(field)}:([^ ]+)", usage)
    if selected:
        return selected[1], ""
    if field == "strength" and name == "amagik":
        return "22", "How strongly to warp the image. Higher values distort it more."
    if field == "speed":
        return "1.22", "Playback speed multiplier. 1 is normal speed."
    if field == "start":
        return "2", "Where to start applying the effect, in seconds."
    if field == "stop":
        return "22", "Where to stop applying the effect, in seconds."
    if name == "emojify" and field == "background":
        return "🐟", ""
    if name == "blur" and field == "position":
        return "67,22", ""
    if name == "combine" and field == "position":
        return "right", ""
    if name == "flip" and field == "direction":
        return "horizontal", ""
    if field == "amount" and name in {"zoom", "shake"}:
        return ("2" if name == "zoom" else "22"), ""
    if name == "text-effect" and field == "opacity":
        return "0.67", ""
    if field in {"strength", "amount", "ratio", "count", "size", "width", "height", "x", "y"}:
        if field == "ratio" and not name.startswith("audio"):
            return "16:9", ""
        match = re.search(rf"-{field} (-?\d+(?:\.\d+)?(?:x\d+)?)(?=[ \]])", text_syntax)
        if match:
            return match[1], ""
    return _MEDIA_VALUES.get(field), ""


_DYNAMIC = {
    "[user] [bid]": ("@gup 67", "Mention an opponent and optionally wager Coins."),
    "[amount] [bombs]": ("67 2", "Coin wager and the number of mines (1–24)."),
    "<amount><asset> [to <asset>]": ("67USD to EUR", "Amount, source currency and optional target currency."),
    "[amount] [count]": ("67 2", "Coins per spin and number of spins (1–10)."),
    "[global] [user] [server] [emoji]": ("@gup 🐟", "Combine user, server and emoji filters, or use global."),
    "[grid_size] [user]": ("3x3 @gup", "Grid width and height, then the member to look up."),
    "[user] [edit]": (_USER, "Use edit to manage your own history."),
    "[user] [server|guild]": ("@gup server", "Add server to use this server's avatars."),
    "[server] [edit]": ("edit", "Choose a server or use edit to manage icon history."),
    "<@user> [ring]": ("@gup singularity", "Member to propose to and an optional ring from your inventory."),
    "[@user|lfm:username] [artist]": ("@gup bladee", "Filter by listener, artist or both."),
    "<series> [series...] <kakera>": ("Cowboy Bebop 333", "Series name and minimum kakera (67 or more)."),
}
_FLAGS = {
    "phone": ("-onlyme", "Relay only your own messages."),
    "download": (f"{_YOUTUBE} -format mp4 -compress 6.7mb", "Use a public link or reply to a message with one."),
    "purge": ("-user @gup", "Filter messages by author, content, attachments or channel."),
    "purge reactions": ("-reaction fishie", "Filter messages or choose the reaction to remove."),
}


def _argument(name: str, field: str, syntax: str) -> tuple[str | None, str]:
    if name == "convert":
        if field in {"argument", "value"}:
            return "67 mph to km/h", "Enter an amount, color or time, like 2 cups to ml, #5865F2 to RGB or 1pm PST."
        if field == "output_format":
            return "png", "Output file format."
        if field.startswith("attachment_"):
            return "image.png", ""
        if field == "media":
            return _USER, "A user, emoji or media link."
    if (name, field) == ("scrobble", "song"):
        return "Push | Jane Remover", "Song title, song - artist, song | artist, or a song link."
    if syntax in _DYNAMIC:
        return _DYNAMIC[syntax]
    if (name, field) == ("avatar", "arguments"):
        return "@gup history 3x3", "Use history for a grid or list for individual avatars."
    if (name, field) == ("icon", "arguments"):
        return "history 3x3", "Use history for a grid or list for individual server icons."
    if field == "flags" and name.startswith("mass "):
        return "-users @gup", "Select members by mention, ID or filters."
    if field == "flags" and name in _FLAGS:
        return _FLAGS[name]
    if field == "search":
        return {
            "anime": "Cowboy Bebop", "manga": "One Piece",
            "character": "Spike Spiegel", "voiceactor": "Subaru Natsuki",
        }.get(name), ""
    if field == "query":
        sample = _QUERIES.get(name)
        return sample, {
            "albumplays": "Album name or artist - album.",
            "artistplays": "Name of the artist to check.",
            "trackplays": "Track name or artist - track.",
            "activity": "An activity name or server member.",
            "serieslist": "A saved series or bundle.",
            "spalbum": "Album name or artist and album.",
            "spartist": "Artist name to look up on Spotify.",
            "timezone": "Time zone, city, country or UTC offset.",
            "play": "Song title, search, music link or sound effect.",
            "queue": "Search for a song to queue. Leave blank to view the queue.",
            "music queue": "Search for a song to queue. Leave blank to view the queue.",
        }.get(name, "")
    if name.startswith("notify"):
        if field == "channel" and name.endswith("twitch") and name != "notify channel twitch":
            return "gup", "Twitch channel name or link."
        if field == "item":
            return "Bleach", ""
    if field == "name" and name.startswith("tag"):
        return "hello", "The tag's name."
    if field == "target" and name.startswith(("starboard ", "clownboard ")):
        return _USER, "A user or channel to include or exclude from the board."
    if field == "amount" and name == "wishkakera":
        return "333", "Minimum kakera to watch for (67 or more)."
    if field == "amount" and name == "purchase ticket":
        return "22", "Number of lottery tickets to purchase."
    if field == "amount" and name.startswith("pet "):
        return "22", ""
    if field == "history" and name == "settings server snipe":
        return "deleted", "Deleted or edited messages."
    if field == "history" or field in {"ids", "list", "disabled"}:
        return "true", ""
    if name == "letterboxd import" and field == "archive":
        return "letterboxd-export.zip", "Your original Letterboxd export. Use /films import or attach it in DMs."
    if name in {"films update", "letterboxd update"} and field == "username":
        return "fluttershy", "Your own linked Letterboxd account."
    if field == "username" and (
        name in {"films", "letterboxd", "watchlist", "reviews"}
        or name.startswith("letterboxd ")
    ):
        return (
            "fluttershy",
            "Letterboxd profile, username or Discord user. Defaults to your linked account.",
        )
    if field == "sort" and name in {"letterboxd directors", "letterboxd actors"}:
        return "rating", "Rank by films watched or average rating."
    if field == "metric" and name == "letterboxd leaderboard":
        return "hours", "Rank by films, hours or this year's diary entries."
    if field == "role" and name.startswith("custom-role "):
        return "@Portal", "The custom role to manage."
    if field == "identifier" and name == "video":
        return "67", "Approved video ID or personal alias."
    if field == "when" and name == "selfmute":
        return "22m", "How long to mute yourself."
    if field == "channel" and name.startswith("logger "):
        return "#logs", "Text channel to receive these logs."
    if field == "emoji" and name in {"equip racing-emoji", "profile equip racing-emoji", "sell racing-emoji", "purchase racing-emoji"}:
        return "🐟", "The emoji to use in races."
    if field == "target" and name in {"posts", "videos"}:
        return _USER, "Filter uploads by member or media type."
    key = f"{name} {field}"
    if key in _CONTEXT:
        return _CONTEXT[key]
    return _FIELDS.get(field, (_VALUES.get(field), ""))


_DESCRIPTIONS = {
    "burger": "Show a burger by number, or pick one at random.",
    "burgers": "Browse the burger collection.",
    "badapple": "Play Bad Apple!! feat. nomico.",
    "help": "Browse commands or look up a command's usage.",
    "kick": "Remove a member from the server.",
    "unban": "Lift a user's ban from this server.",
    "steam": "Look up a Steam profile.",
}

# Keep positional text examples valid when optional values are mutually
# exclusive, or when the final argument consumes the rest of the message.
_TEXT_EXAMPLES = {
    "albumtracks": "bladee - Icedancer", "artisttracks": "yung lean",
    "taste": _USER, "shazam": _AUDIO, "trace": _IMAGE, "purchase badge": "fish",
    "purchase title": "fishie", "equip color": "custom #6767ff",
    "profile equip color": "custom #6767ff", "purchase color": "custom #6767ff",
    "pet": "@gup fox", "choose": "Portal 2 | Half-Life 2", "pet ask": "@gup fox",
    "streak history": "@gup bladee", "music playlists": f"add favorites {_SONG}",
    "music search": f"spotify {_SONG}", "settings server snipe": "deleted enable",
    "notify mention anime": "Bleach @Members", "notify mention twitch": "gup @Members",
    "notify channel anime": "#anime Bleach", "notify channel twitch": "#streams gup",
    "notify add": "anime Bleach", "notify remove": "anime Bleach",
    "notify channel": "anime #anime Bleach", "notify mention": "anime Bleach @Members",
    "custom-role create": "Portal", "honeypot move": "#rules #welcome",
    "qr read": _IMAGE, "user reviews": _USER, "reviews": "fluttershy",
    "logger set": "message #logs", "settings server honeypot": "add #rules",
    "purge": "22 -user @gup", "purge reactions": "22 -reaction fishie",
}


def _sample(param: dict[str, Any], value: str | None) -> str | None:
    if options := param.get("choices"):
        return next((v for v in options if v.casefold() == (value or "").casefold()), options[0])
    lo, hi = param.get("min_value"), param.get("max_value")
    if lo is None and hi is None:
        return value
    for candidate in (value, "22", "67", "333", "2", "1"):
        if not candidate or not re.fullmatch(r"-?\d+(?:\.\d+)?", candidate):
            continue
        if (lo is None or float(candidate) >= lo) and (hi is None or float(candidate) <= hi):
            return candidate
    return None


def text_parameters(c: Any) -> tuple[str, list[dict[str, Any]]]:
    """Share prefix syntax between Discord help and the command directory."""
    usage = c.extras.get("usage") or c.usage or ""
    params = []
    for name, param in c.clean_params.items():
        if name in c.extras.get("hide_params", ()):
            continue
        required = param.default is param.empty
        default = None if required else getattr(param, "displayed_default", None)
        params.append(
            {
                "name": name,
                "required": "required" if required else "optional",
                "description": getattr(param, "description", None) or "",
                "default": (
                    default
                    if isinstance(default, (str, int, float, bool))
                    else None
                ),
            }
        )
    # Dynamic parsers expose one internal parameter, not their public inputs.
    if usage and len(params) == 1 and params[0]["name"] in {
        "argument", "arguments", "args", "pipeline"
    }:
        params[0]["syntax"] = usage
        params[0]["default"] = None
    return usage, params


def enrich_command(entry: dict[str, Any]) -> None:
    name = entry["name"]
    if name in _DESCRIPTIONS:
        entry["description"] = _DESCRIPTIONS[name]
    text = entry["params"]
    slash = entry["slash_params"]
    usage = entry.get("usage", "")
    if len(text) == 1 and text[0]["name"] == "flags" and usage:
        text[0]["syntax"] = usage
    text_syntax = text[0].get("syntax", "") if text else ""
    # Share descriptions between equivalent arguments even when Discord only
    # supplies one side. Generic labels generated by the bot aren't help text.
    descriptions = {
        p["name"]: p["description"]
        for p in [*slash, *text]
        if p.get("description") and not p["description"].endswith("for this command")
    }
    for param in [*text, *slash]:
        field = param["name"]
        syntax = param.get("syntax", "")
        if field == "action" and "on" in usage.strip("[]").split("|"):
            value, description = "on", descriptions.get(field) or "Choose an option from the usage above."
        elif entry["category"] == "Media Effects":
            value, description = _media_argument(name, field, syntax, usage, text_syntax)
            if field not in {"speed", "start", "stop", "strength", "media"}:
                description = descriptions.get(field) or description
        else:
            value, description = _argument(name, field, syntax)
            if field in {"user", "member", "channel", "role"} and descriptions.get(field) in {
                "Discord user to view", "Server member to view", "Discord channel to use",
            }:
                descriptions.pop(field)
            description = descriptions.get(field) or description
        if description:
            param["description"] = description
        if example := _sample(param, value):
            param["example"] = example

    if not entry["text_command"]:
        values = [f"{p['name']}:{p['example']}" for p in slash
                  if p.get("example") and p["name"] not in {"list", "server", "edit"}]
        if values:
            entry["example"] = f"/{name} " + " ".join(values)
        return
    if not text:
        return
    args = _TEXT_EXAMPLES.get(name)
    if args is None:
        values = []
        for p in text:
            if not p.get("example") or p["name"] == "attachment":
                break
            values.append(p["example"])
            if p.get("required") == "optional":
                break
        args = " ".join(values)
    if args:
        entry["example"] = f"fish {entry['text_command']} {args}"
