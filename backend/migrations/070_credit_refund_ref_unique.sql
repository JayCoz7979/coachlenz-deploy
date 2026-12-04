-- One refund per job reference.
--
-- refund_for_job locks the wallet and then checks for an existing refund. This
-- index is the backstop when two transactions still both try to insert: the
-- second insert fails instead of crediting the coach twice.
--
-- Numbered 070. 066-069 are already used on other branches
-- (066_live_tracker_entitlement.sql, 067_halftime_pdf_leads.sql,
-- 068_live_tracker_checkout_reuse.sql, 069_halftime_lead_unsubscribe.sql).
-- This repo's main line ends at 055.
--
-- Refuse to build the index while duplicate refund refs exist. A unique-index
-- failure is a worse error than this one: the operator can read the ref and
-- clean the rows, then re-run. Required read-only check before deploy:
--   SELECT ref FROM credit_ledger
--   WHERE kind = 'refund' AND ref IS NOT NULL
--   GROUP BY ref HAVING count(*) > 1;

DO $$
DECLARE
  dup_ref text;
BEGIN
  SELECT ref INTO dup_ref
  FROM credit_ledger
  WHERE kind = 'refund' AND ref IS NOT NULL
  GROUP BY ref
  HAVING count(*) > 1
  LIMIT 1;
  IF dup_ref IS NOT NULL THEN
    RAISE EXCEPTION
      'duplicate refund refs in credit_ledger (example ref %). Resolve them, then re-run. Read-only check: SELECT ref FROM credit_ledger WHERE kind = ''refund'' AND ref IS NOT NULL GROUP BY ref HAVING count(*) > 1',
      dup_ref;
  END IF;
END
$$;

CREATE UNIQUE INDEX IF NOT EXISTS ux_credit_ledger_refund_ref
    ON credit_ledger (ref)
    WHERE kind = 'refund' AND ref IS NOT NULL;
