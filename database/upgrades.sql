-- The feature files describe the current schema. Existing databases only run
-- new sections here, in order, within a transaction.
--
-- For the next change, edit the feature file, bump SCHEMA_VERSION in
-- src/core/database.py, and append a section using this header (one "--"):
--   -- upgrade: 104 short_name
--   ALTER TABLE ...;
-- Keep applied sections unchanged. Include any required backfill and, for new
-- tables holding user data, the privacy_archive trigger from privacy.sql.

-- upgrade: 98 voice_sessions
-- One interval per member and channel. Overlaps disappear automatically on
-- erasure; no other member's record contains a copy of the deleted user ID.
CREATE TABLE public.voice_sessions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    joined_at timestamptz NOT NULL,
    left_at timestamptz CHECK (left_at >= joined_at)
);
CREATE UNIQUE INDEX voice_active_idx ON voice_sessions (guild_id, user_id) WHERE left_at IS NULL;
CREATE INDEX voice_user_idx ON voice_sessions (user_id, joined_at DESC);
CREATE INDEX voice_channel_idx ON voice_sessions (guild_id, channel_id, joined_at);

-- Closing in the same transaction also covers changes made outside Discord.
CREATE FUNCTION close_disabled_voice() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('fishie.voice_tracking'));
    IF TG_TABLE_NAME IN ('user_settings', 'opted_out') THEN
        UPDATE voice_sessions SET left_at = GREATEST(joined_at, clock_timestamp())
        WHERE user_id = NEW.user_id AND left_at IS NULL;
    ELSE
        UPDATE voice_sessions SET left_at = GREATEST(joined_at, clock_timestamp())
        WHERE guild_id = NEW.guild_id AND left_at IS NULL;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER stop_voice AFTER INSERT OR UPDATE OF tracking_enabled, tracking_consent ON user_settings
    FOR EACH ROW WHEN (NOT NEW.tracking_enabled OR NOT NEW.tracking_consent) EXECUTE FUNCTION close_disabled_voice();
CREATE TRIGGER stop_voice AFTER INSERT OR UPDATE OF tracking_enabled ON guild_settings
    FOR EACH ROW WHEN (NOT NEW.tracking_enabled) EXECUTE FUNCTION close_disabled_voice();
CREATE TRIGGER stop_voice AFTER INSERT OR UPDATE OF items ON opted_out
    FOR EACH ROW WHEN ('voice' = ANY(NEW.items)) EXECUTE FUNCTION close_disabled_voice();
CREATE TRIGGER stop_voice AFTER INSERT OR UPDATE OF items ON guild_opted_out
    FOR EACH ROW WHEN ('voice' = ANY(NEW.items)) EXECUTE FUNCTION close_disabled_voice();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.voice_sessions
    FOR EACH ROW EXECUTE FUNCTION privacy_capture_row();

-- upgrade: 99 voice_plays
CREATE TABLE public.voice_plays (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    played_at timestamptz NOT NULL,
    kind text NOT NULL CHECK (kind IN ('track', 'local_file', 'sound_effect')),
    title text NOT NULL,
    artist text
);
CREATE INDEX voice_plays_user_idx ON voice_plays (user_id, played_at DESC);
CREATE INDEX voice_plays_guild_idx ON voice_plays (guild_id, played_at DESC);
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.voice_plays
    FOR EACH ROW EXECUTE FUNCTION privacy_capture_row();

-- upgrade: 100 command_totals
-- Derived only from live command logs; do not archive or restore counts
-- independently. Restoring a command log increments its counter again.
CREATE TABLE public.command_totals (
    user_id bigint NOT NULL,
    command text NOT NULL,
    total bigint NOT NULL CHECK (total >= 0),
    PRIMARY KEY (user_id, command)
);

