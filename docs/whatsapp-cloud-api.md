# WhatsApp Cloud API: verified facts and operating notes (PRD P2.2)

Checked on **2026-12-13** against Meta's developer documentation. This record exists because PRD Phase 2 forbids building on policy values nobody has confirmed. Re-check every item marked UNVERIFIED, and the version table, before connecting a live account.

## Verified from Meta documentation

| Topic | Fact used by Servio | Source |
|---|---|---|
| API version | Graph API **v27.0**, introduced 2026-11-04. Each version is supported for at least two years. Servio stores this as `GRAPH_VERSION` in [convohub_whatsapp.py](../server/app/convohub_whatsapp.py). | [Changelog](https://developers.facebook.com/docs/graph-api/changelog), [Versioning](https://developers.facebook.com/docs/apps/versions) |
| Webhook verification | `GET` with `hub.mode=subscribe`, `hub.verify_token` and `hub.challenge`. The receiver echoes `hub.challenge`. | [Webhooks getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| Signature | Header `X-Hub-Signature-256: sha256=<hex>`, an HMAC-SHA256 computed with the app's **App Secret**. | Same page |
| Payload | `object=whatsapp_business_account`. `entry[].id` is the WABA ID. `changes[].field=messages`. `value.metadata.phone_number_id` identifies the number. `messages[]` carry `id` (wamid), `from`, `timestamp` (Unix seconds as a string) and `type`. `statuses[]` carry `id`, `status` (`sent`, `delivered`, `read`, `played`, `failed`), `timestamp` and `errors[]`. Payloads are up to 3 MB. | [Webhook components](https://developers.facebook.com/docs/whatsapp/cloud-api/webhooks/components), [Webhooks overview](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview), [Status reference](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/reference/messages/status) |
| Ordering and retries | Webhooks "can be delayed or arrive out of order". `read` implies `delivered`, and the `delivered` callback may never arrive. A non-200 response is retried for up to 7 days, so duplicates occur. | Webhooks overview |
| Sending (P2.3) | `POST /v27.0/{phone-number-id}/messages` with a Bearer token. A success response only means Meta accepted the request. No idempotency key is documented. | [Send messages](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-messages) |
| Service window | A 24-hour window opens or resets on each customer message. Outside it, only pre-approved templates may be sent. | Send messages |
| Pricing | Per-message pricing since 2025-07-01. Charges apply on delivery and vary by category (marketing, utility, authentication, service) and recipient country. Service messages beyond the free tier are charged from 2026-10-01. The rate card changes on 2027-01-01. | [Pricing](https://developers.facebook.com/docs/whatsapp/pricing) |
| Media (P2.3) | `GET /{media-id}` returns a URL that expires after 5 minutes. Download it with the Bearer token. Media IDs from webhooks live for 7 days. Maximum sizes: image 5 MB, video and audio 16 MB, document 100 MB. | [Media](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-phone-numbers/media.md) |
| Tokens | Use system user tokens for services. User tokens expire quickly. | [Access tokens](https://developers.facebook.com/documentation/business-messaging/whatsapp/access-tokens.md) |
| Throughput (P2.3) | Up to 80 messages per second per number by default. At most 1 message every 6 seconds to the same user (error 131056). | [Cloud API](https://developers.facebook.com/docs/whatsapp/cloud-api/) |

## UNVERIFIED: confirm before going live

- Whether the signature covers the raw request body byte for byte. Servio signs and checks the raw body, as the generic Graph webhook guide describes.
- The steps to revoke or rotate a system user token, and how to rotate the App Secret in the Meta dashboard.
- Template name, language and component rules (P2.3). Servio sends body variables only, as `components: [{type: body, parameters: [{type: text, text}]}]`. Header, button and media components are not supported yet.
- The send response shape. Servio reads the wamid from `messages[0].id`. Any other success body counts as `unconfirmed`, never as `accepted`.
- Media fields. Servio reads `url`, `file_size` and `mime_type` from `GET /{media-id}`, and compares the webhook `sha256` only when it is 64 hex characters. A mismatch marks the download `failed`, which staff can retry. Uploads use `POST /{phone-number-id}/media` with `messaging_product`, `type` and `file`, and read `id` from the response. Captions are sent for image, video and document only. Sticker size limits are not recorded, so Servio does not fetch stickers.
- The hosts that serve media URLs. Servio sends the access token to the HTTPS URL that `GET /{media-id}` returns, without a host allowlist, until Meta's media hosts are confirmed.
- Meta's template status API. Templates are entered by hand in `servio_whatsapp_templates` until it is checked.
- WhatsApp-specific differences in endpoint setup.
- The exact rates for the target countries. Read the current rate card.
- The inbound field names Servio reads for `location` (`latitude`, `longitude`, `name`, `address`, `url`), `button` (`text`, `payload`) and `interactive` (`button_reply` / `list_reply` with `id`, `title`, `description`). They follow the webhook payload reference but have not been seen from a real account. Servio type-checks each field and keeps a placeholder when one is missing.

## How Servio uses this

- One **account** is one WABA connection, owned by a Workspace. It stores encrypted App Secrets (the current one, plus the previous one during rotation), the access token and the verify token. The webhook URL is `/api/public/convohub/whatsapp/{account_id}/webhook`.
- Each **phone number** is a Workspace channel (`convohub_channels.kind = 'whatsapp'`). People & Access grants roles per number. A `phone_number_id` can belong to only one account.
- The webhook checks the signature before it locks the account row, so an unsigned flood cannot delay real deliveries. It rejects bad signatures (401) and unknown or disconnected accounts (404). The verify handshake answers 403 for every failure, including unknown account ids. It counts, but never stores, an entry from another WABA (`unknown_account`) or a number that is not registered on this account (`unknown_number`). It answers 200 for everything it accepted, so Meta does not retry valid deliveries.
- Messages are deduplicated per number by wamid. Status callbacks are deduplicated per number, wamid and status, and are merged with `merge_status` so a late `sent` never overwrites `read`. A row lock on the account serializes overlapping deliveries.
- Media is stored as a reference only (`id`, `mime_type`, `sha256`, `filename`, `caption`). It is not downloaded and not analysed by AI.
- Before any send, `omnichannel_policy.check()` applies the 24-hour window from `CAPABILITIES`. A template needs a recorded opt-in in `servio_contact_consent`. That is a conservative Servio rule, not a Meta value. An opted-out contact receives nothing.
- Sending (`POST /api/admin/workspaces/{id}/whatsapp/threads/{thread_id}/messages`) first reserves a row by `request_id`, then calls Meta once. A 2xx with a wamid is `accepted`. A 4xx is `failed` and keeps Meta's error code. A timeout, a 5xx or a body without a wamid is `unconfirmed`. Servio never retries on its own, because Meta documents no idempotency key. Status callbacks that arrive before Meta's response are merged when the wamid is known. The one-message-per-6-seconds pair limit (131056) is not enforced before the call; Meta's error is shown instead.
- Inbound image, document, audio and video files are copied into private S3 storage right after the webhook (`convohub_whatsapp_media`), because the media URL lives 5 minutes and the media id 7 days. Servio stores files up to Meta's limit for the type or 25 MB (`convohub_s3.MAX_FILE_BYTES`), whichever is smaller. A larger file is `unsupported`, and a failed download can be retried. Images get a re-encoded JPEG preview. Files are never analysed by AI.
- Outbound media (`POST .../threads/{thread_id}/media`, multipart) is checked against the policy with Meta's size limit, then uploaded and sent. A failed upload sends nothing and is `failed`. Servio keeps the name, size, type and SHA-256 of a sent file, not a copy. Files larger than 25 MB are refused with 413.
- Location, button and list or button replies keep readable text in `text` and the structured fields in `details`. The ledger never copies `details`.
- Credentials are encrypted with a key derived from `JWT_SECRET_KEY`, as LINE credentials are. Rotating `JWT_SECRET_KEY` makes every stored WhatsApp and LINE credential unreadable: webhooks then answer 503 and the account list shows `credentials_available: false`. Disconnect and reconnect each account after rotating that key.

## Setup, rotation and rollback

1. Install the schema: `DATABASE_AUTO_INIT=false .venv/bin/python -m scripts.install_convohub_registry_schema --apply`. This creates the WhatsApp tables and replaces the `convohub_channels` kind check with `ck_convohub_channels_kind`, which allows `whatsapp`. Rerunning it is safe.
2. As the Workspace owner, call `POST /api/admin/workspaces/{id}/whatsapp/accounts` with the WABA ID, App Secret, system user token and a verify token of at least 16 characters. Then add each number with `POST .../accounts/{account_id}/numbers`.
3. Enter the webhook URL and the verify token in the Meta app dashboard, and subscribe to the `messages` field.
4. To rotate, call `PUT .../credentials` with the current `credential_version`. The new App Secret becomes primary, and the old one keeps verifying retries until you call `DELETE .../previous-secret`.
5. To disconnect, call `DELETE .../accounts/{account_id}`. This wipes the stored secrets, releases the WABA and number IDs, and stops intake. History stays.
6. Rollback: remove the routes by reverting the code. The tables and the widened check are additive. Leave them in place, so no conversation history is lost.
