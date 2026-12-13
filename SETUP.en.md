English | [中文](SETUP.md)

# One-time setup: let Claude cloud sessions rent a Colab GPU

You do this once; it takes about 15 minutes. At the end you have 4 values to put into your Claude cloud environment's environment variables. At any point you can run this in a cloud session. It checks each item in turn and tells you which step you are stuck on, without ever showing a credential:

```bash
python3 /opt/colab-gpu/colab_gpu.py doctor --setup
```

The tool's own messages are in Chinese, but every one names a step number, and the step numbers below are the same as in SETUP.md.

**Do not take screenshots during setup, and do not paste any of these values into a chat.** The client secret and the refresh token are keys to your Colab account.

## Before you start

- A Google account with a paid Colab plan: Colab Pro, Pro+, or a membership that includes Colab compute units, such as Google AI Pro. The free tier can rarely get a GPU.
- A Claude Code cloud environment whose environment variables and setup script you can edit.

**When it worked:** in `doctor --setup`, the subscription check shows `SUBSCRIPTION_TIER_PRO` or `SUBSCRIPTION_TIER_PRO_PLUS` and lists GPUs such as L4 and T4.

**Common pitfall:** the Google account you authorize with in step 6 must be the one that has the Colab subscription.

## Step 1: Create a Google Cloud project

