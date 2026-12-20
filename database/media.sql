CREATE TABLE public.download_events (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    channel_id bigint,
    site text NOT NULL,
    auto_download boolean DEFAULT false NOT NULL,
    downloaded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT download_events_site_check CHECK ((site <> ''::text)),
    CONSTRAINT download_events_pkey PRIMARY KEY (id)
);
CREATE INDEX download_events_guild_downloaded_idx ON public.download_events USING btree (guild_id, downloaded_at DESC);
CREATE INDEX download_events_user_downloaded_idx ON public.download_events USING btree (user_id, downloaded_at DESC);

CREATE TABLE public.download_stats (
    user_id bigint NOT NULL,
    site text NOT NULL,
    downloads bigint DEFAULT 0 NOT NULL,
    first_downloaded_at timestamp with time zone DEFAULT now() NOT NULL,
    last_downloaded_at timestamp with time zone DEFAULT now() NOT NULL,
    auto_download boolean DEFAULT false NOT NULL,
    CONSTRAINT download_stats_downloads_check CHECK ((downloads >= 0)),
    CONSTRAINT download_stats_site_check CHECK ((site <> ''::text)),
    CONSTRAINT download_stats_pkey PRIMARY KEY (user_id, site, auto_download)
);
CREATE INDEX download_stats_site_idx ON public.download_stats USING btree (site, downloads DESC);

CREATE TABLE public.post_library_blocks (
    user_id bigint NOT NULL,
    blocked_uploader_id bigint NOT NULL,
    blocked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT post_library_blocks_not_self CHECK ((user_id <> blocked_uploader_id)),
    CONSTRAINT post_library_blocks_pkey PRIMARY KEY (user_id, blocked_uploader_id)
);
CREATE INDEX post_library_blocks_uploader_idx ON public.post_library_blocks USING btree (blocked_uploader_id, user_id);

CREATE TABLE public.post_upload_blocks (
    user_id bigint NOT NULL,
    blocked_by bigint,
    blocked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT post_upload_blocks_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.post_library_deleted_ids (
    library_id bigint NOT NULL,
    deleted_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT post_library_deleted_ids_pkey PRIMARY KEY (library_id)
);

CREATE TABLE public.post_uploads (
    id bigserial NOT NULL,
    source_url text,
    filename text NOT NULL,
    review_message_id bigint,
    uploader_id bigint NOT NULL,
    source_guild_id bigint,
    source_channel_id bigint,
    status text DEFAULT 'pending'::text NOT NULL,
    approved_by bigint,
    denied_by bigint,
    denial_reason text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    reviewed_at timestamp with time zone,
    library_id bigint,
    CONSTRAINT post_uploads_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'denied'::text]))),
    CONSTRAINT post_uploads_pkey PRIMARY KEY (id)
);
ALTER TABLE public.post_uploads
    ADD CONSTRAINT post_uploads_approved_source_discord CHECK (((status <> 'approved'::text) OR (source_url ~ '^https://(cdn\.discordapp\.com|media\.discordapp\.net)/'::text))) NOT VALID;
ALTER TABLE public.post_uploads
    ADD CONSTRAINT post_uploads_approved_source_required CHECK (((status <> 'approved'::text) OR (source_url IS NOT NULL))) NOT VALID;
CREATE INDEX post_uploads_approved_uploader_idx ON public.post_uploads USING btree (status, uploader_id, id);
CREATE UNIQUE INDEX post_uploads_library_id_idx ON public.post_uploads USING btree (library_id) WHERE (library_id IS NOT NULL);
CREATE INDEX post_uploads_status_idx ON public.post_uploads USING btree (status, id);
CREATE INDEX post_uploads_uploader_idx ON public.post_uploads USING btree (uploader_id, status);

CREATE TABLE public.post_aliases (
    post_id bigint NOT NULL,
    user_id bigint NOT NULL,
    alias text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT post_aliases_alias_length CHECK (((char_length(btrim(alias)) >= 1) AND (char_length(btrim(alias)) <= 100))),
    CONSTRAINT post_aliases_pkey PRIMARY KEY (user_id, post_id),
    CONSTRAINT post_aliases_post_id_fkey FOREIGN KEY (post_id) REFERENCES public.post_uploads(id) ON DELETE CASCADE
);
CREATE INDEX post_aliases_post_idx ON public.post_aliases USING btree (post_id);
CREATE UNIQUE INDEX post_aliases_user_alias_idx ON public.post_aliases USING btree (user_id, lower(btrim(alias)));

