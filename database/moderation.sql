CREATE TABLE public.global_user_blocks (
    user_id bigint NOT NULL,
    blocked_by bigint,
    blocked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT global_user_blocks_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.command_vips (
    user_id bigint PRIMARY KEY
);

CREATE TABLE public.channel_locks (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    had_overwrite boolean NOT NULL,
    allow_bits bigint DEFAULT 0 NOT NULL,
    deny_bits bigint DEFAULT 0 NOT NULL,
    locked_by bigint,
    locked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT channel_locks_pkey PRIMARY KEY (guild_id, channel_id)
);
CREATE INDEX channel_locks_guild_idx ON public.channel_locks USING btree (guild_id);

CREATE TABLE public.guild_protection (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    protection_role_id bigint,
    enabled boolean DEFAULT true NOT NULL,
    response_mode text DEFAULT 'both'::text NOT NULL,
    allowed_vanity_code text,
    configured_by bigint,
    updated_by bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_protection_response_mode_check CHECK ((response_mode = ANY (ARRAY['warn'::text, 'lock'::text, 'both'::text]))),
    CONSTRAINT guild_protection_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.guild_protection_incidents (
    id bigserial NOT NULL,
    guild_id bigint NOT NULL,
    actor_id bigint NOT NULL,
    target_id bigint,
    trigger text NOT NULL,
    audit_entry_id bigint,
    response_mode text NOT NULL,
    contained boolean DEFAULT false NOT NULL,
    details text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_protection_incidents_response_mode_check CHECK ((response_mode = ANY (ARRAY['warn'::text, 'lock'::text, 'both'::text]))),
    CONSTRAINT guild_protection_incidents_pkey PRIMARY KEY (id)
);
CREATE INDEX guild_protection_incidents_actor_created_idx ON public.guild_protection_incidents USING btree (actor_id, created_at DESC);
CREATE UNIQUE INDEX guild_protection_incidents_audit_idx ON public.guild_protection_incidents USING btree (guild_id, audit_entry_id, trigger) WHERE (audit_entry_id IS NOT NULL);
CREATE INDEX guild_protection_incidents_guild_created_idx ON public.guild_protection_incidents USING btree (guild_id, created_at DESC);

CREATE TABLE public.guild_protection_locks (
    guild_id bigint NOT NULL,
    user_id bigint NOT NULL,
    role_ids bigint[] DEFAULT '{}'::bigint[] NOT NULL,
    trigger text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_protection_locks_pkey PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX guild_protection_locks_user_idx ON public.guild_protection_locks USING btree (user_id);

CREATE TABLE public.guild_protection_triggers (
    guild_id bigint NOT NULL,
    trigger text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    threshold integer NOT NULL,
    window_seconds integer NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guild_protection_triggers_threshold_check CHECK ((threshold > 0)),
    CONSTRAINT guild_protection_triggers_window_seconds_check CHECK ((window_seconds > 0)),
    CONSTRAINT guild_protection_triggers_pkey PRIMARY KEY (guild_id, trigger),
    CONSTRAINT guild_protection_triggers_guild_id_fkey FOREIGN KEY (guild_id) REFERENCES public.guild_protection(guild_id) ON DELETE CASCADE
);

CREATE TABLE public.honeypot_channels (
    guild_id bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_template text NOT NULL DEFAULT 'Sending a message in this channel will immediately ban you from the server.',
    warning_message_id bigint,
    message_content text NOT NULL DEFAULT '',
    embed_title text NOT NULL DEFAULT 'Watch your step!',
    embed_color integer CHECK (embed_color BETWEEN 0 AND 16777215),
    embed_footer text NOT NULL DEFAULT '',
    CONSTRAINT honeypot_channels_pkey PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE public.plonks (
    id serial NOT NULL,
    guild_id bigint,
    entity_id bigint,
    CONSTRAINT plonks_entity_id_key UNIQUE (entity_id),
    CONSTRAINT plonks_pkey PRIMARY KEY (id)
);
CREATE INDEX plonks_entity_id_idx ON public.plonks USING btree (entity_id);
CREATE INDEX plonks_guild_id_idx ON public.plonks USING btree (guild_id);