1. Open the [Google Cloud console](https://console.cloud.google.com/) and sign in with the account that has the Colab subscription.
2. Click the project picker at the top left, then **New project**.
3. Give it any **Project name**, for example `colab-gpu`. The **Project ID** (lowercase letters, digits and hyphens) is shown under the name; click **Edit** to change it.
4. Click **Create**, wait for the notification that it is done, then select the new project in the project picker.

Write down the **Project ID**. It is `COLAB_QUOTA_PROJECT`.

**When it worked:** the project picker at the top shows the new project, and the **Project info** card on the dashboard shows the same Project ID.

**Common pitfall:** the project name (which may have spaces and capitals) is not the Project ID. Use the Project ID. If `doctor --setup` says the value does not look like a Project ID, you entered the name.

## Step 2: Enable the Colab API

1. Make sure the project from step 1 is selected at the top.
2. Open the [Colab API](https://console.cloud.google.com/apis/library/colaboratory.googleapis.com) page and click **Enable**.
3. Open the [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com) page and click **Enable** there too. Recommended: large files go to Drive first and the runtime pulls them from there (dozens of times faster than uploading to the runtime directly), Blender, driver files and fonts are cached in Drive, and `run --drive` needs it. Without it everything still works, only slower. The tool can only see files it created itself.

**When it worked:** the button changes to **Manage** and the page says the API is enabled.

**Common pitfall:** enabling it in a different project. APIs are enabled per project, and it has to be the project named by `COLAB_QUOTA_PROJECT`. A newly enabled API can take a few minutes to work; if `doctor --setup` reports `SERVICE_DISABLED`, wait a little and try again.

## Step 3: Fill in the OAuth app's basic information

1. Open [Google Auth Platform](https://console.cloud.google.com/auth/overview). The first time, you see a **Get started** button. Click it:
   - App information: any app name (for example `colab-gpu`), and your own address as the user support email.
   - Audience: choose **External**.
   - Contact information: your own email address.
   - Agree to the policy and click **Create**.
2. Click **Branding** on the left. Under **App domain**, fill in:
   - Application home page and application privacy policy link: pages you control, such as your own website or a simple page on `<your-username>.github.io`.
   - Authorized domains: the domain those two links are on.
3. Click **Save**.

**When it worked:** the Branding page saves without a red error.

**Common pitfall:** without these links, the **Publish app** button in the next step stays greyed out. For an app only you use, you do not need to submit it for brand verification.

## Step 4: Publish the app to production

1. Click **Audience** on the left.
2. Under **Publishing status**, click **Publish app** and confirm.

**When it worked:** the publishing status reads **In production**.

**Common pitfall:** if the app stays in **Testing**, the refresh token from step 6 **expires after 7 days**, and `doctor --setup` then reports `invalid_grant`. A token you got while the app was in Testing still expires after you publish, so go back to step 6 and get a new one.

## Step 5: Create an OAuth client

1. Click **Clients** on the left, then **Create client**.
2. Choose **Web application** as the application type, and give it any name.
3. Under **Authorized redirect URIs**, click **Add URI** and enter:

   ```
   https://developers.google.com/oauthplayground
   ```

4. Click **Create**. The dialog shows the **Client ID** (ending in `.apps.googleusercontent.com`) and the **Client secret** (starting with `GOCSPX-`).

The client ID is `COLAB_CLIENT_ID` and the client secret is `COLAB_CLIENT_SECRET`. Save them in a password manager, or go straight on to steps 6 and 7.

**When it worked:** the web application client appears in the **Clients** list.

**Common pitfall:** the client secret is **shown only once**, when you create the client; after you close the dialog the console shows only its last few characters. If you did not save it, add a new secret in the client's details and disable the old one. The redirect URI must match exactly, with no trailing slash, or the next step fails with `redirect_uri_mismatch`.

## Step 6: Get a refresh token from the OAuth Playground

1. Open the [OAuth Playground](https://developers.google.com/oauthplayground).
2. Click the gear icon at the top right, tick **Use your own OAuth credentials**, enter the client ID and secret from step 5, and close the panel.
3. In the box at the bottom of Step 1 on the left, enter (the two scopes separated by a space):

   ```
   https://www.googleapis.com/auth/colaboratory https://www.googleapis.com/auth/drive.file
   ```

   Entering both is recommended. If you do not want the tool to use Drive, enter only the first one; large files then go straight to the runtime, which is slow.
4. Click **Authorize APIs** and sign in with the account that has the Colab subscription. When you see **Google hasn't verified this app**, click **Advanced**, then **Go to … (unsafe)**. It is your own app, so this is fine.
5. On the permissions page, **tick every checkbox** (above all the Colab one) and click **Continue**.
6. Back in the Playground, click **Exchange authorization code for tokens** under Step 2.
7. A **Refresh token** field appears, with a value starting with `1//`. That is `COLAB_REFRESH_TOKEN`. Copy only that field's value.

**When it worked:** Step 2 shows both a Refresh token and an Access token field.

**Common pitfalls:**
- **Do not screenshot this page or paste it into a chat.** It shows the client secret and the tokens in plain text.
- Not ticking **Use your own OAuth credentials**: the token is issued to the Playground's own client and is revoked automatically within 24 hours; `doctor --setup` reports `unauthorized_client`.
- Copying the access token (starts with `ya29.`, expires in an hour) or the authorization code (starts with `4/`, works only once) instead.
- Leaving the Colab checkbox unticked on the permissions page: the token then lacks the `colaboratory` scope.

## Step 7: Put the values into your Claude cloud environment

1. Open your Claude Code cloud environment's settings (in the environment menu, click the gear next to the current environment; in a Claude project, it is Project settings, then the cloud environment).
2. Add 4 environment variables (copy the names exactly; replace the text after `=` with your values, without quotes):

   ```
   COLAB_CLIENT_ID=client ID from step 5
   COLAB_CLIENT_SECRET=client secret from step 5
   COLAB_REFRESH_TOKEN=refresh token from step 6
   COLAB_QUOTA_PROJECT=Project ID from step 1
   ```

   Two optional variables are not secret; add them if you need them: `COLAB_MAX_CU` (the most compute units one job may spend, default 50; within it the agent runs jobs without asking you) and `COLAB_CU_RATES` (overrides the built-in cost estimates). See the [README](README.en.md#environment-variables-the-person-fills-them-in-the-cloud-environment-the-agent-reads-them-and-never-prints-them).

3. Add this line to the setup script, so every session installs the code to `/opt/colab-gpu` when it starts:

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

4. Save, then **start a new session** (a session that is already open does not see new variables) and ask Claude to run `python3 /opt/colab-gpu/colab_gpu.py doctor --setup`.

**When it worked:** the last line says the one-time setup is done (一次性设置都做好了). Then run the probe job once:

```bash
python3 /opt/colab-gpu/colab_gpu.py run --name probe --gpu L4,T4 --script /opt/colab-gpu/jobs/probe.sh
```

**Common pitfall:** spaces or quotes around a value, or a secret copied from the Playground request line together with `&scope=…`. The tool fixes these and warns you, but it is better to clean them up in the environment settings. The setup script cannot read environment variables, so your credentials never take part in the install.

## Revoking access

Remove the app under [Google Account → Third-party apps & services](https://myaccount.google.com/connections); every token stops working at once. To use the tool again afterwards, start over from step 6.
