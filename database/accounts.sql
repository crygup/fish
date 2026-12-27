CREATE TABLE public.accounts (
    user_id bigint NOT NULL,
    lastfm text,
    lastfm_session_key text,
    steam text,
    roblox text,
    genshin text,
    letterboxd text,
    spotify text,
    spotify_refresh_token text,
    anilist text,
    anilist_access_token text,
    CONSTRAINT accounts_pkey PRIMARY KEY (user_id)
);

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

CREATE TABLE public.oauth_states (
    state_hash text NOT NULL,
    code_verifier text NOT NULL,
    redirect_uri text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT oauth_states_pkey PRIMARY KEY (state_hash)
);
CREATE INDEX oauth_states_expires_at_idx ON public.oauth_states USING btree (expires_at);

CREATE TABLE public.web_sessions (
    session_id_hash text NOT NULL,
    user_id bigint NOT NULL,
    discord_access_token text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT web_sessions_pkey PRIMARY KEY (session_id_hash)
);
CREATE INDEX web_sessions_expires_at_idx ON public.web_sessions USING btree (expires_at);

CREATE TABLE public.banned_ips (
    ip text NOT NULL,
    banned_at timestamp with time zone DEFAULT now(),
    CONSTRAINT banned_ips_pkey PRIMARY KEY (ip)
);
