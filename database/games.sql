CREATE TABLE public.click_totals (
    id boolean DEFAULT true NOT NULL,
    clicks bigint DEFAULT 0 NOT NULL,
    CONSTRAINT click_totals_clicks_check CHECK ((clicks >= 0)),
    CONSTRAINT click_totals_id_check CHECK (id),
    CONSTRAINT click_totals_pkey PRIMARY KEY (id)
);
INSERT INTO public.click_totals (id, clicks) VALUES (true, 0);

CREATE TABLE public.click_guild_totals (
    guild_id bigint NOT NULL,
    clicks bigint DEFAULT 0 NOT NULL,
    CONSTRAINT click_guild_totals_clicks_check CHECK ((clicks >= 0)),
    CONSTRAINT click_guild_totals_pkey PRIMARY KEY (guild_id)
);

CREATE TABLE public.click_user_totals (
    user_id bigint NOT NULL,
    clicks bigint DEFAULT 0 NOT NULL,
    CONSTRAINT click_user_totals_clicks_check CHECK ((clicks >= 0)),
    CONSTRAINT click_user_totals_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.click_user_guild_totals (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    clicks bigint DEFAULT 0 NOT NULL,
    CONSTRAINT click_user_guild_totals_clicks_check CHECK ((clicks >= 0)),
    CONSTRAINT click_user_guild_totals_pkey PRIMARY KEY (user_id, guild_id)
);

-- One save per player, shared by every guild and DM. The interaction high-water
-- mark deduplicates button deliveries; revision invalidates stale confirmations.
CREATE TABLE public.click_reefs (
    user_id bigint PRIMARY KEY,
    state jsonb NOT NULL CHECK (jsonb_typeof(state) = 'object'),
    revision bigint NOT NULL,
    last_interaction_id bigint NOT NULL,
    last_tap_ms bigint NOT NULL DEFAULT 0,
    paused_at bigint
);

-- Server unlocks and reward timers never contain participant IDs.
CREATE TABLE public.click_reef_projects (
    guild_id bigint PRIMARY KEY,
    completed integer NOT NULL DEFAULT 0 CHECK (completed >= 0),
    progress bigint NOT NULL DEFAULT 0 CHECK (progress >= 0),
    boost_until bigint NOT NULL DEFAULT 0 CHECK (boost_until >= 0),
    claim_week integer NOT NULL DEFAULT -1,
    claimed smallint NOT NULL DEFAULT 0 CHECK (claimed BETWEEN 0 AND 15),
    species text[] NOT NULL DEFAULT '{}'
);
CREATE TABLE public.click_reef_contributions (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL,
    stage integer NOT NULL CHECK (stage >= 0),
    amount bigint NOT NULL CHECK (amount > 0),
    PRIMARY KEY (user_id, guild_id)
);
CREATE INDEX click_reef_guild ON public.click_reef_contributions (guild_id);

-- One score per player, week and server (0 for play without a server).
-- The Monday UTC week index lets personal and server erasure remove the
-- same row, without a second copy of the user's scores for global rankings.
CREATE TABLE public.click_reef_weeks (
    user_id bigint NOT NULL,
    guild_id bigint NOT NULL CHECK (guild_id >= 0),
    week integer NOT NULL,
    clicks bigint NOT NULL DEFAULT 0 CHECK (clicks >= 0),
    taps integer NOT NULL DEFAULT 0 CHECK (taps >= 0),
    discoveries integer NOT NULL DEFAULT 0 CHECK (discoveries >= 0),
    companions text[] NOT NULL DEFAULT '{}',
    fastest bigint CHECK (fastest > 0),
    contributions bigint NOT NULL DEFAULT 0 CHECK (contributions >= 0),
    expeditions integer NOT NULL DEFAULT 0 CHECK (expeditions >= 0),
    crew_from integer CHECK (crew_from BETWEEN 0 AND expeditions),
    festival integer NOT NULL DEFAULT 0 CHECK (festival >= 0),
    PRIMARY KEY (user_id, guild_id, week)
);
CREATE INDEX click_reef_week_guild ON public.click_reef_weeks (week, guild_id);

-- Pause production, including when a preference changes outside Discord.
-- Moving the accrual cursor forward preserves earnings from before the pause.
CREATE FUNCTION public.pause_click_reef() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    enabled boolean := NEW.tracking_enabled AND NEW.game_tracking_enabled;
    stamp bigint;
BEGIN
    IF TG_OP = 'UPDATE' AND enabled = (OLD.tracking_enabled AND OLD.game_tracking_enabled) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('reef:' || NEW.user_id, 0));
    stamp := floor(extract(epoch FROM clock_timestamp()));
    IF enabled THEN
        UPDATE public.click_reefs
        SET state = jsonb_set(state, '{last}', to_jsonb(
                (state->>'last')::bigint + greatest(0, stamp - paused_at))),
            paused_at = NULL, revision = revision + 1
        WHERE user_id = NEW.user_id AND paused_at IS NOT NULL;
    ELSE
        UPDATE public.click_reefs SET paused_at = stamp, revision = revision + 1
        WHERE user_id = NEW.user_id AND paused_at IS NULL;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER pause_click_reef AFTER INSERT OR UPDATE OF tracking_enabled, game_tracking_enabled ON public.user_settings
    FOR EACH ROW EXECUTE FUNCTION public.pause_click_reef();

