# plan-connector

Run a self-hosted app that only speaks the OpenAI API on your own ChatGPT or Claude plan.

Plenty of open-source tools (memory servers such as [Honcho](https://github.com/plastic-labs/honcho), note-takers, small agents) only know how to call an OpenAI-style `/v1/chat/completions` endpoint with an API key. That means pay-as-you-go API billing on top of the subscription you already pay for. plan-connector is a small local server that takes those requests and answers them through your plan.

- A ChatGPT plan works through OpenAI's own "Sign in with ChatGPT, ChatGPT plan usage" flow for open-source, locally hosted apps.
- A Claude plan works through the official Claude Code CLI you have already signed in to. The connector never sees your Claude login.

It is one Python file using only the standard library. No dependencies.

## Read the terms first

Read this before you install anything. Both companies allow some of this and rule out some of it, and both change their terms often. None of this is legal advice, so read the current pages yourself.

### ChatGPT plan

OpenAI documents plan usage as an optional part of Sign in with ChatGPT for "open-source and locally hosted apps", and plan-connector follows that documented flow with your own sign-in, your own registered client and requests sent with `store: false` ([overview](https://developers.openai.com/siwc/token-sharing-open-source)). Things to know before you start.

- For a paid or remotely hosted app, OpenAI asks you to fill in its [interest form](https://openai.com/form/sign-in-with-chatgpt-interest/) instead of using this flow.
- The feature is marked as a preview ([limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)).
- Your plan's limits apply. On Plus, the five-hour limit is shared across every app that uses your plan ([accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)).
- In [ChatGPT Settings, Usage](https://chatgpt.com/settings/usage) you can cap how much of your weekly plan each app may use (10% to 100%) and choose whether it may spend credits once plan limits are reached. Switch the credits option off unless you want the app to be able to spend money.
- OpenAI's [Terms of Use](https://openai.com/policies/row-terms-of-use/) say "You may not share your account credentials or make your account available to anyone else". The same terms rule out automatically or programmatically extracting output. The plan-usage flow above is OpenAI's own documented route for apps, so stay inside what those docs describe.

### Claude plan

Be careful here. These are Anthropic's own words.

- The [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) for Free, Pro and Max say you may not, "Except when you are accessing our Services via an Anthropic API Key or where we otherwise explicitly permit it, to access the Services through automated or non-human means, whether through a bot, script, or otherwise."
- [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) says subscription sign-in "is intended exclusively for purchasers of Claude Free, Pro, Max, Ultra, Team, and Enterprise subscription plans and is designed to support ordinary use of Claude Code and other native Anthropic applications." Developers building products "should use API key authentication through Claude Console", and "Anthropic does not permit third-party developers to offer Claude.ai login into their own applications, or to route requests through Free, Pro, Max, or Ultra plan credentials on behalf of their users." It adds that "Advertised usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of Claude Code and the Agent SDK", and Anthropic "reserves the right to take measures to enforce these restrictions and may do so without prior notice."
- The [help centre](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan) says "when you're signed in with your Claude plan, the Claude Agent SDK and `claude -p` still draw from your subscription limits." The same page records that Anthropic announced, then paused, a change to how this usage is billed, so it may change again.

plan-connector runs Anthropic's unmodified `claude` CLI in print mode (`claude -p`), as you, on your machine, after you signed in through Anthropic's own flow. It never reads, copies, stores or forwards your Claude credentials, and nobody runs it as a service for you. You run your own copy for yourself.

That still leaves a real question. A memory server can call the model hundreds of times a day, unattended. That may not count as "ordinary, individual usage", and it may count as automated access that Anthropic hasn't explicitly permitted. We can't tell you it is allowed. If you use the Claude route, use it only for your own setup, keep the volume modest, and accept that Anthropic may limit or act on your account.

For Claude we recommend a different route if your plan allows it. Max, Ultra and Team plans now include monthly Claude API credits, $100 a month on Max, $200 on Ultra and per-seat amounts on Team ([details](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans)). You claim them into a Claude Console organisation (after seven days on the plan), create an API key there and use it like any API key. That is ordinary, permitted API use and needs no connector. The credits don't roll over, and once they run out requests stop unless you have bought credits or turned on auto-reload. Pro plans don't get them.

With such a key you can point your app straight at Anthropic. If the app supports Anthropic natively (Honcho does, with `__TRANSPORT=anthropic`), use that. Otherwise Anthropic has an [OpenAI-compatible endpoint](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk) at `https://api.anthropic.com/v1/`. Read its limits first. `response_format` must be `json_schema` with `strict: true` (`json_object` and `text` are refused), and organisation-wide keys need an `anthropic-workspace-id` header.

## Quick start with a ChatGPT plan

You need Python 3.10 or newer and a ChatGPT plan that offers plan usage to your account (the consent screen tells you if it doesn't).

```bash
git clone https://github.com/tech-team-up/plan-connector
cd plan-connector
python3 signin.py start
```

Open the URL it prints, sign in and approve plan usage. The browser then goes to a `http://127.0.0.1:1455/...` address that does not load. That is expected, wherever the browser is. Copy the whole address from the address bar, then run this.

```bash
python3 signin.py finish        # paste the address when asked
```

Make a connector key once and keep it in a private file so it survives restarts.

```bash
mkdir -p ~/.config/plan-connector && chmod 700 ~/.config/plan-connector
python3 -c 'import secrets; print("CONNECTOR_KEY=" + secrets.token_urlsafe(32))' > ~/.config/plan-connector/env
chmod 600 ~/.config/plan-connector/env
set -a; . ~/.config/plan-connector/env; set +a
CONNECTOR_PROVIDER=chatgpt python3 connector.py
```

Point your app at `http://127.0.0.1:8787/v1`, with the key as its API key. To see which models your plan offers, ask the connector with `curl -s -H "Authorization: Bearer $CONNECTOR_KEY" http://127.0.0.1:8787/v1/models`.

The connector refreshes the sign-in itself. `python3 signin.py status` shows the signed-in account, and `python3 signin.py signout` revokes the session at OpenAI and clears the tokens on your machine.

## Quick start with a Claude plan

Read the Claude part of the terms above first, and consider the API-credits route.

```bash
# 1. Install Claude Code, then sign in as the same user that will run the connector
claude auth login
claude auth status

# 2. Make a connector key once (as in the ChatGPT quick start), then run
set -a; . ~/.config/plan-connector/env; set +a
CONNECTOR_PROVIDER=claude python3 connector.py
```

Point your app at `http://127.0.0.1:8787/v1` with the key and a Claude model name such as `claude-haiku-5-5`, `claude-sonnet-5-5` or `claude-opus-5-5`.

How it runs each request

- One `claude -p` run per request, with tools, MCP servers, settings files, slash commands and saved sessions all switched off. It runs in a private folder inside `CONNECTOR_HOME`.
- Your app's system prompt replaces Claude Code's, and goes in a private temporary file, so it never shows on the command line.
- Function calling and JSON output go through Claude Code's structured output (`--json-schema`), so apps that use tools or `response_format` work.
- Claude Code always adds a short environment note (working folder, date, model and the signed-in account's email address). It can't be switched off when a custom system prompt is used, so the connector tells the model to ignore it. In our tests, a `CLAUDE.md` file in a parent folder and the user's own `~/.claude/CLAUDE.md` did not reach the model.
- Each request has a few seconds of start-up cost. `CONNECTOR_CLAUDE_CONCURRENCY` (default 4) limits how many run at once.
- The CLI gets a short allowlist of environment variables (path, home, locale, proxy and certificate settings, and Claude Code's own sign-in settings). API keys, other providers' switches, a different Anthropic endpoint and anything else in the connector's environment never reach it, so requests use your plan sign-in and nothing else gets billed.
- Claude Code always puts the signed-in account's email address and the working folder path in front of the model. The connector asks the model never to repeat them, but anyone who controls the prompts (people using your app, say) could try to coax them out. If that matters, run the connector as a user whose name and email you don't mind showing, and keep the Claude route for apps only you use.
- The tool and JSON schemas your app sends go on the CLI's command line, so other users on the same machine can see them in the process list. The system prompt and messages don't.

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `CONNECTOR_PROVIDER` | `chatgpt` | `chatgpt` or `claude` |
| `CONNECTOR_KEY` | (required, 16+ characters) | The API key your app must send |
| `CONNECTOR_BIND` / `CONNECTOR_PORT` | `127.0.0.1` / `8787` | Where to listen. Keep it local unless your app runs in a container (see Docker). |
| `CONNECTOR_HOME` | `~/.config/plan-connector` | Sign-in files, request log and route state. The folder is set to 0700 and files to 0600. |
| `CONNECTOR_TIMEOUT` | `300` | Seconds per request |
| `CONNECTOR_MAX_BODY_BYTES` | `10485760` | Largest request accepted |
| `CONNECTOR_READ_SECONDS` | `30` | A request must arrive in full within this time, or the connection is closed |
| `CONNECTOR_MAX_CONNECTIONS` | `64` | Connections handled at once. Extra ones get a 503. |
| `CONNECTOR_STATS_FILE` | `$CONNECTOR_HOME/usage.jsonl` | One line per request with the model, status, time taken and token counts. Never prompts or replies. |
| `CONNECTOR_CLAUDE_BIN` | `claude` | Path to the Claude Code CLI |
| `CONNECTOR_CLAUDE_CONCURRENCY` | `4` | Claude runs allowed at once |
| `CONNECTOR_CLAUDE_DEFAULT_MODEL` | (CLI default) | Used when a request names no model |

## The meter switch (ChatGPT provider, optional)

A busy app can use up a plan you also need for your own work. ChatGPT's own per-app weekly cap (see the terms section) is the simplest guard. If you'd prefer the app to carry on with a paid OpenAI API key once the plan gets low, use the meter switch. Once the plan's usage passes your chosen point, requests move to the paid key, keep the same model, and stay there until the plan's usage window resets.

`CONNECTOR_SWITCH_AT_USED` (a percentage, e.g. `80`) and `CONNECTOR_PAID_KEY` (an OpenAI API key) turn it on. The rest is optional.

| Variable | What it does |
| --- | --- |
| `CONNECTOR_METER_FILE` | The usage reading (default `$CONNECTOR_HOME/plan-usage.json`) |
| `CONNECTOR_STALE_SECONDS` | How old a reading may be before it counts as missing (default `1800`) |
| `CONNECTOR_ROUTE_HOOK` | A shell command run when the route changes, with `CONNECTOR_ROUTE_FROM`, `CONNECTOR_ROUTE_TO` and `CONNECTOR_ROUTE_WHY` set (handy for a notification). It gets a minimal environment, never your keys. |

The connector can't read your plan's usage itself, because OpenAI doesn't report it in API responses. Keep the meter file up to date from whatever source you trust, in this shape.

```json
{"used": 42.5, "reset_at": 1767225600, "read_at": 1766700000}
```

`used` is the percentage used in the current window, `reset_at` is when that window resets (any value that changes at each reset will do) and `read_at` is when you took the reading, in Unix seconds. While the switch is on, a missing, stale or malformed reading also moves requests to the paid key, so an unwatched plan is never run dry. Bear in mind that this means paid usage. With the switch off (the default), every request goes to the plan.

There is no meter switch for the Claude provider. When a Claude plan reaches its limit the connector returns HTTP 429, and your app's own retry or fallback settings decide what happens next.

## Using it with Honcho

Honcho configures each model role separately. Set these for every role you want on your plan. The roles are `DERIVER_MODEL_CONFIG`, `SUMMARY_MODEL_CONFIG`, `DREAM_DEDUCTION_MODEL_CONFIG`, `DREAM_INDUCTION_MODEL_CONFIG`, and `DIALECTIC_LEVELS__<level>__MODEL_CONFIG` for each recall level.

```bash
DERIVER_MODEL_CONFIG__TRANSPORT=openai
DERIVER_MODEL_CONFIG__MODEL=claude-haiku-5-5            # or a model from /v1/models on the ChatGPT route
DERIVER_MODEL_CONFIG__OVERRIDES__BASE_URL=http://plan-connector:8787/v1
DERIVER_MODEL_CONFIG__OVERRIDES__API_KEY=<your CONNECTOR_KEY>
```

Honcho can also fall back to another model on its final retry (`__FALLBACK__TRANSPORT`, `__FALLBACK__MODEL`, `__FALLBACK__OVERRIDES__API_KEY`), which is a sensible place for a paid key. plan-connector doesn't serve embeddings, so leave Honcho's embedding settings on an embeddings provider.

A smaller model is usually fine for the busy roles (note-taking, summaries, quick recall). Keep the larger models for the deeper recall levels.

## Docker

The ChatGPT provider runs well in a container, and `docker-compose.example.yml` shows how. Sign in on the host first, join the connector to your app's Docker network, and run it as your own user so the sign-in files stay yours.

The Claude provider needs the `claude` CLI and its sign-in, so the simplest setup runs it on the host as the user who signed in. If your app runs in a container, set `CONNECTOR_BIND` to an address the container can reach. With rootless Docker the host's loopback usually isn't reachable, so use a private network address, and never expose the port to the internet.

## What it supports

- `POST /v1/chat/completions`, streaming and non-streaming, with `usage` reported back
- system, user, assistant and tool messages, function tools and `tool_choice`
- `response_format` with `json_schema` or `json_object`
- `reasoning_effort` (mapped to Claude Code's effort levels on the Claude route)
- images in user messages, on the ChatGPT route only
- `GET /v1/models` lists your plan's models on the ChatGPT route (an empty list on the Claude route)
- `GET /health` answers `{"ok": ...}` to anyone without doing any work (on the Claude route it is `null` until a request with the key has checked the sign-in), and with the key also checks and shows the provider, sign-in state and current route

Sampling settings such as `temperature`, `max_tokens`, `stop` and `parallel_tool_calls` are accepted and ignored, because neither plan route takes them. `n` must be 1. Any request field it doesn't recognise gets a 400, so nothing is dropped without you knowing.

Errors keep their meaning. A usage limit is 429, a sign-in that needs redoing is 503, a request the plan can't take is 400 and an upstream fault is 502. Your app's retry and fallback logic can rely on them, and the connector never sends a failed request on to be billed somewhere else.

## Security

- Keep `CONNECTOR_KEY` secret and long. Anyone with it can spend your plan.
- Keep the port on localhost or a private network. Never expose it publicly. It is built for one person's apps, and anyone who can reach the port can keep its connections busy even without the key.
- The connector never follows a redirect on a call that carries your sign-in or API key, and `CONNECTOR_UPSTREAM` must be https (plain http is allowed only on the machine itself).
- Sign-in files live in `CONNECTOR_HOME` with owner-only permissions. Don't commit them, copy them to other people or bake them into an image.
- One person's plan, one person's use. Sharing a plan through this connector breaks both companies' terms.
- If you think a ChatGPT sign-in has leaked, disconnect the app in [ChatGPT Settings](https://chatgpt.com/settings/usage) as well as running `signin.py signout`.

Found a security problem? Please report it privately through this repository's Security tab ("Report a vulnerability"), not in a public issue.

## Tests

```bash
python3 -m unittest test_connector        # offline tests, no sign-in needed
LIVE=1 CONNECTOR_URL=http://127.0.0.1:8787/v1 CONNECTOR_KEY=... TEST_MODEL=<model> python3 -m unittest test_connector
```

The offline tests use `openssl` for the sign-in signature tests (skipped without it). The live tests need the `openai` and `pydantic` packages.

## Licence

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by OpenAI or Anthropic. ChatGPT, Claude and Claude Code are their owners' trademarks.
