-- JSON-managed offers come from the shop catalog, not SQL seed rows.
CREATE TABLE public.badge_catalog (
    badge_key text NOT NULL,
    category text NOT NULL,
    display_name text NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    is_custom boolean DEFAULT false NOT NULL,
    unicode boolean DEFAULT true NOT NULL,
    animated boolean DEFAULT false NOT NULL,
    price bigint,
    enabled boolean DEFAULT true NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    catalog_managed boolean DEFAULT false NOT NULL,
    CONSTRAINT badge_catalog_category_check CHECK ((category = ANY (ARRAY['stat'::text, 'purchase'::text]))),
    CONSTRAINT badge_catalog_check CHECK (((category = 'stat'::text) OR (price IS NOT NULL))),
    CONSTRAINT badge_catalog_price_check CHECK (((price IS NULL) OR (price > 0))),
    CONSTRAINT badge_catalog_pkey PRIMARY KEY (badge_key)
);

CREATE TABLE public.user_badges (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    is_custom boolean NOT NULL,
    unicode boolean DEFAULT false NOT NULL,
    animated boolean DEFAULT false NOT NULL,
    badge_key text DEFAULT 'custom'::text NOT NULL,
    text text NOT NULL,
    badge_source text DEFAULT 'owner'::text NOT NULL,
    catalog_key text,
    purchase_price bigint DEFAULT 0 NOT NULL,
    purchase_guild_id bigint,
    active boolean DEFAULT true NOT NULL,
    revoked_at timestamp with time zone,
    refund_amount bigint DEFAULT 0 NOT NULL,
    revocation_reason text,
    CONSTRAINT user_badges_badge_source_check CHECK ((badge_source = ANY (ARRAY['owner'::text, 'stat'::text, 'purchase'::text]))),
    CONSTRAINT user_badges_check CHECK (((is_custom AND (emoji_id IS NOT NULL) AND (NOT unicode)) OR ((NOT is_custom) AND (emoji_id IS NULL) AND unicode))),
    CONSTRAINT user_badges_purchase_price_check CHECK ((purchase_price >= 0)),
    CONSTRAINT user_badges_refund_amount_check CHECK ((refund_amount >= 0)),
    CONSTRAINT user_badges_pkey PRIMARY KEY (id)
);
CREATE INDEX user_badges_active_idx ON public.user_badges USING btree (user_id, id DESC) WHERE active;
CREATE INDEX user_badges_catalog_idx ON public.user_badges USING btree (catalog_key, active, id DESC);
CREATE INDEX user_badges_user_idx ON public.user_badges USING btree (user_id, id DESC);
CREATE UNIQUE INDEX user_badges_user_key_idx ON public.user_badges USING btree (user_id, badge_key);

CREATE TABLE public.user_badge_orders (
    user_id bigint NOT NULL,
    badge_keys text[] DEFAULT ARRAY[]::text[] NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT user_badge_orders_pkey PRIMARY KEY (user_id)
);
CREATE INDEX user_badge_orders_updated_idx ON public.user_badge_orders USING btree (updated_at DESC);

CREATE TABLE public.color_catalog (
    color_key text NOT NULL,
    display_name text NOT NULL,
    hex_value text NOT NULL,
    price bigint NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    catalog_managed boolean DEFAULT false NOT NULL,
    CONSTRAINT color_catalog_price_check CHECK ((price > 0)),
    CONSTRAINT color_catalog_pkey PRIMARY KEY (color_key)
);

CREATE TABLE public.user_colors (
    user_id bigint NOT NULL,
    color_key text NOT NULL,
    hex_value text NOT NULL,
    purchase_price bigint NOT NULL,
    active boolean DEFAULT true NOT NULL,
    equipped boolean DEFAULT false NOT NULL,
    purchased_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT user_colors_purchase_price_check CHECK ((purchase_price > 0)),
    CONSTRAINT user_colors_pkey PRIMARY KEY (user_id, color_key),
    CONSTRAINT user_colors_color_key_fkey FOREIGN KEY (color_key) REFERENCES public.color_catalog(color_key),
    CONSTRAINT user_colors_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id)
);
CREATE INDEX user_colors_active_idx ON public.user_colors USING btree (user_id, purchased_at DESC) WHERE active;
CREATE UNIQUE INDEX user_colors_one_equipped_idx ON public.user_colors USING btree (user_id) WHERE (active AND equipped);

