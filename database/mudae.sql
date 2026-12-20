CREATE TABLE public.mudae_dm_consent (
    user_id bigint NOT NULL,
    consented boolean DEFAULT true NOT NULL,
    CONSTRAINT mudae_dm_consent_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.mudae_channels (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    CONSTRAINT mudae_channels_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.mudae_recent_claims (
    id bigserial NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    character_name text NOT NULL,
    claiming_username text DEFAULT 'Unknown'::text NOT NULL,
    claiming_user_id bigint DEFAULT 1 NOT NULL,
    claimed_at timestamp with time zone DEFAULT now() NOT NULL,
    event_key text DEFAULT ''::text NOT NULL,
    CONSTRAINT mudae_recent_claims_character_name_check CHECK ((length(btrim(character_name)) > 0)),
    CONSTRAINT mudae_recent_claims_pkey PRIMARY KEY (id)
);
CREATE INDEX mudae_recent_claims_claimant_idx ON public.mudae_recent_claims USING btree (guild_id, claiming_user_id);
CREATE UNIQUE INDEX mudae_recent_claims_event_idx ON public.mudae_recent_claims USING btree (guild_id, message_id, event_key);
CREATE INDEX mudae_recent_claims_guild_time_idx ON public.mudae_recent_claims USING btree (guild_id, claimed_at DESC, id DESC);

CREATE TABLE public.mudae_series_bundles (
    id bigserial NOT NULL,
    guild_id bigint NOT NULL,
    source_guild_id bigint,
    source_channel_id bigint,
    source_message_id bigint,
    bundle_name text NOT NULL,
    bundle_key text NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    latest_page integer,
    latest_total_pages integer,
    latest_message_id bigint,
    CONSTRAINT mudae_series_bundles_bundle_key_check CHECK ((length(btrim(bundle_key)) > 0)),
    CONSTRAINT mudae_series_bundles_bundle_name_check CHECK ((length(btrim(bundle_name)) > 0)),
    CONSTRAINT mudae_series_bundles_latest_page_check CHECK (((latest_page IS NULL) OR (latest_page > 0))),
    CONSTRAINT mudae_series_bundles_latest_total_pages_check CHECK (((latest_total_pages IS NULL) OR (latest_total_pages > 0))),
    CONSTRAINT mudae_series_bundles_guild_id_bundle_key_key UNIQUE (guild_id, bundle_key),
    CONSTRAINT mudae_series_bundles_pkey PRIMARY KEY (id)
);
CREATE INDEX mudae_series_bundles_guild_idx ON public.mudae_series_bundles USING btree (guild_id, bundle_key);
CREATE INDEX mudae_series_bundles_source_message_idx ON public.mudae_series_bundles USING btree (source_message_id) WHERE (source_message_id IS NOT NULL);

CREATE TABLE public.mudae_series (
    id bigserial NOT NULL,
    bundle_id bigint NOT NULL,
    series_name text NOT NULL,
    normalized_name text NOT NULL,
    character_count integer,
    source_guild_id bigint,
    source_channel_id bigint,
    source_message_id bigint,
    source_page integer,
    source_entry integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT mudae_series_character_count_check CHECK (((character_count IS NULL) OR (character_count >= 0))),
    CONSTRAINT mudae_series_normalized_name_check CHECK ((length(btrim(normalized_name)) > 0)),
    CONSTRAINT mudae_series_series_name_check CHECK ((length(btrim(series_name)) > 0)),
    CONSTRAINT mudae_series_source_entry_check CHECK (((source_entry IS NULL) OR (source_entry > 0))),
    CONSTRAINT mudae_series_source_page_check CHECK (((source_page IS NULL) OR (source_page > 0))),
    CONSTRAINT mudae_series_bundle_id_normalized_name_key UNIQUE (bundle_id, normalized_name),
    CONSTRAINT mudae_series_pkey PRIMARY KEY (id),
    CONSTRAINT mudae_series_bundle_id_fkey FOREIGN KEY (bundle_id) REFERENCES public.mudae_series_bundles(id) ON DELETE CASCADE
);
CREATE INDEX mudae_series_bundle_idx ON public.mudae_series USING btree (bundle_id, source_page, source_entry);
CREATE INDEX mudae_series_name_idx ON public.mudae_series USING btree (normalized_name);
CREATE INDEX mudae_series_source_message_idx ON public.mudae_series USING btree (source_message_id) WHERE (source_message_id IS NOT NULL);

CREATE TABLE public.mudae_subs (
    guild_id bigint NOT NULL,
    item text NOT NULL,
    user_ids bigint[] DEFAULT '{}'::bigint[] NOT NULL,
    CONSTRAINT mudae_subs_pkey PRIMARY KEY (guild_id, item)
);

CREATE TABLE public.mudae_timers (
    guild_id bigint NOT NULL,
    item text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT mudae_timers_pkey PRIMARY KEY (guild_id, item)
);

CREATE TABLE public.mudae_wishes (
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    wish_type text NOT NULL,
    wish_value text NOT NULL,
    id bigserial NOT NULL,
    bundle_id bigint,
    bundle_key text,
    bundle_name text,
    bundle_created_at timestamp with time zone,
    source_guild_id bigint,
    source_channel_id bigint,
    source_message_id bigint,
    source_page integer,
    source_entry integer,
    kakera_threshold bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT mudae_wishes_check CHECK (((wish_type <> 'series_kakera'::text) OR (kakera_threshold IS NOT NULL))),
    CONSTRAINT mudae_wishes_kakera_threshold_check CHECK (((kakera_threshold IS NULL) OR (kakera_threshold >= 0))),
    CONSTRAINT mudae_wishes_series_kakera_check CHECK (((wish_type <> 'series_kakera'::text) OR (kakera_threshold IS NOT NULL))),
    CONSTRAINT mudae_wishes_source_entry_check CHECK (((source_entry IS NULL) OR (source_entry > 0))),
    CONSTRAINT mudae_wishes_source_page_check CHECK (((source_page IS NULL) OR (source_page > 0))),
    CONSTRAINT mudae_wishes_wish_type_check CHECK ((wish_type = ANY (ARRAY['character'::text, 'series'::text, 'series_kakera'::text, 'kakera'::text]))),
    CONSTRAINT mudae_wishes_wish_value_check CHECK ((length(TRIM(BOTH FROM wish_value)) > 0)),
    CONSTRAINT mudae_wishes_id_key UNIQUE (id),
    CONSTRAINT mudae_wishes_pkey PRIMARY KEY (guild_id, user_id, wish_type, wish_value)
);
CREATE INDEX mudae_wishes_bundle_idx ON public.mudae_wishes USING btree (guild_id, user_id, bundle_key) WHERE (bundle_key IS NOT NULL);
CREATE INDEX mudae_wishes_guild_idx ON public.mudae_wishes USING btree (guild_id);
CREATE UNIQUE INDEX mudae_wishes_id_idx ON public.mudae_wishes USING btree (id);
CREATE INDEX mudae_wishes_source_message_idx ON public.mudae_wishes USING btree (source_message_id) WHERE (source_message_id IS NOT NULL);
CREATE INDEX mudae_wishes_user_idx ON public.mudae_wishes USING btree (user_id);
