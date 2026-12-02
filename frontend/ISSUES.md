# Open issues

- **Standalone cards do not update in another customer tab.** Start a standalone OTP challenge, open `/app` for the same customer in a second tab, then complete the challenge in the first tab. The second tab can keep showing the challenge until SSE reconnects or the page reloads. The C6 outbox triggers require a `hold_id`. The acting tab now closes the OTP card from the successful action response and reconnects reload the card history. The cross-tab reproduction still needs a browser check.