CREATE FUNCTION public.count_command_log() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parent text;
    remaining bigint;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        TRUNCATE public.command_totals;
        RETURN NULL;
    END IF;
    IF TG_OP <> 'INSERT' AND OLD.user_id > 0 THEN
        parent := split_part(lower(OLD.command), ' ', 1);
        UPDATE public.command_totals SET total = total - 1
        WHERE user_id = OLD.user_id AND command = parent
        RETURNING total INTO remaining;
        IF remaining = 0 THEN
            DELETE FROM public.command_totals
            WHERE user_id = OLD.user_id AND command = parent;
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.user_id > 0 THEN
        parent := split_part(lower(NEW.command), ' ', 1);
        IF parent <> '' THEN
            INSERT INTO public.command_totals (user_id, command, total)
            VALUES (NEW.user_id, parent, 1)
            ON CONFLICT (user_id, command) DO UPDATE SET total = command_totals.total + 1;
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER command_counts AFTER INSERT OR DELETE OR UPDATE OF command, user_id
    ON public.command_logs FOR EACH ROW EXECUTE FUNCTION public.count_command_log();
CREATE TRIGGER clear_command_counts AFTER TRUNCATE
    ON public.command_logs FOR EACH STATEMENT EXECUTE FUNCTION public.count_command_log();

-- Creating the triggers takes a write-conflicting lock until commit, so
-- the snapshot and subsequent increments cannot overlap or miss a write.
INSERT INTO public.command_totals (user_id, command, total)
SELECT user_id, split_part(lower(command), ' ', 1), count(*)
FROM public.command_logs
WHERE user_id > 0 AND split_part(lower(command), ' ', 1) <> ''
GROUP BY 1, 2;

-- upgrade: 101 configurable_fish_prefix
-- Dashboard prefixes used to keep their original casing. Keep the oldest
-- registration when the same prefix was added with multiple spellings.
WITH ranked AS (
    SELECT guild_id, prefix, row_number() OVER (
        PARTITION BY guild_id, lower(prefix) ORDER BY time, prefix
    ) AS position
    FROM public.guild_prefixes
)
DELETE FROM public.guild_prefixes p USING ranked r
WHERE (p.guild_id, p.prefix) = (r.guild_id, r.prefix) AND r.position > 1;
UPDATE public.guild_prefixes SET prefix = lower(prefix) WHERE prefix <> lower(prefix);

-- Existing servers previously had an implicit fish prefix. Seed it once.
INSERT INTO public.guild_prefixes (guild_id, prefix, time)
SELECT guild_id, 'fish', now() FROM public.guild_settings
ON CONFLICT DO NOTHING;

-- upgrade: 102 compact_presence
LOCK TABLE public.user_status_history IN ACCESS EXCLUSIVE MODE;
DROP FUNCTION record_presence(bigint, bigint, text, bigint);
CREATE TYPE presence_status AS ENUM ('offline', 'idle', 'online', 'dnd');

-- One sequence keeps record IDs stable across active, completed and restored rows.
CREATE TABLE public.user_status_active (
    id bigint PRIMARY KEY DEFAULT nextval('user_status_history_id_seq'),
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    status presence_status NOT NULL,
    started_at timestamptz NOT NULL,
    mobile_seen boolean,
    UNIQUE (user_id, guild_id)
);

CREATE TABLE public.presence_heartbeat (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    observed_at timestamptz NOT NULL
);

WITH active AS (
    DELETE FROM user_status_history WHERE ended_at IS NULL RETURNING *
)
INSERT INTO user_status_active(id, user_id, guild_id, status, started_at)
SELECT id, user_id, guild_id, status::presence_status, started_at FROM active;

DROP INDEX user_status_history_active_idx, user_status_history_retention_idx,
           user_status_history_user_guild_started_idx;
-- Changing the physical type rewrites the heap and rebuilds the primary key.
ALTER TABLE user_status_history
    DROP CONSTRAINT user_status_history_status_check,
    DROP COLUMN created_at,
    ALTER COLUMN status TYPE presence_status USING status::presence_status,
    ALTER COLUMN started_at DROP DEFAULT,
    ALTER COLUMN ended_at SET NOT NULL,
    ADD COLUMN mobile_seen boolean;
ALTER TABLE user_status_history SET (
    autovacuum_vacuum_scale_factor = 0.025, autovacuum_analyze_scale_factor = 0.02
);

CREATE INDEX user_status_history_user_started_idx ON user_status_history (user_id, started_at DESC);
CREATE INDEX user_status_history_retention_idx ON user_status_history (ended_at);

CREATE VIEW user_status_intervals AS
    SELECT id, user_id, guild_id, status, started_at, ended_at, mobile_seen FROM user_status_history
    UNION ALL
    SELECT id, user_id, guild_id, status, started_at, NULL::timestamptz, mobile_seen FROM user_status_active;