CREATE TABLE public.connectfour_games (
    id bigserial NOT NULL,
    guild_id bigint,
    channel_id bigint NOT NULL,
    player_yellow_id bigint NOT NULL,
    player_red_id bigint NOT NULL,
    winner_id bigint,
    loser_id bigint,
    against_bot boolean DEFAULT false NOT NULL,
    bot_difficulty text,
    started_by_id bigint NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone DEFAULT now() NOT NULL,
    move_count integer DEFAULT 0 NOT NULL,
    move_history jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT connectfour_bot_difficulty_check CHECK (((against_bot AND (bot_difficulty = ANY (ARRAY['easy'::text, 'normal'::text, 'hard'::text]))) OR ((NOT against_bot) AND (bot_difficulty IS NULL)))),
    CONSTRAINT connectfour_loser_player_check CHECK (((loser_id IS NULL) OR ((loser_id = player_yellow_id) OR (loser_id = player_red_id)))),
    CONSTRAINT connectfour_move_count_check CHECK ((move_count >= 0)),
    CONSTRAINT connectfour_winner_loser_check CHECK (((winner_id IS NULL) OR (loser_id IS NULL) OR (winner_id <> loser_id))),
    CONSTRAINT connectfour_winner_player_check CHECK (((winner_id IS NULL) OR ((winner_id = player_yellow_id) OR (winner_id = player_red_id)))),
    CONSTRAINT connectfour_games_pkey PRIMARY KEY (id)
);
CREATE INDEX connectfour_games_difficulty_winner_idx ON public.connectfour_games USING btree (bot_difficulty, winner_id) WHERE against_bot;
CREATE INDEX connectfour_games_loser_idx ON public.connectfour_games USING btree (loser_id);
CREATE INDEX connectfour_games_player_red_idx ON public.connectfour_games USING btree (player_red_id);
CREATE INDEX connectfour_games_player_yellow_idx ON public.connectfour_games USING btree (player_yellow_id);
CREATE INDEX connectfour_games_winner_idx ON public.connectfour_games USING btree (winner_id);

CREATE TABLE public.tictactoe_games (
    id bigserial NOT NULL,
    guild_id bigint,
    channel_id bigint NOT NULL,
    player_x_id bigint NOT NULL,
    player_o_id bigint NOT NULL,
    winner_id bigint,
    loser_id bigint,
    against_bot boolean DEFAULT false NOT NULL,
    bot_difficulty text,
    started_by_id bigint NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT tictactoe_bot_difficulty_check CHECK (((against_bot AND (bot_difficulty = ANY (ARRAY['easy'::text, 'normal'::text, 'hard'::text]))) OR ((NOT against_bot) AND (bot_difficulty IS NULL)))),
    CONSTRAINT tictactoe_loser_player_check CHECK (((loser_id IS NULL) OR ((loser_id = player_x_id) OR (loser_id = player_o_id)))),
    CONSTRAINT tictactoe_winner_loser_check CHECK (((winner_id IS NULL) OR (loser_id IS NULL) OR (winner_id <> loser_id))),
    CONSTRAINT tictactoe_winner_player_check CHECK (((winner_id IS NULL) OR ((winner_id = player_x_id) OR (winner_id = player_o_id)))),
    CONSTRAINT tictactoe_games_pkey PRIMARY KEY (id)
);
CREATE INDEX tictactoe_games_loser_idx ON public.tictactoe_games USING btree (loser_id);
CREATE INDEX tictactoe_games_player_o_idx ON public.tictactoe_games USING btree (player_o_id);
CREATE INDEX tictactoe_games_player_x_idx ON public.tictactoe_games USING btree (player_x_id);
CREATE INDEX tictactoe_games_winner_idx ON public.tictactoe_games USING btree (winner_id);

