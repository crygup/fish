CREATE TABLE public.highlights (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    word text NOT NULL,
    word_normalized text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT highlights_pkey PRIMARY KEY (user_id, guild_id, word_normalized)
);
CREATE INDEX highlights_guild_idx ON public.highlights USING btree (guild_id);

CREATE TABLE public.reminders (
    id serial NOT NULL,
    expires timestamp with time zone,
    created timestamp with time zone DEFAULT now(),
    event text,
    extra jsonb DEFAULT '{}'::jsonb,
    timezone text DEFAULT 'UTC'::text NOT NULL,
    CONSTRAINT reminders_pkey PRIMARY KEY (id)
);
CREATE INDEX reminders_expires_idx ON public.reminders USING btree (expires);
CREATE INDEX reminders_user_expires_idx ON public.reminders USING btree (((extra #>> '{args,0}'::text[])), expires) WHERE (event = 'reminder'::text);

CREATE TABLE public.notify_anime_follows (
    id bigserial NOT NULL,
    guild_id bigint,
    user_id bigint,
    anilist_id bigint NOT NULL,
    title text NOT NULL,
    site_url text,
    banner_url text,
    official_site_url text,
    crunchyroll_url text,
    announce_channel_id bigint,
    mention_role_id bigint,
    mention_everyone boolean DEFAULT false NOT NULL,
    release_at timestamp with time zone,
    next_airing_at timestamp with time zone,
    next_episode integer,
    last_checked_at timestamp with time zone,
    last_notified_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pending_notifications jsonb DEFAULT '{}'::jsonb NOT NULL CHECK (jsonb_typeof(pending_notifications) = 'object'),
    CONSTRAINT notify_anime_episode_check CHECK (((next_episode IS NULL) OR (next_episode > 0))),
    CONSTRAINT notify_anime_id_check CHECK ((anilist_id > 0)),
    CONSTRAINT notify_anime_mention_check CHECK ((NOT ((mention_role_id IS NOT NULL) AND mention_everyone))),
    CONSTRAINT notify_anime_owner_check CHECK (((guild_id IS NOT NULL) <> (user_id IS NOT NULL))),
    CONSTRAINT notify_anime_title_check CHECK (((length(btrim(title)) >= 1) AND (length(btrim(title)) <= 500))),
    CONSTRAINT notify_anime_follows_pkey PRIMARY KEY (id)
);
COMMENT ON TABLE public.notify_anime_follows IS 'Notify follows: maximum 20 distinct AniList entries per guild or DM scope; one row per followed anime and scope.';
CREATE INDEX notify_anime_airing_idx ON public.notify_anime_follows USING btree (next_airing_at) WHERE (next_airing_at IS NOT NULL);
CREATE INDEX notify_anime_guild_idx ON public.notify_anime_follows USING btree (guild_id) WHERE (guild_id IS NOT NULL);
CREATE UNIQUE INDEX notify_anime_guild_key_idx ON public.notify_anime_follows USING btree (guild_id, anilist_id) WHERE (guild_id IS NOT NULL);
CREATE INDEX notify_anime_user_idx ON public.notify_anime_follows USING btree (user_id) WHERE (user_id IS NOT NULL);
CREATE UNIQUE INDEX notify_anime_user_key_idx ON public.notify_anime_follows USING btree (user_id, anilist_id) WHERE (user_id IS NOT NULL);

CREATE TABLE public.notify_twitch_follows (
    id bigserial NOT NULL,
    guild_id bigint,
    user_id bigint,
    channel_name text NOT NULL,
    broadcaster_id text,
    announce_channel_id bigint,
    mention_role_id bigint,
    mention_everyone boolean DEFAULT false NOT NULL,
    last_stream_id text,
    last_live_at timestamp with time zone,
    last_offline_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT notify_twitch_channel_name_check CHECK (((length(btrim(channel_name)) >= 1) AND (length(btrim(channel_name)) <= 25))),
    CONSTRAINT notify_twitch_mention_check CHECK ((NOT ((mention_role_id IS NOT NULL) AND mention_everyone))),
    CONSTRAINT notify_twitch_owner_check CHECK (((guild_id IS NOT NULL) <> (user_id IS NOT NULL))),
    CONSTRAINT notify_twitch_follows_pkey PRIMARY KEY (id)
);
COMMENT ON TABLE public.notify_twitch_follows IS 'Notify follows: maximum 10 distinct Twitch channels per guild or DM scope; one row per followed channel and scope.';
CREATE INDEX notify_twitch_broadcaster_idx ON public.notify_twitch_follows USING btree (broadcaster_id);
CREATE INDEX notify_twitch_guild_idx ON public.notify_twitch_follows USING btree (guild_id) WHERE (guild_id IS NOT NULL);
CREATE UNIQUE INDEX notify_twitch_guild_key_idx ON public.notify_twitch_follows USING btree (guild_id, lower(btrim(channel_name))) WHERE (guild_id IS NOT NULL);
CREATE INDEX notify_twitch_user_idx ON public.notify_twitch_follows USING btree (user_id) WHERE (user_id IS NOT NULL);
CREATE UNIQUE INDEX notify_twitch_user_key_idx ON public.notify_twitch_follows USING btree (user_id, lower(btrim(channel_name))) WHERE (user_id IS NOT NULL);

CREATE TABLE public.twitch_announcement_deliveries (
    stream_id text NOT NULL,
    stream_payload jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_error text,
    follow_id bigint NOT NULL REFERENCES public.notify_twitch_follows(id) ON DELETE CASCADE,
    CONSTRAINT twitch_announcement_deliveries_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'done'::text, 'dead'::text]))),
    CONSTRAINT twitch_announcement_deliveries_pkey PRIMARY KEY (follow_id, stream_id)
);