-- Preserve old summary-only observations when no duration was ever recorded.
INSERT INTO user_statuses (user_id, guild_id, status, last_seen)
SELECT user_id, guild_id, status::text, max(ended_at)
FROM user_status_history GROUP BY user_id, guild_id, status
ON CONFLICT (user_id, guild_id, status) DO UPDATE
SET last_seen=greatest(user_statuses.last_seen, EXCLUDED.last_seen);

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON user_status_active
    FOR EACH ROW EXECUTE FUNCTION privacy_capture_row();

-- Last seen is the end of a completed interval, not when it began.
-- Restoring an older interval must not overwrite more recent activity.
CREATE FUNCTION remember_presence_end() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO user_statuses(user_id, guild_id, status, last_seen)
    VALUES (NEW.user_id, NEW.guild_id, NEW.status::text, NEW.ended_at)
    ON CONFLICT (user_id, guild_id, status) DO UPDATE
    SET last_seen = greatest(user_statuses.last_seen, EXCLUDED.last_seen);
    RETURN NULL;
END;
$$;
CREATE TRIGGER remember_presence AFTER INSERT ON user_status_history
    FOR EACH ROW EXECUTE FUNCTION remember_presence_end();

CREATE FUNCTION finish_presence(p_end timestamptz, p_user bigint DEFAULT NULL,
                                p_guild bigint DEFAULT NULL) RETURNS void LANGUAGE sql AS $$
    WITH finished AS (
        DELETE FROM user_status_active
        WHERE (p_user IS NULL OR user_id = p_user) AND (p_guild IS NULL OR guild_id = p_guild)
        RETURNING *
    )
    INSERT INTO user_status_history (id, user_id, guild_id, status, started_at, ended_at, mobile_seen)
        OVERRIDING SYSTEM VALUE
    SELECT id, user_id, guild_id, status, started_at, greatest(started_at, p_end), mobile_seen
    FROM finished;
$$;

-- The shared policy lock serializes captures against opt-outs, including when
-- the setting being disabled did not exist before the current transaction.
CREATE FUNCTION record_presence(p_user bigint, p_guild bigint, p_status text,
    p_observed timestamptz, p_mobile boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    active user_status_active%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock_shared(hashtext('fishie.presence'));
    PERFORM pg_advisory_xact_lock(hashtextextended(p_user::text || ':' || p_guild::text, 0));
    IF p_status IS NOT NULL AND (
        EXISTS (SELECT FROM user_settings WHERE user_id=p_user AND NOT tracking_enabled)
        OR EXISTS (SELECT FROM guild_settings WHERE guild_id=p_guild AND NOT tracking_enabled)
        OR EXISTS (SELECT FROM opted_out WHERE user_id=p_user AND 'status'=ANY(items))
        OR EXISTS (SELECT FROM guild_opted_out WHERE guild_id=p_guild AND 'status'=ANY(items))
        OR EXISTS (SELECT FROM privacy_deletions WHERE full_account AND restored_at IS NULL
            AND expires_at > now() AND ((scope='user' AND subject_id=p_user)
                                    OR (scope='guild' AND subject_id=p_guild)))
    ) THEN RETURN; END IF;
    SELECT * INTO active FROM user_status_active WHERE user_id=p_user AND guild_id=p_guild FOR UPDATE;
    IF FOUND THEN
        IF p_observed < active.started_at THEN RETURN; END IF;
        IF active.status::text = p_status THEN
            IF p_mobile AND active.mobile_seen IS NOT TRUE THEN
                UPDATE user_status_active SET mobile_seen=true WHERE id=active.id;
            END IF;
            RETURN;
        END IF;
        PERFORM finish_presence(p_observed, p_user, p_guild);
    END IF;
    IF p_status IS NOT NULL THEN
        INSERT INTO user_status_active(user_id, guild_id, status, started_at, mobile_seen)
        VALUES (p_user, p_guild, p_status::presence_status, p_observed, p_mobile);
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION close_disabled_presence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('fishie.presence'));
    IF TG_TABLE_NAME IN ('user_settings', 'opted_out') THEN
        PERFORM finish_presence(clock_timestamp(), NEW.user_id, NULL);
    ELSE
        PERFORM finish_presence(clock_timestamp(), NULL, NEW.guild_id);
    END IF;
    RETURN NULL;