CREATE TABLE public.game_2048_games (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    guild_id bigint,
    channel_id bigint,
    score bigint DEFAULT 0 NOT NULL,
    highest_tile bigint DEFAULT 0 NOT NULL,
    move_count integer DEFAULT 0 NOT NULL,
    move_history jsonb DEFAULT '[]'::jsonb NOT NULL,
    timed_out boolean DEFAULT false NOT NULL,
    gave_up boolean DEFAULT false NOT NULL,
    duration_seconds bigint DEFAULT 0 NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT game_2048_games_duration_seconds_check CHECK ((duration_seconds >= 0)),
    CONSTRAINT game_2048_games_highest_tile_check CHECK ((highest_tile >= 0)),
    CONSTRAINT game_2048_games_move_count_check CHECK ((move_count >= 0)),
    CONSTRAINT game_2048_games_score_check CHECK ((score >= 0)),
    CONSTRAINT game_2048_games_pkey PRIMARY KEY (id)
);
CREATE INDEX game_2048_games_user_idx ON public.game_2048_games USING btree (user_id, finished_at DESC);

CREATE TABLE public.game_2048_stats (
    user_id bigint NOT NULL,
    high_score bigint DEFAULT 0 NOT NULL,
    total_playtime_seconds bigint DEFAULT 0 NOT NULL,
    games_completed bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT game_2048_stats_games_completed_check CHECK ((games_completed >= 0)),
    CONSTRAINT game_2048_stats_high_score_check CHECK ((high_score >= 0)),
    CONSTRAINT game_2048_stats_total_playtime_seconds_check CHECK ((total_playtime_seconds >= 0)),
    CONSTRAINT game_2048_stats_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.lightsout_games (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    guild_id bigint,
    channel_id bigint NOT NULL,
    move_count integer NOT NULL,
    duration_seconds double precision NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lightsout_games_duration_seconds_check CHECK ((duration_seconds >= (0)::double precision)),
    CONSTRAINT lightsout_games_move_count_check CHECK ((move_count >= 0)),
    CONSTRAINT lightsout_games_pkey PRIMARY KEY (id)
);
CREATE INDEX lightsout_games_fastest_idx ON public.lightsout_games USING btree (duration_seconds, move_count, finished_at);
CREATE INDEX lightsout_games_fewest_moves_idx ON public.lightsout_games USING btree (move_count, duration_seconds, finished_at);
CREATE INDEX lightsout_games_user_idx ON public.lightsout_games USING btree (user_id, finished_at DESC);

CREATE TABLE public.lastletter_stats (
    user_id bigint NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lastletter_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT lastletter_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT lastletter_stats_pkey PRIMARY KEY (user_id)
);
CREATE INDEX lastletter_stats_leaderboard_idx ON public.lastletter_stats USING btree (wins DESC, losses, updated_at, user_id);

CREATE TABLE public.lucky_roll_stats (
    user_id bigint NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    coins_earned bigint DEFAULT 0 NOT NULL,
    coins_lost bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT lucky_roll_stats_coins_earned_check CHECK ((coins_earned >= 0)),
    CONSTRAINT lucky_roll_stats_coins_lost_check CHECK ((coins_lost >= 0)),
    CONSTRAINT lucky_roll_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT lucky_roll_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT lucky_roll_stats_pkey PRIMARY KEY (user_id)
);
CREATE INDEX lucky_roll_stats_leaderboard_idx ON public.lucky_roll_stats USING btree (wins DESC, coins_earned DESC, updated_at, user_id);

CREATE TABLE public.minigame_stats (
    game text NOT NULL,
    user_id bigint NOT NULL,
    difficulty text NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    fails bigint DEFAULT 0 NOT NULL,
    CONSTRAINT minigame_stats_fails_check CHECK ((fails >= 0)),
    CONSTRAINT minigame_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT minigame_stats_pkey PRIMARY KEY (game, user_id, difficulty)
);
CREATE INDEX minigame_stats_game_idx ON public.minigame_stats USING btree (game, difficulty, wins DESC);

CREATE TABLE public.streak_game_stats (
    game text NOT NULL,
    user_id bigint NOT NULL,
    highest_streak bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    highest_streak_payout bigint DEFAULT 0 NOT NULL,
    highest_payout bigint DEFAULT 0 NOT NULL,
    highest_payout_streak bigint DEFAULT 0 NOT NULL,
    CONSTRAINT streak_game_stats_game_check CHECK ((game = ANY (ARRAY['higher_or_lower'::text, 'heads_or_tails'::text, 'rock_paper_scissors'::text]))),
    CONSTRAINT streak_game_stats_highest_payout_check CHECK ((highest_payout >= 0)),
    CONSTRAINT streak_game_stats_highest_payout_streak_check CHECK ((highest_payout_streak >= 0)),
    CONSTRAINT streak_game_stats_highest_streak_check CHECK ((highest_streak >= 0)),
    CONSTRAINT streak_game_stats_highest_streak_payout_check CHECK ((highest_streak_payout >= 0)),
    CONSTRAINT streak_game_stats_pkey PRIMARY KEY (game, user_id)
);
CREATE INDEX streak_game_stats_leaderboard_idx ON public.streak_game_stats USING btree (game, highest_streak DESC, updated_at, user_id);
CREATE INDEX streak_game_stats_payout_leaderboard_idx ON public.streak_game_stats USING btree (game, highest_payout DESC, highest_payout_streak DESC, user_id);

CREATE TABLE public.pokemon_guesses (
    pokemon_name text NOT NULL,
    author_id bigint NOT NULL,
    correct bigint DEFAULT 0,
    incorrect bigint DEFAULT 0,
    CONSTRAINT pokemon_guesses_pkey PRIMARY KEY (pokemon_name, author_id)
);

CREATE TABLE public.pokemon_solves (
    id serial NOT NULL,
    user_id bigint NOT NULL,
    pokemon_name text NOT NULL,
    method text NOT NULL,
    guild_id bigint,
    created_at timestamp with time zone DEFAULT now()
);
CREATE INDEX pokemon_solves_user_created_idx ON public.pokemon_solves USING btree (user_id, created_at DESC);

CREATE TABLE public.sea_animal_race_stats (
    user_id bigint NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    faints bigint DEFAULT 0 NOT NULL,
    coins_earned bigint DEFAULT 0 NOT NULL,
    coins_lost bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sea_animal_race_stats_coins_earned_check CHECK ((coins_earned >= 0)),
    CONSTRAINT sea_animal_race_stats_coins_lost_check CHECK ((coins_lost >= 0)),
    CONSTRAINT sea_animal_race_stats_faints_check CHECK ((faints >= 0)),
    CONSTRAINT sea_animal_race_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT sea_animal_race_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT sea_animal_race_stats_pkey PRIMARY KEY (user_id)
);
CREATE INDEX sea_animal_race_stats_leaderboard_idx ON public.sea_animal_race_stats USING btree (wins DESC, coins_earned DESC, updated_at, user_id);

CREATE TABLE public.wordbomb_custom_words (
    word text NOT NULL,
    added_by bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT wordbomb_custom_words_alpha CHECK ((word ~ '^[[:alpha:]]{2,}$'::text)),
    CONSTRAINT wordbomb_custom_words_pkey PRIMARY KEY (word)
);
CREATE INDEX wordbomb_custom_words_added_by_idx ON public.wordbomb_custom_words USING btree (added_by, created_at DESC);

CREATE TABLE public.wordbomb_stats (
    user_id bigint NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT wordbomb_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT wordbomb_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT wordbomb_stats_pkey PRIMARY KEY (user_id)
);
CREATE INDEX wordbomb_stats_leaderboard_idx ON public.wordbomb_stats USING btree (wins DESC, losses, updated_at, user_id);

CREATE TABLE public.wordle_games (
    id bigserial NOT NULL,
    user_id bigint NOT NULL,
    guild_id bigint,
    channel_id bigint NOT NULL,
    answer text NOT NULL,
    solved boolean NOT NULL,
    attempts smallint NOT NULL,
    hard_mode boolean DEFAULT false NOT NULL,
    colourblind_mode boolean DEFAULT false NOT NULL,
    duration_seconds bigint DEFAULT 0 NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT wordle_games_attempts_check CHECK (((attempts >= 0) AND (attempts <= 6))),
    CONSTRAINT wordle_games_duration_seconds_check CHECK ((duration_seconds >= 0)),
    CONSTRAINT wordle_games_pkey PRIMARY KEY (id)
);
CREATE INDEX wordle_games_guild_idx ON public.wordle_games USING btree (guild_id, finished_at DESC);
CREATE INDEX wordle_games_user_idx ON public.wordle_games USING btree (user_id, finished_at DESC);

CREATE TABLE public.wordle_stats (
    user_id bigint NOT NULL,
    wins bigint DEFAULT 0 NOT NULL,
    losses bigint DEFAULT 0 NOT NULL,
    total_playtime_seconds bigint DEFAULT 0 NOT NULL,
    attempt_1 bigint DEFAULT 0 NOT NULL,
    attempt_2 bigint DEFAULT 0 NOT NULL,
    attempt_3 bigint DEFAULT 0 NOT NULL,
    attempt_4 bigint DEFAULT 0 NOT NULL,
    attempt_5 bigint DEFAULT 0 NOT NULL,
    attempt_6 bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT wordle_stats_attempt_1_check CHECK ((attempt_1 >= 0)),
    CONSTRAINT wordle_stats_attempt_2_check CHECK ((attempt_2 >= 0)),
    CONSTRAINT wordle_stats_attempt_3_check CHECK ((attempt_3 >= 0)),
    CONSTRAINT wordle_stats_attempt_4_check CHECK ((attempt_4 >= 0)),
    CONSTRAINT wordle_stats_attempt_5_check CHECK ((attempt_5 >= 0)),
    CONSTRAINT wordle_stats_attempt_6_check CHECK ((attempt_6 >= 0)),
    CONSTRAINT wordle_stats_losses_check CHECK ((losses >= 0)),
    CONSTRAINT wordle_stats_total_playtime_seconds_check CHECK ((total_playtime_seconds >= 0)),
    CONSTRAINT wordle_stats_wins_check CHECK ((wins >= 0)),
    CONSTRAINT wordle_stats_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.fishing_accounts (
    user_id bigint NOT NULL,
    coins bigint DEFAULT 20 NOT NULL,
    equipped_rod_key text,
    equipped_rod_rarity_key text,
    equipped_bait_key text,
    total_catches bigint DEFAULT 0 NOT NULL,
    CONSTRAINT fishing_accounts_coins_check CHECK ((coins >= 0)),
    CONSTRAINT fishing_accounts_total_catches_check CHECK ((total_catches >= 0)),
    CONSTRAINT fishing_accounts_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.fishing_bait (
    user_id bigint NOT NULL,
    bait_key text NOT NULL,
    quantity bigint DEFAULT 0 NOT NULL,
    CONSTRAINT fishing_bait_quantity_check CHECK ((quantity >= 0)),
    CONSTRAINT fishing_bait_pkey PRIMARY KEY (user_id, bait_key),
    CONSTRAINT fishing_bait_account_fk FOREIGN KEY (user_id) REFERENCES public.fishing_accounts(user_id) ON DELETE CASCADE
);

CREATE TABLE public.fishing_catches (
    user_id bigint NOT NULL,
    creature_key text NOT NULL,
    rarity_key text NOT NULL,
    quantity bigint DEFAULT 1 NOT NULL,
    CONSTRAINT fishing_catches_quantity_check CHECK ((quantity > 0)),
    CONSTRAINT fishing_catches_pkey PRIMARY KEY (user_id, creature_key, rarity_key),
    CONSTRAINT fishing_catches_account_fk FOREIGN KEY (user_id) REFERENCES public.fishing_accounts(user_id) ON DELETE CASCADE
);

CREATE TABLE public.fishing_rods (
    user_id bigint NOT NULL,
    rod_key text NOT NULL,
    rarity_key text NOT NULL,
    quantity bigint DEFAULT 1 NOT NULL,
    CONSTRAINT fishing_rods_quantity_check CHECK ((quantity > 0)),
    CONSTRAINT fishing_rods_pkey PRIMARY KEY (user_id, rod_key, rarity_key),
    CONSTRAINT fishing_rods_account_fk FOREIGN KEY (user_id) REFERENCES public.fishing_accounts(user_id) ON DELETE CASCADE
);

CREATE TABLE public.user_fishing (
    user_id bigint NOT NULL,
    rod_level integer,
    fish_caught bigint,
    coins bigint,
    CONSTRAINT user_fishing_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.caught_fish (
    user_id bigint NOT NULL,
    bass bigint,
    commandtuna bigint,
    salmon bigint,
    caught_fish bigint,
    carp bigint,
    trout bigint,
    sardine bigint,
    blue_tang bigint,
    pike bigint,
    mackerel bigint,
    red_snapper bigint,
    shark bigint,
    hammerhead_shark bigint,
    great_white_shark bigint,
    leviathan bigint,
    kraken bigint,
    CONSTRAINT caught_fish_pkey PRIMARY KEY (user_id)
);

CREATE TABLE public.sold_fish (
    user_id bigint NOT NULL,
    bass bigint,
    commandtuna bigint,
    salmon bigint,
    caught_fish bigint,
    carp bigint,
    trout bigint,
    sardine bigint,
    blue_tang bigint,
    pike bigint,
    mackerel bigint,
    red_snapper bigint,
    shark bigint,
    hammerhead_shark bigint,
    great_white_shark bigint,
    leviathan bigint,
    kraken bigint,
    CONSTRAINT sold_fish_pkey PRIMARY KEY (user_id)
);
