CREATE TABLE public.avatars (
    id serial NOT NULL,
    user_id bigint NOT NULL,
    avatar_key text NOT NULL,
    created_at timestamp with time zone,
    avatar text,
    CONSTRAINT avatars_pkey PRIMARY KEY (user_id, avatar_key)
);
CREATE INDEX avatars_created_idx ON public.avatars USING btree (created_at);
CREATE INDEX avatars_user_created_idx ON public.avatars USING btree (user_id, created_at DESC);

CREATE TABLE public.guild_avatars (
    id serial NOT NULL,
    member_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    avatar_key text NOT NULL,
    created_at timestamp with time zone,
    avatar text,
    CONSTRAINT guild_avatars_pkey PRIMARY KEY (member_id, avatar_key, guild_id)
);
CREATE INDEX guild_avatars_created_idx ON public.guild_avatars USING btree (created_at);

CREATE TABLE public.guild_icons (
    id serial NOT NULL,
    guild_id bigint NOT NULL,
    icon_key text NOT NULL,
    created_at timestamp with time zone,
    icon text,
    CONSTRAINT guild_icons_pkey PRIMARY KEY (icon_key, guild_id)
);
CREATE INDEX guild_icons_created_idx ON public.guild_icons USING btree (created_at);

CREATE TABLE public.guild_join_logs (
    guild_id bigint,
    owner_id bigint,
    "time" timestamp with time zone,
    added_by bigint
);

CREATE TABLE public.guild_name_logs (
    id serial NOT NULL,
    guild_id bigint,
    name text,
    created_at timestamp with time zone
);
CREATE INDEX guild_name_logs_created_idx ON public.guild_name_logs USING btree (created_at);

CREATE TABLE public.member_join_logs (
    id serial NOT NULL,
    member_id bigint,
    guild_id bigint,
    "time" timestamp with time zone
);
CREATE INDEX member_join_logs_member_guild_time_idx ON public.member_join_logs USING btree (member_id, guild_id, "time" DESC);
CREATE INDEX member_join_logs_time_idx ON public.member_join_logs USING btree ("time");

CREATE TABLE public.username_logs (
    id serial NOT NULL,
    user_id bigint,
    username text,
    created_at timestamp with time zone
);
CREATE INDEX username_logs_created_idx ON public.username_logs USING btree (created_at);
CREATE INDEX username_logs_user_created_idx ON public.username_logs USING btree (user_id, created_at DESC);

CREATE TABLE public.display_name_logs (
    id serial NOT NULL,
    user_id bigint,
    display_name text,
    created_at timestamp with time zone
);
CREATE INDEX display_name_logs_created_idx ON public.display_name_logs USING btree (created_at);
CREATE INDEX display_name_logs_user_created_idx ON public.display_name_logs USING btree (user_id, created_at DESC);

CREATE TABLE public.nickname_logs (
    id serial NOT NULL,
    user_id bigint,
    guild_id bigint,
    nickname text,
    created_at timestamp with time zone
);
CREATE INDEX nickname_logs_created_idx ON public.nickname_logs USING btree (created_at);
CREATE INDEX nickname_logs_user_guild_created_idx ON public.nickname_logs USING btree (user_id, guild_id, created_at DESC);

CREATE TABLE public.discrim_logs (
    id serial NOT NULL,
    user_id bigint,
    discrim text,
    created_at timestamp with time zone
);
CREATE INDEX discrim_logs_created_idx ON public.discrim_logs USING btree (created_at);
CREATE INDEX discrim_logs_user_created_idx ON public.discrim_logs USING btree (user_id, created_at DESC);

CREATE TABLE public.stag_logs (
    id serial NOT NULL,
    user_id bigint NOT NULL,
    tag text,
    guild_id bigint,
    guild_created_at timestamp with time zone,
    badge_url text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);
CREATE INDEX stag_logs_guild_idx ON public.stag_logs USING btree (guild_id) WHERE (guild_id IS NOT NULL);
CREATE INDEX stag_logs_user_created_idx ON public.stag_logs USING btree (user_id, created_at DESC);

CREATE TABLE public.command_logs (
    user_id bigint,
    guild_id bigint,
    channel_id bigint,
    message_id bigint,
    command text,
    created_at timestamp with time zone
);
CREATE INDEX command_logs_created_idx ON public.command_logs USING btree (created_at);
CREATE INDEX command_logs_guild_command_created_idx ON public.command_logs USING btree (guild_id, command, created_at DESC);
CREATE INDEX command_logs_guild_created_idx ON public.command_logs USING btree (guild_id, created_at DESC);
CREATE INDEX command_logs_user_created_idx ON public.command_logs USING btree (user_id, created_at DESC);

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

CREATE TABLE public.corn_reacts (
    id serial NOT NULL,
    receiver_id bigint NOT NULL,
    giver_id bigint NOT NULL,
    guild_id bigint,
    message_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT corn_reacts_pkey PRIMARY KEY (id)
);
CREATE INDEX corn_reacts_giver_idx ON public.corn_reacts USING btree (giver_id);
CREATE UNIQUE INDEX corn_reacts_giver_message_idx ON public.corn_reacts USING btree (giver_id, message_id);
CREATE INDEX corn_reacts_guild_idx ON public.corn_reacts USING btree (guild_id);
CREATE INDEX corn_reacts_receiver_idx ON public.corn_reacts USING btree (receiver_id);