END;
$$;

ANALYZE user_status_history;
ANALYZE user_status_active;

-- upgrade: 103 message_tracking
-- Separate global opt-in. Reaction consent does not control message history.
CREATE TABLE public.message_tracking (
    user_id bigint PRIMARY KEY,
    enabled boolean NOT NULL DEFAULT false,
    include_history boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (enabled OR NOT include_history)
);

CREATE TABLE public.tracked_messages (
    message_id bigint PRIMARY KEY,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    created_at timestamptz NOT NULL,
    edited_at timestamptz,
    content text NOT NULL,
    reply_message_id bigint,
    reply_channel_id bigint,
    receiver_id bigint,
    details jsonb NOT NULL DEFAULT '{}',
    logged_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tracked_messages_author_idx ON public.tracked_messages (user_id, message_id DESC);
CREATE INDEX tracked_messages_channel_idx ON public.tracked_messages (guild_id, channel_id, message_id DESC);
CREATE INDEX tracked_messages_receiver_idx ON public.tracked_messages (receiver_id) WHERE receiver_id IS NOT NULL;

-- Only the original row holds the text. A reply still identifies its target
-- if the target never consented, opts out, or removes their history.
CREATE VIEW public.tracked_message_history AS
SELECT m.*, coalesce(m.receiver_id, parent.user_id) AS reply_user_id,
       CASE WHEN t.enabled AND u.tracking_enabled IS NOT FALSE THEN parent.content END AS reply_content
FROM public.tracked_messages m
LEFT JOIN public.tracked_messages parent
    ON parent.message_id=m.reply_message_id AND parent.guild_id=m.guild_id
   AND parent.channel_id=m.channel_id
LEFT JOIN public.message_tracking t ON t.user_id=parent.user_id
LEFT JOIN public.user_settings u ON u.user_id=parent.user_id;

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.message_tracking
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.tracked_messages
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE INDEX privacy_message_id_idx ON privacy_deleted_rows ((identity_data->>'message_id'))
    WHERE table_name='tracked_messages';

-- upgrade: 104 pet_points
-- The requester is the owner, the recipient is the pet. Index both IDs as
-- singleton ranges so the same person cannot occupy either role twice.
CREATE TABLE public.social_pets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requester_id bigint NOT NULL,
    recipient_id bigint NOT NULL,
    pet_type text NOT NULL CHECK (char_length(pet_type) BETWEEN 1 AND 32),
    emoji text NOT NULL DEFAULT '⭐' CHECK (char_length(emoji) BETWEEN 1 AND 64),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (requester_id <> recipient_id),
    members int8multirange GENERATED ALWAYS AS (int8multirange(
        int8range(requester_id, requester_id, '[]'),
        int8range(recipient_id, recipient_id, '[]')
    )) STORED,
    EXCLUDE USING gist (members WITH &&)
);

