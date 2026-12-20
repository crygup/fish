# Privacy Policy for Fishie

Effective date: September 8, 2026

This policy explains the data Fishie stores when the Discord bot and its dashboard are used. It should be read together with the Terms of Service.

## Data Fishie processes

Depending on enabled server features and individual choices, Fishie may store:

- Discord user, guild, channel, message, role, and webhook identifiers;
- username, display-name, discriminator, nickname, server-tags, avatar, guild-name, guild-icon, membership, status, command-use, XP, reaction, pinboard, and Pokémon-solve history;
- voice channel attendance, time spent sharing a screen, muted or deafened, and music play history. These timers use Discord voice states and do not record audio or screen contents;
- saved playlists, temporary room ownership, VoiceMaster settings and temporary role assignments. A Last.fm jam checks the consenting host's current track while the jam is active;
- separately opted-in server message history, including text, timestamps, reply references, mentions, poll choices, and attachment metadata (including Discord links without their temporary signatures);
- reminders, highlight words, prefixes, moderation/logger settings, honeypot settings, opt-outs, and game state;
- accepted Pet Points relationships, profile visibility, pet types, point emojis, and dated point changes with optional reasons. Ending a pairing keeps its history for a future reunion; deleting either account removes the pairing and its history;
- account identifiers for Last.fm, Spotify, Steam, AniList, Roblox, Genshin, and Letterboxd;
- OAuth access, refresh, or session credentials needed for explicitly linked services;
- Twitch follow configuration, EventSub delivery records, and announcement delivery state;
- dashboard session identifiers, expiry times, and security metadata such as rate-limit IP addresses.

## Purpose and legal basis

Data is used to provide requested bot and dashboard features, remember server configuration, prevent abuse, recover background work after failures, diagnose operational errors, and honor opt-out or deletion requests. Server administrators decide which guild-level features to enable. Users explicitly authorize linked third-party accounts.

## Credentials and security

Opaque dashboard session IDs are stored as hashes. Stored Discord access tokens and supported third-party OAuth credentials are encrypted at rest with an application key kept separately from the database. Access is restricted to operators who need it. Network encryption, host access controls, backups, dependency updates, and monitoring should also be used by the deployment operator. No system can guarantee absolute security.

## Third parties

Fishie sends data to Discord and, when a corresponding feature is used, may communicate with Twitch, Spotify, Last.fm, Steam, AniList, Google, Roblox, Letterboxd, media hosts, or other URLs a user requests Fishie to process. Those services process data under their own policies. Fishie does not sell personal data.

## Retention

When status tracking is enabled, Fishie records online, idle, Do Not Disturb and offline periods per server. It also records whether Discord reported a mobile client during a visible status. This indicator is not shown in public lookups. Completed periods are kept for 32 days, except that the latest occurrence of each status is kept for last-seen information until replaced or deleted. Unobserved time is not treated as offline activity.

Dashboard and OAuth state records expire automatically. Completed webhook inbox records and temporary media files are removed by cleanup jobs. Other history and configuration remains until it is deleted, the relevant guild removes it, or an operator applies a documented retention policy. Backups may retain deleted data until they age out and are protected from normal application access.

## Choices, access, and deletion

Deleting an account does not reset birthday reward eligibility. An HMAC-derived
pseudonymous identifier and reward eligibility timestamp are retained only until
the one-year cooldown expires, then removed by the reward scheduler. This marker
contains no birthday, raw Discord ID, wallet balance, or transaction history.

The dashboard and bot settings provide per-category opt-outs for supported history including avatars, names, nicknames, primary server tags, joins, status, XP, commands, Pokémon solves, and corn reactions. Reaction history is separate and disabled by default. Fishie only records a reaction after the person adding it enables reaction tracking with `fish tracking reactions`; the person receiving it does not need to opt in. An opt-out prevents new collection for that category; it does not erase existing rows.

Saved previous avatar, username, display-name, server-tag, status, join, and legacy discriminator histories require a short consent prompt the first time a tracking-history command is used. People who used these commands before the prompt was introduced are treated as already consented, while their existing visibility setting is preserved. Accepting the prompt makes new users' saved history public so the command can be used as intended. Users can make that history private or turn tracking off at any time from their tracking settings. Account settings, linked services, and deletion controls remain restricted to the authenticated account owner.

Authenticated users can inspect and delete their own stored data. A full user deletion removes account links, wallet and inventory, sessions, settings, histories, reminders, game state and subscriptions. Active moderation restrictions remain in effect. Fishie retains the affected IDs and role or permission snapshots needed to enforce and reverse those restrictions, but clears the deleting moderator's attribution. Server managers can delete guild-owned history and configuration.

Deletion hides the affected data from normal bot and website access immediately and retains a private recovery copy for 31 days. This applies to individual records, categories, and entire accounts. During that window, use `settings restore` in Fishie or **Restore all data** in the Discord page's Settings tab. Server restoration requires Manage Server permission. After the deadline, recovery is refused and the archive is purged by the hourly cleanup job. Existing downloaded files, previously sent Discord messages, and third-party copies cannot be recalled by this process.

Restoration does not reactivate revoked website login sessions or overwrite newer settings. Shared records remain hidden while another affected user's deletion request is pending. Conflicting relationships or expired one-shot tasks may remain pending rather than replacing current state. Reward limits continue to apply during the recovery window. Some security or backup records may persist temporarily where needed to prevent abuse or complete backup expiry.

To request help with access, correction, deletion, or a failed self-service request, contact the Fishie developers through the bot's support Discord. The operator may ask for proof that the requester controls the relevant Discord account or server.

## Children and regional rights

Users must meet Discord's minimum age and any higher age required in their country. Depending on location, users may have additional rights such as objection, restriction, portability, or complaint to a supervisory authority; contact the operator to exercise them.

## Changes

Material changes will be posted through the bot, dashboard, repository, or support server. The effective date above identifies the current version.
