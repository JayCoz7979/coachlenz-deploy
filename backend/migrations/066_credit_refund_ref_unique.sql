-- One refund per job reference.
--
-- refund_for_job locks the wallet and then checks for an existing refund. This
-- index is the backstop when two transactions still both try to insert: the
-- second insert fails instead of crediting the coach twice.
--
-- Numbered 066 so it does not collide with 056-065, which other branches
-- already use on staging. This repo's main line ends at 055.

CREATE UNIQUE INDEX IF NOT EXISTS ux_credit_ledger_refund_ref
    ON credit_ledger (ref)
    WHERE kind = 'refund' AND ref IS NOT NULL;