CREATE TABLE public.social_pet_points (
    message_id bigint PRIMARY KEY,
    pair_id bigint NOT NULL REFERENCES public.social_pets(id) ON DELETE CASCADE,
    delta integer NOT NULL CHECK (delta <> 0),
    reason text CHECK (char_length(reason) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX social_pet_points_history_idx ON public.social_pet_points (pair_id, created_at DESC, message_id DESC);

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.social_pets
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.social_pet_points
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 105 pet_privacy_and_history
ALTER TABLE public.social_user_settings
    ADD COLUMN pet_status_hidden boolean DEFAULT false NOT NULL;

-- Keep a ledger for each owner/pet pair but reserve only active memberships.
ALTER TABLE public.social_pets
    DROP CONSTRAINT social_pets_members_excl,
    ADD COLUMN ended_at timestamptz,
    ADD UNIQUE (requester_id, recipient_id),
    ADD EXCLUDE USING gist (members WITH &&) WHERE (ended_at IS NULL);

-- upgrade: 106 pet_bonds_and_rewards
ALTER TABLE public.social_pets
    ADD COLUMN bond_xp bigint NOT NULL DEFAULT 0 CHECK (bond_xp >= 0),
    ADD COLUMN daily_streak integer NOT NULL DEFAULT 0 CHECK (daily_streak >= 0),
    ADD COLUMN walks integer NOT NULL DEFAULT 0 CHECK (walks >= 0),
    ADD COLUMN walk_streak integer NOT NULL DEFAULT 0 CHECK (walk_streak >= 0),
    ADD COLUMN walked_on date,
    ADD COLUMN fed_on date,
    ADD COLUMN cuddled_on date,
    ADD COLUMN walk_started_at timestamptz,
    ADD COLUMN walk_started_by bigint,
    ADD COLUMN walk_route text,
    ADD COLUMN walk_event smallint;

CREATE TABLE public.social_pet_rewards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pair_id bigint NOT NULL REFERENCES public.social_pets(id) ON DELETE CASCADE,
    cost integer NOT NULL CHECK (cost > 0),
    name text NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 80)
);
CREATE UNIQUE INDEX social_pet_rewards_name_idx ON public.social_pet_rewards (pair_id, lower(name));

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.social_pet_rewards
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 107 channel_honeypots
ALTER TABLE public.honeypot_channels
    DROP CONSTRAINT honeypot_channels_pkey,
    ADD PRIMARY KEY (guild_id, channel_id),
    ALTER COLUMN message_template SET DEFAULT 'Sending a message in this channel will immediately ban you from the server.',
    ADD COLUMN warning_message_id bigint,
    ADD COLUMN message_content text NOT NULL DEFAULT '',
    ADD COLUMN embed_title text NOT NULL DEFAULT 'Watch your step!',
    ADD COLUMN embed_color integer CHECK (embed_color BETWEEN 0 AND 16777215),
    ADD COLUMN embed_footer text NOT NULL DEFAULT '';

-- upgrade: 108 voice_activity_times
ALTER TABLE public.voice_sessions
    ADD COLUMN screen_share_time interval NOT NULL DEFAULT interval '0',
    ADD COLUMN mute_time interval NOT NULL DEFAULT interval '0',
    ADD COLUMN deafen_time interval NOT NULL DEFAULT interval '0',
    ADD COLUMN screen_share_since timestamptz,
    ADD COLUMN mute_since timestamptz,
    ADD COLUMN deafen_since timestamptz;

-- Opt-outs close sessions directly in SQL. A restored session may also have
-- been active at deletion; in both cases stop the clocks at left_at.
CREATE FUNCTION finish_voice_timers() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.screen_share_time := NEW.screen_share_time + greatest(NEW.left_at - NEW.screen_share_since, interval '0');
    NEW.mute_time := NEW.mute_time + greatest(NEW.left_at - NEW.mute_since, interval '0');
    NEW.deafen_time := NEW.deafen_time + greatest(NEW.left_at - NEW.deafen_since, interval '0');
    NEW.screen_share_since := NULL;
    NEW.mute_since := NULL;
    NEW.deafen_since := NULL;
    RETURN NEW;
END;
$$;

CREATE TRIGGER finish_voice_timers BEFORE INSERT OR UPDATE OF left_at ON voice_sessions
    FOR EACH ROW WHEN (NEW.left_at IS NOT NULL AND (
        NEW.screen_share_since IS NOT NULL OR NEW.mute_since IS NOT NULL OR NEW.deafen_since IS NOT NULL
    )) EXECUTE FUNCTION finish_voice_timers();

-- upgrade: 109 voice_rooms_and_playlists
CREATE TABLE public.voice_hubs (
    guild_id bigint PRIMARY KEY,
    category_id bigint NOT NULL,
    lobby_id bigint NOT NULL,
    role_id bigint
);

CREATE TABLE public.voice_rooms (
    channel_id bigint PRIMARY KEY,
    guild_id bigint NOT NULL REFERENCES public.voice_hubs(guild_id) ON DELETE CASCADE,
    owner_id bigint
);
CREATE INDEX voice_rooms_guild ON public.voice_rooms (guild_id);

-- Keep a receipt until Discord confirms removal, even during a reset.
CREATE TABLE public.voice_role_grants (
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    role_id bigint NOT NULL,
    PRIMARY KEY (guild_id, user_id, role_id)
);

