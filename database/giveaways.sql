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
