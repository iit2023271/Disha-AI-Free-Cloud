# Disha 2.5 · Set up a free online workspace

**Use fictional details and test voices only.** This setup is for trying the complete account and care-team workflow from a phone or laptop. Your computer can be off after deployment. Nothing has been published for you. Choose free plans throughout. If any screen shows a price, paid upgrade, required purchase or automatic spending, stop before confirming. Do not attach a payment method for this setup. Use a fresh workspace without existing paid services.

Use **Disha-Free-Cloud-2.5.zip** to deploy. It contains the app and one free Blueprint. The larger source archive includes tests, technical reports and alternative configurations.

## What runs where

| Service to select | What it does | Limit to remember |
| --- | --- | --- |
| Cloudflare Pages with Functions, Workers Free | Serves the website, forwards authorized API requests and protects the server secret | [Functions share the Workers quota](https://developers.cloudflare.com/pages/functions/pricing/) |
| Render Free web service | Checks permissions, handles memory, approves changes, runs safety checks and selects the next response | [Sleeps after 15 idle minutes](https://render.com/docs/free). Allow about a minute to start. Heavy outgoing traffic or exhausted quotas can suspend service |
| Neon Free Postgres | Keeps accounts, passkey public data, saved information, consent, events and reviewed content across server restarts | [Storage, compute and egress are limited](https://neon.com/pricing). Use a new, empty project |
| Workers AI on the Free plan | [Llama 3.3](https://developers.cloudflare.com/workers-ai/models/llama-3.3-70b-instruct-fp8-fast/) suggests a conversation step. [Whisper Turbo](https://developers.cloudflare.com/workers-ai/models/whisper-large-v3-turbo/) turns short clips into editable text | [10,000 Neurons per day](https://developers.cloudflare.com/workers-ai/platform/pricing/), shared with other usage. On Workers Free requests fail at the limit. Workers Paid can bill excess usage |

These are provider limits, which can change. The software cannot tell whether your account is on a paid plan. Keep Workers on Free and check each dashboard. Do not enable paid overages or set up traffic to keep the server awake. Render's free PostgreSQL database expires after 30 days. Use Neon for this configuration.

## 1 · Put the application in a private repository

Unzip the release in a new folder. Create a **private** GitHub repository. Upload the contents of the inner `Disha-AI` folder so `render.yaml`, `functions`, `web`, `ops` and `scripts` appear at the top level. GitHub Desktop can publish this folder as a private repository. Include the dotfiles from the release. Keep credentials, databases, recordings, development folders and earlier ZIPs out of Git.

Use a **new** Render service. Do not change an existing disk-backed deployment in place. This release does not move old SQLite records into PostgreSQL.

## 2 · Get the website address and AI token

1. In Cloudflare, create a **Pages** project by [connecting the repository](https://developers.cloudflare.com/pages/get-started/git-integration/). Select the main branch, no framework preset, empty root directory, build command `python3 scripts/build_pages.py` and output directory `pages-dist`. Do not use drag-and-drop hosting. The repository's `functions/[[path]].js` forwards API requests.
2. Save the permanent production website address, for example `https://my-disha.pages.dev`. Use this exact address without a path or trailing slash. Sign-in will work after step 5. Avoid changing domains after people register passkeys.
3. In the same account open **Workers AI** and use [Cloudflare's REST API token setup](https://developers.cloudflare.com/workers-ai/get-started/rest-api/). Save the **Account ID** and **API token** in a password manager. Scope the token to Workers AI Read and Edit on this account. Do not use a Global API key. The token belongs in Render only.

Cloudflare handles chat, language hints and transcription with that one token. No OpenAI, Sarvam, Hugging Face or separate language detection key is needed. Playback uses an installed device voice when available. The app does not download a model to the user's device.

## 3 · Create the database and your administrator invitation

1. In [Neon](https://console.neon.tech/) create a Free project in a region close to the Render region you intend to use. Choose **Connect**, turn connection pooling off, select the default database and copy the entire direct `postgresql://` connection string including its password. Store it privately. Do not copy a shell command or quotation marks. The application enforces [certificate and hostname verification with channel binding](https://neon.com/docs/connect/connect-securely).
2. On your computer open a terminal inside the inner `Disha-AI` folder and run the following with Python 3. No packages or models are needed.

```powershell
python scripts/cloud_keys.py --team
```

Save all three outputs privately. The **first administrator invitation** goes only in the staff enrollment page. The other two values are deployment settings. Keep the original invitation separate from its hash. Do not paste these values into messages or screenshots.

## 4 · Create the free server

In Render select **New → Blueprint**, connect your private repository and use [render.yaml](../render.yaml). Confirm the preview lists **one Free web service, no disk and no paid database**. Skip `render-pro.yaml` and `render-private.yaml`. The service uses the [lightweight Dockerfile](../ops/Dockerfile.free). Supply the following six values as service environment variables.

| Render setting | Value |
| --- | --- |
| DATABASE_URL | Direct Neon connection string |
| DISHA_ADMIN_INVITE_HASH | Generated hash, 64 characters |
| DISHA_EDGE_SECRET | Generated shared secret |
| DISHA_PUBLIC_ORIGIN | Exact production Pages address |
| CLOUDFLARE_ACCOUNT_ID | Cloudflare account ID |
| CLOUDFLARE_AI_TOKEN | Scoped Workers AI token |

Wait for the deployment. Copy the Render HTTPS address, for example `https://my-disha-api.onrender.com`, without a trailing slash. Automatic deploys are off. Manually deploy reviewed changes and coordinate updates to Pages and Render. Leave the Render hostname unchanged.

## 5 · Connect the website and sign in

In Pages project settings, add these [production variables and secrets](https://developers.cloudflare.com/pages/functions/bindings/) and **redeploy Pages**. Keep production settings out of previews.

| Pages production setting | Value |
| --- | --- |
| BACKEND_ORIGIN | Render HTTPS address |
| DISHA_PUBLIC_ORIGIN | Same Pages HTTPS address as Render |
| DISHA_EDGE_SECRET | Same generated secret as Render, stored as an encrypted secret |

1. Open your Pages address with `/health/live` appended. After startup, `cloud`, `team`, `assistant` and `workers_ai` should all be true. These indicate configuration only. The server's `/health/awake` is a process check that avoids repeatedly waking Neon. Direct patient and staff requests to Render should be refused.
2. Open **Staff sign-in** on Pages or go to `/care.html`. Open **First sign-in or recovery**, enter the original invitation and create a passkey. Sign in using the new passkey. You need a supported browser and device screen lock.
3. Under **Manage access**, click **Check AI connection**. This uses one short fictional greeting to test the credential and chat provider. It does not test transcription, medical correctness or remaining quota. Only an administrator can run it, once a minute at most.
4. Invite a second administrator for recovery, then a clinician, independent reviewer and patient. Staff register on the staff page, patients on the homepage. Use fictional aliases and separate browser profiles for testing. Verify roles independently before giving anyone access. Ordinary invitations last 30 minutes.
5. Try [publishing and withdrawing a fictional topic](CARE-TEAM.md#change-a-rule-or-educational-article-without-code). Check that an unpublished change is invisible, that a published answer shows its source and that withdrawal removes it on the next turn.
6. In a patient account enable memory under **My preferences** and save a made-up goal. Start a check-in with AI off and ask about the goal. End it and begin again, this time checking **Allow Cloudflare Workers AI**. Choose **Hindi + Hinglish**, start a voice call and speak a short fictional question. Check and edit the transcript before sending. Confirm the goal still matches. Check the same account after the server sleeps and you sign in again. Verify a different patient's account cannot see it.

## What happens to the information

Pages forwards requests to Render. Neon stores confirmed records and operational data. Cloudflare Workers AI receives eligible messages only when enabled for that check-in. A chat request can include two recent conversational exchanges, channel, language, previous action, names of available memory fields and reviewed topic titles. The server does not add saved field values, stored plan contents, articles or sign-in credentials to that prompt. Words you say or type can still contain such information. Voice clips go to Cloudflare for transcription during an enabled call. The application does not store the audio. Check provider policies before sharing any sensitive information. Ending a check-in stops future use of its grant. An already transmitted request cannot be recalled.

The model may suggest a bounded next step. The application checks authorization, current consent, freshness, allowed actions and safety before responding. A possible topic match requires confirmation and another check of the active publication. Disha cannot dispatch help, provide a diagnosis, verify a prescription or replace a clinician. Voice is turn-based, up to 11 seconds per clip, with review required on every team call.

## Recovery and limits

- **Expired first invitation**. If nobody ever enrolled and the 24-hour window has expired, run the key script again. Change only `DISHA_ADMIN_INVITE_HASH` in Render, keep the original edge secret and redeploy. Use the new invitation. This will not reset an enrolled administrator. Establish a second administrator early.
- **Waking up or signed out**. Wait about a minute, reload and sign in again. A restart invalidates sessions and clears temporary chat context. Confirmed memory and publications stay in Neon. A pending selection or unsaved draft can be lost.
- **Chat unavailable**. Check the admin connection result, token permissions, Workers AI usage and Render logs. AI requests have timeouts and a cooldown. Basic typed check-ins and reviewed topics still work when only AI is down. There is no paid provider fallback. Check the database, Render and Pages quotas separately if the entire site stops.
- **Voice unavailable**. Check microphone permission, HTTPS, the opt-in box and daily allowance. Recheck short Hindi and mixed-language clips in a quiet room. Use text if errors persist. A compatible local voice is required for spoken replies.
- **Clinical launch**. Keep this workspace restricted to fictional evaluation. Before considering real patients, follow the [clinical validation checklist](CLINICAL-VALIDATION.md), including independent review, evaluation with representative speakers, privacy and provider review, tested recovery, incident handling and reliable escalation coverage. [Render explicitly excludes Free instances from production use](https://render.com/docs/free).