CREATE TABLE public.ring_catalog (
    ring_key text NOT NULL,
    display_name text NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    unicode boolean DEFAULT true NOT NULL,
    animated boolean DEFAULT false NOT NULL,
    display text NOT NULL,
    price bigint NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    catalog_managed boolean DEFAULT false NOT NULL,
    CONSTRAINT ring_catalog_price_check CHECK ((price > 0)),
    CONSTRAINT ring_catalog_pkey PRIMARY KEY (ring_key)
);

CREATE TABLE public.user_rings (
    user_id bigint NOT NULL,
    ring_key text NOT NULL,
    quantity bigint DEFAULT 0 NOT NULL,
    equipped_count bigint DEFAULT 0 NOT NULL,
    purchased_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT user_rings_check CHECK (((equipped_count = ANY (ARRAY[(0)::bigint, (1)::bigint])) AND (equipped_count <= quantity))),
    CONSTRAINT user_rings_quantity_check CHECK ((quantity >= 0)),
    CONSTRAINT user_rings_pkey PRIMARY KEY (user_id, ring_key),
    CONSTRAINT user_rings_ring_key_fkey FOREIGN KEY (ring_key) REFERENCES public.ring_catalog(ring_key),
    CONSTRAINT user_rings_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id)
);
CREATE INDEX user_rings_inventory_idx ON public.user_rings USING btree (user_id, updated_at DESC) WHERE (quantity > 0);
CREATE UNIQUE INDEX user_rings_one_equipped_idx ON public.user_rings USING btree (user_id) WHERE (equipped_count > 0);

CREATE TABLE public.title_catalog (
    title_key text NOT NULL,
    display_name text NOT NULL,
    price bigint NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    category text DEFAULT 'Misc titles'::text NOT NULL,
    catalog_managed boolean DEFAULT false NOT NULL,
    CONSTRAINT title_catalog_price_check CHECK ((price > 0)),
    CONSTRAINT title_catalog_pkey PRIMARY KEY (title_key)
);

CREATE TABLE public.user_titles (
    user_id bigint NOT NULL,
    title_key text NOT NULL,
    text text NOT NULL,
    purchase_price bigint NOT NULL,
    active boolean DEFAULT true NOT NULL,
    purchased_at timestamp with time zone DEFAULT now() NOT NULL,
    equipped boolean DEFAULT false NOT NULL,
    CONSTRAINT user_titles_purchase_price_check CHECK ((purchase_price > 0)),
    CONSTRAINT user_titles_pkey PRIMARY KEY (user_id, title_key),
    CONSTRAINT user_titles_title_key_fkey FOREIGN KEY (title_key) REFERENCES public.title_catalog(title_key)
);
CREATE INDEX user_titles_active_idx ON public.user_titles USING btree (user_id, purchased_at DESC) WHERE active;
CREATE UNIQUE INDEX user_titles_one_equipped_idx ON public.user_titles USING btree (user_id) WHERE (active AND equipped);

CREATE TABLE public.user_racing_emojis (
    user_id bigint NOT NULL,
    emoji_key text NOT NULL,
    emoji_name text NOT NULL,
    emoji_id bigint,
    unicode boolean DEFAULT true NOT NULL,
    animated boolean DEFAULT false NOT NULL,
    display text NOT NULL,
    category text NOT NULL,
    purchase_price bigint NOT NULL,
    purchase_guild_id bigint,
    active boolean DEFAULT true NOT NULL,
    equipped boolean DEFAULT false NOT NULL,
    purchased_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT user_racing_emojis_purchase_price_check CHECK ((purchase_price > 0)),
    CONSTRAINT user_racing_emojis_pkey PRIMARY KEY (user_id, emoji_key),
    CONSTRAINT user_racing_emojis_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id)
);
CREATE INDEX user_racing_emojis_active_idx ON public.user_racing_emojis USING btree (user_id, purchased_at DESC) WHERE active;
CREATE UNIQUE INDEX user_racing_emojis_one_equipped_idx ON public.user_racing_emojis USING btree (user_id) WHERE (active AND equipped);
