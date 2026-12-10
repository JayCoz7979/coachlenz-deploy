# CoachLenz CRM in the admin back office (read only)

Page: `/admin/crm` (sidebar: Account, CRM). API: `GET /admin/crm`. Both sit behind the same
platform-admin gate as the rest of `/admin` (`require_admin`: an `ADMIN_EMAILS` address or an
org with `admin_level` platform/super). A coach or school owner gets a 404, a logged-out
caller gets 401/403, and the CRM is not contacted for either.

## Where the data comes from
The CRM lives in Lovable Cloud (the marketing site, project Film Room AI). This service reads
`GET {CRM_ADMIN_URL}/api/crm/admin-snapshot` server to server with `Authorization: Bearer
{CRM_ADMIN_TOKEN}`. The browser never sees the key and the key is never returned or logged.
The CRM site answers a bad or missing key with a bare 404. Nothing here writes to the CRM.

## Environment (this service only)
- `CRM_ADMIN_URL` default `https://coachlenz.com` (must be https).
- `CRM_ADMIN_TOKEN` the same value as the CRM site's `CRM_ADMIN_TOKEN` secret. Empty means the
  page shows "not connected" and no outbound call is made.

## Rollback
Revert the PR. Nothing else changes: no migration, no new table, no write path. To switch the
page off without a deploy, clear `CRM_ADMIN_TOKEN` on the service.
