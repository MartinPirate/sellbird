# Several products, and Slack delivery

## Slack delivery

Set `channels.email.provider: slack` and put a Slack incoming-webhook address
in `.env`:

```
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
```

Sellbird then works as it does with a mailbox (finding people, writing,
the Outbox, the pre-send gate, daily caps, follow-up timing), but the last
step posts each email to the channel instead of sending it: who it goes to,
the subject and the body, quoted so it can be copied as written. A person
sends it by hand. Nothing is emailed.

- Follow-ups are posted on their day, labelled as follow-ups.
- There is no inbox behind a webhook, so Sellbird reads no replies. They land
  with whoever sent the email.
- Address checks still apply: only verified addresses (and catch-alls with
  `send_to_risky: true`) are posted, so add a verifier key (`REOON_API_KEY`).
- Only `https://hooks.slack.com/` addresses are accepted, and the address is
  never logged.
- `test_connection` checks the address without posting. To post one test
  message on purpose, use `sellbird products slack-test`.

## Several products from one install

Each product gets its own home folder (config, knowledge, database,
dashboard), and runs as its own process, so no product reads another's data.

```bash
sellbird products add acme --name "Acme" --website https://acme.example --group work
sellbird products add side --name "Side Project" --website https://side.example --group personal
sellbird products list
sellbird products exec acme -- train https://acme.example
sellbird products exec --all -- status
sellbird products start              # every heartbeat + dashboard (ports from 5561)
sellbird products slack-test --all   # one test message per product's channel
```

A product with `--group` delivers to Slack. Each group's webhook goes in
`products/slack.env`, next to the registry:

```
SLACK_WEBHOOK_WORK=https://hooks.slack.com/services/...
SLACK_WEBHOOK_PERSONAL=https://hooks.slack.com/services/...
```

The runner gives each product's process only its own group's webhook, as
`SLACK_WEBHOOK_URL`. `products.yaml` and `products/` are gitignored: they hold
real product details and secrets.