CREATE TABLE public.post_library_hides (
    user_id bigint NOT NULL,
    post_id bigint NOT NULL,
    hidden_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT post_library_hides_pkey PRIMARY KEY (user_id, post_id),
    CONSTRAINT post_library_hides_post_id_fkey FOREIGN KEY (post_id) REFERENCES public.post_uploads(id) ON DELETE CASCADE
);
CREATE INDEX post_library_hides_post_idx ON public.post_library_hides USING btree (post_id);

CREATE TABLE public.video_library_blocks (
    user_id bigint NOT NULL,
    blocked_uploader_id bigint NOT NULL,
    blocked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT video_library_blocks_not_self CHECK ((user_id <> blocked_uploader_id)),
    CONSTRAINT video_library_blocks_pkey PRIMARY KEY (user_id, blocked_uploader_id)
);
CREATE INDEX video_library_blocks_uploader_idx ON public.video_library_blocks USING btree (blocked_uploader_id, user_id);

CREATE TABLE public.video_upload_blocks (
    user_id bigint NOT NULL,
    blocked_by bigint,
    blocked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT video_upload_blocks_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.video_library_deleted_ids (
    library_id bigint NOT NULL,
    deleted_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT video_library_deleted_ids_pkey PRIMARY KEY (library_id)
);

CREATE TABLE public.video_uploads (
    id bigserial NOT NULL,
    source_url text,
    filename text NOT NULL,
    review_message_id bigint,
    uploader_id bigint NOT NULL,
    source_guild_id bigint,
    source_channel_id bigint,
    status text DEFAULT 'pending'::text NOT NULL,
    approved_by bigint,
    denied_by bigint,
    denial_reason text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    reviewed_at timestamp with time zone,
    library_id bigint,
    CONSTRAINT video_uploads_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'denied'::text]))),
    CONSTRAINT video_uploads_pkey PRIMARY KEY (id)
);
ALTER TABLE public.video_uploads
    ADD CONSTRAINT video_uploads_approved_source_discord CHECK (((status <> 'approved'::text) OR (source_url ~ '^https://(cdn\.discordapp\.com|media\.discordapp\.net)/'::text))) NOT VALID;
ALTER TABLE public.video_uploads
    ADD CONSTRAINT video_uploads_approved_source_required CHECK (((status <> 'approved'::text) OR (source_url IS NOT NULL))) NOT VALID;
CREATE INDEX video_uploads_approved_uploader_idx ON public.video_uploads USING btree (status, uploader_id, id);
CREATE UNIQUE INDEX video_uploads_library_id_idx ON public.video_uploads USING btree (library_id) WHERE (library_id IS NOT NULL);
CREATE INDEX video_uploads_status_idx ON public.video_uploads USING btree (status, id);
CREATE INDEX video_uploads_uploader_idx ON public.video_uploads USING btree (uploader_id, status);

CREATE TABLE public.video_aliases (
    video_id bigint NOT NULL,
    user_id bigint NOT NULL,
    alias text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT video_aliases_alias_length CHECK (((char_length(btrim(alias)) >= 1) AND (char_length(btrim(alias)) <= 100))),
    CONSTRAINT video_aliases_pkey PRIMARY KEY (user_id, video_id),
    CONSTRAINT video_aliases_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.video_uploads(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX video_aliases_user_alias_idx ON public.video_aliases USING btree (user_id, lower(btrim(alias)));
CREATE INDEX video_aliases_video_idx ON public.video_aliases USING btree (video_id);

CREATE TABLE public.video_library_hides (
    user_id bigint NOT NULL,
    video_id bigint NOT NULL,
    hidden_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT video_library_hides_pkey PRIMARY KEY (user_id, video_id),
    CONSTRAINT video_library_hides_video_id_fkey FOREIGN KEY (video_id) REFERENCES public.video_uploads(id) ON DELETE CASCADE
);
CREATE INDEX video_library_hides_video_idx ON public.video_library_hides USING btree (video_id);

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
