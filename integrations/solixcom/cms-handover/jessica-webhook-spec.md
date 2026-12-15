# Jessica (www.solix.com) → MarkHub: conversation and lead webhook

For: nextlevel.ai, who run the "AI Agents" widget that powers Jessica on www.solix.com.
From: Solix marketing (MarkHub is Solix's lead and visitor-journey system).

## What we need

For each Jessica conversation on www.solix.com, an HTTPS `POST` to MarkHub with what the visitor shared:

* **When the conversation captures contact details** (an email address at least), and/or
* **When the conversation ends** (closed, timed out), with the summary.

Sending the same conversation more than once is fine and expected: MarkHub updates it by `conversation_id` and never
creates a second lead for the same conversation and email.

## Endpoint

```
POST https://solix-backend-mf5w.onrender.com/api/integrations/jessica/leads
Content-Type: application/json
X-MarkHub-Key: <key, shared with you through a password manager>
```

`Authorization: Bearer <key>` is accepted instead of `X-MarkHub-Key`. The address will later move to a Solix domain;
we will tell you in advance and keep the old one working during the switch.

## Body

A JSON object (or an array of up to 50 objects for a batch). Maximum 256 KB per request.

| Field | Required | Notes |
|---|---|---|
| `conversation_id` | **Yes** | Your stable id for the conversation (room / chat / thread id). Same id on every update. |
| `event` | Advised | e.g. `lead_captured`, `conversation_ended`. |
| `user_id` | **Strongly advised** | The widget's user id, the value `AiAgentsWebWidget.getUserId()` returns on the page. This is how MarkHub joins the chat to the visitor's browsing. |
| `session_id` | **Strongly advised** | The session or room id, the value in `AiAgentsWebWidget.getActiveSession()`. Same purpose. |
| `page_url` | Advised | The page the conversation started on. |
| `agent_id` | Optional | Which Jessica agent answered. |
| `email` | For a lead | The visitor's business email. Without it, the conversation is kept and counts toward the visitor's interest, but no lead is created. |
| `first_name`, `last_name` (or `name`) | Optional | |
| `company`, `job_title`, `phone`, `country` | Optional | |
| `interest` | Advised | What they asked about: product, solution or use case, in a few words. |
| `summary` | Advised | Your AI summary of the conversation (a few sentences). |
| `transcript` | Optional | Either a string, or an array of `{ "role": "user" \| "assistant", "text": "..." }`. Up to 20,000 characters are kept. |
| `test` | Optional | `true` for test conversations: they are kept apart from real leads. |

Field names are matched flexibly (`email` / `emailAddress` / `business_email`, `conversationId` / `room_id`, and
fields nested under `lead`, `contact`, `user`, `data`, `conversation` are all understood), so if you already have a
webhook format, send it as it is and we will check it with you.

### Example

```json
{
  "event": "lead_captured",
  "conversation_id": "room-8f2c1a",
  "user_id": "u-51b9e0",
  "session_id": "room-8f2c1a",
  "agent_id": "solix-main",
  "page_url": "https://www.solix.com/products/sap-archiving/",
  "first_name": "Priya",
  "last_name": "Nair",
  "email": "priya.nair@example-bank.com",
  "company": "Example Bank",
  "job_title": "Director, Data Platforms",
  "country": "India",
  "interest": "SAP ECC archiving before S/4HANA",
  "summary": "Moving SAP ECC to S/4HANA next year; wants to archive 12 TB of history first and asked for a demo.",
  "transcript": [
    { "role": "user", "text": "We move to S/4HANA next year. Can we archive ECC history first?" },
    { "role": "assistant", "text": "Yes. Solix SAP Archiving..." }
  ]
}
```

## Responses

| Status | Meaning | Retry? |
|---|---|---|
| `201` | Stored. Body: `{"status":"ok","conversation_id":"...","lead":true,"visitor_linked":true}` (`"duplicate":true` when the lead already existed). | No |
| `422` | Nothing to store. An **empty body `{}` with the right key returns 422**: use it as a connection test. | No |
| `400` / `413` | Not valid JSON / larger than 256 KB. | No |
| `401` | Wrong key. | No (check the key) |
| `503` | MarkHub is not configured yet. | Yes |
| `5xx` / timeout | Temporary. | Yes, with backoff (for example 1 min, 5 min, 30 min). Repeats are safe. |

## Connection test

```bash
curl -i -X POST https://solix-backend-mf5w.onrender.com/api/integrations/jessica/leads \
  -H "Content-Type: application/json" -H "X-MarkHub-Key: <key>" -d '{}'
```

Expected: `HTTP/1.1 422` with "connection test OK". `401` means the key is wrong.

## If a webhook is not possible

Either of these works for us too:

1. **An agent action / tool call.** When Jessica collects contact details, the agent calls the same endpoint with the
   same JSON (as an HTTP action configured in your agent builder).
2. **A periodic export** we can pull (an API listing conversations since a time, with the fields above).

## Privacy

The data is used by Solix only, for sales follow-up and to measure which content leads to conversations. MarkHub
deletes a person's conversations on a GDPR erasure request. Please do not send payment data or special-category data.

## Also, separately

The widget on www.solix.com loads from `uat-cdn.nextlevel.ai` and authenticates against `uat-api.nextlevel.ai`. Please
confirm the production addresses we should switch to.