CREATE TABLE public.music_playlists (
    user_id bigint NOT NULL,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 48),
    tracks jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_array_length(tracks) <= 50),
    PRIMARY KEY (user_id, name)
);

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.voice_hubs
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.voice_rooms
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.voice_role_grants
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.music_playlists
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 110 command_vips
CREATE TABLE public.command_vips (
    user_id bigint PRIMARY KEY
);
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.command_vips
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 111 history_visibility
-- A saved false can be a deliberate choice. Do not rewrite existing settings.
DROP TRIGGER stop_voice ON public.user_settings;
ALTER TABLE public.user_settings
    ALTER COLUMN history_public SET DEFAULT true,
    ADD COLUMN history_visibility jsonb DEFAULT '{}' NOT NULL,
    DROP COLUMN tracking_consent,
    DROP COLUMN first_use_notice_shown;
CREATE TRIGGER stop_voice AFTER INSERT OR UPDATE OF tracking_enabled ON public.user_settings
    FOR EACH ROW WHEN (NOT NEW.tracking_enabled) EXECUTE FUNCTION public.close_disabled_voice();

-- The separate avatar service only needs a deny list, not other preferences.
CREATE VIEW public.private_avatar_history AS
    SELECT user_id FROM public.user_settings
    WHERE NOT tracking_enabled OR NOT coalesce((history_visibility->>'avatar')::boolean, history_public)
    UNION ALL SELECT user_id FROM public.opted_out WHERE 'avatar'=ANY(items);

-- upgrade: 112 letterboxd_profiles
CREATE TABLE public.letterboxd_profiles (
    user_id bigint PRIMARY KEY REFERENCES public.accounts(user_id) ON DELETE CASCADE,
    username text NOT NULL,
    snapshot jsonb NOT NULL DEFAULT '{}',
    checked_at timestamptz,
    synced_at timestamptz,
    manual_at timestamptz,
    retry_at timestamptz DEFAULT now(),
    imported jsonb,
    imported_at timestamptz
);

-- Both the dashboard and the Discord account modal write to accounts.
-- Discard the old profile on unlink or change, even during an in-flight sync.
CREATE FUNCTION public.letterboxd_link_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND lower(OLD.letterboxd) IS NOT DISTINCT FROM lower(NEW.letterboxd) THEN
        RETURN NEW;
    END IF;
    DELETE FROM public.letterboxd_profiles WHERE user_id = NEW.user_id;
    IF NEW.letterboxd ~ '^[a-zA-Z0-9_-]{2,30}$' THEN
        INSERT INTO public.letterboxd_profiles(user_id, username)
        VALUES (NEW.user_id, lower(NEW.letterboxd));
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER letterboxd_link_changed AFTER INSERT OR UPDATE OF letterboxd ON public.accounts
    FOR EACH ROW EXECUTE FUNCTION public.letterboxd_link_changed();

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.letterboxd_profiles
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

INSERT INTO public.letterboxd_profiles(user_id, username)
    SELECT user_id, lower(letterboxd) FROM public.accounts
    WHERE letterboxd ~ '^[a-zA-Z0-9_-]{2,30}$';

-- upgrade: 113 giveaways
CREATE TABLE public.giveaways (
    id bigserial PRIMARY KEY,
    bot_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint UNIQUE,
    created_by bigint NOT NULL,
    prize text NOT NULL,
    description text,
    image_url text,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    winner_count integer NOT NULL CHECK (winner_count BETWEEN 1 AND 20),
    config jsonb NOT NULL,
    status text NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','active','ended','cancelled')),
    escrow bigint NOT NULL DEFAULT 0 CHECK (escrow >= 0),
    claim_until timestamptz,
    retries integer NOT NULL DEFAULT 0 CHECK (retries BETWEEN 0 AND 3),
    event text NOT NULL DEFAULT 'created',
    version bigint NOT NULL DEFAULT 1,
    pending boolean NOT NULL DEFAULT false,
    lease_until timestamptz
);
CREATE INDEX giveaways_guild ON public.giveaways (bot_id, guild_id, id DESC);
CREATE INDEX giveaways_host ON public.giveaways (created_by);
CREATE INDEX giveaways_start ON public.giveaways (bot_id, starts_at) WHERE status = 'scheduled';
CREATE INDEX giveaways_end ON public.giveaways (bot_id, ends_at) WHERE status = 'active';
CREATE INDEX giveaways_claim ON public.giveaways (bot_id, claim_until) WHERE claim_until IS NOT NULL;
CREATE INDEX giveaways_pending ON public.giveaways (bot_id, id) WHERE pending;

