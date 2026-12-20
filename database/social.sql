CREATE TABLE public.user_profiles (
    user_id bigint NOT NULL,
    description text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT user_profiles_description_length CHECK (((description IS NULL) OR (char_length(description) <= 500))),
    CONSTRAINT user_profiles_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.user_birthdays (
    user_id bigint NOT NULL,
    month smallint NOT NULL,
    day smallint NOT NULL,
    year smallint,
    CONSTRAINT user_birthdays_check CHECK ((EXTRACT(month FROM make_date(COALESCE((year)::integer, 2000), (month)::integer, (day)::integer)) = (month)::numeric)),
    CONSTRAINT user_birthdays_day_check CHECK (((day >= 1) AND (day <= 31))),
    CONSTRAINT user_birthdays_month_check CHECK (((month >= 1) AND (month <= 12))),
    CONSTRAINT user_birthdays_year_check CHECK (((year >= 1) AND (year <= 9999))),
    CONSTRAINT user_birthdays_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.social_user_settings (
    user_id bigint NOT NULL,
    friend_requests_enabled boolean DEFAULT true NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pet_status_hidden boolean DEFAULT false NOT NULL,
    CONSTRAINT social_user_settings_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.social_follows (
    follower_id bigint NOT NULL,
    followed_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT social_follows_check CHECK ((follower_id <> followed_id)),
    CONSTRAINT social_follows_pkey PRIMARY KEY (follower_id, followed_id)
);
CREATE INDEX social_follows_followed_idx ON public.social_follows USING btree (followed_id, created_at DESC);

CREATE TABLE public.social_friend_requests (
    requester_id bigint NOT NULL,
    recipient_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT social_friend_requests_check CHECK ((requester_id <> recipient_id)),
    CONSTRAINT social_friend_requests_pkey PRIMARY KEY (requester_id, recipient_id)
);
CREATE INDEX social_friend_requests_recipient_idx ON public.social_friend_requests USING btree (recipient_id, created_at DESC);

CREATE TABLE public.social_friendships (
    user_low_id bigint NOT NULL,
    user_high_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT social_friendships_check CHECK ((user_low_id < user_high_id)),
    CONSTRAINT social_friendships_pkey PRIMARY KEY (user_low_id, user_high_id)
);
CREATE INDEX social_friendships_high_idx ON public.social_friendships USING btree (user_high_id, created_at DESC);

CREATE TABLE public.social_marriage_cooldowns (
    user_id bigint NOT NULL,
    available_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT social_marriage_cooldowns_pkey PRIMARY KEY (user_id)
);
CREATE INDEX social_marriage_cooldowns_available_idx ON public.social_marriage_cooldowns USING btree (available_at);

CREATE TABLE public.social_marriages (
    id bigserial NOT NULL,
    proposer_id bigint NOT NULL,
    recipient_id bigint NOT NULL,
    ring_key text NOT NULL,
    married_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT social_marriages_check CHECK ((proposer_id <> recipient_id)),
    CONSTRAINT social_marriages_pkey PRIMARY KEY (id),
    CONSTRAINT social_marriages_ring_key_fkey FOREIGN KEY (ring_key) REFERENCES public.ring_catalog(ring_key)
);

CREATE TABLE public.social_marriage_members (
    user_id bigint NOT NULL,
    marriage_id bigint NOT NULL,
    CONSTRAINT social_marriage_members_pkey PRIMARY KEY (user_id),
    CONSTRAINT social_marriage_members_marriage_id_fkey FOREIGN KEY (marriage_id) REFERENCES public.social_marriages(id) ON DELETE CASCADE
);
CREATE INDEX social_marriage_members_marriage_idx ON public.social_marriage_members USING btree (marriage_id);

-- The requester is the owner, the recipient is the pet. Index both IDs as
-- singleton ranges so the same person cannot occupy either role twice.
CREATE TABLE public.social_pets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requester_id bigint NOT NULL,
    recipient_id bigint NOT NULL,
    pet_type text NOT NULL CHECK (char_length(pet_type) BETWEEN 1 AND 32),
    emoji text NOT NULL DEFAULT '⭐' CHECK (char_length(emoji) BETWEEN 1 AND 64),
    bond_xp bigint NOT NULL DEFAULT 0 CHECK (bond_xp >= 0),
    daily_streak integer NOT NULL DEFAULT 0 CHECK (daily_streak >= 0),
    walks integer NOT NULL DEFAULT 0 CHECK (walks >= 0),
    walk_streak integer NOT NULL DEFAULT 0 CHECK (walk_streak >= 0),
    walked_on date,
    fed_on date,
    cuddled_on date,
    walk_started_at timestamptz,
    walk_started_by bigint,
    walk_route text,
    walk_event smallint,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (requester_id <> recipient_id),
    members int8multirange GENERATED ALWAYS AS (int8multirange(
        int8range(requester_id, requester_id, '[]'),
        int8range(recipient_id, recipient_id, '[]')
    )) STORED,
    ended_at timestamptz,
    UNIQUE (requester_id, recipient_id),
    EXCLUDE USING gist (members WITH &&) WHERE (ended_at IS NULL)
);

CREATE TABLE public.social_pet_points (
    message_id bigint PRIMARY KEY,
    pair_id bigint NOT NULL REFERENCES public.social_pets(id) ON DELETE CASCADE,
    delta integer NOT NULL CHECK (delta <> 0),
    reason text CHECK (char_length(reason) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX social_pet_points_history_idx ON public.social_pet_points (pair_id, created_at DESC, message_id DESC);

CREATE TABLE public.social_pet_rewards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pair_id bigint NOT NULL REFERENCES public.social_pets(id) ON DELETE CASCADE,
    cost integer NOT NULL CHECK (cost > 0),
    name text NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 80)
);
CREATE UNIQUE INDEX social_pet_rewards_name_idx ON public.social_pet_rewards (pair_id, lower(name));

CREATE TABLE public.message_xp (
    id serial NOT NULL,
    user_id bigint NOT NULL,
    messages bigint,
    xp bigint,
    CONSTRAINT message_xp_pkey PRIMARY KEY (user_id)
);
CREATE INDEX message_xp_leaderboard_idx ON public.message_xp USING btree (xp DESC, user_id);

CREATE TABLE public.guild_rep (
    guild_id bigint NOT NULL,
    count bigint DEFAULT 0 NOT NULL,
    CONSTRAINT guild_rep_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.user_rep (
    id serial NOT NULL,
    user_id bigint,
    count integer
);
CREATE UNIQUE INDEX user_rep_user_idx ON public.user_rep USING btree (user_id);

CREATE TABLE public.user_rep_logs (
    id serial NOT NULL,
    user_id bigint,
    author_id bigint,
    value boolean,
    comment text,
    guild_id bigint,
    source_message_id bigint,
    created_at timestamp with time zone DEFAULT now()
);
CREATE UNIQUE INDEX user_rep_logs_source_message_idx ON public.user_rep_logs USING btree (source_message_id) WHERE (source_message_id IS NOT NULL);

CREATE TABLE public.reputation_events (
    id bigserial NOT NULL,
    giver_id bigint NOT NULL,
    receiver_id bigint,
    guild_id bigint,
    kind text NOT NULL,
    source text NOT NULL,
    source_message_id bigint,
    period_start date NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT reputation_events_check CHECK ((((kind = 'user'::text) AND (receiver_id IS NOT NULL)) OR ((kind = 'guild'::text) AND (receiver_id IS NULL) AND (guild_id IS NOT NULL)))),
    CONSTRAINT reputation_events_kind_check CHECK ((kind = ANY (ARRAY['user'::text, 'guild'::text]))),
    CONSTRAINT reputation_events_source_check CHECK ((source = ANY (ARRAY['fishie'::text, 'tatsu'::text]))),
    CONSTRAINT reputation_events_pkey PRIMARY KEY (id)
);
CREATE UNIQUE INDEX reputation_events_fishie_period_idx ON public.reputation_events USING btree (giver_id, kind, period_start) WHERE (source = 'fishie'::text);
CREATE INDEX reputation_events_giver_idx ON public.reputation_events USING btree (giver_id, created_at);
CREATE INDEX reputation_events_guild_idx ON public.reputation_events USING btree (guild_id, created_at);
CREATE INDEX reputation_events_receiver_idx ON public.reputation_events USING btree (receiver_id, created_at);
CREATE UNIQUE INDEX reputation_events_source_message_idx ON public.reputation_events USING btree (source_message_id) WHERE (source_message_id IS NOT NULL);