CREATE TABLE public.emoji_stats (
    author_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    emoji_id text NOT NULL,
    guild_id bigint NOT NULL,
    unicode boolean DEFAULT false NOT NULL
);
CREATE INDEX emoji_stats_author_emoji_idx ON public.emoji_stats USING btree (author_id, emoji_id, unicode);
CREATE INDEX emoji_stats_created_at_idx ON public.emoji_stats USING btree (created_at);
CREATE INDEX emoji_stats_guild_emoji_idx ON public.emoji_stats USING btree (guild_id, emoji_id, unicode);

CREATE TABLE public.reaction_logs (
    id bigserial NOT NULL,
    giver_id bigint NOT NULL,
    receiver_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    unicode boolean DEFAULT false NOT NULL,
    user_created_at timestamp with time zone,
    guild_created_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT reaction_logs_pkey PRIMARY KEY (id)
);
CREATE INDEX reaction_logs_giver_idx ON public.reaction_logs USING btree (giver_id);
CREATE INDEX reaction_logs_guild_emoji_idx ON public.reaction_logs USING btree (guild_id, emoji_name, emoji_id, unicode);
CREATE INDEX reaction_logs_guild_giver_idx ON public.reaction_logs USING btree (guild_id, giver_id);
CREATE INDEX reaction_logs_guild_receiver_idx ON public.reaction_logs USING btree (guild_id, receiver_id);
CREATE UNIQUE INDEX reaction_logs_message_giver_emoji_idx ON public.reaction_logs USING btree (message_id, giver_id, emoji_name, COALESCE(emoji_id, (0)::bigint), unicode);
CREATE INDEX reaction_logs_receiver_idx ON public.reaction_logs USING btree (receiver_id);

CREATE TABLE public.reaction_tracking (
    user_id bigint NOT NULL,
    enabled boolean DEFAULT false NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT reaction_tracking_pkey PRIMARY KEY (user_id)
);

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

CREATE TYPE presence_status AS ENUM ('offline', 'idle', 'online', 'dnd');

CREATE TABLE public.user_status_history (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    status presence_status NOT NULL,
    started_at timestamptz NOT NULL,
    ended_at timestamptz NOT NULL CHECK (ended_at >= started_at),
    mobile_seen boolean
) WITH (autovacuum_vacuum_scale_factor = 0.025, autovacuum_analyze_scale_factor = 0.02);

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

CREATE INDEX user_status_history_user_started_idx ON user_status_history (user_id, started_at DESC);
CREATE INDEX user_status_history_retention_idx ON user_status_history (ended_at);

CREATE VIEW user_status_intervals AS
    SELECT id, user_id, guild_id, status, started_at, ended_at, mobile_seen FROM user_status_history
    UNION ALL
    SELECT id, user_id, guild_id, status, started_at, NULL::timestamptz, mobile_seen FROM user_status_active;

CREATE TABLE public.user_statuses (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    status text NOT NULL,
    last_seen timestamp with time zone DEFAULT now(),
    CONSTRAINT user_statuses_pkey PRIMARY KEY (user_id, guild_id, status)
);

CREATE TABLE public.user_statuses_legacy_backup (
    user_id bigint CONSTRAINT user_statuses_user_id_not_null NOT NULL,
    guild_id bigint CONSTRAINT user_statuses_guild_id_not_null NOT NULL,
    status text CONSTRAINT user_statuses_status_not_null NOT NULL,
    last_seen timestamp with time zone DEFAULT now(),
    CONSTRAINT user_statuses_legacy_backup_pkey PRIMARY KEY (user_id, guild_id, status)
);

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
CREATE TRIGGER stop_presence AFTER INSERT OR UPDATE OF tracking_enabled ON user_settings
    FOR EACH ROW WHEN (NOT NEW.tracking_enabled) EXECUTE FUNCTION close_disabled_presence();
CREATE TRIGGER stop_presence AFTER INSERT OR UPDATE OF tracking_enabled ON guild_settings
    FOR EACH ROW WHEN (NOT NEW.tracking_enabled) EXECUTE FUNCTION close_disabled_presence();
CREATE TRIGGER stop_presence AFTER INSERT OR UPDATE OF items ON opted_out
    FOR EACH ROW WHEN ('status' = ANY(NEW.items)) EXECUTE FUNCTION close_disabled_presence();
CREATE TRIGGER stop_presence AFTER INSERT OR UPDATE OF items ON guild_opted_out
    FOR EACH ROW WHEN ('status' = ANY(NEW.items)) EXECUTE FUNCTION close_disabled_presence();

-- One interval per member and channel. Overlaps disappear automatically on
-- erasure; no other member's record contains a copy of the deleted user ID.
CREATE TABLE public.voice_sessions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    joined_at timestamptz NOT NULL,
    left_at timestamptz CHECK (left_at >= joined_at),
    screen_share_time interval NOT NULL DEFAULT interval '0',
    mute_time interval NOT NULL DEFAULT interval '0',
    deafen_time interval NOT NULL DEFAULT interval '0',
    screen_share_since timestamptz,
    mute_since timestamptz,
    deafen_since timestamptz
);
CREATE UNIQUE INDEX voice_active_idx ON voice_sessions (guild_id, user_id) WHERE left_at IS NULL;
CREATE INDEX voice_user_idx ON voice_sessions (user_id, joined_at DESC);
CREATE INDEX voice_channel_idx ON voice_sessions (guild_id, channel_id, joined_at);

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

-- One row per playback start, attributed to the requester, not the listeners.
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
