**To:** nextlevel.ai (Solix account contact)
**Subject:** Solix: sending Jessica conversations and leads to our MarkHub system
**Attach:** `jessica-webhook-spec.md` (or paste it below the email)

---

Hi <name>,

We are bringing all www.solix.com leads into MarkHub, our own lead and visitor-journey system. Forms and page visits
are already connected. The missing piece is Jessica: the details visitors share in the chat stay on your side, so
they never reach our sales team's view of the account.

Could you set up a webhook that posts each Jessica conversation to MarkHub? The attached spec has the endpoint, the
fields and an example. In short:

1. A JSON `POST` when Jessica captures contact details and/or when the conversation ends.
2. Please include the widget's `user_id` and `session_id` (the values `getUserId()` / `getActiveSession()` return on
   the page): that is how we join the chat to the visitor's browsing.
3. Repeats are fine: we de-duplicate on `conversation_id`.

We will share the access key through <password manager>, not by email. An empty `{}` POST with the key returns 422:
that confirms the connection without creating anything.

If a webhook isn't available, an agent HTTP action calling the same endpoint, or an export API we can poll, would work
as well.

Two related questions:

* The widget on www.solix.com still loads from `uat-cdn.nextlevel.ai` / `uat-api.nextlevel.ai`. What are the production
  addresses, and when should we switch?
* Do you already send lead notifications anywhere for Solix (email, HubSpot, Digiprise)? We want to avoid sales getting
  the same lead twice.

Could you let us know the timeline, or who on your side we should work with?

Thanks,
<your name>
Solix marketing
