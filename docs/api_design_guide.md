# Yaadein API Design & Integration Guide

This guide is the complete REST API contract for the **Yaadein** platform. It specifies all endpoints, HTTP methods, headers, request bodies, query parameters, and response structures for frontend developers integrating with the backend.

---

## Table of Contents
1. [Global API Standards & Authentication](#global-api-standards--authentication)
2. [Authentication & User Profile](#1-authentication--user-profile)
3. [Event Lifecycle Management](#2-event-lifecycle-management)
4. [Payments & Checkout (Razorpay Integration)](#3-payments--checkout-razorpay-integration)
5. [Guest PIN Gate & Registration](#4-guest-pin-gate--registration)
6. [Media Upload Pipeline (Direct-to-R2)](#5-media-upload-pipeline-direct-to-r2)
7. [Live Gallery & Infinite Scroll](#6-live-gallery--infinite-scroll)
8. [AI Face Recognition & Search (OpenCV YuNet + SFace)](#7-ai-face-recognition--search-opencv-yunet--sface)
9. [Albums Management](#8-albums-management)
10. [Downloads & Background Exports](#9-downloads--background-exports)
11. [Standard Error Responses](#10-standard-error-responses)

---

## Global API Standards & Authentication

- **Base URL**: `http://localhost:8000/api/v1` (or your deployed backend host `/api/v1`)
- **Content-Type**: `application/json` (except multipart file uploads)
- **JSON Casing**: The backend supports **`camelCase`** (used by the frontend) as well as `snake_case`.
- **Authentication Mechanisms**:
  - **Host / User Endpoints**: Provide Supabase JWT Bearer token in the request headers:
    ```http
    Authorization: Bearer <supabase_access_token>
    ```
  - **Guest Endpoints**: No login required. Pass guest session tracking headers:
    ```http
    X-Guest-Session-ID: <UUID>
    X-Event-ID: <UUID>
    ```

---

## 1. Authentication & User Profile

### `GET /auth/profile`
Fetches the profile of the currently authenticated host/user, including total events created.

- **Auth**: Required (`Bearer <JWT>`)
- **Response `200 OK`**:
```json
{
  "id": "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d",
  "email": "host@yaadein.com",
  "name": "Aarav Sharma",
  "avatarUrl": "https://cdn.yaadein.com/avatars/user.jpg",
  "plan": "premium",
  "eventsCreated": 3
}
```

### `PATCH /auth/profile`
Updates the name and avatar of the authenticated user.

- **Auth**: Required (`Bearer <JWT>`)
- **Request Body**:
```json
{
  "name": "Aarav S. Sharma",
  "avatarUrl": "https://cdn.yaadein.com/avatars/new_user.jpg"
}
```
- **Response `200 OK`**: Updated `UserProfile` object.

---

## 2. Event Lifecycle Management

### `POST /events` (Create Event)
Creates a new event with initial configuration.
- For free tiers (`starter`, `free`): Sets status to `active`.
- For paid tiers (`basic`, `premium`, `elite`, `professional`): Sets status to `pending` and **automatically creates an initial record in the `payments` table with `status: "pending"`**.
- Automatically generates a clean, URL-safe slug if not supplied.

- **Auth**: Required (`Bearer <JWT>`, Host/Admin)
- **Request Body**:
```json
{
  "name": "Rohan & Priya Wedding",
  "type": "wedding",
  "date": "2026-12-15T18:30:00.000Z",
  "city": "Udaipur",
  "coverPhotoUrl": "https://cdn.yaadein.com/covers/wedding.jpg",
  "plan": "premium",
  "guestPin": "4821",
  "enableFaceSearch": true
}
```
- **Response `201 Created`**:
```json
{
  "id": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
  "hostId": "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d",
  "slug": "rohan-priya-wedding-4k9z",
  "name": "Rohan & Priya Wedding",
  "type": "wedding",
  "date": "2026-12-15T18:30:00.000Z",
  "city": "Udaipur",
  "coverPhotoUrl": "https://cdn.yaadein.com/covers/wedding.jpg",
  "status": "pending",
  "plan": "premium",
  "photoCount": 0,
  "videoCount": 0,
  "guestCount": 0,
  "storageExpiresAt": "2027-03-15T18:30:00.000Z",
  "uploadExpiresAt": "2026-12-29T18:30:00.000Z",
  "expiresAt": "2027-03-15T18:30:00.000Z",
  "faceClustered": false,
  "faceSearchEnabled": true,
  "enableFaceSearch": true,
  "isWedding": true,
  "shareUrl": "/e/rohan-priya-wedding-4k9z",
  "guestPin": "4821",
  "hasPin": true,
  "createdAt": "2026-08-22T14:00:00.000Z"
}
```

> **PIN visibility:** `guestPin` is only returned to the event's host or an admin. For everyone else (including `GET /events/slug/{slug}` and unauthenticated callers) it is `null`/omitted; use `hasPin` to decide whether to show the PIN gate. A PIN must be exactly 4 digits (`^\d{4}$`), otherwise `422`.

### `PATCH /events/{event_id}` (Update Event)
Performs partial updates on an event. Used for editing event details, updating cover photos, or changing PIN.

- **Auth**: Required (`Bearer <JWT>`, Host/Owner)
- **Request Body** (all fields optional):
```json
{
  "status": "active",
  "coverPhotoUrl": "https://cdn.yaadein.com/covers/wedding-hd.jpg",
  "guestPin": "5920",
  "enableFaceSearch": true
}
```
- **Response `200 OK`**: Complete updated `EventResponse` object.

### `GET /events` (List User Events)
Lists all events created by the logged-in host with real-time aggregated photo, video, and guest counts for dashboard cards.

- **Auth**: Required (`Bearer <JWT>`)
- **Response `200 OK`**: Array of `EventResponse` objects.

### `GET /events/{id_or_slug}` (Get Event Details)
Flexible lookup accepting either event UUID (`id`) or human-readable `slug`.

- **Auth**: Public (Optional `Bearer <JWT>`)
- **Response `200 OK`**: Complete `EventResponse` object.

### `GET /events/{id_or_slug}/stats` (Get Event Media Storage & Count Breakdown)
Returns real-time aggregated counts, storage sizes in bytes, and human-readable formatted sizes for photos/images and videos.

- **Auth**: Bearer Token (Host or Admin only)
- **Response `200 OK`**:
```json
{
  "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
  "photos": {
    "count": 156,
    "totalSizeBytes": 452891230,
    "totalSizeFormatted": "431.91 MB"
  },
  "videos": {
    "count": 12,
    "totalSizeBytes": 1245901230,
    "totalSizeFormatted": "1.16 GB"
  },
  "total": {
    "count": 168,
    "totalSizeBytes": 1698792460,
    "totalSizeFormatted": "1.58 GB"
  },
  "photoCount": 156,
  "photoSizeBytes": 452891230,
  "videoCount": 12,
  "videoSizeBytes": 1245901230,
  "totalCount": 168,
  "totalSizeBytes": 1698792460
}
```

### `GET /events/{event_id}/qr` (Get QR Code & Share Links)
Generates and returns the QR code asset URL and pre-formatted share links.

- **Auth**: Public / Host
- **Response `200 OK`**:
```json
{
  "qrUrl": "https://api.qrserver.com/v1/create-qr-code/?size=400x400&data=/e/rohan-priya-wedding-4k9z",
  "shareUrl": "/e/rohan-priya-wedding-4k9z",
  "whatsappUrl": "https://api.whatsapp.com/send?text=Upload%20your%20photos%20to%20Rohan%20%26%20Priya%20Wedding%20at%20%2Fe%2Frohan-priya-wedding-4k9z"
}
```

---

## 3. Payments & Checkout (Razorpay Integration)

Prices are computed **server-side** from `src/core/plans.py`. The client never sends an amount, and a payment can only become `success` through a verified Razorpay signature (checkout or webhook). All amounts on the wire are in **paise** (`amountPaise`); `PaymentResponse.amount` is the stored rupee value.

Flow: `POST /payments/orders` -> Razorpay Checkout in the browser -> `POST /payments/verify` (and, independently, Razorpay calls `POST /payments/webhook`). Both paths are idempotent and activate the event once.

### `POST /payments/orders`
Creates a Razorpay order for an event that is still `pending`, priced from the event's plan plus add-ons.

- **Auth**: Required (`Bearer <JWT>`, Host/Owner)
- **Request Body**: `{ "eventId": "<uuid>", "addOnIds": ["qr_2_days"] }`
- **Response `201 Created`**: `{ "paymentId", "orderId", "amountPaise", "currency": "INR", "keyId" }`
- **Errors**: `400` unknown add-on or plan not purchasable online, `403` not the host, `404` event not found, `409` event is not pending, `502` Razorpay failure, `503` Razorpay not configured.

### `POST /payments/verify`
Verifies the Razorpay checkout signature (`HMAC-SHA256(orderId|paymentId)`), marks the payment `success`, and activates the event. The paid storage/upload window starts at this moment.

- **Auth**: Required (`Bearer <JWT>`, the user who created the order)
- **Request Body**: `{ "razorpayOrderId", "razorpayPaymentId", "razorpaySignature" }`
- **Response `200 OK`**: `PaymentResponse` (`eventStatus: "active"`). Repeating the call returns the same result without extending expiry.
- **Errors**: `400` invalid signature, `403` not the paying user, `404` unknown order, `409` refunded, `503` not configured.

### `POST /payments/webhook`
Razorpay server-to-server events (`payment.captured`, `payment.failed`). No JWT; authenticated by the `X-Razorpay-Signature` header (HMAC-SHA256 of the raw body with `RAZORPAY_WEBHOOK_SECRET`). Unknown orders are acknowledged with `200`; an invalid signature returns `400`.

### `GET /payments/events/{event_id}`
Latest payment record for an event.

- **Auth**: Required (`Bearer <JWT>`, Host/Owner)
- **Response `200 OK`**: `PaymentResponse`.

> Removed: `POST /payments/events/{event_id}/status`, `PATCH /payments/{payment_id}/status` and `POST /payments`. They let a host mark a payment `success` and activate an event without paying. `PATCH /events/{id}` also no longer accepts `status` or `plan` from hosts (admin only).

### Configuration
`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`. Order and verify return `503` until set.

---
## 4. Guest PIN Gate & Registration

Access to an event's gallery, face search, albums, downloads and uploads is granted by **registering as a guest**. If the event has a PIN, registration requires it; the server is the only place the PIN is checked.

Guests then identify themselves on every request with the headers `X-Guest-Session-ID` and `X-Event-ID` (the same `guestSessionId` and the event UUID used at registration). Hosts and admins use their `Bearer <JWT>` instead.

**PIN throttling:** attempts are counted per event and client IP (`GUEST_PIN_MAX_ATTEMPTS` per `GUEST_PIN_WINDOW_SECONDS`, default 5 per 15 minutes). Once exceeded, both endpoints below return `429` with a `Retry-After` header, even for the correct PIN. A correct PIN resets the counter. Behind a reverse proxy, run uvicorn with `--proxy-headers` and `FORWARDED_ALLOW_IPS`, otherwise all guests share one bucket. If Redis is unavailable the limiter fails open.

### `POST /events/{event_id}/authenticate` (Verify PIN)
Optional pre-check for the gate screen. It does **not** grant access by itself; registering does.

- **Auth**: Public
- **Request Body**:
```json
{
  "pin": "4821"
}
```
- **Response `200 OK`**:
```json
{
  "success": true,
  "message": "Authenticated successfully"
}
```
- **Response `403 Forbidden`**: wrong PIN. **`429`**: too many attempts.

### `POST /events/{event_id}/guests` (Register Session & Consent)
Registers guest session information and stores DPDP/GDPR face search consent. Required PIN check happens before anything is written.

- **Auth**: Public (PIN-gated when the event has one)
- **Request Body** (`pin` is required only when the event has a PIN, otherwise ignored):
```json
{
  "guestSessionId": "7f2a8901-4433-2211-9988-aabbccddeeff",
  "name": "Kavita Rao",
  "phone": "+919876543210",
  "faceSearchConsent": true,
  "pin": "4821"
}
```
- **Errors**: `403` wrong or missing PIN, `429` too many attempts, `404` unknown event.
- **Response `200 OK`**:
```json
{
  "status": "success",
  "guest": {
    "guestSessionId": "7f2a8901-4433-2211-9988-aabbccddeeff",
    "name": "Kavita Rao",
    "faceSearchConsent": true
  }
}
```

---

## 5. Media Upload Pipeline (Direct-to-R2)

Yaadein uses direct-to-cloud (Cloudflare R2 / S3) chunked multipart uploads so client devices upload large media quickly and reliably without loading the API server.

> [!NOTE]
> **R2 Bucket CORS**:
> Cloudflare R2 bucket (`yaadein`) is configured with CORS allowing `PUT`, `GET`, `OPTIONS`, `HEAD`, `DELETE` from frontend domains.

> **API CORS**: the API only answers browsers from the origins in `CORS_ORIGINS` (a JSON list, default `["http://localhost:3000"]`) and does not allow credentials; authentication is via the `Authorization` and guest headers. Set it to the deployed frontend origin(s) in production.

### `POST /media/presigned-urls` (or `/uploads/presign`)
Requests presigned upload URLs for batch file uploads (chunk size 8MB).

- **Auth**: Bearer Token (Host/admin) OR `X-Guest-Session-ID` + `X-Event-ID` (a guest registered for the event). `403` otherwise.
- **Event state**: uploads are only accepted while the event `status` is `active` and `uploadExpiresAt` has not passed. Otherwise `409 Conflict` (an unpaid `pending` event cannot be used for storage).
- **Request Body**:
```json
{
  "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
  "files": [
    {
      "filename": "wedding_photo.jpg",
      "mimeType": "image/jpeg",
      "sizeBytes": 14500000
    }
  ]
}
```
- **Response `200 OK`**:
```json
{
  "uploads": [
    {
      "fileId": "file_a1b2c3d4e5",
      "uploadId": "r2_mp_upload_token_9988",
      "partUrls": [
        "https://r2.cloudflarestorage.com/yaadein/events/...?partNumber=1",
        "https://r2.cloudflarestorage.com/yaadein/events/...?partNumber=2"
      ],
      "confirmUrl": "/api/v1/media/confirm-upload",
      "chunkSize": 8388608
    }
  ]
}
```

### `POST /media/confirm-upload` (or `/media/confirm`)
Confirms completed upload, registers database record in `media` table, and triggers background thumbnailing and face indexing.

- **Auth**: Bearer Token OR Guest Headers; same rules and `409` event-state checks as presign.
- **Validation**:
  - `r2ObjectKey` must start with `events/{eventId}/originals/`, otherwise `400`.
  - The object must exist in storage (`head_object`): `400` if it does not, `502` if storage could not be reached. Nothing is created in either case.
  - The row is committed first and the worker job is enqueued afterwards. If the queue is unreachable the row is removed and `503` is returned, so the client can retry with the same `idempotencyKey`.
- **Processing**: the media is created with status `pending_verify` and has no `url`/`thumbnailUrl` until the worker (moderation, de-duplication, thumbnails) marks it `visible`. Only `visible` media appears in the gallery.
- **Request Body**:
```json
{
  "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
  "idempotencyKey": "9a8b7c6d5e...",
  "r2ObjectKey": "events/e3b0c442-98fc-11ee-b9d1-0242ac120002/originals/file_a1b2c3d4e5.jpg",
  "r2UploadId": "r2_mp_upload_token_9988",
  "faceConsent": true
}
```
- **Response `202 Accepted`**:
```json
{
  "id": "med_1122334455-uuid",
  "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
  "uploadedBy": "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d",
  "type": "image",
  "status": "pending_verify",
  "url": null,
  "thumbnailUrl": null,
  "fileSizeBytes": 14500000,
  "mimeType": "image/jpeg",
  "width": null,
  "height": null,
  "durationSeconds": null,
  "albumIds": [],
  "createdAt": "2026-08-22T14:15:00.000Z"
}
```

### `DELETE /media/{media_id}` (DPDP Right to Erasure)
Permanently erases a specific photo or video asset and all associated personal data in compliance with **Section 12 of the Digital Personal Data Protection (DPDP) Act, 2023** (*Right to Correction and Erasure of Personal Data*).

- **Auth**: 
  - **Host / Admin / Registered Uploader**: `Authorization: Bearer <JWT>`
  - **Guest Uploader**: `X-Guest-Session-ID: <UUID>` and `X-Event-ID: <UUID>`
- **Authorization Rules**:
  1. **Event Host**: Allowed to delete any media within their event (Host / Content Moderator).
  2. **Platform Admin**: Allowed to delete any media platform-wide (Governance / Legal Compliance).
  3. **Authenticated Registered Uploader**: Allowed to erase their own uploaded media (`media.uploaded_by == identity.user_id`).
  4. **Guest Uploader**: Allowed to erase their own uploaded media (`media.guest_session_id == identity.guest_session_id` and `media.event_id == identity.event_id`).
  5. Any other caller is rejected with `403 Forbidden`.
- **Permanent Purge Actions**:
  1. **Cloud Storage (R2)**: Batched deletion of original file (`media.r2_object_key`), generated WebP preview (`events/{event_id}/previews/{media_id}.webp`), and WebP thumbnail (`events/{event_id}/thumbnails/{media_id}.webp`).
  2. **Biometric Face Embeddings**: All 128-d biometric embeddings (`face_embeddings`) linked to this photo are permanently purged.
  3. **Album Associations**: Links in `album_media` are deleted.
  4. **Cover References**: If this photo served as `Event.cover_photo_url` or `FaceCluster.cover_thumbnail_url`, references are nulled.
  5. **Gallery Cache Invalidation**: The pre-built `gallery_cache` payload for the event is invalidated and cleared.
  6. **Audit Compliance**: A structured `DPDP_ERASURE_COMPLETED` audit log is emitted recording media ID, event ID, requesting actor, and purged storage keys.
- **Responses**:
  - `204 No Content`: Successful permanent erasure.
  - `403 Forbidden`: `{"detail": "Not authorized to delete this media under DPDP erasure policy."}`
  - `404 Not Found`: `{"detail": "Media not found."}`

---

## 6. Live Gallery & Infinite Scroll

### `GET /events/{id_or_slug}/gallery`
Fetches a cursor-paginated grid of visible media, associated albums, and total counts. Supports infinite scrolling.

- **Auth**: Host/admin (`Bearer <JWT>`) or a registered guest (`X-Guest-Session-ID` + `X-Event-ID`). `401` without credentials, `403` for a guest who is not registered for this event and for any other user.
- **Query Parameters**:
  - `limit`: Integer (default: `30`, max `100`)
  - `cursor`: Opaque string; pass the previous response's `nextCursor` unchanged. Keyset on `(createdAt, id)`, newest first, so pages never skip or repeat items even when many items share a timestamp or new uploads arrive. `400` if malformed.
  - `albumId`: Optional UUID to filter by album (static or dynamic). `404` if the album is not in this event.
  - `search`: Optional text (max 100 chars). Media has no text fields, so this matches **album names** (case-insensitive substring) and returns media in matching albums.
- **Counts**: `totalCount` is the number of visible items matching the filters (ignoring the cursor). Each album's `mediaCount` is its visible-item count and each media's `albumIds` lists its static albums.
- **URLs**: built from `MEDIA_BASE_URL` (a CDN/public bucket domain; defaults to `<R2_ENDPOINT_URL>/<R2_BUCKET_NAME>`). Processed photos return the WebP `thumbnailUrl` (400px) and a 1600px WebP preview as `url`; videos return a WebP poster as `thumbnailUrl` and the original as `url`. Use `GET /media/{eventId}/{mediaId}/download` for the original.
- **Response `200 OK`**:
```json
{
  "media": [
    {
      "id": "med_1122334455",
      "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
      "type": "photo",
      "status": "ready",
      "url": "https://cdn.yaadein.com/events/e3b0/previews/med_1122334455.webp",
      "thumbnailUrl": "https://cdn.yaadein.com/events/e3b0/thumbnails/med_1122334455.webp",
      "fileSizeBytes": 3400000,
      "width": 1920,
      "height": 1080,
      "albumIds": [],
      "createdAt": "2026-08-22T14:15:00.000Z"
    }
  ],
  "albums": [
    {
      "id": "alb_sangeet_uuid",
      "eventId": "e3b0c442-98fc-11ee-b9d1-0242ac120002",
      "name": "Sangeet Night",
      "type": "static",
      "emoji": "📁",
      "mediaCount": 42,
      "createdAt": "2026-08-22T12:00:00.000Z"
    }
  ],
  "totalCount": 156,
  "nextCursor": "MjAyNi0wOC0yMlQxNDoxNTowMCswMDowMHxlM2IwYzQ0Mi05OGZj..."
}
```

---

## 7. AI Face Recognition & Search (OpenCV YuNet + SFace)

Yaadein's face recognition engine uses **OpenCV Zoo YuNet** (face detection) and **SFace** (feature extraction) running on self-hosted worker CPUs.
- **Licensing**: Apache-2.0 (Commercially safe, zero API per-call fees).
- **Embedding Format**: **128-dimensional unit-norm vectors** stored in PostgreSQL `pgvector`.
- **Search Algorithm**: HNSW index with cosine distance (`vector_cosine_ops`).

### `POST /events/{id_or_slug}/face-search`
Uploads a selfie photo to detect the face, extract its 128-d embedding, and search the event gallery using pgvector cosine distance.

- **Auth**: Host/admin (`Bearer <JWT>`) or a registered guest (`X-Guest-Session-ID` + `X-Event-ID`).
- **Request Format**: `multipart/form-data`
- **Form Fields**:
  - `image`: Binary file (`image/jpeg` or `image/png`, max 10 MB, else `413`)
- **Behaviour**:
  - `403` if face search is not enabled for the event.
  - Rate limited per event and viewer (`FACE_SEARCH_RATE_LIMIT` per `FACE_SEARCH_RATE_WINDOW_SECONDS`, default 10 per minute), `429` when exceeded.
  - Only returns **visible** media whose uploader's face consent is **not revoked**, whose embedding has not passed its purge date, and whose cosine distance is at most `FACE_MATCH_MAX_DISTANCE` (default `0.637`, from OpenCV's recommended SFace cosine similarity of 0.363). Closest first, at most 50.
  - No close match returns an empty `mediaIds` list; it never falls back to arbitrary photos.
- **Response `200 OK`**:
```json
{
  "mediaIds": [
    "med_1122334455",
    "med_9988776655",
    "med_4433221100"
  ]
}
```

---

## 8. Albums Management

### `GET /events/{event_id}/albums`
Fetches all albums created for an event.

- **Auth**: Public
- **Response `200 OK`**: Array of `AlbumResponse` objects.

### `POST /events/{event_id}/albums`
Creates a static album (with list of media IDs) or a dynamic album (with filter criteria).

- **Auth**: Required (`Bearer <JWT>`, Host)
- **Request Body (Static Album)**:
```json
{
  "name": "Haldi Ceremony",
  "type": "static",
  "mediaIds": ["med_1122334455", "med_9988776655"]
}
```
- **Response `201 Created`**: `AlbumResponse` object.

### `GET /events/{event_id}/albums/{album_id}`
Returns all media items belonging to a specific album.

- **Auth**: Public
- **Response `200 OK`**: Array of `MediaResponse` objects.

---

## 9. Downloads & Background Exports

### `GET /media/{event_id}/{media_id}/download`
Redirects directly to a short-lived presigned CDN download URL for the original high-resolution photo/video.

- **Auth**: Host/admin (`Bearer <JWT>`) or a guest registered for this event (`X-Guest-Session-ID` + `X-Event-ID`). `403` otherwise.
- **Response `307 Temporary Redirect`**: Redirect to R2 download URL.

### `POST /events/{event_id}/exports`
Triggers background ZIP compilation of all event media.

- **Auth**: Required (`Bearer <JWT>`, Host)
- **Request Body**:
```json
{
  "scope": "full_event"
}
```
- **Response `202 Accepted`**:
```json
{
  "exportId": "exp_11223344-uuid",
  "status": "queued"
}
```

---

## 10. Standard Error Responses

All API errors return a standard JSON error structure with corresponding HTTP status codes:

```json
{
  "detail": "Descriptive error message explaining the failure"
}
```

| HTTP Status | Error Type | Description |
| :--- | :--- | :--- |
| `400 Bad Request` | Validation / Conflict | Invalid parameter format or slug collision. |
| `401 Unauthorized` | Missing / Invalid Token | JWT expired, invalid, or missing Bearer token. |
| `403 Forbidden` | Permission Denied | Attempting to modify an event/payment owned by another host. |
| `404 Not Found` | Resource Missing | Event, media, payment, or user profile does not exist. |
| `422 Unprocessable Entity` | Pydantic Schema Error | Payload body fields missing or invalid data types. |
| `500 Server Error` | Internal Server Error | Storage or database exception. |
