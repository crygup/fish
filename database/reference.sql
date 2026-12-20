CREATE TABLE public.added_pokemon (
    name text NOT NULL,
    created_at timestamp with time zone,
    CONSTRAINT added_pokemon_pkey PRIMARY KEY (name)
);

CREATE TABLE public.roblox_templates (
    asset_id bigint NOT NULL,
    image_url text NOT NULL,
    item_name text DEFAULT ''::text NOT NULL,
    extra jsonb DEFAULT '{}'::jsonb,
    cached_at timestamp with time zone DEFAULT now(),
    CONSTRAINT roblox_templates_pkey PRIMARY KEY (asset_id)
);

CREATE TABLE public.ror2_enemies (
    id serial NOT NULL,
    internal_name text NOT NULL,
    name text,
    type text,
    lore text,
    stats jsonb DEFAULT '{}'::jsonb,
    extra jsonb DEFAULT '{}'::jsonb,
    img_url text,
    CONSTRAINT ror2_enemies_pkey PRIMARY KEY (internal_name)
);

CREATE TABLE public.ror2_items (
    id serial NOT NULL,
    internal_name text NOT NULL,
    name text,
    desc_short text,
    desc_full text,
    rarity text,
    categories text[] DEFAULT '{}'::text[],
    achievement_locked text,
    stats jsonb DEFAULT '{}'::jsonb,
    lore text,
    desc_full_info text,
    corrupted_iname text,
    extra jsonb DEFAULT '{}'::jsonb,
    CONSTRAINT ror2_items_pkey PRIMARY KEY (internal_name)
);
