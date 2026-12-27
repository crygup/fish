CREATE TABLE public.user_settings (
    user_id bigint NOT NULL,
    timezone text,
    anilist_default_media text DEFAULT 'anime'::text NOT NULL,
    currency_tracking_enabled boolean DEFAULT true NOT NULL,
    tracking_enabled boolean DEFAULT true NOT NULL,
    history_public boolean DEFAULT true NOT NULL,
    history_visibility jsonb DEFAULT '{}' NOT NULL,
    wordle_hard_mode boolean DEFAULT false NOT NULL,
    wordle_colourblind_mode boolean DEFAULT false NOT NULL,
    game_tracking_enabled boolean DEFAULT true NOT NULL,
    game_history_public boolean DEFAULT true NOT NULL,
    CONSTRAINT user_settings_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.guild_settings (
    guild_id bigint NOT NULL,
    auto_download bigint,
    auto_upload bigint,
    auto_upload_images boolean DEFAULT true NOT NULL,
    auto_upload_gifs boolean DEFAULT true NOT NULL,
    auto_upload_videos boolean DEFAULT true NOT NULL,
    poketwo boolean DEFAULT false,
    poketwo_channel bigint,
    auto_reactions boolean DEFAULT false,
    auto_reactions_channel bigint,
    pinboard bigint,
    mudae_auto_scrape_series boolean DEFAULT false NOT NULL,
    mudae_recent_claims boolean DEFAULT true NOT NULL,
    dehoist boolean DEFAULT false,
    snipe_enabled boolean DEFAULT false NOT NULL,
    editsnipe_enabled boolean DEFAULT false NOT NULL,
    tracking_enabled boolean DEFAULT true NOT NULL,
    history_public boolean DEFAULT true NOT NULL,
    CONSTRAINT guild_settings_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.opted_out (
    user_id bigint NOT NULL,
    items text[],
    CONSTRAINT opted_out_pkey PRIMARY KEY (user_id)
);

-- The separate avatar service only needs a deny list, not other preferences.
CREATE VIEW public.private_avatar_history AS
    SELECT user_id FROM public.user_settings
    WHERE NOT tracking_enabled OR NOT coalesce((history_visibility->>'avatar')::boolean, history_public)
    UNION ALL SELECT user_id FROM public.opted_out WHERE 'avatar'=ANY(items);

CREATE TABLE public.guild_opted_out (
    guild_id bigint NOT NULL,
    items text[],
    CONSTRAINT guild_opted_out_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.phone_consent (
    user_id bigint NOT NULL,
    consented boolean NOT NULL,
    CONSTRAINT phone_consent_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.bot_restart_state (
    singleton boolean DEFAULT true NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    requested_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT bot_restart_state_singleton_check CHECK (singleton),
    CONSTRAINT bot_restart_state_pkey PRIMARY KEY (singleton)
);

CREATE TABLE public.guild_prefixes (
    guild_id bigint NOT NULL,
    prefix text NOT NULL,
    author_id bigint,
    "time" timestamp with time zone,
    CONSTRAINT guild_prefixes_pkey PRIMARY KEY (guild_id, prefix)
);

CREATE TABLE public.command_config (
    id serial NOT NULL,
    guild_id bigint,
    channel_id bigint,
    name text,
    whitelist boolean,
    CONSTRAINT command_config_pkey PRIMARY KEY (id)
);
CREATE INDEX command_config_guild_id_idx ON public.command_config USING btree (guild_id);

CREATE TABLE public.command_disables (
    guild_id bigint NOT NULL,
    command text NOT NULL,
    channel_id bigint DEFAULT 0 NOT NULL,
    CONSTRAINT command_disables_pkey PRIMARY KEY (guild_id, command, channel_id)
);
CREATE INDEX command_disables_guild_channel_idx ON public.command_disables USING btree (guild_id, channel_id);

CREATE TABLE public.global_command_disables (
    target text NOT NULL,
    target_type text NOT NULL,
    disabled_by bigint,
    disabled_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT global_command_disables_target_type_check CHECK ((target_type = ANY (ARRAY['command'::text, 'cog'::text]))),
    CONSTRAINT global_command_disables_pkey PRIMARY KEY (target)
);
CREATE INDEX global_command_disables_type_idx ON public.global_command_disables USING btree (target_type);

CREATE TABLE public.guild_log_channels (
    guild_id bigint NOT NULL,
    event text NOT NULL,
    channel_id bigint NOT NULL,
    webhook_url text,
    CONSTRAINT guild_log_channels_pkey PRIMARY KEY (guild_id, event)
);
CREATE INDEX guild_log_channels_guild_idx ON public.guild_log_channels USING btree (guild_id);

CREATE TABLE public.guild_auto_reaction_channels (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_auto_reaction_channels_pkey PRIMARY KEY (guild_id, channel_id)
);
CREATE INDEX guild_auto_reaction_channels_channel_idx ON public.guild_auto_reaction_channels USING btree (channel_id, guild_id);

CREATE TABLE public.guild_boards (
    guild_id bigint NOT NULL,
    board_type text NOT NULL,
    channel_id bigint NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    threshold integer DEFAULT 3 NOT NULL,
    allow_nsfw boolean DEFAULT true NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    emoji_animated boolean DEFAULT false NOT NULL,
    emoji_set_by bigint,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_boards_board_type_check CHECK ((board_type = ANY (ARRAY['starboard'::text, 'clownboard'::text]))),
    CONSTRAINT guild_boards_check CHECK (((emoji_id IS NOT NULL) OR (NOT emoji_animated))),
    CONSTRAINT guild_boards_emoji_name_check CHECK ((length(emoji_name) > 0)),
    CONSTRAINT guild_boards_threshold_check CHECK ((threshold > 0)),
    CONSTRAINT guild_boards_pkey PRIMARY KEY (guild_id, board_type)
);
CREATE INDEX guild_boards_channel_idx ON public.guild_boards USING btree (channel_id, guild_id);
CREATE UNIQUE INDEX guild_boards_custom_emoji_unique_idx ON public.guild_boards USING btree (guild_id, emoji_id) WHERE (emoji_id IS NOT NULL);
CREATE UNIQUE INDEX guild_boards_unicode_emoji_unique_idx ON public.guild_boards USING btree (guild_id, emoji_name) WHERE (emoji_id IS NULL);

CREATE TABLE public.guild_board_blocks (
    guild_id bigint NOT NULL,
    board_type text NOT NULL,
    target_type text NOT NULL,
    target_id bigint NOT NULL,
    blocked_by bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_board_blocks_target_type_check CHECK ((target_type = ANY (ARRAY['user'::text, 'channel'::text]))),
    CONSTRAINT guild_board_blocks_pkey PRIMARY KEY (guild_id, board_type, target_type, target_id),
    CONSTRAINT guild_board_blocks_guild_id_board_type_fkey FOREIGN KEY (guild_id, board_type) REFERENCES public.guild_boards(guild_id, board_type) ON DELETE CASCADE
);
CREATE INDEX guild_board_blocks_target_idx ON public.guild_board_blocks USING btree (target_type, target_id, guild_id);

CREATE TABLE public.guild_board_entries (
    guild_id bigint NOT NULL,
    board_type text NOT NULL,
    source_channel_id bigint NOT NULL,
    source_message_id bigint NOT NULL,
    board_channel_id bigint NOT NULL,
    board_message_id bigint NOT NULL,
    reaction_count integer DEFAULT 0 NOT NULL,
    source_author_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_board_entries_reaction_count_check CHECK ((reaction_count >= 0)),
    CONSTRAINT guild_board_entries_pkey PRIMARY KEY (guild_id, board_type, source_message_id),
    CONSTRAINT guild_board_entries_guild_id_board_type_fkey FOREIGN KEY (guild_id, board_type) REFERENCES public.guild_boards(guild_id, board_type) ON DELETE CASCADE
);
CREATE UNIQUE INDEX guild_board_entries_message_unique_idx ON public.guild_board_entries USING btree (board_message_id);
CREATE INDEX guild_board_entries_source_channel_idx ON public.guild_board_entries USING btree (guild_id, source_channel_id, source_message_id);

CREATE TABLE public.guild_hourly_posts (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    images boolean DEFAULT true NOT NULL,
    gifs boolean DEFAULT true NOT NULL,
    videos boolean DEFAULT true NOT NULL,
    interval_minutes integer DEFAULT 60 NOT NULL,
    next_post_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_hourly_posts_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.guild_hourly_post_blocks (
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    blocked_by bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_hourly_post_blocks_pkey PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX guild_hourly_post_blocks_user_idx ON public.guild_hourly_post_blocks USING btree (user_id, guild_id);

CREATE TABLE public.custom_roles (
    guild_id bigint NOT NULL,
    role_id bigint NOT NULL,
    created_by bigint NOT NULL,
    booster_only boolean DEFAULT false NOT NULL,
    emoji text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT custom_roles_pkey PRIMARY KEY (guild_id, role_id)
);
CREATE INDEX custom_roles_guild_idx ON public.custom_roles USING btree (guild_id);

CREATE TABLE public.custom_role_assignments (
    guild_id bigint NOT NULL,
    role_id bigint NOT NULL,
    user_id bigint NOT NULL,
    assigned_by bigint NOT NULL,
    assigned_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT custom_role_assignments_pkey PRIMARY KEY (guild_id, role_id, user_id)
);
CREATE INDEX custom_role_assignments_role_idx ON public.custom_role_assignments USING btree (guild_id, role_id);
CREATE INDEX custom_role_assignments_user_idx ON public.custom_role_assignments USING btree (guild_id, user_id);

CREATE TABLE public.pinboard_pins (
    message_id bigint,
    author_id bigint,
    target_id bigint,
    guild_id bigint,
    channel_id bigint
);
CREATE INDEX pinboard_pins_guild_idx ON public.pinboard_pins USING btree (guild_id);
CREATE UNIQUE INDEX pinboard_pins_message_idx ON public.pinboard_pins USING btree (message_id);

CREATE TABLE public.tags (
    id serial NOT NULL,
    guild_id bigint NOT NULL,
    name text NOT NULL,
    content text NOT NULL,
    aliases text[] DEFAULT '{}'::text[] NOT NULL,
    author_id bigint NOT NULL,
    claimed boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    claimed_at timestamp with time zone,
    uses bigint DEFAULT 0 NOT NULL,
    CONSTRAINT tags_uses_check CHECK ((uses >= 0)),
    CONSTRAINT tags_pkey PRIMARY KEY (id)
);
CREATE INDEX tags_guild_author_idx ON public.tags USING btree (guild_id, author_id);
CREATE UNIQUE INDEX tags_guild_name_idx ON public.tags USING btree (guild_id, lower(name));
CREATE UNIQUE INDEX tags_id_unique_idx ON public.tags USING btree (id);
