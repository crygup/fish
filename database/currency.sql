CREATE TABLE public.currency_wallets (
    user_id bigint NOT NULL,
    balance bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT currency_wallets_balance_check CHECK (((balance >= 0) AND (balance <= '9000000000000000000'::bigint))),
    CONSTRAINT currency_wallets_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.currency_claims (
    user_id bigint NOT NULL,
    claim_type text NOT NULL,
    period_start date NOT NULL,
    base_amount bigint NOT NULL,
    bonus_amount bigint DEFAULT 0 NOT NULL,
    claimed_at timestamp with time zone DEFAULT now() NOT NULL,
    streak integer DEFAULT 0 NOT NULL,
    streak_bonus_amount bigint DEFAULT 0 NOT NULL,
    CONSTRAINT currency_claims_base_amount_check CHECK ((base_amount > 0)),
    CONSTRAINT currency_claims_bonus_amount_check CHECK ((bonus_amount >= 0)),
    CONSTRAINT currency_claims_claim_type_check CHECK ((claim_type = ANY (ARRAY['daily'::text, 'weekly'::text]))),
    CONSTRAINT currency_claims_streak_bonus_amount_check CHECK ((streak_bonus_amount >= 0)),
    CONSTRAINT currency_claims_streak_check CHECK ((streak >= 0)),
    CONSTRAINT currency_claims_pkey PRIMARY KEY (user_id, claim_type, period_start),
    CONSTRAINT currency_claims_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);

CREATE TABLE public.currency_daily_rewards (
    user_id bigint NOT NULL,
    source text NOT NULL,
    period_start date NOT NULL,
    amount bigint NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT currency_daily_rewards_amount_check CHECK ((amount >= 0)),
    CONSTRAINT currency_daily_rewards_pkey PRIMARY KEY (user_id, source, period_start),
    CONSTRAINT currency_daily_rewards_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);

CREATE TABLE public.currency_gambling_stats (
    user_id bigint NOT NULL,
    total_wagered numeric(38,0) DEFAULT 0 NOT NULL,
    total_earned numeric(38,0) DEFAULT 0 NOT NULL,
    total_lost numeric(38,0) DEFAULT 0 NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT currency_gambling_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT currency_gambling_stats_total_earned_check CHECK ((total_earned >= 0)),
    CONSTRAINT currency_gambling_stats_total_lost_check CHECK ((total_lost >= 0)),
    CONSTRAINT currency_gambling_stats_total_wagered_check CHECK ((total_wagered >= 0)),
    CONSTRAINT currency_gambling_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT currency_gambling_stats_pkey PRIMARY KEY (user_id),
    CONSTRAINT currency_gambling_stats_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);
CREATE INDEX currency_gambling_stats_wins_idx ON public.currency_gambling_stats USING btree (wins DESC, user_id);

CREATE TABLE public.currency_transactions (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    amount bigint NOT NULL,
    source text NOT NULL,
    reference_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT currency_transactions_amount_check CHECK ((amount <> 0)),
    CONSTRAINT currency_transactions_pkey PRIMARY KEY (id),
    CONSTRAINT currency_transactions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX currency_transactions_reference_idx ON public.currency_transactions USING btree (user_id, reference_key) WHERE (reference_key IS NOT NULL);
CREATE INDEX currency_transactions_user_created_idx ON public.currency_transactions USING btree (user_id, created_at DESC);

CREATE TABLE public.currency_wagers (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    source text NOT NULL,
    stake bigint,
    status text DEFAULT 'open'::text NOT NULL,
    payout bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    settled_at timestamp with time zone,
    round_id bigint,
    last_active_at timestamp with time zone,
    pending_payout bigint,
    pending_stats boolean,
    CONSTRAINT currency_wagers_check CHECK ((((status = 'open'::text) AND (payout = 0) AND (settled_at IS NULL)) OR ((status = 'lost'::text) AND (payout = 0) AND (settled_at IS NOT NULL)) OR ((status = 'cashed_out'::text) AND (payout > 0) AND (settled_at IS NOT NULL)))),
    CONSTRAINT currency_wagers_payout_check CHECK (payout >= 0 AND (payout <= 1000000000000000000 OR (stake IS NOT NULL AND payout = stake))),
    CONSTRAINT currency_wagers_status_check CHECK ((status = ANY (ARRAY['open'::text, 'lost'::text, 'cashed_out'::text]))),
    CONSTRAINT currency_wagers_pkey PRIMARY KEY (id),
    CONSTRAINT currency_wagers_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);
ALTER TABLE public.currency_wagers
    ADD CONSTRAINT currency_wagers_stake_limit_check CHECK ((stake >= 10)) NOT VALID;
CREATE INDEX currency_wagers_user_created_idx ON public.currency_wagers USING btree (user_id, created_at DESC);
CREATE INDEX currency_wagers_open_round_idx ON public.currency_wagers (COALESCE(round_id, id)) WHERE status = 'open';

CREATE TABLE public.birthday_rewards (
    user_id bigint NOT NULL,
    last_awarded_on date NOT NULL,
    CONSTRAINT birthday_rewards_pkey PRIMARY KEY (user_id)
);

-- Keep only an expiring pseudonymous marker after account deletion.
CREATE TABLE public.reward_cooldowns (
    subject_hash text PRIMARY KEY,
    eligible_at timestamptz NOT NULL
);
CREATE INDEX reward_cooldowns_expiry_idx ON public.reward_cooldowns (eligible_at);

CREATE TABLE public.lottery_rounds (
    round_start timestamp with time zone NOT NULL,
    prize_pool bigint DEFAULT 1000 NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    winning_ticket character(6),
    winner_user_id bigint,
    drawn_at timestamp with time zone,
    CONSTRAINT lottery_rounds_check CHECK ((((status = 'open'::text) AND (winning_ticket IS NULL) AND (winner_user_id IS NULL) AND (drawn_at IS NULL)) OR ((status = 'no_winner'::text) AND (winning_ticket IS NULL) AND (winner_user_id IS NULL) AND (drawn_at IS NOT NULL)) OR ((status = 'drawn'::text) AND (winning_ticket IS NOT NULL) AND (drawn_at IS NOT NULL)))),
    CONSTRAINT lottery_rounds_prize_pool_check CHECK (((prize_pool >= 1000) AND (prize_pool <= '9000000000000000000'::bigint))),
    CONSTRAINT lottery_rounds_status_check CHECK ((status = ANY (ARRAY['open'::text, 'drawn'::text, 'no_winner'::text]))),
    CONSTRAINT lottery_rounds_pkey PRIMARY KEY (round_start),
    CONSTRAINT lottery_rounds_winner_user_id_fkey FOREIGN KEY (winner_user_id) REFERENCES public.currency_wallets(user_id) ON DELETE SET NULL
);

CREATE TABLE public.lottery_tickets (
    id bigserial NOT NULL,
    round_start timestamp with time zone NOT NULL,
    user_id bigint NOT NULL,
    ticket_digits character(6) NOT NULL,
    purchased_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lottery_tickets_ticket_digits_check CHECK ((ticket_digits ~ '^[0-9]{6}$'::text)),
    CONSTRAINT lottery_tickets_pkey PRIMARY KEY (id),
    CONSTRAINT lottery_tickets_round_start_ticket_digits_key UNIQUE (round_start, ticket_digits),
    CONSTRAINT lottery_tickets_round_start_fkey FOREIGN KEY (round_start) REFERENCES public.lottery_rounds(round_start) ON DELETE CASCADE,
    CONSTRAINT lottery_tickets_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.currency_wallets(user_id) ON DELETE CASCADE
);
CREATE INDEX lottery_tickets_user_round_idx ON public.lottery_tickets USING btree (user_id, round_start);
