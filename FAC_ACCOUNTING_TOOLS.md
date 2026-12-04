# Optional FAC accounting tools (ERPNext 15)

This change registers four tools through the FAC `assistant_tools` hook. FAC is optional: ordinary app startup does not import it. No ERPNext or FAC core source changes are required.

| Tool | Use |
| --- | --- |
| get_print_pdf | Export one invoice using its approved Print Format and stored Letter Head. |
| bulk_export_pdf | Export 1–60 invoices, each with an explicit Print Format, into a private ZIP with manifest. |
| upload_file | Attach an actual base64-encoded PDF, XLSX, CSV, PNG or JPEG (max 8 MiB) to a permitted accounting document. |
| reconcile_payments | Preview one exact customer/supplier allocation; apply only after approval and rechecking the preview balances. |

All tools run as the authenticated ERP user. File creation, print and target permissions are checked, and reconciliation requires Accounts Manager or Administrator plus native permissions on the company, party, account and vouchers. No direct GL or Payment Ledger mutation. No automatic FIFO, return/credit notes, currency gain/loss, write-offs, separate advance accounts or new receipts. Standard accounting validations remain active.

Export URLs point to private ERP files and require the authenticated user's ERP session; the external client must support returning a link to the user. PDF output respects native print settings and does not certify previous receivables or infer legal entities. Select approved formats explicitly and check a representative preview before dispatch. ZIP size is limited by the site's own File size limit as well as the tool's memory limit. Split batches if rendering exceeds FAC request timeout. Temporary private export files remain in File until the owner deletes them under the normal retention policy.

Uploads require the actual bytes; a ChatGPT attachment ID by itself does not provide those bytes. Confirm the external client supports transferring binary/base64 data. FAC audit input retention may retain encoded attachment content; apply the site's normal confidential-data retention policy. Never pass credentials as file contents.

## Deployment and verification

1. Review and merge this change into the approved release branch using the existing release process. Test on a staging bench with ERPNext v15 and the installed FAC version before updating production.
2. Update the Abenext AI app to the reviewed revision through the existing hosting/deployment mechanism. Run the normal site migration/cache clear and worker reload as required by that mechanism.
3. In FAC Admin enable Custom Tools and refresh tool discovery. Verify the four names and restrict write/reconciliation access to the approved accounting roles. Refresh the external MCP connection's tool list.
4. Run unit tests in a dedicated test site: `bench --site <test-site> run-tests --module abenext_ai.test_fac_accounting_tools`.
5. Smoke test single invoice PDF and 2-invoice ZIP; check correct legal entity, print format, tax, letterhead, previous balance display, page count, private link and unauthorized access refusal.
6. Test upload against a test voucher; check actual attachment, role denial, invalid/oversized file and retry behavior.
7. In staging, preview an exact reconciliation, then apply a user-approved test allocation. Verify residual invoice outstanding and existing payment reference, unchanged cash balances, expected Payment Ledger Entries, repeated-call/stale-preview refusal, cross-company refusal and audit results. Verify rollback behavior when a native validation fails.
8. Only after the tests pass, deploy to production and verify external tool visibility and permissions.

The tools are not yet tested in the user's actual ERP environment. Reconciliation is deliberately single-pair and should not be enabled for production writes until the native accounting integration tests pass.