-- Retire superseded winners instead of returning them to the draw pool.
CREATE TABLE public.giveaway_entries (
    giveaway_id bigint NOT NULL REFERENCES public.giveaways ON DELETE CASCADE,
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    entered_at timestamptz NOT NULL DEFAULT now(),
    weight integer NOT NULL CHECK (weight >= 1),
    state text NOT NULL DEFAULT 'entered' CHECK (state IN ('entered','pending','claimed','retired')),
    draw_version bigint,
    announced boolean NOT NULL DEFAULT false,
    PRIMARY KEY (giveaway_id, user_id)
);
CREATE INDEX giveaway_user ON public.giveaway_entries (user_id, guild_id);

CREATE TABLE public.giveaway_actions (
    id bigserial PRIMARY KEY,
    giveaway_id bigint NOT NULL REFERENCES public.giveaways ON DELETE CASCADE,
    guild_id bigint NOT NULL,
    actor_id bigint,
    target_id bigint,
    action text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX giveaway_history ON public.giveaway_actions (giveaway_id, id DESC);

-- Keep a single receipt per role, even for overlapping temporary awards.
-- Do not lose an expiry when a host erases their giveaway history.
CREATE TABLE public.giveaway_roles (
    bot_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    role_id bigint NOT NULL,
    giveaway_id bigint NOT NULL,
    seconds integer NOT NULL,
    granted_at timestamptz,
    remove_at timestamptz,
    PRIMARY KEY (bot_id, guild_id, user_id, role_id)
);

CREATE TABLE public.giveaway_settings (
    bot_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    host_role_id bigint,
    channel_id bigint,
    log_channel_id bigint,
    dm_winners boolean NOT NULL DEFAULT false,
    claim_seconds integer NOT NULL DEFAULT 0 CHECK (claim_seconds >= 0),
    PRIMARY KEY (bot_id, guild_id)
);

CREATE TABLE public.giveaway_templates (
    bot_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    name text NOT NULL,
    created_by bigint NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (bot_id, guild_id, name)
);

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaways
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaway_entries
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaway_actions
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaway_roles
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaway_settings
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.giveaway_templates
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 114 click_reef
-- One save per player, shared by every guild and DM. The interaction high-water
-- mark deduplicates button deliveries; revision invalidates stale confirmations.
CREATE TABLE public.click_reefs (
    user_id bigint PRIMARY KEY,
    state jsonb NOT NULL CHECK (jsonb_typeof(state) = 'object'),
    revision bigint NOT NULL,
    last_interaction_id bigint NOT NULL,
    last_tap_ms bigint NOT NULL DEFAULT 0,
    paused_at bigint
);

-- No participant IDs in a server's permanent unlocks. Only the player's
-- contribution to the current project needs a separate, erasable record.
CREATE TABLE public.click_reef_projects (
    guild_id bigint PRIMARY KEY,
    completed integer NOT NULL DEFAULT 0 CHECK (completed >= 0),
    progress bigint NOT NULL DEFAULT 0 CHECK (progress >= 0)
);
CREATE TABLE public.click_reef_contributions (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    stage integer NOT NULL CHECK (stage >= 0),
    amount bigint NOT NULL CHECK (amount > 0),
    PRIMARY KEY (user_id, guild_id)
);
CREATE INDEX click_reef_guild ON public.click_reef_contributions (guild_id);

-- Pause production, including when a preference changes outside Discord.
-- Moving the accrual cursor forward preserves earnings from before the pause.
CREATE FUNCTION public.pause_click_reef() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    enabled boolean := NEW.tracking_enabled AND NEW.game_tracking_enabled;
    stamp bigint;
BEGIN
    IF TG_OP = 'UPDATE' AND enabled = (OLD.tracking_enabled AND OLD.game_tracking_enabled) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('reef:' || NEW.user_id, 0));
    stamp := floor(extract(epoch FROM clock_timestamp()));
    IF enabled THEN
        UPDATE public.click_reefs
        SET state = jsonb_set(state, '{last}', to_jsonb(
                (state->>'last')::bigint + greatest(0, stamp - paused_at))),
            paused_at = NULL, revision = revision + 1
        WHERE user_id = NEW.user_id AND paused_at IS NOT NULL;
    ELSE
        UPDATE public.click_reefs SET paused_at = stamp, revision = revision + 1
        WHERE user_id = NEW.user_id AND paused_at IS NULL;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER pause_click_reef AFTER INSERT OR UPDATE OF tracking_enabled, game_tracking_enabled ON public.user_settings
    FOR EACH ROW EXECUTE FUNCTION public.pause_click_reef();

CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.click_reefs
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.click_reef_projects
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.click_reef_contributions
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 115 click_reef_weeks
ALTER TABLE public.click_reef_projects
    ADD COLUMN boost_until bigint NOT NULL DEFAULT 0 CHECK (boost_until >= 0),
    ADD COLUMN claim_week integer NOT NULL DEFAULT -1,
    ADD COLUMN claimed smallint NOT NULL DEFAULT 0 CHECK (claimed BETWEEN 0 AND 7);

-- One score per player, week and server (0 for play without a server).
-- The Monday UTC week index lets personal and server erasure remove the
-- same row, without a second copy of the user's scores for global rankings.
CREATE TABLE public.click_reef_weeks (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL CHECK (guild_id >= 0),
    week integer NOT NULL,
    clicks bigint NOT NULL DEFAULT 0 CHECK (clicks >= 0),
    taps integer NOT NULL DEFAULT 0 CHECK (taps >= 0),
    discoveries integer NOT NULL DEFAULT 0 CHECK (discoveries >= 0),
    companions text[] NOT NULL DEFAULT '{}',
    fastest bigint CHECK (fastest > 0),
    contributions bigint NOT NULL DEFAULT 0 CHECK (contributions >= 0),
    PRIMARY KEY (user_id, guild_id, week)
);
CREATE INDEX click_reef_week_guild ON public.click_reef_weeks (week, guild_id);
CREATE TRIGGER privacy_archive BEFORE DELETE OR UPDATE ON public.click_reef_weeks
    FOR EACH ROW EXECUTE FUNCTION public.privacy_capture_row();

-- upgrade: 116 wager_rounds
-- Lifetime volume can outgrow a single wallet even with bounded bets.
ALTER TABLE public.currency_gambling_stats
    ALTER COLUMN total_wagered TYPE numeric(38,0),
    ALTER COLUMN total_earned TYPE numeric(38,0),
    ALTER COLUMN total_lost TYPE numeric(38,0);

-- Existing single wagers use their own id and creation time until first refreshed.
ALTER TABLE public.currency_wagers
    ADD COLUMN round_id bigint,
    ADD COLUMN last_active_at timestamptz,
    ADD COLUMN pending_payout bigint,
    ADD COLUMN pending_stats boolean,
    -- Older versions allowed oversized stakes. Only their exact refund may exceed the cap.
    DROP CONSTRAINT currency_wagers_payout_check,
    ADD CONSTRAINT currency_wagers_payout_check CHECK (
        payout >= 0 AND (payout <= 1000000000000000000 OR (stake IS NOT NULL AND payout = stake))
    );
CREATE INDEX currency_wagers_open_round_idx ON public.currency_wagers (COALESCE(round_id, id)) WHERE status = 'open';

-- upgrade: 117 reef_community
-- The fourth weekly reward is a cooperative voyage. The aquarium stores
-- species, not member IDs. Joining a voyage snapshots this week's trips.
ALTER TABLE public.click_reef_projects
    DROP CONSTRAINT click_reef_projects_claimed_check,
    ADD CONSTRAINT click_reef_projects_claimed_check CHECK (claimed BETWEEN 0 AND 15),
    ADD COLUMN species text[] NOT NULL DEFAULT '{}';
ALTER TABLE public.click_reef_weeks
    ADD COLUMN expeditions integer NOT NULL DEFAULT 0 CHECK (expeditions >= 0),
    ADD COLUMN crew_from integer CHECK (crew_from BETWEEN 0 AND expeditions),
    ADD COLUMN festival integer NOT NULL DEFAULT 0 CHECK (festival >= 0);
