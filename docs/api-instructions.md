# Records API

The versioned API is available under `/api/v1/`. It provides JWT-authenticated
record search, details, and recovery reporting. Excel imports remain in the web
application.

## Authentication

Obtain a pair of tokens:

```http
POST /api/v1/token/
Content-Type: application/json

{"username": "district-user", "password": "your-password"}
```

Use the returned access token on API requests:

```http
Authorization: Bearer <access-token>
```

Access tokens expire after 15 minutes; refresh tokens expire after one day:

```http
POST /api/v1/token/refresh/
Content-Type: application/json

{"refresh": "<refresh-token>"}
```

Token sign-in uses the portal's five-failure account lockout. Only superusers
and accounts with an active application profile can obtain tokens. Use HTTPS
outside local development and keep tokens private.

## Run locally and test with Postman

### Start the API server (Windows)

Follow the project setup in [README.md](../README.md) first: install
dependencies, configure `.env` from [.env.example](../.env.example) with MySQL
credentials, and apply migrations. From the project folder, run:

```powershell
py manage.py migrate
py manage.py runserver 127.0.0.1:8000
```

Keep the server running while testing. In Postman on the same computer, set
`base_url` to `http://127.0.0.1:8000/api/v1`. This local address is not
reachable from your friend's computer; remote testing requires a deployed
HTTPS staging server and its URL instead.

### Configure Postman

1. Create a Postman environment with `base_url` set to the URL above. Add
   `access_token` and `refresh_token` as empty variables.
2. Create a request named **Get tokens**:
   - Method: `POST`
   - URL: `{{base_url}}/token/`
   - Body: **raw** → **JSON**

   ```json
   {
     "username": "your-test-username",
     "password": "your-test-password"
   }
   ```

3. In the request's **Scripts → Post-response** tab, save the returned tokens:

   ```javascript
   const tokens = pm.response.json();
   pm.environment.set("access_token", tokens.access);
   pm.environment.set("refresh_token", tokens.refresh);
   ```

   Send the request. A successful response is `200 OK`. Use a superuser or an
   account with an active application profile.
4. For each protected request, open **Authorization**, choose **Bearer Token**,
   and enter `{{access_token}}`.
5. Try these requests (replace IDs with values from your test data):

   | Method | URL | Notes |
   | --- | --- | --- |
   | `GET` | `{{base_url}}/records/` | List records visible to the signed-in user |
   | `GET` | `{{base_url}}/records/?search=REQ-123` | Search visible records |
   | `GET` | `{{base_url}}/records/123/` | Get a record's details |
   | `GET` | `{{base_url}}/users/` | Superuser only; list active district users |
   | `GET` | `{{base_url}}/users/5/records/` | District records for user ID 5; superuser can query any active district user, while district users can query only their own ID |
   | `POST` | `{{base_url}}/token/refresh/` | Get a new access token |

   To test the district-user endpoints, first create a test account with an
   active **District** profile and assign it to a district in the project
   admin. Use a superuser token to call `/users/` and find that account's user
   ID.

   For the refresh request, use **Body → raw → JSON**:

   ```json
   {
     "refresh": "{{refresh_token}}"
   }
   ```

   The response contains a new `access` token. In **Scripts → Post-response**
   for this refresh request, use:

   ```javascript
   pm.environment.set("access_token", pm.response.json().access);
   ```

Recovery reporting uses `POST {{base_url}}/records/{id}/recover/` with an
optional JSON body such as
`{"recovery_date":"2026-12-10","remarks":"Test recovery"}`. This changes data,
so test it only with dummy records on a local or staging database—not real
cases. District users can report recovery only for records in their district.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/token/` | Obtain access and refresh tokens |
| `POST` | `/api/v1/token/refresh/` | Refresh an access token |
| `GET` | `/api/v1/records/` | List and search visible records |
| `GET` | `/api/v1/records/{id}/` | Retrieve a visible record and recovery history |
| `POST` | `/api/v1/records/{id}/recover/` | Mark a visible record as recovered |
| `GET` | `/api/v1/users/` | List active district users (superusers only) |
| `GET` | `/api/v1/users/{user_id}/records/` | List records mapped to a district user's district |

### List and search

`GET /api/v1/records/` supports these query parameters:

- `search` (or `q`): partial match against request ID, IMEI, or PIN code.
- `district`: a district ID, `mapped`, or `unmapped`.
- `recovery_status`: one of `NOT_RECOVERED`, `UNDER_INVESTIGATION`,
  `RECOVERED`, `HANDED_OVER`, or `CLOSED`.
- `page`: page number. Responses contain 20 records per page.

Example:

```http
GET /api/v1/records/?search=REQ-123&district=mapped&recovery_status=RECOVERED
Authorization: Bearer <access-token>
```

List responses use the standard pagination shape:

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": []
}
```

### Report a recovery

`POST /api/v1/records/{id}/recover/` accepts an optional recovery date and
remarks. If the date is omitted, the current local date is used.

```http
POST /api/v1/records/123/recover/
Authorization: Bearer <access-token>
Content-Type: application/json

{"recovery_date": "2026-12-10", "remarks": "Device recovered"}
```

Successful requests update the record, add recovery history, and create an
audit log entry. A record already marked recovered returns `409 Conflict`.

### District users and their records

`GET /api/v1/users/` is available only to superusers. It returns active
district users with their user ID, username, name, and district; it does not
include email addresses or phone numbers.

`GET /api/v1/users/{user_id}/records/` returns records mapped to the district
on that user's active profile. Superusers may request any active district
user. A district user may request only their own user ID and sees only their
district's records. Records are associated with districts in this project,
not assigned individually to officers. This endpoint supports the existing
record search and filter parameters.

## Access rules

Record access follows the portal's existing visibility rules: district users
see only their district, police-station users see only their station, and
administrators/viewers see the records allowed to their role. Only
administrators, district users, and police-station users may report a
recovery; viewers are read-only.