CREATE TABLE public.twitch_eventsub_events (
    message_id text NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    payload jsonb,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_error text,
    CONSTRAINT twitch_eventsub_events_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'done'::text, 'dead'::text]))),
    CONSTRAINT twitch_eventsub_events_pkey PRIMARY KEY (message_id)
);
CREATE INDEX twitch_eventsub_events_pending_idx ON public.twitch_eventsub_events USING btree (next_attempt_at) WHERE (status = ANY (ARRAY['pending'::text, 'processing'::text]));

CREATE TABLE public.twitch_eventsub_subscriptions (
    broadcaster_id text NOT NULL,
    subscription_id text NOT NULL,
    status text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT twitch_eventsub_subscriptions_pkey PRIMARY KEY (broadcaster_id)
);

CREATE TABLE public.youtube_announcement_deliveries (
    guild_id bigint NOT NULL,
    youtube_channel_id text NOT NULL,
    item_id text NOT NULL,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_error text,
    CONSTRAINT youtube_announcement_event_type_check CHECK ((event_type = ANY (ARRAY['video'::text, 'live'::text, 'short'::text, 'community'::text]))),
    CONSTRAINT youtube_announcement_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'done'::text, 'dead'::text]))),
    CONSTRAINT youtube_announcement_deliveries_pkey PRIMARY KEY (guild_id, youtube_channel_id, item_id, event_type)
);

CREATE TABLE public.youtube_community_state (
    youtube_channel_id text NOT NULL,
    latest_post_id text,
    checked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT youtube_community_state_pkey PRIMARY KEY (youtube_channel_id)
);

CREATE TABLE public.youtube_events (
    event_id text NOT NULL,
    youtube_channel_id text NOT NULL,
    video_id text NOT NULL,
    payload jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    last_error text,
    CONSTRAINT youtube_events_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'processing'::text, 'done'::text, 'dead'::text]))),
    CONSTRAINT youtube_events_pkey PRIMARY KEY (event_id)
);

CREATE TABLE public.youtube_follows (
    guild_id bigint NOT NULL,
    youtube_channel_id text NOT NULL,
    channel_name text NOT NULL,
    channel_handle text,
    announce_channel_id bigint NOT NULL,
    message_template text,
    event_types text[] DEFAULT ARRAY['video'::text, 'live'::text, 'short'::text, 'community'::text] NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT youtube_follows_event_types_check CHECK (((cardinality(event_types) > 0) AND (event_types <@ ARRAY['video'::text, 'live'::text, 'short'::text, 'community'::text]))),
    CONSTRAINT youtube_follows_pkey PRIMARY KEY (guild_id, youtube_channel_id)
);
CREATE INDEX youtube_follows_channel_idx ON public.youtube_follows USING btree (youtube_channel_id);

CREATE TABLE public.youtube_websub_subscriptions (
    youtube_channel_id text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    lease_expires_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_error text,
    CONSTRAINT youtube_websub_subscriptions_pkey PRIMARY KEY (youtube_channel_id)
);
