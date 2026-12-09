# BagelUp Briefing

A private, AI-hosted podcast made automatically from the BagelUp newsletter.

Every morning GitHub checks your Fastmail inbox for new emails from sam@bagelup.com. When one arrives, it:

1. Strips out ads, sponsors, webinars and footers.
2. Opens each linked article and reads the full text (paywalled sites only give a preview).
3. Has Google Gemini write a two-host conversation (Ben and Maya) covering every story.
4. Turns it into audio with two Gemini voices.
5. Adds the episode to your private feed in Apple Podcasts.

Cost: $0 (GitHub free account, Gemini free tier).

## Setup (about 30 minutes, best done on a computer)

### 1. Create the GitHub repository
1. Sign in at github.com and click **New** (or the **+** at top right, then **New repository**).
2. Name it `bagelup-podcast`.
3. Choose **Public**. (Free GitHub Pages needs a public repository. Nobody will find it unless you share the link.)
4. Leave everything else off and click **Create repository**.

### 2. Upload the files
1. On the new repository page, click **uploading an existing file**.
2. Unzip `bagelup-podcast.zip` and drag everything inside the folder (`podcast.py`, `requirements.txt`, `README.md` and the `docs` folder) into the page.
3. Click **Commit changes**.

### 3. Add the automation
1. Click **Add file**, then **Create new file**.
2. In the name box type exactly: `.github/workflows/podcast.yml`
3. Paste in the full contents of `podcast.yml`.
4. Click **Commit changes**.

### 4. Get a Fastmail app password
1. In Fastmail, go to **Settings**, then **Privacy & Security**, and create a **new app password**.
2. Give it IMAP (mail) access, name it "Podcast", and copy the password it shows you.

### 5. Get a free Gemini API key
1. Go to aistudio.google.com and sign in with a Google account.
2. Click **Get API key**, then **Create API key**, and copy it.
3. You don't need to add billing. The free tier covers this.

### 6. Store the keys in GitHub
In your repository, go to **Settings**, then **Secrets and variables**, then **Actions**, and click **New repository secret** three times:

| Name | Value |
|---|---|
| `FASTMAIL_USER` | grabelsbagels@fastmail.com |
| `FASTMAIL_APP_PASSWORD` | the app password from step 4 |
| `GEMINI_API_KEY` | the key from step 5 |

### 7. Turn on GitHub Pages
**Settings**, then **Pages**. Under "Build and deployment", set Source to **Deploy from a branch**, Branch to **main**, and folder to **/docs**. Click **Save**.

### 8. Make the first episode
1. Click the **Actions** tab. If asked, click the button to enable workflows.
2. Click **Build podcast** on the left, then **Run workflow**, then the green **Run workflow** button.
3. It takes about 5 to 15 minutes. A green check means the episode is done. The first run only uses the most recent newsletter.

### 9. Add it to Apple Podcasts
1. Your feed address is: `https://YOUR-GITHUB-USERNAME.github.io/bagelup-podcast/feed.xml`
2. On your iPhone open Apple Podcasts, go to **Library**, tap the **...** menu at top right, and choose **Follow a Show by URL**.
3. Paste the feed address and tap **Follow**.

After this, it runs every morning on its own. New episodes show up in Apple Podcasts automatically.

## Customizing (optional)
**Settings**, then **Secrets and variables**, then **Actions**, then the **Variables** tab. Add any of these:

| Variable | What it does | Default |
|---|---|---|
| `SHOW_TITLE` | Podcast name | BagelUp Briefing |
| `HOST_A_NAME`, `HOST_B_NAME` | Host names | Ben, Maya |
| `HOST_A_VOICE`, `HOST_B_VOICE` | Gemini voices (for example Charon, Algenib, Orus, Umbriel, Sulafat, Achernar, Kore) | Charon, Sulafat |
| `LISTENER_NOTE` | Tells the hosts who's listening, so they can relate stories to you | small-batch wholesale bagel business |
| `VOICE_STYLE`, `HOST_A_STYLE`, `HOST_B_STYLE` | How the voices should sound, in plain English | relaxed and warm, with dry humor |
| `NEWSLETTER_SENDER` | Which sender to turn into episodes | sam@bagelup.com |
| `IMAP_FOLDERS` | Fastmail folders to check | INBOX,Archive |

## Troubleshooting
- **Red X in Actions:** click the run, then **build**, then **Make episode** to see the message. Wrong secrets are the usual cause.
- **"No new emails":** the script only looks back 10 days and only at the folders listed above. If a Fastmail rule moves the newsletter to another folder, add that folder name to `IMAP_FOLDERS`.
- **Daily limit:** if Gemini's free daily limit runs out, the run stops cleanly and the next run picks up where it left off.
- Emails are never marked read, moved or deleted. The script also never opens unsubscribe or preference links.

## Good to know
- The feed and audio are on a public but unlisted web address. Keep the feed link to yourself.
- On Gemini's free tier, Google may use the text sent to it to improve its products. Here that's just the newsletter and public articles.
- GitHub pauses scheduled runs if a repository has no activity for 60 days. New episodes count as activity, so this only matters if the newsletter stops for two months. If it happens, the Actions tab shows a button to turn it back on.
