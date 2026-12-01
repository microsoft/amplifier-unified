# Install Amplifier on Windows

This is a preview. The setup file is not signed yet. You do not need WSL,
Python, Git or a terminal. The steps below describe Microsoft Edge.

1. Download the setup file from the Windows row of the [download table](INSTALL.md#downloads).
2. Microsoft Edge holds the download if it "isn't commonly downloaded".
   Choose **More actions (…) → Keep**, then the arrow beside **Delete → Keep anyway**.
3. Open the file under your usual account, without **Run as administrator**.
   Select **OK** to install. Let running chats finish before accepting an update.
   At the end, choose **Yes** to start
   Amplifier or **No** to open it later.
4. On first start, follow Amplifier's message. Windows asks whether to install a certificate named
   "Amplifier Unified (this PC only)". Select **Yes**; the default is **No**.
   This secures your browser's connection to Amplifier on this PC.
5. Connect an AI account. If Edge offers to save your API key as a password,
   choose **Not now**.

The first message can take a few minutes to prepare.
To return later, use the Start menu: **Amplifier Unified**.

## Repair an update that times out

The linked **0.138.10 installer** fixes an older update-verification timeout.
Let work finish, open it under the same account, and accept its offer to keep your
chats and settings. You do not need to uninstall or delete data first.

General same-version and damaged-program repair needs a newer installer that is
**not yet published**. See [Repair Amplifier](RESET.md) for availability and next steps.
If Setup is interrupted, reopen the same file and follow its message.

## Other setup messages

In these cases, setup or the first start does not finish. A message says what
to do:

- Setup says: "This Windows sign-in runs every program as administrator."
  Sign in to Windows with a standard account, or turn User Account Control
  on, and then run setup again.
- Setup says that the path of the Amplifier folder "is too long for Windows"
  (the limit is 59 characters). Use a Windows account with a shorter name.
- In step 4, Amplifier says that "this PC's security settings do not let it
  finish setting up its private connection to your browser". If your
  organization manages this PC, ask its IT support to trust the certificate
  file named in the message for your account.

## Preview limits

- Windows 11 with an Intel or AMD processor. ARM processors are not supported yet.
- Installs for your own Windows account only, without administrator rights.
- Fresh installs keep Amplifier's data in `%LOCALAPPDATA%\Amplifier`. Recognized earlier installations keep their existing folders.
- Your organization's download and certificate policies still apply. Ask IT if a step is blocked.

## Uninstall

Open **Settings > Apps > Installed apps**, find **Amplifier Unified (unsigned preview)**,
and choose **Uninstall**.

Choose **No** when asked to delete your chats, settings and saved accounts to keep
them. Choose **Yes**, then confirm, only to delete that data permanently.
**Cancel** leaves Amplifier installed. If uninstall cannot finish, follow its
message before opening Amplifier again.

[Detailed uninstall choices and file locations](design/native-windows-installation.md#windows-preview-reference) ·
[Network requirements](INSTALL.md#network-access) ·
[Advanced installation](DEPLOYMENT.md#manual-installation)
